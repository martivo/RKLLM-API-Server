"""
Calibration data for RKLLM quantization, in the shape the WhatsApp agent's turns
reach the model: ChatML, the server's <function=...> tool instructions, the agent
prompt, a question, then tool results and answers.

    python make_calibration.py [count] > data_quant.json
    python convert_rkllm.py --model Qwen/Qwen3.5-9B --context 16384 --dataset data_quant.json

The toolkit's built-in calibration text is exam questions; activations are then
quantized for ranges the agent never produces.  For Qwen3.5 and Granite 4.2 (the
models the server gives the <function=...> format to).  On 16 CPU cores a 9B model
took about 5 minutes per layer with all 44 samples (29k tokens), 17 seconds with the
toolkit's default text.
"""
import ast
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IM, END = "<|im_start|>", "<|im_end|>"
NO_THINK = "<think>\n\n</think>\n\n"   # what api.py's explicit ChatML template appends


def constant(path, name):
    """A module-level constant read from the source, so this cannot drift from it
    (api.py cannot be imported without the runtime library)."""
    for node in ast.parse((ROOT / path).read_text()).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == name:
            value = node.value.values[-1] if isinstance(node.value, ast.BoolOp) else node.value
            return ast.literal_eval(value)
    raise SystemExit(f"{name} not found in {path}")


TOOLS = constant("wa_agent.py", "TOOLS")
SYSTEM = (constant("api.py", "_TOOL_SYSTEM_TEMPLATE_XML").format(
              tools_json="\n".join(json.dumps(t["function"], ensure_ascii=False) for t in TOOLS))
          + "\n\n" + constant("wa_agent.py", "BASE_PROMPT")
          + "\nOnly when the user asks you to remember something, run: "
            "echo '- the fact' >> /root/agent/notes.md")


def call(command):
    return f"<tool_call>\n<function=shell>\n<parameter=command>\n{command}\n</parameter>\n</function>\n</tool_call>"


# (question, [(why, command, output), ...], answer).  More than one step means the
# first command was not enough.  `why` is the reasoning used in the thinking samples.
SCENARIOS = [
    ("what updates do we have?",
     [("Any question about updates starts with image-updates, with no arguments.", "image-updates",
       "haproxy: 3.3.17 -> 3.3.19, 3.4.7\ngrafana/grafana:12.2.1: newer image for the same tag\n"
       "phonesync (build): ubuntu:24.04 base republished 2026-11-20\nwireguard: up to date\n"
       "Critical CVEs with a fix: haproxy 1, phonesync 3")],
     "*haproxy* 3.3.17: 3.3.19 and 3.4.7 are out, 1 critical CVE\n*grafana* 12.2.1: tag was republished\n"
     "*phonesync*: Ubuntu 24.04 base republished, 3 critical CVEs\n*wireguard*: up to date"),
    ("is there anything new for wireguard",
     [("One service, so image-updates with its name.", "image-updates wireguard",
       "wireguard (linuxserver/wireguard:1.0.20250521): up to date\nCritical CVEs with a fix: 0")],
     "*wireguard* is up to date and has no critical CVEs."),
    ("update haproxy to 3.4.7",
     [("The user asked for this exact change, so image-apply with the new tag.", "image-apply haproxy 3.4.7",
       "backup: /root/compose/docker-compose.yml.bak-20261127-214512\nhaproxy:3.3.17 -> haproxy:3.4.7\n"
       "pulled haproxy:3.4.7\nrecreated container haproxy\nhaproxy is running")],
     "Done. *haproxy* is now 3.4.7 and running.\nBackup: docker-compose.yml.bak-20261127-214512"),
    ("refresh the grafana image",
     [("Same tag, so image-apply without a tag.", "image-apply grafana",
       "grafana/grafana:12.2.1: pulled a newer image\nrecreated container grafana\ngrafana is running")],
     "*grafana* was refreshed on the same tag (12.2.1) and is running."),
    ("move phonesync to ubuntu 24.10",
     [("phonesync is built from a Dockerfile, so the new base image goes to image-apply.",
       "image-apply phonesync ubuntu:24.10",
       "error: ubuntu:24.10 is not an LTS release; only LTS base images are accepted (24.04, 26.04)")],
     "Not done. image-apply refused *ubuntu:24.10* because it is not an LTS release.\n"
     "It accepts 24.04 or 26.04. Which one do you want?"),
    ("how much disk space is left?",
     [("df shows free space per filesystem.", "df -h / /home",
       "Filesystem      Size  Used Avail Use% Mounted on\n/dev/mmcblk1p2  233G  171G   53G  77% /\n"
       "/dev/nvme0n1p1  916G  402G  468G  47% /home")],
     "*/* 53G free of 233G (77% used)\n*/home* 468G free of 916G (47% used)"),
    ("which containers are running",
     [("docker ps lists them; a format keeps the output short.",
       "docker ps --format '{{.Names}}\\t{{.Status}}'",
       "rkllm\tUp 3 hours (healthy)\nopen-webui\tUp 6 days (healthy)\nhaproxy\tUp 6 days\n"
       "grafana\tUp 2 days\nwireguard\tUp 6 days\nphonesync\tRestarting (1) 12 seconds ago")],
     "5 are up: rkllm, open-webui, haproxy, grafana, wireguard.\n*phonesync* is restarting in a loop."),
    ("why does phonesync keep restarting?",
     [("The last log lines of the container should show why it exits.", "docker logs --tail 20 phonesync",
       "Traceback (most recent call last):\n  File \"/app/sync.py\", line 12, in <module>\n"
       "    conf = json.load(open('/data/config.json'))\n"
       "FileNotFoundError: [Errno 2] No such file or directory: '/data/config.json'")],
     "*phonesync* crashes at start: /data/config.json is missing.\n"
     "The file has to exist in the volume mounted at /data."),
    ("how hot is the cpu",
     [("The thermal zones are in sysfs, in millidegrees.",
       "paste <(cat /sys/class/thermal/thermal_zone*/type) <(cat /sys/class/thermal/thermal_zone*/temp)",
       "soc-thermal\t52692\nbigcore0-thermal\t53615\nbigcore1-thermal\t52692\nlittlecore-thermal\t52692\n"
       "center-thermal\t51769\ngpu-thermal\t50846\nnpu-thermal\t51769")],
     "About *53 C*. Hottest is bigcore0 at 53.6 C, the NPU is at 51.8 C."),
    ("what is using the most memory?",
     [("ps sorted by resident memory, top few.", "ps -eo rss,comm --sort=-rss | head -6",
       "    RSS COMMAND\n5912344 gunicorn\n 812300 open-webui\n 402112 grafana\n 188020 dockerd\n  96512 haproxy")],
     "*gunicorn* (the model server) with 5.6 GB.\nThen open-webui 0.8 GB and grafana 0.4 GB."),
    ("is ssh open to the internet?",
     [("See what sshd listens on first.", "ss -tlnp | grep -w 22",
       "LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:((\"sshd\",pid=812,fd=3))"),
      ("It listens on all addresses; the firewall decides whether the internet reaches it.",
       "nft list ruleset | grep -n -w 22",
       "14:\t\tip saddr 192.168.2.0/24 tcp dport 22 accept\n19:\t\ttcp dport 22 drop")],
     "No. sshd listens on all addresses, but the firewall accepts port 22 only from 192.168.2.0/24 "
     "and drops the rest."),
    ("how long has the box been up",
     [("uptime answers that directly.", "uptime",
       " 21:58:03 up 6 days,  4:12,  2 users,  load average: 1.84, 1.52, 1.31")],
     "Up *6 days 4 hours*. Load is 1.84."),
    ("any failed systemd units?",
     [("systemctl can list only the failed ones.", "systemctl --failed --no-legend",
       "● fstrim.service loaded failed failed Discard unused blocks on filesystems from /etc/fstab")],
     "One: *fstrim.service* failed. Everything else is fine."),
    ("show me the last errors in the kernel log",
     [("dmesg filtered to error level, newest lines.", "dmesg --level=err,crit | tail -5",
       "dmesg: read kernel buffer failed: Operation not permitted"),
      ("dmesg is restricted here; the journal has the same messages.",
       "journalctl -k -p err -n 5 --no-pager",
       "Nov 27 03:11:42 opi5 kernel: rk_gmac-dwmac fe1c0000.ethernet eth0: Link is Down\n"
       "Nov 27 03:11:45 opi5 kernel: rk_gmac-dwmac fe1c0000.ethernet eth0: Link is Up - 1Gbps/Full")],
     "Only two, both from 03:11 last night: *eth0* link went down and came back 3 seconds later at 1 Gbps."),
    ("when does the haproxy certificate expire?",
     [("Ask the served certificate for its end date.",
       "echo | openssl s_client -connect localhost:443 2>/dev/null | openssl x509 -noout -enddate",
       "notAfter=Jan 14 08:21:33 2027 GMT")],
     "On *14 January 2027*, in about 7 weeks."),
    ("remember that the backup disk is /dev/sda1",
     [("The user asked to remember a fact, so append it to the notes file.",
       "echo '- the backup disk is /dev/sda1' >> /root/agent/notes.md", "")],
     "Noted: the backup disk is /dev/sda1."),
    ("what ip does the pi have",
     [("ip in brief form shows addresses per interface.", "ip -4 -brief addr",
       "lo               UNKNOWN        127.0.0.1/8\neth0             UP             192.168.2.180/24\n"
       "docker0          UP             172.17.0.1/16\nwg0              UNKNOWN        10.8.0.1/24")],
     "*192.168.2.180* on eth0.\nWireGuard is 10.8.0.1."),
    ("how big are the docker images in total?",
     [("docker system df summarises images, containers and volumes.", "docker system df",
       "TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE\nImages          14        6         21.4GB    9.8GB (45%)\n"
       "Containers      6         6         312MB     0B (0%)\nLocal Volumes   9         7         48.2GB    1.1GB (2%)\n"
       "Build Cache     41        0         3.6GB     3.6GB")],
     "Images take *21.4 GB* (14 images, 6 in use).\n9.8 GB of that is reclaimable, plus 3.6 GB of build cache."),
    ("is the model server healthy?",
     [("The server has a health endpoint.", "curl -s http://127.0.0.1:8000/health",
       "{\"status\":\"ok\",\"current_model\":\"qwen3.5-9b-16k\",\"models_available\":3,\"active_request\":null}")],
     "Yes. Status is ok, *qwen3.5-9b-16k* is loaded and nothing is running."),
    ("who is logged in?",
     [("who lists the sessions.", "who",
       "martivo  pts/0        2026-11-27 19:02 (192.168.2.44)\nmartivo  pts/1        2026-11-27 21:40 (10.8.0.2)")],
     "*martivo*, twice: from 192.168.2.44 since 19:02 and over WireGuard (10.8.0.2) since 21:40."),
    ("did the nightly backup run?",
     [("Check when the timer last fired.", "systemctl list-timers backup.timer --no-pager",
       "NEXT                        LEFT     LAST                        PASSED  UNIT         ACTIVATES\n"
       "Sat 2026-11-28 02:30:00 EET 4h 31min Fri 2026-11-27 02:30:04 EET 19h ago backup.timer backup.service"),
      ("It fired; the service result says whether it worked.",
       "systemctl show backup.service -p Result -p ExecMainStatus",
       "Result=success\nExecMainStatus=0")],
     "Yes. It ran at 02:30 last night and finished with *success*.\nNext run is tonight at 02:30."),
    ("how many critical cves does grafana have",
     [("CVE questions go to image-updates; one service, so with its name.", "image-updates grafana",
       "grafana (grafana/grafana:12.2.1): newer image for the same tag\nCritical CVEs with a fix: 2\n"
       "  CVE-2026-41877 golang.org/x/crypto 0.44.0 -> 0.45.1\n  CVE-2026-39012 stdlib 1.25.3 -> 1.25.5")],
     "*grafana* has 2 critical CVEs with a fix:\nCVE-2026-41877 in x/crypto\nCVE-2026-39012 in the Go stdlib\n"
     "A newer image for the same tag is out; refreshing it should fix them."),
    ("what's the load on the npu?",
     [("The driver reports per-core load in debugfs.", "cat /sys/kernel/debug/rknpu/load",
       "NPU load:  Core0: 61%, Core1: 60%, Core2: 62%,")],
     "About *61%* on all three NPU cores."),
    ("restart open-webui",
     [("The user asked for this exact change.", "docker restart open-webui", "open-webui")],
     "*open-webui* was restarted."),
]

# Ordinary chat through Open WebUI: no tools, no agent prompt.
CHAT = [
    ("What does the w8a8 in a model name mean?",
     "It is the quantization: 8-bit weights and 8-bit activations. The model is stored and run with "
     "8-bit integers instead of 16- or 32-bit floats, which is what the RK3588 NPU supports."),
    ("Write a bash one-liner that prints the five largest files under /var/log.",
     "```bash\nfind /var/log -type f -printf '%s %p\\n' | sort -nr | head -5\n```\n"
     "`-printf '%s %p'` prints the size in bytes and the path, `sort -nr` puts the largest first."),
    ("Mis vahe on TCP-l ja UDP-l?",
     "TCP loob ühenduse, kinnitab iga paketi kättesaamise ja saadab kadunud andmed uuesti, seega jõuab "
     "kõik kohale ja õiges järjekorras. UDP saadab paketid ilma ühenduse ja kinnituseta: see on kiirem, "
     "aga pakett võib kaduma minna. TCP sobib veebile ja failidele, UDP häälkõnedele, DNS-ile ja mängudele."),
    ("Explain what a reverse proxy does in two sentences.",
     "A reverse proxy accepts requests from clients and forwards them to one or more servers behind it, "
     "so clients only ever talk to the proxy. That lets it terminate TLS, balance load and hide or "
     "protect the servers."),
]


def samples():
    out = []
    for n, (question, steps, answer) in enumerate(SCENARIOS):
        thinking = n % 3 == 2
        text = f"{IM}user\n{SYSTEM}\n{question}{END}\n"
        for i, (why, command, output) in enumerate(steps):
            head = f"<think>\n{why}\n</think>\n\n" if thinking else NO_THINK
            split = len("<think>\n") if thinking else len(head)   # the template ends there
            reply = head + call(command) + END
            out.append({"input": text + f"{IM}assistant\n" + reply[:split], "target": reply[split:]})
            text += f"{IM}assistant\n{reply}\n{IM}user\n<tool_response>\n{output}\n</tool_response>{END}\n"
        # the answer turn for every second scenario and for all multi-step ones
        if n % 2 == 0 or len(steps) > 1:
            head = "<think>\nThe output has what the user asked for.\n</think>\n\n" if thinking else NO_THINK
            split = len("<think>\n") if thinking else len(head)
            reply = head + answer + END
            out.append({"input": text + f"{IM}assistant\n" + reply[:split], "target": reply[split:]})
    for question, answer in CHAT:
        out.append({"input": f"{IM}user\n{question}{END}\n{IM}assistant\n{NO_THINK}", "target": answer + END})
    return out


if __name__ == "__main__":
    data = samples()
    if len(sys.argv) > 1:   # fixed random subset: build time grows with the tokens calibrated on
        data = random.Random(0).sample(data, int(sys.argv[1]))
    # every tool call must be one the server's parser would accept
    assert all(t["target"].count("<tool_call>") == t["target"].count("</tool_call>") <= 1 for t in data)
    assert all(t["input"].startswith(IM) and t["target"].endswith(END) for t in data)
    json.dump(data, sys.stdout, ensure_ascii=False, indent=1)
    print(f"{len(data)} samples", file=sys.stderr)
