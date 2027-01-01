# AcruX JobPilot

**English** | [简体中文](README.zh-CN.md)

---

<p align="center">
  <img src="assets/jobpilot_banner.png" alt="AcruX JobPilot concept illustration" width="800">
</p>

---

A local-first personal job-hunting workbench with read-only access to external sources, an AI chat and a memory layer.

> Status (2026-12-31): the web board with manual entry, read-only Gmail and Google Calendar sync, rule-based mail classification with an optional LLM triager (off by default), the review queue, and the evaluation tools for classification are in `main`. Mail now falls into six categories, and each application is tracked as a list of selection steps. Next: a UI redesign, then LinkedIn export import and the interview page. Chat, job search and the memory layer have not been started. See [docs/ROADMAP.md](docs/ROADMAP.md) for the order of work.

## What it does

- Derives the status, deadlines and interview schedule of every selection process from **read-only** sources such as Gmail, Google Calendar and LinkedIn's official data export.
- Lets you check progress, evaluate roles and operate the system by chatting with Claude or GPT. The model can only propose; nothing is written until you confirm.
- Remembers your profile, preferences and application results, and uses them to search for and rank new roles.
- Starts with new-graduate hiring in Japan for the class of 2027, but the job-hunting cycle and regional rules are configurable, and anyone can self-host it.

## Hard constraint

**Read-only towards external services.** It never sends, replies, applies, changes labels or writes to a calendar. Credential scopes, the transport layer, the code surface, the tool registry and tests enforce this together.

## Documentation

The documents below are mostly in Chinese.

| Document | Contents |
|---|---|
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | Positioning, full requirements, hard constraints, the Japanese job-hunting baseline, research conclusions, current state, decisions, open questions |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Architecture principles, technology choices, read-only guarantees, data model, integration strategy, memory, chat, deployment |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Scope, status and exit criteria for steps 0 to 7 |
| [docs/design/](docs/design/README.md) | Claude Design prompts and deliverables (`v1/`: tokens, information architecture and flows) |
| [docs/research/](docs/research/README.md) | Research appendix (integration feasibility, architecture proposals and reviews, deployment, the Japanese domain) |
| [docs/ref/gpt_design.txt](docs/ref/gpt_design.txt) | Product requirements baseline from the reference prototype |

## Development

- Python 3.12 + [uv](https://docs.astral.sh/uv/), Node 22 + npm for the frontend.
- Windows 11 is the first development and runtime platform; the architecture is designed to be portable to Linux and containers.

```bash
uv sync                                   # install runtime and dev dependencies (uv 0.10.x)
uv run jobpilot --help
uv run jobpilot doctor                    # environment, schema, time zone, secret backend, region packs
cd frontend && npm install && npm run build && cd ..   # build the web UI (frontend/dist is not committed)
uv run jobpilot serve                     # http://127.0.0.1:8765 : board / applications / details / settings
```

For frontend work, also run `cd frontend && npm run dev` (port 5173, with `/api` proxied to 8765).

Configuration comes from `JOBPILOT_*` environment variables or a `.env` file; `env.example` lists every key. The data directory defaults to the platform's user data directory (`%LOCALAPPDATA%\JobPilot` on Windows) and can be overridden with `JOBPILOT_DATA_DIR`.

Checks before committing (pre-commit runs the same set):

```bash
uv run pytest
uv run ruff check --fix . && uv run ruff format .
uv run pyright
uv run python scripts/check_pii.py
uv run pre-commit install                 # once per clone; prek can run the same configuration
cd frontend && npm run lint && npm run build
```
