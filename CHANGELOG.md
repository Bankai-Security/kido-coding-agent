# Changelog

## Unreleased
- `GET /v1/capabilities` reports the run options `kido serve` supports and whether its command sandbox is ready.
- `kido serve` runs accept `task_type`, `lessons`, `attempts` (up to 3), `stop_when_proven`, `strong_model` and
  `planner_model`, so service callers get the same agent as the benchmarks. `KIDO_STRONG_MODEL` and
  `KIDO_PLANNER_MODEL` set the defaults. A run with several attempts is not checkpointed.
- Fix: `kido serve` reported a run as finished just before it stored the result and removed the checkpoint.
  The final status is now visible only after both.
- Fix: Vul4J commands never ran. Modal starts a sandbox with the image's own command, and `maven:*` runs a
  bare `mvn`, which exits at once; every command container, dependency download and Java project check
  found its sandbox gone. Sandboxes now start with `sleep infinity`. A failed dependency download is no
  longer retried for every command, and records list `command_failures` and `command_errors`.
- `check_build` for Maven builds only the edited modules (`-pl ... -am`), from the top `pom.xml` even
  below the repository root, and an edited `pom.xml` is built too.
- Fix: parallel attempts failed at once in the benchmark worker. The worker's wall-clock deadline used a
  signal, which only the main thread can set; off it, the request's network timeout now ends by the deadline.
  Attempts also shared tree-sitter parsers, which parse one file at a time; each thread now has its own.
- Parallel attempts: `run_task(parallel_attempts=True, executor_factory=...)` runs attempts at once, each in a copy
  of the workspace with its own command environment; on by default in the benchmarks (`--no-parallel-attempts`).
  The benchmark worker's channel now matches replies to requests by id, and each attempt gets its own container.
- Lessons: `result.lesson` records the commands that worked, missing tools, where the fix went and how the run
  ended; `run_task(lessons=[...])` gives them to later runs on the same repository. Kido stores nothing itself.
  Benchmarks: `--lessons-from DIR`, refused when that run shares a task with this one.
- Bypass checks are saved only if they fail on the original code, like reproductions, so they test what the
  attack achieves and not one fix's error message.
- Vul4J gets commands (and so two attempts, reproduction, regression tests and the build check): dependencies
  are resolved in a container limited to the package repositories, and the command container runs offline.
- Typed tasks: one model call narrows the ranked suspects to the places that most likely change, added to the
  brief as leads (`narrow=False` to skip); `replace_symbol` rewrites a function, method or class by name.
- Attempts the checks rank equal are compared by one judge call, the strong model when set (`result.judged`,
  `judge=False` to skip).
- Typed tasks with commands drop the hunks their verified proofs do not need before submitting
  (`result.shrunk`, `shrink=False` to skip).
- `add_check`: reproduction scripts (fail without the fix, pass with it) and, for `security_fix`, bypass checks
  that try variants of the attack. With several attempts and commands, each attempt is asked for them, and every
  attempt's checks run against every other's fix; a fix another attempt's bypass check gets through ranks last.
  `run_task(attempt_providers=[...])` and `--attempt-models` vary the model per attempt.
- Benchmarks: two attempts per task by default when commands are on.
- `check_build`: compile and type checks for the edited files' toolchains, counting only errors the change adds;
  run automatically before finishing, with new errors sent back to the model (at most twice).
- Planner: `run_task(planner_model=...)` / `--planner-model` plans the first steps without editing and writes the
  plan into the notes; the regular model carries it out (`usage.planner_calls`).
- Evaluation: `--eval` (30 tasks, fixed seed); records gain `localization` (against the reference fix) and
  `failure_mode`, results gain `diagnostics` (a check before the first edit, the problem reproduced), and
  `summary.json` reports the rates.
- Task types: `run_task(task_type=...)` with `security_fix`, `bug_fix` and `feature`, each with its own prompt
  and workflow; `remediation` (the default) keeps the CI and dependency prompt. PatchEval and Vul4J run as
  `security_fix`, SWE-bench as `bug_fix`.
- Localization: typed tasks get ranked suspect locations (named declarations, top search lines, their usages,
  and for `security_fix` the sinks of the vulnerability class), each with its enclosing function, plus an
  outline of those files. The model is asked to choose one in `update_notes` before editing.
- History sized to the model: when `history_char_budget` is not set, headless runs use half the model's
  context window, between 8,000 and 240,000 characters. OpenRouter windows are read from its endpoint list;
  Claude counts as 200k and Ollama uses `num_ctx`.
- `recall_observation`: output removed by compaction is kept, and the note that replaces it names an id to
  bring it back without re-running the tool. Checkpoints keep it (at most 2 MB a run).
- Benchmarks: token caps grew with the history: 1.2M with commands, 700k without.
- Benchmarks: PatchEval and SWE-bench give Kido `run_command` by default (100 steps, 800k tokens, now 1.2M);
  `--no-commands` keeps the older setup. Resuming a run directory with the other setup is refused, so older
  results need `--no-commands` to resume. Vul4J still has no commands.
- Reproduce first: in headless runs with `run_command`, the first edit sent before any command has run is
  refused once and not applied. Sending the same edit again applies it. This replaces the reminder that came
  after such an edit.
- `run_command` for every kind of run, not just benchmarks:
  - Interactive CLI: shell commands in the workspace, each one approved by the user.
  - Headless runs and `kido serve`: opt-in with `KIDO_SANDBOX_IMAGE` (an image, or `devcontainer`). Each run
    gets a throwaway Docker or Podman container with no network by default; Kido's edits are copied in
    before every command and nothing comes back. The Python API takes `command_executor=`.
- Regression tests: `verify_regression_test` runs a test with Kido's fix and with its non-test changes
  undone, and reports it verified only when it fails without the fix and passes with it. Runs that can
  execute commands are asked once to add one; the result is in `RunResult.regression_test` and the PR text.
- Working memory: `update_notes` keeps the agent's plan, confirmed facts and failed attempts. The latest
  notes are never compacted, history size now counts tool-call arguments, and old edits' file content is
  replaced by a note once the edit is out of the recent window.
- Localization: stack frames resolved to repository files, and failing tests mapped to the code they
  exercise, lead the repository brief. The import-following from the benchmark's test discovery now lives
  in `kido.agent.localize`.
- Long runs: the token cap counts cache reads at 10%, as they are billed (a run that resent its history
  stopped at 500k tokens after 26 steps for about a cent); autonomous runs that explore for 15 steps without
  an edit are asked to commit to a first fix; and before compaction removes old tool output, the run is asked
  to save what it learned with `update_notes`.
- Benchmarks: `--max-modal-cost` caps estimated Modal spend; `--control gold` works for PatchEval (the
  fix commit, or the dataset's fixed functions); `vul4j --build-from` builds the grading image on Modal from
  the Vul4J Dockerfile; removing `.git` tolerates Git's background maintenance.
- `navigate`: definition, references and type information from jedi, gopls and the TypeScript language
  service, for whichever are installed (`navigation` extra; the benchmark image has all three).
- `compare_tests`: runs tests on the original code and on Kido's change and reports only new failures;
  runs with commands are asked once to use it (`RunResult.test_comparison`).
- Repair playbooks for twelve vulnerability classes, chosen by CWE or wording and added to the prompt.
- `run_task(strong_model=...)` / `--strong-model`: a stronger model takes over for six steps when fixes keep
  failing or the project check fails.
- SWE-bench adapter (`python -m kido.bench.security swebench`, `swebench` extra), graded with the official
  harness's report; Kido's test files are not submitted, and grading data never reaches the agent.
- Variant analysis: `find_variants` finds copies of the code a fix replaced and other calls to what it
  changed; runs are shown these leads once before finishing (`RunResult.variants`).
- Attempts are chosen with each other's verified regression tests (`pooled_tests`) when commands are
  available, and at least two attempts are made then.
- `revert_changes`, plus a nudge to revert and change hypothesis after three failing fixes in a row.
- `run_task(attempts=N)` and `python -m kido.bench.security --attempts N`: several independent fixes, the
  best kept by Kido's own checks only (never the grader).
- History compaction trims in one batch down to 60% of `history_char_budget` instead of every step, which
  keeps the prompt cache valid for longer. DeepSeek's `prompt_cache_hit_tokens` is now read; `usage` gains
  `cache_hit_rate` and `compactions`.
- A tool that fails with a reason (for example `run_tests` with no test command) now shows that reason to
  the model; it used to see only `{"success": false}`.
- External security benchmarks: `python -m kido.bench.security` runs Kido on PatchEval-Verified (230 CVEs in
  Go, JavaScript and Python) and Vul4J (79 Java vulnerabilities with PoV tests). Each patch is graded by
  the benchmark's own exploit test in Modal Sandboxes (optional `bench` extra).
  - Kido works on a copy of the project with one-commit Git history, so the reference fix stays out of reach.
  - The agent container can reach only `openrouter.ai`. Advisory lookups are off.
  - Requests are pinned to one OpenRouter provider (default `deepseek/deepseek-v4-flash-0731` on DeepInfra).
  - Runs have a per-task token cap and a model-spend cap (`--max-cost`), and resume after an interruption.
  - Grader checks run without a model (`--control empty`, `--control gold`).
  - Patches are exported in each benchmark's official submission format.
- Claude provider (`provider = "anthropic"`, optional `anthropic` extra), built on the official SDK and
  defaulting to `claude-opus-5-5`:
  - Prompt caching: a breakpoint on the system prompt (covering the tools) plus automatic caching of the
    growing conversation. `usage` gains `cache_read_tokens` and `cache_write_tokens`.
  - Thinking blocks are sent back unchanged. When history compaction rewrites an earlier message, the
    blocks after it are dropped instead of being rejected by the API. A rejection that still happens drops
    every block and retries once.
  - `reasoning_effort` sets Claude's effort. No sampling parameters are sent. The output limit is at least
    64,000 tokens.
  - Server-side refusal fallback on the models that support it (`refusal_fallback`, on by default). A
    request that is still declined ends the run with `ModelRefused`.
  - SDK errors go through Kido's retry handling, so waits honour `retry-after`, can be cancelled and are
    reported as `retry` events. HTTP 529 (overloaded) is now retried for every provider.
  - `kido serve` accepts `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` in place of `KIDO_API_KEY`.
- Tree-sitter parsing (optional `treesitter` extra) for Java, C#, Go, Rust, JavaScript, TypeScript, C, C++,
  Ruby, PHP and Scala, from the official grammar wheels (nothing is downloaded at run time):
  - Symbols have their full line span and enclosing class or type (Go methods: their receiver).
    `get_symbol_definition` returns the whole body, accepts `Class.method`, and lists other definitions
    with the same name. `find_symbol` lists exact matches first.
  - `find_references` returns the lines that use a name, grouped by file, with where it is defined. It
    falls back to text search for languages without a grammar. Python gets the same, from `ast`.
  - Syntax checks report parse errors (such as `int x = ;`) instead of only unbalanced brackets. They stay
    warnings, so a grammar that lags new syntax cannot block an edit.
  - Files with parse errors, and fragments, still get the line-based recognizer's symbols.
  - The index schema changed. An existing index is rebuilt once, and files are re-analyzed when a grammar
    is installed later.
- `kido serve` resumes runs after a restart:
  - Remediation and pipeline runs save a checkpoint after every step: the request (never the fetch token),
    the conversation, loop state, usage and each changed file's original and current content.
  - At startup, each run that was in progress becomes `interrupted` and is resumed in a fresh clone of the
    same commit, from the next step, with the same run ID. Event IDs jump forward so reconnecting clients
    miss nothing new.
  - A private repository needs its token again: `POST /v1/runs/{id}/resume` with `repo.token`.
    `KIDO_AUTO_RESUME=0` leaves every interrupted run waiting for that call.
  - Interactive sessions are still not resumable.
  - `run_task` takes `checkpoint=` and `resume=` for callers that keep their own checkpoints.
- Run cost: `usage.cost_usd` and `usage.cost_source`. The cost comes from the provider's report (OpenRouter's
  `usage.cost`) or from `price_input`, `price_output`, `price_cache_read` and `price_cache_write` (dollars per
  million tokens, or `KIDO_PRICE_*`). With neither it is `null`. A cloned repository's `.kido.toml` cannot set
  prices. `kido serve` logs each finished run's tokens and cost. OpenAI-style cached-token counts are recorded.
- OpenTelemetry tracing (optional `otel` extra): spans for runs, clones, steps, model calls and tools, with IDs,
  counts and statuses only. `kido serve` exports over OTLP/HTTP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
- `run_tests` tool for interactive sessions: the agent can run the project's test command to check its
  change, and you approve each run. The command comes from `validation_commands` (a string or an argument
  list) or is detected. The model can only add arguments that narrow the run, and arguments that skip tests
  (`-DskipTests`, `--collect-only`, `-x test`, `-run '^$'`) are refused. Output is reduced to a build-log
  digest. Available in `agent` mode only, never in headless runs. On Windows, commands such as `npm` are
  resolved through `PATH`, so `npm.cmd` is found. `command_timeout` now applies to command runs and
  defaults to 600 seconds (it was a fixed 120).
- Recovery when the model gets stuck:
  - `edit_file` failures say what to do next. A missing `old_text` explains how to add code; text
    that differs only in indentation is shown as it really appears, with its line; text found in
    another file names that file; an ambiguous match lists its lines. Nothing is applied on a guess.
  - A repeated identical tool call gets a redirect (and, if it failed, its original error) instead
    of a bare refusal; three repeats in a row end the run as `gave_up` instead of using up the budget.
    Repeats appear in the event stream as failed tool calls.
  - `search_code` reports where matches concentrate when it hits its result limit.
  - The JSON protocol accepts a registered tool's name in `action`
    (`{"action": "read_file", "path": ...}`), and `finish`/`done` for `final`.
- Reasoning models:
  - A reply cut off by the output limit (`finish_reason: "length"`, often mid-reasoning) is no longer
    treated as a malformed reply. Its partial tool calls are not run; the request is retried with twice
    the output limit, up to 32768 tokens, and the run gives up only after five cut-off replies in a row.
    The self-review retry gets the same extra room. Cut-off replies are counted in `usage` and in
    `kido bench` results, alongside `model_calls`.
  - New `reasoning_effort` setting (`KIDO_REASONING_EFFORT`), sent to OpenRouter as `reasoning.effort`.
    Unset, the model's default applies. A workspace `.kido.toml` cannot set it in headless runs.
  - The OpenAI-compatible provider reads streamed reasoning, so cancellation stays responsive while a
    model thinks, and keeps it and the finish reason on `last_reasoning` / `last_finish_reason`.
  - The headless output limit is 16384 tokens (was 4096): it is a ceiling, and reasoning counts against it.
- Provider errors:
  - OpenAI-compatible requests that fail with HTTP 408, 429, 500, 502, 503 or 504, or a network error,
    are retried up to `max_retries` (5) times. The wait follows `Retry-After` or OpenRouter's
    `X-RateLimit-Reset`, otherwise it doubles from 2 s up to 60 s with jitter. A provider that asks for a
    longer wait than `max_retry_wait` (120 s) ends the request at once with `ProviderUnavailable`, which
    names the wait. Other errors (bad request, missing key, no credits) are not retried. Cancelling a run
    stops a wait at once. Each retry is a `retry` event, and `usage` and `kido bench` count them.
  - A run that ends in an error keeps its step count (it was reported as 0).
- `kido bench` reports:
  - Errored runs (rate limits, used-up quotas, network failures) are shown as `ERROR` with their reason
    and are not scored: the pass rate and medians cover attempted runs, `errors` counts the rest, and
    `pass_rate_all` keeps the strict rate. The exit code is 0 only when every run was attempted and passed.
  - The JSON report keeps each run's diff (up to 20,000 characters per file), its pipeline escalation,
    the self-review's issues and the full summary (it was cut at 300 characters).
- Hosting:
  - `kido serve` listens on `PORT`/`KIDO_PORT` and `KIDO_HOST`, and fills in the OpenRouter or OpenAI
    endpoint when none is set.
  - It checks the provider, model and key at startup without logging the key, and falls back when a
    mounted volume or `TMPDIR` is not writable.
  - Added `railway.toml` and a container `HEALTHCHECK`.
  - OpenRouter requests carry an `X-Title: Kido` header.
- Multi-language support:
  - Manifests: Bundler, Composer, NuGet (`.csproj`, central package management, `packages.config`),
    SwiftPM, pub, mix, sbt, Gradle version catalogs, Pipfile, Conan and vcpkg.
  - Lockfiles and graphs: Cargo, Bundler, Composer, NuGet, uv and pnpm (v6 and v9) lockfiles, plus
    `gradle dependencies` and `go mod graph` output; flat Pipfile.lock, pubspec.lock,
    Package.resolved, gradle.lockfile and mix.lock.
  - Lookups: crates.io, RubyGems, Packagist, NuGet, pub.dev and Hex, plus OSV advisories for Swift.
    Go `v` versions and pseudo-versions now sort correctly.
  - Build logs: cargo/rustc, dotnet/MSBuild/NuGet, gcc/clang/CMake, Swift, RSpec/Minitest, PHPUnit/PHP,
    Dart/Flutter, Elixir, sbt, ESLint, mypy and ruff, and TRX reports. Log paths are mapped onto
    workspace files.
  - Syntax: MSBuild and other XML formats, lockfiles, and JSON with comments. Rust lifetimes and raw
    strings, C# verbatim strings and PHP `#` comments are handled.
  - Symbols: Go, Rust, Ruby, PHP, Swift, Dart, Elixir, C and C++.
  - Test guard: test files and skips for Rust, .NET, PHPUnit, RSpec/Minitest, ExUnit, XCTest, Dart,
    Kotest, ScalaTest and GoogleTest; build-level exclusions for cargo, dotnet, pytest, go, phpunit,
    rspec, jest, sbt, mix, swift, flutter and ctest; assertions in each of those languages.
  - Edit policy recognises their manifests and lockfiles.
  - Four new bench scenarios: C#, PHP, Kotlin and Rust.
- Syntax check after every edit: edits that would break XML (including `pom.xml`), JSON, TOML or
  Python are refused; bracket and indentation problems in other languages come back as
  `syntax_warnings`. Jenkinsfile proposals are validated. `RunResult.checks` reports the final
  state, and a hard failure makes the run `guard_rejected`.
- Build-log analyzer for Maven, Gradle, javac, kotlinc, tsc, npm, Jest, pytest, Go, Docker and
  JUnit XML. Evidence is digested automatically, and `analyze_build_log` works on workspace files.
- `lookup_vulnerability` (OSV.dev) and `lookup_package_versions` (Maven Central, npm, PyPI, Go
  proxy) with a host allowlist and a 24-hour cache. Config `lookups` / `KIDO_LOOKUPS=0`.
- `explain_dependency` traces transitive dependencies through lockfiles, `mvn dependency:tree`
  output or published POMs, and recommends the right override mechanism.
- Native tool calling for OpenAI-compatible and Ollama providers, with parallel calls per step and
  automatic fallback to the JSON protocol. Config `tool_calling`.
- Self-review: one review pass over the final diff, at most one revision round, and a markdown PR
  description in `RunResult.pr_description`. On by default for headless runs.
- `kido bench`: eight remediation scenarios with offline lookup fixtures, deterministic checks, a
  model-free self-test and a JSON report.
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
