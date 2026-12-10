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

## 0.6.0
- Added local provider abstraction and OpenAI-compatible endpoint support.
- Added configuration defaults, persistent sessions, task validation coordination,
  process timeout/cancellation, multiline terminal input, and KIDO.md guidance.
- This remains a prerelease; see README for release limitations.
