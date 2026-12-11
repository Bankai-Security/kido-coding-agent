# Changelog

## Unreleased
- Headless API (`kido.api.run_task`, `KidoSession`) that returns a structured `RunResult`
  (status, net changed files with git blob SHAs, pipeline escalation, guard violations).
- Edit policies (`interactive`, `remediation`, `pipeline`) in place of interactive approval.
  Remediation may edit dependency manifests; CI pipeline files are escalated through
  `propose_pipeline_change` and never written.
- Test-weakening guard that rejects change sets that skip, ignore or delete tests.
- `kido serve` (extra `kido-cli[server]`): token-authenticated HTTP + SSE service that clones a
  repository at an exact SHA, runs Kido, and returns changes. It never pushes.
- Budgets (`max_steps`, `max_history_turns`, `max_observation_length`, `max_output_tokens`) are
  configurable; `api_key` reaches OpenAI-compatible providers; `KIDO_*` environment overrides;
  `KIDO_STATE_DIR` relocates all local state.
- Edits keep a file's CRLF line endings instead of rewriting it as LF.
- Project understanding: `get_directory_tree`, `list_project_dependencies` (Maven with property
  resolution, npm, pip, pyproject, Go, Gradle, Cargo) and `get_build_configuration` (Jenkinsfile,
  Dockerfile, GitHub workflows, compose, Makefile), all with line numbers.
- The index covers Java/Kotlin/Scala/C# symbols, XML, Gradle, properties, Jenkinsfiles and
  Dockerfiles. Repository tools have distinct descriptions, and the repository map is bounded.
- `read_file` line ranges, `search_code` across all text files with globs, and multi-replacement
  `edit_file`.
- Token efficiency: a task-aware repository brief, a compact tool catalog, plain-text observations,
  bulk history compaction, real or estimated token accounting, and a `max_total_tokens` budget.
- Tolerant parsing of model replies (code fences, surrounding prose, `<think>` blocks, arguments
  sent as a JSON string). Limits now count consecutive malformed replies.
- OpenAI-compatible endpoints accept `/v1` and `/api/v1` base URLs. Usage is read from responses
  and from streams.
- `kido serve` keeps finished results on disk for 24 hours so they survive a restart.
- Earlier reads can be repeated after a file is edited. `.gitignore` rules are cached, and
  directory rules such as `build/` now match.

## 0.6.0
- Added local provider abstraction and OpenAI-compatible endpoint support.
- Added configuration defaults, persistent sessions, task validation coordination,
  process timeout/cancellation, multiline terminal input, and KIDO.md guidance.
- This remains a prerelease; see README for release limitations.
