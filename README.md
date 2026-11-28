# RKLLM API Server

An OpenAI-compatible API for LLMs running on the Rockchip RK3588 NPU (Orange Pi 5 and
similar boards), with a small WhatsApp agent that can run shell commands on the host.

It ships as one ARM64 Docker image:

- **API server** (`api.py`): loads `.rkllm` models with the RKLLM runtime and serves
  `/v1/chat/completions` with tool calling, streaming, reasoning and vision models.
- **WhatsApp agent** (`wa_agent.py`, optional): answers messages with the local model and
  one `shell` tool, and can look into alerts posted to its webhook. See [AGENT.md](AGENT.md).
- **Helper commands** for the agent: `image-updates` and `image-apply` to report and apply
  Docker image updates.

This is a fork of [GatekeeperZA/RKLLM-API-Server](https://github.com/GatekeeperZA/RKLLM-API-Server).
The upstream README documents the server internals in depth (RAG, vision, LoRA, the
Ollama-compatible endpoints); those parts of `api.py` are unchanged here.

## Requirements

- An RK3588 or RK3588S board with the RKNPU kernel driver 0.9.8 on the host
  (`dmesg | grep -i rknpu`).
- Docker. The RKLLM runtime (1.3.1) is inside the image; models must be converted with
  rkllm-toolkit 1.3.1.
- Memory for the model. A 9 GB model needs about 10 GB at an 8k context.

## Run

```yaml
services:
  rkllm:
    image: ghcr.io/martivo/rkllm-api-server:latest
    container_name: rkllm
    privileged: true            # the NPU devices need it
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - /path/to/models:/root/models
```

```bash
docker compose up -d
curl -s localhost:8000/v1/models
```

The image is built and pushed by GitHub Actions on every push to `main`.

## Models

Each model is a folder under the models directory holding one `.rkllm` file. The folder
name, lower-cased, is the model ID.

```
models/
  granite-4.2-8b-16k/
    granite-4.2-8b-16k_RK3588_w8a8.rkllm
    model_config.json
```

`model_config.json` is optional and overrides what the server would guess from the name:

| Key | Meaning |
|---|---|
| `context_length` | Context to allocate. Can be lower than the limit the file was built with; this is how a model is made to fit in memory. |
| `capabilities` | `["instruct"]`, or `["instruct", "thinking"]` to let the model reason before answering. |
| `sampling` | Any of `temperature`, `top_p`, `top_k`, `repeat_penalty`, `presence_penalty`, `frequency_penalty`. Applied when the model loads. |
| `chat_template` | `"chatml"` to set the template explicitly, `"auto"` to use the one embedded in the file. |

Example:

```json
{
  "context_length": 8192,
  "capabilities": ["instruct"],
  "sampling": {"temperature": 0.9, "top_p": 0.95}
}
```

Two things are decided by the model name:

- Models with `qwen3.5` or `granite` in the name get tool instructions in the
  `<function=...><parameter=...>` form they were trained on. Others get the JSON form.
- For the same models the server knows the reply starts inside a `<think>` block when
  thinking is on, and removes the reasoning from the answer.

### Tested on an Orange Pi 5 (16 GB)

| Model | Result |
|---|---|
| [Granite 4.2 8B](https://huggingface.co/martivo/Granite-4.2-8B-RK3588-rkllm-w8a8) | Works well as the agent model. 8k context, 10 GB, 1.6 to 2.9 tokens/s. A 16k context does not fit. |
| Granite 4.2 3B | Works, 6.7 tokens/s, but ignores instructions too easily to be trusted with a shell. |
| Qwen3.5 4B | Works. |
| Qwen3.5 9B | Not usable: the 8-bit conversion produces garbage, while the original model answers the same prompt correctly. |

Reasoning ("thinking") made the 8B and smaller models slower without making them better
at this job; it is off in the configuration above.

## Converting a model

Run on an x86-64 Linux machine with Python 3.10 to 3.12 and rkllm-toolkit 1.3.1. A 9B model
needs about 36 GB of RAM.

```bash
python tools/convert_rkllm.py --model Qwen/Qwen3-4B --context 16384
```

- `--dataset data.json` calibrates the quantization on your own prompts.
  `tools/make_calibration.py` writes such a file from the agent's real prompt and tool
  format. Calibration time grows with the amount of text.
- Granite is not supported by the toolkit directly. Its attention multiplier has to be
  folded into the weights first; the script is published with the
  [converted model](https://huggingface.co/martivo/Granite-4.2-8B-RK3588-rkllm-w8a8/tree/main/conversion).

## API

OpenAI-compatible, no authentication:

| Endpoint | |
|---|---|
| `POST /v1/chat/completions` | Chat, with `tools`, `stream` and images for vision models |
| `GET /v1/models` | Models found on disk |
| `POST /v1/models/unload` | Free the NPU memory |
| `POST /v1/abort` | Stop the running generation |
| `POST /v1/tokenize`, `POST /v1/count_tokens` | Token counts |
| `GET /health`, `GET /ready` | Health and readiness |
| `GET /metrics` | Prometheus metrics; a Grafana dashboard is in `grafana/` |

One request runs at a time. A model is loaded on first use and unloaded after five idle
minutes.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `RKLLM_MODELS_ROOT` | `/root/models` | Where models are looked up |
| `RKLLM_IDLE_UNLOAD` | `300` | Seconds of idle time before the model is unloaded; `0` keeps it loaded |
| `RKLLM_LOG_IO` | `1` | Log the exact text sent to and received from the model |
| `RKLLM_LOG_IO_CHARS` | `6000` | How much of each to log |
| `RKLLM_API_LOG_LEVEL` | `INFO` | Server log level |
| `GUNICORN_TIMEOUT` | `300` | Seconds before a request is cut off |
| `AGENT_ENABLED` | `0` | Start the WhatsApp agent; its other settings are in [AGENT.md](AGENT.md) |

Requests to `/health` and `/metrics` are left out of the access log.

## Repository layout

| Path | |
|---|---|
| `api.py` | The API server |
| `wa_agent.py`, `AGENT.md` | The WhatsApp agent and its documentation |
| `tests/` | Tests that run without a model: `python -m unittest discover tests` |
| `tools/image-updates`, `tools/image-apply` | Agent helpers, installed in the image |
| `tools/convert_rkllm.py`, `tools/make_calibration.py` | Model conversion, run on x86 |
| `Dockerfile`, `entrypoint.sh`, `gunicorn.config.py`, `healthcheck.py` | The image |
| `grafana/` | Dashboard for the Prometheus metrics |
| `searxng-docker/`, `settings.yml` | SearXNG web search setup and its settings file |

## Security

The API has no authentication and the container is privileged: keep it on a trusted
network. With the agent enabled, anyone allowed to message it can run commands on the
host. See [SECURITY.md](SECURITY.md) and [AGENT.md](AGENT.md).

## License

MIT, see [LICENSE](LICENSE). Model files carry the license of their base model.
