<p align="center">
  <img src="assets/kido-banner.svg" alt="Kido" width="720" />
</p>

<h3 align="center">Agentic Coding Assistant</h3>

<p align="center">
  Inspect. Plan. Edit. Verify. Kido is a coding agent that works in your terminal with your approval,<br/>
  or runs headless under policy inside automated remediation pipelines.
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?logo=python&logoColor=white">
  <img alt="Version" src="https://img.shields.io/badge/version-0.6.0-informational">
  <img alt="Ollama" src="https://img.shields.io/badge/Ollama-default%20provider-000000?logo=ollama&logoColor=white">
  <img alt="OpenAI-compatible" src="https://img.shields.io/badge/OpenAI--compatible-endpoints-412991">
  <img alt="Starlette" src="https://img.shields.io/badge/Starlette-HTTP%20%2B%20SSE-009485">
  <img alt="Status" src="https://img.shields.io/badge/status-prerelease-orange">
</p>

---

## Table of Contents

- [Overview](#overview)
- [Core Capabilities](#core-capabilities)
- [Token Efficiency](#token-efficiency)
- [Architecture](#architecture)
- [Technology Stack](#technology-stack)
- [Repository Structure](#repository-structure)
- [Getting Started](#getting-started)
- [Configuration](#configuration)
- [Headless API](#headless-api)
- [Service API (`kido serve`)](#service-api-kido-serve)
- [Security Model](#security-model)
- [Testing and CI](#testing-and-ci)
- [Project Status](#project-status)
- [Contributing](#contributing)
- [License](#license)

---

## Overview

**Kido** is an agentic coding assistant built around a structured JSON tool loop. It reads and
searches a workspace, builds a repository index, and changes files through an atomic change
manager.

Kido operates in two modes:

- **Interactive.** A terminal assistant backed by a local model. Every proposed change is shown as
  a diff, and nothing is written until you approve it.
- **Headless.** A Python API and an HTTP service. Edit policies take the place of human approval,
  so other systems can embed Kido. In particular, Bankai uses it to fix security remediations
  until they pass CI, deployment and verification.

```
Goal + evidence  →  Index + retrieve context  →  Tool loop (read · search · edit)  →  Policy + guard  →  Structured result
```

Kido never commits, pushes or merges. Version control is always left to the user or the calling
system.

---

## Core Capabilities

### 1. Workspace-Scoped Tooling
- **Read and search:** compact directory tree, directory listing, line-range file reads,
  filename search, and text search across every text file (code, XML, YAML, Jenkinsfile,
  Dockerfile) with optional globs.
- **Project understanding:**
  - `list_project_dependencies` reads `pom.xml`, `package.json`, `requirements*.txt`,
    `pyproject.toml`, `go.mod`, Gradle and Cargo manifests and returns versions, scopes and line
    numbers. Maven `${properties}` are resolved down to the line that defines them.
  - `get_build_configuration` summarizes Jenkinsfiles (agent, parameters, stages, commands),
    Dockerfiles (stages, images, ports, entrypoint), GitHub workflows, compose files and Makefiles,
    with line numbers.
- **Modify:** create, exact-match edit (several replacements in one call), strict single-file
  unified patch, and delete.
- **Repository intelligence:** repository map, symbol lookup and definitions, references,
  dependencies, file context and ranked search.
- **Read-only Git:** status, diff, log, show and current branch. Kido never runs a Git command
  that changes the repository.

### 2. Atomic, Verifiable Changes
Each write goes to a temporary file and is then atomically renamed into place. Before applying a
change, Kido checks that the file still matches the previewed content, and it keeps each file's
existing line endings (LF or CRLF). `/undo` refuses to overwrite later external edits. Headless
runs report a **net change set**: one entry per file with its diff, final content and the
original git blob SHA. Edits that cancel each other out are dropped.

### 3. Edit Policies
Three policies govern what Kido may write:

| Policy | Purpose | Dependency manifests | CI pipeline files |
| --- | --- | --- | --- |
| `interactive` | Human-approved terminal and UI sessions | Allowed (with approval) | Allowed (with approval) |
| `remediation` | Autonomous security fixes | Allowed | **Escalated**: proposed, never written |
| `pipeline` | Repairing CI and container definitions | Denied | Allowed |

Policies can be narrowed further with `allow_globs` and `deny_globs`. Secrets, environment files
and `.git` are always protected, whatever the policy.

### 4. Pipeline Escalation
Under the `remediation` policy, Kido cannot edit `Jenkinsfile`, `.github/workflows/*` or other CI
definitions. It may instead call `propose_pipeline_change`, which records the proposed content
and a reason for a human to review and merge through a separate channel.

### 5. Test-Integrity Guard
Change sets that make a build pass by weakening tests are rejected. This covers:
- adding `@Ignore` or `@Disabled`, `pytest` skips, or `xit`/`.skip`
- `-DskipTests` and `maven.test.skip`
- `continue-on-error` and other failure-swallowing constructs
- deleting test files
- removing or commenting out assertions

### 6. Repository Intelligence
A workspace-specific SQLite index stores paths, languages, content hashes, symbols, imports and
full-text search data (FTS5 when available). It covers source code, XML, Gradle, properties, shell
scripts, Jenkinsfiles and Dockerfiles, and refreshes incrementally before each request. Python is
analyzed with `ast`. Java, Kotlin, Scala and C# classes and methods, and other languages' symbols,
use a lightweight line-based recognizer.
Retrieved context is ranked and kept within a fixed character budget.

### 7. Sessions and Workflow
Conversations persist locally and can be named, resumed, exported and deleted. A bounded
validation coordinator records real command results and caps retries. In interactive mode, each
command run still requires approval.

---

## Token Efficiency

Each step resends the whole conversation, so Kido keeps that conversation small:

| Technique | Effect |
| --- | --- |
| **Repository brief** | Autonomous runs start with one bounded overview: layout, languages, build tooling, Jenkinsfile stages, Dockerfile images, and the dependencies that match the task, with line numbers. Kido can go straight to the edit instead of spending steps exploring. |
| **Compact tool catalog** | Tools are listed one line each instead of as pretty-printed JSON schemas. This is about 70% smaller for the full tool set. |
| **Plain-text observations** | File bodies and diffs are passed raw, not JSON-escaped. Oversized output is cut with a hint on how to narrow the request. |
| **History compaction** | When the conversation passes `history_char_budget`, older tool outputs are replaced with one-line summaries in a single pass. Between passes the start of the conversation stays the same, so provider prompt caching keeps working. |
| **Targeted reads and edits** | Line-range reads, filtered dependency and search queries, and multi-replacement edits mean fewer and smaller round trips. |
| **Budgets and accounting** | Real token usage is recorded from the provider, or estimated when the provider reports none. `max_total_tokens` stops a run that reaches its cap. |

---

## Architecture

```mermaid
flowchart LR
    subgraph Entry["Entry points"]
        CLI["Terminal CLI<br/>(prompt-toolkit + rich)"]
        API["Headless API<br/>run_task · KidoSession"]
        SRV["kido serve<br/>(Starlette, HTTP + SSE)"]
    end

    subgraph Core["Agent core"]
        AGENT["KidoAgent<br/>JSON tool loop + budgets"]
        PROTO["AgentProtocol"]
        POLICY["EditPolicy +<br/>PermissionManager"]
        GUARD["Test-integrity guard"]
    end

    subgraph Tools["ToolRegistry"]
        WS["Workspace boundary"]
        CHG["ChangeManager<br/>(atomic writes, journal)"]
        IDX["RepositoryIndex<br/>(SQLite + FTS5)"]
        GIT["Read-only Git"]
        ESC["propose_pipeline_change"]
    end

    subgraph Providers
        OLL["Ollama"]
        OAI["OpenAI-compatible<br/>(LM Studio, OpenRouter, …)"]
    end

    CLI --> AGENT
    SRV --> API --> AGENT
    AGENT --> PROTO
    AGENT --> Tools
    CHG --> POLICY
    API --> GUARD
    AGENT --> Providers
```

- **CLI:** owns terminal approvals, sessions and slash commands.
- **Headless API:** runs the agent under a policy and returns a structured `RunResult`.
- **Service:** clones a repository at an exact commit into a throwaway workspace, streams agent
  events and returns the result. Each clone is deleted when its run ends.
- **Agent core:** the tool loop, with configurable budgets, protocol validation and
  repeated-call suppression.
- **Providers:** interchangeable model back ends behind a single `ModelProvider` interface.

---

## Technology Stack

| Layer | Technology |
| --- | --- |
| Language | Python ≥ 3.10 |
| Terminal UI | prompt-toolkit, rich |
| Model access | httpx (Ollama and OpenAI-compatible chat completions, streaming) |
| Indexing and state | SQLite, FTS5, Python `ast` |
| Service | Starlette, uvicorn (optional `server` extra) |
| Testing | `unittest`, Starlette TestClient |
| Containerization | Docker (`python:3.12-slim`, non-root) |
| CI | GitHub Actions on Windows, Linux and macOS |

---

## Repository Structure

```
.
├── kido/
│   ├── cli.py                  Terminal entry point and slash commands
│   ├── api.py                  Headless API: run_task, KidoSession, RunResult
│   ├── config.py               Defaults and system prompts
│   ├── configuration.py        Layered config, environment overrides, provider factory
│   ├── paths.py                Local state locations (KIDO_STATE_DIR)
│   ├── sessions.py             Persistent conversation store
│   ├── agent/
│   │   ├── engine.py           KidoAgent tool loop
│   │   ├── protocol.py         JSON action protocol
│   │   └── workflow.py         Task store, command runner, validation coordinator
│   ├── providers/              Ollama and OpenAI-compatible providers
│   ├── server/                 kido serve: HTTP/SSE app and run manager
│   └── tools/                  Workspace, filesystem, search, repository, modification,
│                               permissions, policy, guard, pipeline escalation
├── tests/                      Offline unit and service tests
├── assets/                     Brand assets
├── Dockerfile                  Container image for kido serve
├── KIDO.md                     Project guidance read by the agent (untrusted)
├── CHANGELOG.md
└── pyproject.toml
```

---

## Getting Started

### Prerequisites

- Python **3.10 or newer**
- One of the following:
  - [Ollama](https://ollama.com) running locally with the configured model pulled (default
    `qwen2.5-coder:3b`)
  - an OpenAI-compatible endpoint (LM Studio, OpenRouter or similar)

### Install

```bash
python -m pip install -e .            # CLI
python -m pip install -e ".[server]"  # CLI + kido serve
pipx install .                        # isolated executable install
```

### Run

```bash
kido --workspace PATH                 # or: python -m kido --workspace PATH
kido doctor                           # check workspace, provider, model and configuration
```

The workspace defaults to the current directory. Each proposed change appears as a diff. Answer
`y` to approve it once, `n` to reject it, or `s` to approve all changes for the rest of the
session. The model can never grant approval.

**Interactive commands:** `/help`, `/tools`, `/diff`, `/changes`, `/permissions`, `/undo`,
`/clear`, `/index`, `/reindex`, `/repo`, `/context`, `/git`, `/plan`, `/tasks`, `/mode`, `/run`,
`/test`, `/sessions`, `/session-name`, `/session-delete`, `/session-export`, `/exit`.
`--resume ID` resumes a saved session. `--mode ask|explore|plan|agent` limits what the agent may
do.

---

## Configuration

Configuration is loaded in this order, with later sources winning:

1. built-in defaults
2. `%APPDATA%/Kido/config.toml`
3. the workspace `.kido.toml`
4. `KIDO_*` environment variables

In headless and service runs, a cloned repository's `.kido.toml` cannot change the provider,
endpoint, model or API key.

| Key | Default | Description |
| --- | --- | --- |
| `provider` | `ollama` | `ollama`, `openai-compatible`, `openai`, `openrouter` or `lm-studio` |
| `model` | `qwen2.5-coder:3b` | Model name passed to the provider |
| `endpoint` | `http://127.0.0.1:11434` | Provider base URL. `host`, `host/v1`, `host/api/v1` and full `/chat/completions` URLs are all accepted |
| `api_key` | none | Bearer key for OpenAI-compatible endpoints. Set it globally or through `KIDO_API_KEY`, never in project TOML |
| `context_window` | `8192` | Ollama context window |
| `temperature` | `0.1` | Sampling temperature |
| `timeout` | `180` | Model request timeout in seconds |
| `max_steps` | `10` | Tool-loop steps per turn (headless default: 40) |
| `max_history_turns` | `3` | Conversation turns kept in context |
| `max_observation_length` | `6000` | Tool output characters returned to the model |
| `max_output_tokens` | `1024` | Model output token limit (headless default: 4096) |
| `history_char_budget` | `48000` | Conversation size that triggers compaction of older tool outputs (headless default: 60000) |
| `max_total_tokens` | `0` (no cap) | Total prompt and completion tokens per run (headless default: 400000) |
| `max_protocol_errors` | `2` | Consecutive malformed model replies before giving up (headless default: 3) |
| `context_budget` | `6000` | Characters of retrieved code excerpts added to a request (headless default: 3000) |
| `session_persistence` | `true` | Store conversations locally |

| Environment variable | Purpose |
| --- | --- |
| `KIDO_PROVIDER` / `KIDO_MODEL` / `KIDO_ENDPOINT` / `KIDO_API_KEY` | Override provider settings |
| `KIDO_STATE_DIR` | Move all local state (index, tasks, sessions) into one directory |
| `KIDO_SERVICE_TOKEN` | Bearer token required by `kido serve` (at least 16 characters) |
| `KIDO_MAX_RUNS` | Maximum concurrent service runs (default `4`) |

---

## Headless API

```python
from kido.api import run_task

result = run_task(
    "/path/to/checkout",
    "Upgrade log4j-core to a non-vulnerable version and keep the build green",
    evidence=ci_log,            # untrusted CI, deployment or verification output
    policy="remediation",       # or "interactive", "pipeline", or a policy dict
    budget={"max_steps": 40},
)

result.status          # completed | no_change | escalated | guard_rejected | gave_up | budget_exhausted | cancelled | error
result.changed_files   # [{path, op, diff, content, before_sha}]
result.escalation      # proposed CI pipeline change, if any
result.violations      # test-integrity guard findings
result.usage           # model_calls, prompt_tokens, completion_tokens, total_tokens, estimated
```

`KidoSession` provides the multi-turn equivalent for interactive interfaces. It routes each edit
through a caller-supplied approval callback.

---

## Service API (`kido serve`)

```bash
export KIDO_SERVICE_TOKEN=...      # at least 16 characters
kido serve --host 127.0.0.1 --port 8765
```

Every endpoint except health requires `Authorization: Bearer <token>`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/v1/health` | Liveness |
| `POST` | `/v1/runs` | Start a run: `{mode, repo: {clone_url, ref, sha, token}, goal, evidence, policy, budget, model}` |
| `GET` | `/v1/runs/{id}` | Status and pending approvals |
| `GET` | `/v1/runs/{id}/events` | Server-sent events. Resume with `after` or `Last-Event-ID` |
| `GET` | `/v1/runs/{id}/result` | Result and net changed files |
| `POST` | `/v1/runs/{id}/messages` | Send the next turn of an interactive session |
| `POST` | `/v1/runs/{id}/approvals` | `{change_id, decision: approve \| reject \| session}` |
| `POST` | `/v1/runs/{id}/cancel` | Stop a run or close a session |

Finished results are saved under `KIDO_STATE_DIR` for 24 hours, so a caller can still collect
them after the service restarts. Runs that were still in progress when the service stopped are
lost and should be started again.

A container image is available through the included `Dockerfile`:

```bash
docker build -t kido .
docker run -e KIDO_SERVICE_TOKEN=... -e KIDO_PROVIDER=openrouter \
  -e KIDO_ENDPOINT=https://openrouter.ai/api/v1 -e KIDO_MODEL=... -e KIDO_API_KEY=... \
  -p 8765:8765 kido
```

---

## Security Model

- **Workspace boundary:** absolute paths, `..` escapes, symlinks and junctions are rejected.
  Version-control metadata, virtual environments, dependency directories, environment files and
  credential paths are protected. The boundary is a safeguard, **not an OS sandbox**.
- **Explicit approval:** interactive changes and commands need human approval, and the model
  cannot approve on its own behalf. Headless runs replace approval with an explicit edit policy.
- **Untrusted inputs:** file contents, tool output, `KIDO.md` and CI evidence are all passed to
  the model as untrusted data. None of them can change the permission policy.
- **Test integrity:** the guard blocks change sets that skip, ignore or delete tests, or that make
  a build ignore failures.
- **Service hardening:**
  - Clone URLs must be `https`. Credentials in URLs are refused.
  - The fetch token is supplied through git environment configuration. It is never written to
    `.git/config` and never appears in process arguments.
  - Requests fetch an exact commit, and each clone is deleted when its run ends.
  - The service never executes repository code and never pushes.
  - Deploy it only behind a trusted backend, never on the open internet.
- **Limits:** Kido does not promise complete secret detection or safe execution of arbitrary
  build scripts. Review diffs and commands before approving them.

---

## Testing and CI

```bash
python -m pip install -e ".[server]"
python -m unittest discover -s tests
python -m build
```

Tests run fully offline: providers, workflows and the service are driven by scripted mocks and a
local Git fixture. GitHub Actions runs the suite, a CLI smoke check and wheel creation on
Windows, Linux and macOS.

---

## Project Status

Prerelease and under active development.

**Implemented:**
- the interactive CLI with approved edits and undo
- repository intelligence
- persistent sessions
- the bounded validation workflow
- the headless API with edit policies and the test-integrity guard
- the `kido serve` HTTP/SSE service

**In progress:** integration as the remediation agent inside Bankai, where Kido is dispatched
automatically until a fix passes CI, deployment, verification and a vulnerability rescan, and
an interactive Kido workspace page.

Production release criteria are not yet met. Workflow recovery, streaming cancellation, security
regression tests and packaging checks must pass on every supported platform first.

Benchmark on the included 24-file project (Python 3.13, local run):

| Measurement | Result |
| --- | --- |
| Forced indexing | 0.129 s |
| Keyword retrieval | 3.417 ms |
| Context reduction | 98.1% |

Measure on the target checkout before setting expectations for large monorepos.

---

## Contributing

Create a virtual environment and install with `python -m pip install -e ".[server]"`. Keep
provider, workflow and service tests offline by using mocks. Do not include credentials, real
user data or external service dependencies in tests. Record notable changes in
[`CHANGELOG.md`](CHANGELOG.md).

---

## License

No license has been selected yet. Until a `LICENSE` file is added, all rights are reserved.
