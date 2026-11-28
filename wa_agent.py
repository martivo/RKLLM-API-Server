#!/usr/bin/env python3
"""Minimal WhatsApp agent for the RKLLM API server.

Built for a slow NPU with a single KV cache, so every design choice keeps the
prompt small and the conversation append-only:

- one request at a time: chat messages and scheduled tasks share one queue
- a short system prompt (constant within a conversation) and one `shell` tool
- history is only ever appended to, so the server can stay in KV-incremental
  mode and prefill just the new turn instead of the whole prompt
- tool output is truncated, because every 30 tokens of it costs ~1s of prefill

Standing knowledge lives in files, not in the conversation:

- notes.md           remembered facts, included in the system prompt
- tasks/<name>.md    scheduled jobs: a "schedule:" line plus instructions
- tasks/<name>.notes what the agent learned while running that job

Configuration is by environment variable (see AGENT.md).  Run with --cli to
chat on stdin without WhatsApp.
"""
import hashlib
import hmac
import http.server
import json
import logging
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("wa_agent")


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


API_URL = os.environ.get("AGENT_API_URL", "http://127.0.0.1:8000/v1").rstrip("/")
MODEL = os.environ.get("AGENT_MODEL", "")
DATA_DIR = os.environ.get("AGENT_DATA_DIR", "/root/agent")
WORKDIR = os.environ.get("AGENT_WORKDIR", "/root")
ALLOW_FROM = {n.strip().lstrip("+") for n in os.environ.get("AGENT_ALLOW_FROM", "").split(",") if n.strip()}
PREFIX = os.environ.get("AGENT_PREFIX", "").strip()
NOTIFY_TO = os.environ.get("AGENT_NOTIFY_TO", "").strip().lstrip("+")
MAX_STEPS = _env_int("AGENT_MAX_STEPS", 15)
TOOL_TIMEOUT = _env_int("AGENT_TOOL_TIMEOUT", 900)
TOOL_OUTPUT_CHARS = _env_int("AGENT_TOOL_OUTPUT_CHARS", 8000)
HISTORY_CHARS = _env_int("AGENT_HISTORY_CHARS", 24000)
NOTES_CHARS = _env_int("AGENT_NOTES_CHARS", 2000)
WEBHOOK_TOKEN = os.environ.get("AGENT_WEBHOOK_TOKEN", "")   # empty: no webhook listener
WEBHOOK_PORT = _env_int("AGENT_WEBHOOK_PORT", 8002)
WEBHOOK_REPEAT = _env_int("AGENT_WEBHOOK_REPEAT", 3600)
WEBHOOK_STEPS = _env_int("AGENT_WEBHOOK_STEPS", 6)
SESSION_IDLE = _env_int("AGENT_SESSION_IDLE", 3600)
REQUEST_TIMEOUT = _env_int("AGENT_REQUEST_TIMEOUT", 3600)
PROGRESS = os.environ.get("AGENT_PROGRESS", "1") == "1"
BASE_PROMPT = os.environ.get("AGENT_SYSTEM_PROMPT") or (
    "You are a Linux ops assistant answering over WhatsApp. "
    "Use the shell tool to investigate, one command at a time. "
    "If a command fails or is not enough, try another way before answering. "
    "Never guess what a command would print; run it. "
    "Never change files, images or containers unless the user asked for that exact change. "
    "Your only tool is shell. These programs are installed; run them through the shell tool. "
    "image-updates, with no arguments, reports newer versions and critical CVEs for every "
    "service in one run and changes nothing; for any question about updates or CVEs run it "
    "first, on its own. image-updates <name> reports one service. "
    "image-apply <service> [new-tag] updates one service when the user asks for it "
    "(backs up the files, pulls or rebuilds, recreates). Without a tag it only refreshes the "
    "current tag. To move to another version give it: image-apply haproxy 3.4.7, or for a "
    "service built from a Dockerfile: image-apply phonesync ubuntu:24.10. "
    "Report only what its output says was done; if it fails, read its message and fix the arguments. "
    "Both find the compose file themselves, so do not open or print it for these questions. "
    "When you have the answer, reply in short plain text. "
    "WhatsApp shows no tables or headings; use short lines and *bold* only."
)

NOTES_FILE = os.path.join(DATA_DIR, "notes.md")
TASKS_DIR = os.path.join(DATA_DIR, "tasks")
STATE_FILE = os.path.join(TASKS_DIR, ".state.json")

TOOLS = [{
    "type": "function",
    "function": {
        "name": "shell",
        "description": "Run a shell command and return its output.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
}]

HELP = (
    "/stop - stop what is running and drop queued messages\n"
    "/new - start a new conversation\n"
    "/status - model and history size\n"
    "/note <text> - remember something\n"
    "/notes - show what is remembered\n"
    "/task list\n"
    "/task add <name> <schedule> | <instructions>\n"
    "/task show|run|rm <name>\n"
    "Schedules: every 30m, every 6h, every 2d, daily 08:00"
)


def strip_prefix(text):
    """Return the message without AGENT_PREFIX, or None if it is not addressed
    to the agent.  With no prefix configured every message is."""
    if not PREFIX:
        return text
    if text[:len(PREFIX)].lower() != PREFIX.lower():
        return None
    rest = text[len(PREFIX):]
    if rest and not rest[0].isspace() and rest[0] not in ",:" and PREFIX[-1].isalnum():
        return None  # "botany ..." is not "bot ..."
    return rest.lstrip(" \t,:").strip() or None


def _read(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return default


def _tail(text, limit):
    return text if len(text) <= limit else "[...]\n" + text[-limit:]


def _http_json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def resolve_model():
    """Return AGENT_MODEL, or the first model the server lists (waits for it)."""
    if MODEL:
        return MODEL
    while True:
        try:
            models = _http_json(f"{API_URL}/models").get("data", [])
            if models:
                return models[0]["id"]
            log.warning("API lists no models yet")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.info("Waiting for the API at %s (%s)", API_URL, exc)
        time.sleep(5)


class Stopped(Exception):
    """The user sent /stop."""


STOP = threading.Event()
_running = {"proc": None}


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)   # the shell and everything it started
    except OSError:
        pass


def request_stop():
    """Stop the current step: the shell command and the model's generation."""
    STOP.set()
    proc = _running["proc"]
    if proc is not None:
        _kill(proc)
    try:
        _http_json(f"{API_URL}/abort", {}, timeout=10)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.warning("Abort request failed: %s", exc)


def run_shell(command):
    proc = subprocess.Popen(
        command, shell=True, cwd=WORKDIR, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace",
    )
    _running["proc"] = proc
    try:
        out = proc.communicate(timeout=TOOL_TIMEOUT)[0].strip()
        if proc.returncode != 0:
            out = f"{out}\n[exit code {proc.returncode}]".strip()
    except subprocess.TimeoutExpired:
        _kill(proc)
        proc.communicate()
        out = f"[command timed out after {TOOL_TIMEOUT}s]"
    finally:
        _running["proc"] = None
    if not out:
        out = "[no output]"
    if len(out) > TOOL_OUTPUT_CHARS:
        half = TOOL_OUTPUT_CHARS // 2
        out = f"{out[:half]}\n[... {len(out) - 2 * half} chars cut ...]\n{out[-half:]}"
    return out


def build_system_prompt():
    """Base prompt plus the notes file.  Built once per conversation so the
    prompt stays constant (and the KV cache valid) while the agent edits notes."""
    prompt = (f"{BASE_PROMPT}\nOnly when the user asks you to remember something, run: "
              f"echo '- the fact' >> {NOTES_FILE}")
    notes = _read(NOTES_FILE).strip()
    if notes:
        prompt += f"\n\nYour notes:\n{_tail(notes, NOTES_CHARS)}"
    return prompt


_BAD_CALL_RE = re.compile(r"<tool_call|</tool_call>|<function[\s=>-]", re.IGNORECASE)
BAD_CALL_HINT = (
    "That tool call was malformed and nothing ran. The only tool is shell and its only "
    "parameter is command. Call it again in exactly the tool call format from your instructions."
)


MAX_BAD_CALLS = 3
_SALVAGE_RE = re.compile(r"<tool_call>\s*(?:command|shell)\s*[:=]\s*(.+?)\s*(?:\n\s*<|</|\Z)", re.DOTALL)


def salvage_command(content):
    """Recover the command from a call written as '<tool_call> command: ls -l </parameter>...'.

    Only this one shape is accepted (the argument name, then the value); any
    other broken call is sent back to the model instead of being guessed at."""
    m = _SALVAGE_RE.search(content)
    command = m.group(1).strip() if m else ""
    return command if command and "<tool_call" not in command else None


class Agent:
    """One append-only conversation against the chat completions API."""

    def __init__(self, model):
        self.model = model
        self.history = []
        self.system = None
        self.last_used = 0.0
        self.max_steps = MAX_STEPS

    def reset(self):
        self.history = []
        self.system = None

    def history_chars(self):
        return sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls") or ""))
                   for m in self.history)

    def _complete(self):
        if self.system is None:
            self.system = build_system_prompt()
        body = {
            "model": self.model,
            "stream": False,
            "tools": TOOLS,
            "messages": [{"role": "system", "content": self.system}] + self.history,
        }
        resp = _http_json(f"{API_URL}/chat/completions", body, timeout=REQUEST_TIMEOUT)
        return resp["choices"][0]["message"]

    def handle(self, text, notify=lambda _msg: None):
        """Answer one user message; returns the reply text."""
        now = time.time()
        notes = []
        if self.history and SESSION_IDLE and now - self.last_used > SESSION_IDLE:
            self.reset()
        elif self.history_chars() > HISTORY_CHARS:
            self.reset()
            notes.append("(context was full, started a new conversation)")
        self.last_used = now

        log.info("user: %s", text)
        start = len(self.history)
        self.history.append({"role": "user", "content": text})
        try:
            return "\n".join(notes + [self._steps(notify)])
        except Stopped:
            del self.history[start:]   # forget the unfinished turn
            raise

    def _steps(self, notify):
        bad_calls = 0
        for _step in range(self.max_steps):
            msg = self._complete()
            if STOP.is_set():
                raise Stopped()
            calls = msg.get("tool_calls") or []
            content = (msg.get("content") or "").strip()
            if not calls and _BAD_CALL_RE.search(content):
                # The model tried to call a tool but the server could not parse it.
                command = salvage_command(content)
                if command:
                    log.info("malformed tool call, recovered the command from: %s", content)
                    calls = [{"id": f"call_{int(time.time() * 1000)}", "type": "function",
                              "function": {"name": "shell",
                                           "arguments": json.dumps({"command": command})}}]
                    content = content[:_BAD_CALL_RE.search(content).start()].strip()
                else:
                    bad_calls += 1
                    log.info("malformed tool call (%d): %s", bad_calls, content)
                    if bad_calls >= MAX_BAD_CALLS:
                        self.history.append({"role": "assistant", "content": content})
                        self.last_used = time.time()
                        return (f"The model failed to write a valid tool call {bad_calls} times, "
                                "so nothing ran. Try again or send /new.")
                    self.history.append({"role": "assistant", "content": content})
                    self.history.append({"role": "user", "content": BAD_CALL_HINT})
                    continue
            if not calls:
                log.info("reply: %s", content)
                self.history.append({"role": "assistant", "content": content})
                self.last_used = time.time()
                return content or "(empty answer)"

            self.history.append({"role": "assistant", "content": content, "tool_calls": calls})
            for call in calls:
                fn = call.get("function", {})
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                command = args.get("command") if isinstance(args, dict) else None
                if fn.get("name") != "shell" or not isinstance(command, str) or not command.strip():
                    result = "[error: call the shell tool with a 'command' string]"
                else:
                    log.info("shell: %s", command)
                    if PROGRESS:
                        notify(f"$ {command}")
                    result = run_shell(command)
                    log.info("shell output (%d chars): %s", len(result),
                             result if len(result) <= 2000 else result[:1000] + "\n[...]\n" + result[-1000:])
                    if STOP.is_set():
                        raise Stopped()
                self.history.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
        self.last_used = time.time()
        return (f"Stopped after {self.max_steps} steps without a final answer. "
                "Send a follow-up to continue or /new to start over.")


# --- Scheduled tasks -------------------------------------------------------

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
_EVERY_RE = re.compile(r"^every\s+(\d+)\s*([mhd])$")
_DAILY_RE = re.compile(r"^daily\s+(\d{1,2}):(\d{2})$")


def parse_schedule(text):
    """'every 6h' -> ('every', 21600); 'daily 08:00' -> ('daily', (8, 0)); else None."""
    text = text.strip().lower()
    m = _EVERY_RE.match(text)
    if m and int(m.group(1)) > 0:
        return "every", int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
    m = _DAILY_RE.match(text)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return "daily", (int(m.group(1)), int(m.group(2)))
    return None


def next_run(schedule, last):
    """Earliest time a task should run again, given when it last ran."""
    kind, value = schedule
    if kind == "every":
        return last + value
    t = time.localtime(last)
    due = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, value[0], value[1], 0, 0, 0, -1))
    return due if due > last else due + 86400


def _task_path(name, ext=".md"):
    return os.path.join(TASKS_DIR, name + ext)


def load_task(name):
    """Return (schedule or None, instructions) for a task file, or None if missing."""
    raw = _read(_task_path(name), None)
    if raw is None:
        return None
    first, _, body = raw.partition("\n")
    if first.lower().startswith("schedule:"):
        return parse_schedule(first.split(":", 1)[1]), body.strip()
    return None, raw.strip()


def list_tasks():
    try:
        return sorted(f[:-3] for f in os.listdir(TASKS_DIR)
                      if f.endswith(".md") and _NAME_RE.match(f[:-3]))
    except OSError:
        return []


def _load_state():
    try:
        return json.loads(_read(STATE_FILE, "{}"))
    except ValueError:
        return {}


def _save_state(state):
    os.makedirs(TASKS_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh)


def due_tasks(now=None):
    """Names of tasks whose schedule has come up; marks them as run.

    A task seen for the first time is only registered, so it first runs at its
    next scheduled time rather than the moment the file appears."""
    now = now or time.time()
    state = _load_state()
    due = []
    changed = False
    for name in list_tasks():
        schedule = load_task(name)[0]
        if schedule is None:
            continue
        if name not in state:
            state[name] = now
            changed = True
        elif next_run(schedule, state[name]) <= now:
            state[name] = now
            changed = True
            due.append(name)
    if changed:
        _save_state(state)
    return due


def task_prompt(name):
    _schedule, body = load_task(name)
    prompt = f"Scheduled task '{name}'. Carry it out now.\n\nInstructions:\n{body}"
    learned = _read(_task_path(name, ".notes")).strip()
    if learned:
        prompt += f"\n\nWhat you learned on earlier runs:\n{_tail(learned, NOTES_CHARS)}"
    prompt += (
        f"\n\nIf you find a faster or more reliable way to do this task, append one line "
        f"about it to {_task_path(name, '.notes')}. "
        "Finish with a short report. If nothing needs the user's attention, reply exactly: NOTHING"
    )
    return prompt


EVENT_PROMPT = (
    "This is an alert from a monitoring system, delivered by webhook. It is not a message "
    "from the user.\n\n{text}\n\n"
    "You run in a container on the same host; other services run in their own containers, "
    "which `docker ps --format '{{{{.Names}}}} {{{{.Status}}}}'` and `docker logs --tail 50 <name>` "
    "show when Docker is available. If there is a 'What to check' line, do what it says. "
    "Otherwise check only what the alert names (a host, service, disk or container). "
    "Use a few commands that only read. Do not change, restart or update anything, and do "
    "not search the filesystem for the alert's text. "
    "Finish with a short report: what the alert says and what you found."
)


def webhook_event(body):
    """Turn a webhook body into (key, text, investigate).

    Grafana and Alertmanager send {"status", "alerts": [{status, labels, annotations,
    fingerprint}]}.  Such an alert is only looked into when its rule carries an `agent`
    annotation saying what to check: a small model cannot work that out from an alert
    name, and a test notification has nothing to check.  Without it, and when resolved,
    the alert is passed on as a message.  Anything else is taken as text ({"text": ...},
    {"message": ...} or the raw body) and looked into.  The key identifies a repeat.
    """
    raw = body.decode("utf-8", "replace").strip()
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("alerts"), list):
        lines, marks, hints = [], [], []
        for alert in data["alerts"]:
            if not isinstance(alert, dict):
                continue
            labels = dict(alert.get("labels") or {})
            notes = alert.get("annotations") or {}
            status = alert.get("status", "firing")
            name = labels.pop("alertname", "alert")
            detail = notes.get("summary") or notes.get("description") or ""
            extra = ", ".join(f"{k}={v}" for k, v in sorted(labels.items()))
            lines.append(" ".join(x for x in (f"{status}: {name}", detail, f"({extra})" if extra else "") if x))
            marks.append(f"{status}:{alert.get('fingerprint') or name + extra}")
            hint = str(notes.get("agent") or "").strip()
            if hint and status != "resolved" and hint not in hints:
                hints.append(hint)
        text = "\n".join(lines)
        key = "|".join(sorted(marks))
        investigate = bool(hints) and data.get("status") != "resolved"
        if investigate:
            text += "\nWhat to check: " + " ".join(hints)
    else:
        if isinstance(data, dict):
            raw = str(data.get("text") or data.get("message") or raw)
        text, key, investigate = raw, raw, True
    return hashlib.sha256(key.encode()).hexdigest(), _tail(text, 2000), investigate


def start_webhook(inbox, port=None):
    """Listen for POSTs and queue them: ("event", None, text) for the model to look
    into, ("say", None, text) for what is only passed on (see webhook_event)."""
    last_seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _reply(self, code, text):
            self.send_response(code)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(text.encode() + b"\n")

        def do_POST(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            given = self.headers.get("Authorization", "").removeprefix("Bearer ").strip() \
                or (query.get("token") or [""])[0]
            if not hmac.compare_digest(given.encode(), WEBHOOK_TOKEN.encode()):
                return self._reply(401, "wrong or missing token")
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 65536:
                return self._reply(413, "body must be 1 to 65536 bytes")
            key, text, investigate = webhook_event(self.rfile.read(length))
            if not text:
                return self._reply(400, "nothing to report")
            now = time.time()
            if now - last_seen.get(key, 0) < WEBHOOK_REPEAT:
                return self._reply(200, "repeat, ignored")
            last_seen[key] = now
            log.info("webhook: %s", text.replace("\n", " | "))
            inbox.put(("event" if investigate else "say", None, text))
            self._reply(202, "queued")

    server = http.server.ThreadingHTTPServer(("0.0.0.0", WEBHOOK_PORT if port is None else port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Webhook listening on port %d", server.server_address[1])
    return server


class Core:
    """Routes chat messages, slash commands and scheduled tasks to the model."""

    def __init__(self, model):
        self.chat = Agent(model)

    def run_task(self, name, notify=lambda _msg: None):
        """Run a task in its own short conversation; returns the report."""
        if load_task(name) is None:
            return f"No task named {name}."
        log.info("Running task %s", name)
        report = Agent(self.chat.model).handle(task_prompt(name), notify)
        # Let the user follow up on the report in the normal chat.
        self.chat.history.append({"role": "user", "content": f"(scheduled task '{name}' ran)"})
        self.chat.history.append({"role": "assistant", "content": report})
        self.chat.last_used = time.time()
        return report

    def run_event(self, text, notify=lambda _msg: None):
        """Look into a webhook event in its own short conversation; returns the report."""
        agent = Agent(self.chat.model)
        agent.max_steps = WEBHOOK_STEPS   # an alert must not keep the model busy for long
        report = agent.handle(EVENT_PROMPT.format(text=text), notify)
        self.chat.history.append({"role": "user", "content": f"(webhook event)\n{text}"})
        self.chat.history.append({"role": "assistant", "content": report})
        self.chat.last_used = time.time()
        return report

    def command(self, text, notify=lambda _msg: None):
        """Handle slash commands without the model; None if not a command."""
        cmd, _, rest = text.strip().partition(" ")
        cmd, rest = cmd.lower(), rest.strip()
        if not re.match(r"^/[a-z]+$", cmd):
            return None  # not a command; "/root/compose is ..." goes to the model
        if cmd == "/tasks":
            cmd = "/task"
        if cmd == "/stop":
            return "Nothing is running."   # a running job is stopped before it gets here
        if cmd == "/new":
            self.chat.reset()
            return "Started a new conversation."
        if cmd == "/status":
            return (f"model: {self.chat.model}\nhistory: {len(self.chat.history)} messages, "
                    f"{self.chat.history_chars()} chars (limit {HISTORY_CHARS})\n"
                    f"tasks: {', '.join(list_tasks()) or 'none'}")
        if cmd == "/note" and rest:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(NOTES_FILE, "a", encoding="utf-8") as fh:
                fh.write(f"- {rest}\n")
            return "Noted. It applies from the next conversation (/new)."
        if cmd == "/notes":
            return _read(NOTES_FILE).strip() or "No notes yet."
        if cmd == "/task":
            return self._task_command(rest, notify)
        if cmd == "/help":
            return HELP
        return f"Unknown command {cmd}.\n{HELP}"

    def _task_command(self, rest, notify):
        sub, _, arg = rest.partition(" ")
        sub, arg = sub.lower() or "list", arg.strip()
        if sub == "list":
            state = _load_state()
            lines = []
            for name in list_tasks():
                schedule = load_task(name)[0]
                if schedule is None:
                    lines.append(f"{name}: no valid schedule (manual only)")
                else:
                    nxt = next_run(schedule, state.get(name, time.time()))
                    lines.append(f"{name}: next {time.strftime('%a %H:%M', time.localtime(nxt))}")
            return "\n".join(lines) or "No tasks."
        if sub == "add":
            head, sep, body = arg.partition("|")
            name, _, schedule = head.strip().partition(" ")
            if not sep or not body.strip() or not _NAME_RE.match(name) or not parse_schedule(schedule):
                return ("Usage: /task add <name> <schedule> | <instructions>\n"
                        "Name: lowercase letters, digits, - and _. "
                        "Schedules: every 30m, every 6h, every 2d, daily 08:00")
            os.makedirs(TASKS_DIR, exist_ok=True)
            with open(_task_path(name), "w", encoding="utf-8") as fh:
                fh.write(f"schedule: {schedule.strip().lower()}\n{body.strip()}\n")
            state = _load_state()
            state[name] = time.time()
            _save_state(state)
            return f"Task {name} saved. Try it now with: /task run {name}"
        if sub in ("show", "run", "rm") and not (_NAME_RE.match(arg) and load_task(arg) is not None):
            return f"No task named {arg or '?'}."
        if sub == "show":
            learned = _read(_task_path(arg, ".notes")).strip()
            return _read(_task_path(arg)).strip() + (f"\n\nLearned:\n{learned}" if learned else "")
        if sub == "run":
            return f"[{arg}] {self.run_task(arg, notify)}"
        if sub == "rm":
            for ext in (".md", ".notes"):
                if os.path.exists(_task_path(arg, ext)):
                    os.remove(_task_path(arg, ext))
            return f"Task {arg} removed."
        return f"Unknown /task command '{sub}'.\n{HELP}"

    def dispatch(self, text, notify=lambda _msg: None):
        """Answer one inbound message (command or chat)."""
        STOP.clear()
        try:
            reply = self.command(text, notify)
            if reply is None:
                reply = self.chat.handle(text, notify)
            return reply
        except Stopped:
            return "Stopped."
        except Exception as exc:
            log.exception("Request failed")
            return f"Error: {exc}"


def run_cli(core):
    print("wa_agent CLI mode (no scheduler; use /task run). /help lists commands, Ctrl-D quits.")
    for line in sys.stdin:
        if line.strip():
            print(core.dispatch(line.strip(), notify=lambda m: print(f"  {m}", flush=True)), flush=True)


def run_whatsapp(core):
    import segno
    from neonize.client import NewClient
    from neonize.events import ConnectedEv, MessageEv
    from neonize.utils.jid import build_jid
    from neonize.utils.message import extract_text

    os.makedirs(DATA_DIR, exist_ok=True)
    qr_path = os.path.join(DATA_DIR, "qr.png")
    client = NewClient(os.path.join(DATA_DIR, "whatsapp.db"))
    inbox = queue.Queue()
    connected = threading.Event()
    busy = threading.Event()   # the worker is handling a message or task
    seen_ids = set()
    sent_ids = set()
    sent_texts = set()
    started = time.time()

    def on_qr(_client, data):
        qr = segno.make_qr(data)
        qr.terminal(compact=True)
        try:
            qr.save(qr_path, scale=8)
        except OSError as exc:
            log.warning("Could not write %s: %s", qr_path, exc)
        log.info("Scan the QR code above (WhatsApp > Linked devices), or open %s", qr_path)

    client.event.qr(on_qr)

    def me_users():
        # get_me() crashes the process before login, so only call it once connected.
        if not connected.is_set():
            return set()
        try:
            me = client.get_me()
            return {u for u in (me.JID.User, me.LID.User) if u}
        except Exception:
            return set()

    def home_chat():
        """Where unprompted task reports go: AGENT_NOTIFY_TO or the self chat."""
        if NOTIFY_TO:
            return build_jid(NOTIFY_TO)
        return build_jid(client.get_me().JID.User)

    def send(chat, text):
        try:
            resp = client.send_message(chat, text)
            sent_ids.add(resp.ID)
            sent_texts.add(text)
        except Exception as exc:
            log.error("Sending to %s failed: %s", chat.User, exc)

    @client.event(ConnectedEv)
    def _on_connected(_client, _ev):
        connected.set()
        if os.path.exists(qr_path):
            os.remove(qr_path)
        log.info("WhatsApp connected as %s", ", ".join(sorted(me_users())) or "?")

    @client.event(MessageEv)
    def _on_message(_client, ev):
        src = ev.Info.MessageSource
        msg_id = ev.Info.ID
        if src.IsGroup or msg_id in seen_ids or msg_id in sent_ids:
            return
        seen_ids.add(msg_id)
        ts = ev.Info.Timestamp
        if ts > 1e12:
            ts /= 1000
        if ts and ts < started - 600:
            return  # backlog delivered on reconnect
        text = strip_prefix((extract_text(ev.Message) or "").strip())
        if not text:
            return
        if src.IsFromMe:
            # Only the "message yourself" chat, and never our own replies.
            if src.Chat.User not in me_users() or text in sent_texts:
                return
        else:
            senders = {u for u in (src.Sender.User, src.SenderAlt.User) if u}
            if not senders & ALLOW_FROM:
                log.warning("Ignoring message from %s (not in AGENT_ALLOW_FROM)", sorted(senders))
                return
        if text.lower() == "/stop" and busy.is_set():
            # Handled here, not queued: the worker is busy with what we stop.
            dropped = 0
            while True:
                try:
                    inbox.get_nowait()
                    dropped += 1
                except queue.Empty:
                    break
            threading.Thread(target=request_stop, daemon=True).start()
            if dropped:
                send(src.Chat, f"Stopping; dropped {dropped} queued message(s).")
            return
        inbox.put(("msg", src.Chat, text))

    def worker():
        while True:
            kind, chat, text = inbox.get()
            busy.set()
            try:
                if kind == "say":      # passed on, not investigated
                    send(home_chat(), text)
                    continue
                if kind in ("task", "event"):
                    label = text if kind == "task" else "alert"
                    STOP.clear()
                    try:
                        report = core.run_task(text) if kind == "task" else core.run_event(text)
                    except Stopped:
                        report = "stopped."
                    except Exception as exc:
                        log.exception("%s %s failed", kind, label)
                        report = f"failed: {exc}"
                    if report.strip().upper().startswith("NOTHING"):
                        log.info("%s %s: nothing to report", kind, label)
                    else:
                        send(home_chat(), f"[{label}] {report}")
                    continue
                if PROGRESS and not inbox.empty():
                    send(chat, f"({inbox.qsize()} more queued)")
                send(chat, core.dispatch(text, notify=lambda m: send(chat, m)))
            finally:
                busy.clear()

    def scheduler():
        connected.wait()
        while True:
            try:
                for name in due_tasks():
                    inbox.put(("task", None, name))
            except Exception:
                log.exception("Scheduler error")
            time.sleep(30)

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    if WEBHOOK_TOKEN:   # only once logged in: reports need the chat to send to
        threading.Thread(target=lambda: (connected.wait(), start_webhook(inbox)), daemon=True).start()
    log.info("Connecting to WhatsApp (session in %s)", DATA_DIR)
    client.connect()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [agent] %(message)s")
    core = Core(resolve_model())
    log.info("Using model %s at %s", core.chat.model, API_URL)
    if "--cli" in sys.argv:
        run_cli(core)
    else:
        run_whatsapp(core)


if __name__ == "__main__":
    main()
