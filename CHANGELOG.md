# Changelog

## Unreleased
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
