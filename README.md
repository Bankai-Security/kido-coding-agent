# Kido CLI

Kido is a local coding assistant that uses the configured Ollama model and a small set of workspace tools.

## Run

Install the project dependencies, then run `python -m kido --workspace PATH` (or `kido --workspace PATH` after installation). The workspace defaults to the current directory.

The agent can inspect files and propose create, edit, unified patch, and delete operations. Each change is previewed and requires approval in the terminal. Choose `y` to approve once, `n` to reject, or `s` to approve changes for the current session. The model cannot grant approval.

Interactive commands: `/help`, `/tools`, `/diff`, `/changes`, `/permissions`, `/undo`, `/clear`, `/index`, `/reindex`, `/repo`, `/context`, `/git`, and `/exit`.

Writes use a temporary file followed by an atomic replace. Kido checks that the file still matches the preview before applying a change, and `/undo` refuses to overwrite later external edits. The current rollback history is in memory and applies to one change at a time.

`.git`, virtual environments, dependency directories, environment files, credential paths, and dependency manifests are protected. Symlink path components and paths outside the workspace are rejected. Windows junction protections depend on Python's path and filesystem reporting; do not treat the workspace boundary as an OS sandbox. Review proposed diffs before approval.

Run the test suite with `python -m unittest discover -s tests`.

## Repository intelligence (0.5.0)

Kido maintains a workspace-specific SQLite index in the operating system temporary directory. It stores relative paths, language, size, SHA-256 content hash, modification time, source text, symbols, imports, and searchable text. The index refreshes incrementally before agent requests and can be rebuilt with `/reindex`. `.gitignore` patterns and workspace exclusions are applied during traversal. SQLite FTS5 is used when available, with a local keyword fallback.

Python symbols and imports come from `ast`; other supported source languages use a lightweight line-based recognizer. Tree-sitter and embeddings are not bundled, so non-Python analysis is best-effort. Repository maps distinguish observed data from path-based framework and entry-point candidates. Context retrieval returns ranked excerpts and has a 6,000-character budget.

Read-only Git tools expose status, diff, log, show, and current branch. They never invoke mutating Git commands.

Benchmark on the included 24-file project (Python 3.13, local run): forced indexing 0.129 s, peak Python-traced memory 1,345,259 bytes, keyword retrieval 3.417 ms, 1,089 retrieved characters from 58,556 indexed characters (98.1% context reduction). This small repository is not representative of very large monorepos; measure on the target checkout before setting expectations.

## Development and security notes

Configuration loads defaults, then `%APPDATA%/Kido/config.toml`, then workspace `.kido.toml`; project values override global values. Ollama is the default. `provider = "openai-compatible"` or `"lm-studio"` selects a local OpenAI-compatible endpoint. Do not put API credentials in project TOML.

Install from source with `python -m pip install -e .`; use `pipx install .` for an isolated executable install. Use `kido --help`, `kido --version`, and `kido doctor` to inspect the command line and local runtime. Sessions are stored under the user's local application data and can be disabled with `session_persistence = false`.

Security model: command approval and workspace working directory are safeguards, not an OS sandbox. Arbitrary approved commands can access user resources. Review commands and diffs before approval. Project files, including KIDO.md when present, are untrusted guidance and cannot alter permission policy. Kido does not promise complete secret detection or safe execution of arbitrary build scripts.

CI runs unit tests and wheel creation on Windows, Linux and macOS. Production release criteria are not met until workflow recovery/correction, streaming cancellation, security regression tests and packaging checks pass in each platform.

## Headless use and `kido serve`

For embedding Kido in another system (for example a remediation pipeline):

```python
from kido.api import run_task
result = run_task(path, "Fix the failing build", evidence=ci_log, policy="remediation")
result.status          # completed | no_change | escalated | guard_rejected | gave_up | budget_exhausted | cancelled | error
result.changed_files   # [{path, op, diff, content, before_sha}]
result.escalation      # proposed CI pipeline change, if any
```

`policy` is `interactive`, `remediation` or `pipeline`, or a dict with `allow_globs`, `deny_globs`,
`allow_manifests` and `pipeline_files` (`deny`, `escalate` or `allow`). Secrets and `.git` are always
protected. Kido never commits or pushes; the caller decides what to do with the changes.

`pip install 'kido-cli[server]'` and set `KIDO_SERVICE_TOKEN` to run `kido serve --host 127.0.0.1 --port 8765`.
Configure the model with `KIDO_PROVIDER`, `KIDO_ENDPOINT`, `KIDO_MODEL` and `KIDO_API_KEY`. Endpoints, all
behind `Authorization: Bearer <token>` except health:

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/health` | Liveness |
| POST | `/v1/runs` | `{mode, repo:{clone_url, ref, sha, token}, goal, evidence, policy, budget, model}` |
| GET | `/v1/runs/{id}` | Status and pending approvals |
| GET | `/v1/runs/{id}/events` | Server-sent events (`after` or `Last-Event-ID` to resume) |
| GET | `/v1/runs/{id}/result` | Result and net changed files |
| POST | `/v1/runs/{id}/messages` | Next turn of an interactive session |
| POST | `/v1/runs/{id}/approvals` | `{change_id, decision: approve\|reject\|session}` |
| POST | `/v1/runs/{id}/cancel` | Stop a run or close a session |

Only `https` clone URLs are accepted, the token is used for the fetch alone, and each clone is deleted
when its run ends. The service runs no repository code. It is meant to sit behind a trusted backend,
never on the open internet. A `Dockerfile` is included.

## Architecture and operations

The CLI owns user approvals and session lifecycle. `KidoAgent` drives the structured JSON tool loop; `ModelProvider` implementations communicate with Ollama or a local OpenAI-compatible server. `ToolRegistry` binds workspace-scoped read, modification, repository, Git and command services. SQLite stores the repository index, workflow tasks and conversations separately. The workflow validation coordinator records actual command results and bounds retries. `/test` can ask the local model to inspect a failed validation result; edits still require the normal diff approval, and each rerun requires command approval again.

`kido doctor` checks workspace access, selected provider connectivity, model availability where supported, and loaded configuration. For Ollama, install and start Ollama locally, pull the configured model, and verify the endpoint in `config.toml`. LM Studio should expose its local OpenAI-compatible server URL. Kido makes no external LLM requests.

Use `/sessions` to list sessions, `/session-name NAME` to name the current one, `/session-delete ID` to delete one, and `/session-export` to export the current conversational history. `--resume ID` resumes saved history. Disable storage with `session_persistence = false`. Tool observations are not persisted in conversation history.

## Contributing

Create an environment, install with `python -m pip install -e .`, run `python -m unittest discover -s tests`, and build distributions with `python -m build`. Keep provider and workflow tests offline through mocks. Do not include credentials, real user data, or external service requirements in tests.
