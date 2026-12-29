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
- [Language Support](#language-support)
- [Fix Quality](#fix-quality)
- [Token Efficiency](#token-efficiency)
- [Architecture](#architecture)
- [Technology Stack](#technology-stack)
- [Repository Structure](#repository-structure)
- [Getting Started](#getting-started)
- [Configuration](#configuration)
- [Headless API](#headless-api)
- [Service API (`kido serve`)](#service-api-kido-serve)
- [Security Model](#security-model)
- [Benchmarks](#benchmarks)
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
- **Run tests (interactive only):** `run_tests` runs the project's test command so the agent can
  check its own change. You approve every run. The command comes from `validation_commands` or is
  detected from the project (pytest, unittest, npm, Go, Cargo, Maven, Gradle). The model can only
  add arguments that narrow the run, such as a test file, and arguments that skip tests are
  refused. Failures come back as a build-log digest. The tool is available only in `agent` mode,
  and headless runs never get it.
- **Run commands:** `run_command` runs a shell command so Kido can reproduce a problem, check its fix
  and run tests. Where it runs depends on how Kido is started:
  - **Interactive CLI:** in the workspace on your machine, after you approve each command (Git Bash or
    PowerShell on Windows, bash elsewhere).
  - **Headless runs and `kido serve`:** only when the operator opts in, in a throwaway Docker or Podman
    container per run (see `KIDO_SANDBOX_IMAGE` below). The container has no network by default. The
    workspace is mounted read-only and copied in, Kido's edits are copied over before every command, and
    nothing a command changes comes back, so the change set is always exactly Kido's own edits.
  - **Python API:** pass `command_executor=` (`ContainerExecutor`, `HostExecutor`, or your own callable).
- **Regression tests:** with `run_command`, Kido is asked to turn its reproduction into a test in the
  project's suite and prove it with `verify_regression_test`. That tool runs the test with Kido's fix and
  again with every non-test change temporarily undone, and reports it verified only when the test fails
  without the fix and passes with it. If Kido finishes without a verified test, it is asked once to add
  one or explain why it cannot. The result is in `result.regression_test` and in the PR description.
- **Localization from evidence:** stack frames in the evidence (Python, Java/Kotlin, JavaScript/TypeScript,
  Go, C#, Ruby and plain `file:line`) that resolve to files in the repository, and failing tests mapped to
  the code they import (Python, JavaScript) or are named after (Java, Go), lead the repository brief.
  Frames in dependencies and the standard library are dropped. In headless runs with `run_command`, the first
  edit sent before any command has run is refused once and not applied, so Kido reproduces the problem first;
  sending the same edit again applies it (for changes no command can reproduce, such as a version bump).
- **Precise navigation:** `navigate` asks the language's own analyzer for a symbol's definition, its real
  references (not every use of the same name) or its type and docs: jedi for Python
  (`pip install -e ".[navigation]"`), gopls for Go, and the TypeScript 5/6 language service through Node for
  JavaScript and TypeScript. Each language is offered only when its analyzer is installed; otherwise
  `find_symbol` and `find_references` remain. The benchmark agent image installs all three.
- **Nothing broken:** `compare_tests` runs a test command on the original code and on Kido's change and
  reports only the tests that fail with the change; tests that already failed are listed apart. Without
  test names in the output it compares exit codes. Runs that can execute commands are asked once to use it
  before finishing; the result is in `result.test_comparison`.
- **Repair playbooks:** when the task names a CWE or describes a common vulnerability class (path traversal,
  command injection, prototype pollution, ReDoS, SSRF, XSS, injection into queries, unsafe
  deserialization, XXE, open redirect, missing authorization, memory safety), a short playbook joins the
  prompt: how to reproduce it, where fixes belong, and which fixes look right but do not hold.
- **A stronger model when stuck:** `run_task(strong_model=...)` (or `strong_provider=`) names a stronger
  model that takes over for six steps when fixes keep failing their checks or the project check fails, then
  hands back. Only those steps pay its price; `usage` reports `strong_model_calls` and `escalations`.
- **Every instance:** `find_variants` lists other places with the code a fix changed: copies of the lines
  it replaced, and other calls to what it removed or changed (rare calls first; tests and the lines already
  fixed are left out). Before a run finishes, Kido is shown these leads once, fixes the ones with the same
  problem and says why the rest are safe. They are in `result.variants`.
- **Starting over:** `revert_changes` puts Kido's changed files back to their original content and records
  why the approach failed. After three fixes in a row that still fail their check, Kido is told to revert
  and try a different explanation instead of stacking more edits.
- **Several attempts:** `run_task(..., attempts=N)` makes up to N independent fixes, each from the original
  files with its own budget, and keeps the best by Kido's own checks: the project check, a finished run, a
  verified regression test, the review verdict, then the smaller diff. With commands, every attempt's
  verified regression test is also run against every other attempt's fix, and the fix that passes the most
  of them ranks right after the project check: a test written for one fix is an independent check of the
  others. It stops early once an attempt passes every check (with commands, after at least two attempts).
  Later attempts sample more freely and are told why earlier ones were discarded. Cost grows with each
  attempt; `result.attempts` lists them, with `pooled_tests` passed and run.
- **Checks that judge attempts:** with several attempts and commands, each attempt is asked to save its
  reproduction with `add_check(kind="reproduction")`: a script, kept outside the repository, that fails while
  the problem exists and passes with the fix. `security_fix` attempts also save a bypass check
  (`kind="bypass"`) that tries variants of the attack (other encodings, paths, payloads). Both kinds are saved
  only if they fail on the original code and pass with the fix, so a bypass check shows the attack working
  rather than one fix's error message, which would sink a correct fix that rejects the input differently. Every attempt's
  checks run against every other attempt's fix: reproductions count with the regression tests, and a fix that
  another attempt's bypass check gets through ranks below every fix it does not (`bypassed` in
  `result.attempts`). `run_task(attempt_providers=[...])` gives attempts different models, so they do not all
  fail the same way.
- **Parallel attempts:** `run_task(parallel_attempts=True)` runs the attempts at the same time, each in a
  temporary copy of the workspace with its own copies of the providers, so a task takes about as long as one
  attempt. With commands it needs `executor_factory(copy_path, attempt_number)`: every attempt gets its own
  command environment, never a shared one. `command_executor` still runs the cross-checks at the end. The
  trade-off is that no attempt learns from another and none stops early. Off by default; the benchmarks turn it
  on (`--no-parallel-attempts` for one after another).
- **Lessons from earlier runs:** every run returns `result.lesson`, built from what happened without a model call:
  the test and build commands that worked, tools the environment lacks, where the fix went (file and function),
  the outcome, and whether a test or check proved it. It holds no code. The caller keeps lessons per repository
  and passes them to later runs on that repository with `run_task(lessons=[...])` (strings work too). They reach
  the model as untrusted notes to confirm. Kido stores nothing between runs, so lessons cannot move between
  repositories or customers unless the caller moves them.
- **Judge for ties:** when the checks rank two or more attempts equal (only diff size would separate them), one
  model call compares their diffs and picks the one that removes the cause for every input. It uses the strong
  model when there is one; `result.judged` records the candidates, the choice and why. `run_task(judge=False)`
  turns it off.
- **Shrinking the fix:** for typed tasks with commands, once a run completes, each changed hunk outside test
  files is undone in turn and stays undone if the verified regression test and checks still pass; the build
  check and project check must agree with the result, or the whole fix is kept. No model calls; at most 24
  command runs and 15 minutes. Without a verified proof nothing is removed. `result.shrunk` lists what went;
  `run_task(shrink=False)` turns it off.
- **Build check:** with commands, `check_build` compiles and type-checks around the edited files (py_compile,
  `node --check`, `go build` plus test compilation, `tsc --noEmit`, `cargo check`, Maven or Gradle
  test-compile, `dotnet build`, `php -l`, `ruby -c`). It runs again on the original files when it fails, and
  reports only errors the change adds, so a project that cannot build offline is not blamed on the fix. Before
  a run finishes it runs automatically, and new errors go back to the model (twice at most).
  `result.build_check` has the last result.
- **Planner and coder:** `run_task(planner_model=...)` (or `planner_provider=`) lets a stronger model take the
  first steps (up to eight): it investigates without editing, writes the plan into the notes, and the regular
  model carries it out. Only those steps pay the planner's price; `usage` reports `planner_calls`.
- **Run diagnostics:** `result.diagnostics` says whether a check ran, and whether it showed the problem,
  before the first edit.
- **Cache-friendly history:** once history passes `history_char_budget`, the oldest tool output is trimmed
  in one batch down to 60% of the budget, so the earlier messages, and the provider's prompt cache over
  them, stay unchanged for many steps. `usage` reports `compactions` and `cache_hit_rate`.
- **History sized to the model:** headless runs that don't set `history_char_budget` size it from the model's
  context window: half of it, between 8,000 and 240,000 characters (about 60k tokens; every step resends the
  history, so the cap bounds cost). The window comes from OpenRouter's endpoint list (the pinned provider's),
  200k for Claude, and `num_ctx` for Ollama. Unknown windows keep the 60,000 default.
- **Recalling trimmed output:** compaction keeps what it removes, and its note names an id;
  `recall_observation(id)` shows that output again, as it was, without re-running the tool.
- **Task types:** `run_task(task_type=...)` picks the prompt and workflow. `remediation` (the default) is CI,
  deployment and dependency findings; `security_fix` is a vulnerability in the project's own code (find the
  input and the sink, fix every instance); `bug_fix` is an issue report (expected against actual behaviour, the
  general case, no special-casing); `feature` is new behaviour in the project's conventions.
- **Localization before editing:** typed tasks start with a ranked list of suspect locations, and the model is
  asked to choose one in `update_notes` before it edits. The ranking combines declarations named in the task,
  the lines search ranks highest, where those names are used, and for `security_fix`, lines that perform the
  operation the vulnerability class abuses (a file join for path traversal, a shell call for command injection,
  by CWE or wording). Each suspect names its enclosing function, and an outline of those files' classes and
  functions, with line spans, follows.
- **Narrowing the suspects:** that ranking is lexical, so typed tasks then make one model call (the planner model
  when there is one) that reads the code around the top suspects and the outlines, and names up to four files,
  functions and line ranges that most likely need to change. Its answer is checked against the index (real
  files, real lines) and goes into the brief as leads to confirm. `usage` reports `narrowing_calls`;
  `run_task(narrow=False)` turns it off.
- **Editing a function by name:** typed tasks also get `replace_symbol(path, name, new_code)`, which replaces a
  whole function, method or class (decorators included) using the index's span, so the model need not copy old
  text exactly. It goes through `edit_file`, so the edit policy, approvals and syntax checks apply as usual.

All of the above that is new for typed tasks leaves `remediation` (the default task type) unchanged.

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
analyzed with `ast`. With the optional `treesitter` extra, Java, C#, Go, Rust, JavaScript, TypeScript,
C, C++, Ruby, PHP and Scala are parsed with tree-sitter:
- symbols get their full span and the class or type that contains them;
- `find_references` returns the exact lines that use a name, not text-search hits;
- syntax checks report real parse errors instead of unbalanced brackets.

Other languages, and installs without the extra, use a lightweight line-based recognizer. Each
grammar comes from its official wheel, installed with Kido, so nothing is downloaded at run time.
Retrieved context is ranked and kept within a fixed character budget.

### 7. Sessions and Workflow
Conversations persist locally and can be named, resumed, exported and deleted. A bounded
validation coordinator records real command results and caps retries. In interactive mode, each
command run still requires approval.

---

## Language Support

Kido edits any text file. These layers understand specific ecosystems:

| Ecosystem | Manifests | Lockfiles and graphs | Version lookups | Build and test logs | Test guard |
| --- | --- | --- | --- | --- | --- |
| Java, Kotlin, Scala | `pom.xml`, Gradle, `libs.versions.toml`, `build.sbt` | `dependency:tree`, `gradle dependencies`, `gradle.lockfile`, published POMs | Maven Central | Maven, Gradle, javac, kotlinc, sbt, JUnit XML | JUnit, Kotest, ScalaTest, build-level skips |
| JavaScript, TypeScript | `package.json` | `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml` | npm | npm, tsc, Jest, ESLint | Jest/Mocha/Vitest skips, no-op test scripts |
| Python | `requirements*.txt`, `pyproject.toml`, `Pipfile` | `poetry.lock`, `uv.lock`, `Pipfile.lock` | PyPI | pytest, mypy, ruff/flake8 | pytest/unittest skips, deselection |
| Go | `go.mod` | `go mod graph`, `go.mod` indirect | Go proxy | go build/test, golangci-lint | `t.Skip`, `-run '^$'` |
| Rust | `Cargo.toml` | `Cargo.lock` | crates.io | cargo, rustc | `#[ignore]`, `--no-run` |
| C#, F#, VB | `.csproj`/`.fsproj`/`.vbproj`, `Directory.Packages.props`, `packages.config` | `packages.lock.json` | NuGet | dotnet/MSBuild, NuGet, TRX | xUnit/NUnit/MSTest skips, `--filter` exclusions |
| Ruby | `Gemfile` | `Gemfile.lock` | RubyGems | RSpec, Minitest, Bundler | `xit`, `skip`, `pending` |
| PHP | `composer.json` | `composer.lock` | Packagist | PHPUnit, PHP errors, Composer | `markTestSkipped`, excluded groups |
| Swift | `Package.swift` | `Package.resolved` | advisories only | swift build, XCTest, swift-testing | `XCTSkip`, `.disabled` |
| Dart, Flutter | `pubspec.yaml` | `pubspec.lock` | pub.dev | dart/flutter analyze and test | `skip:` |
| Elixir | `mix.exs` | `mix.lock` | Hex | mix compile, ExUnit | `@tag :skip`, `--exclude` |
| C, C++ | `conanfile.txt`, `vcpkg.json` | — | — | gcc/clang, CMake, linker | GoogleTest `DISABLED_`, `GTEST_SKIP`, `ctest -E` |

Syntax checks parse XML (including MSBuild, `.nuspec`, `.plist`), JSON (including `composer.lock` and
`Package.resolved`), TOML (including `Cargo.lock`, `uv.lock`, `Pipfile`) and Python. Brackets and strings are
checked for C-family languages, Rust (lifetimes and raw strings), Swift, Dart, PHP, Go, Kotlin, Scala,
Groovy and JSON-with-comments files. Symbol search covers Python, the JVM languages, C#, Go, Rust, Ruby,
PHP, Swift, Dart, Elixir, C and C++. Paths in CI logs are mapped back onto the files in the workspace.

Kido cannot run package managers, so it never rewrites lockfile hashes. When a fix needs a regenerated
lockfile, `explain_dependency` says which command to run, and Kido names it in its summary.

---

## Fix Quality

Every run goes through the same checks, so fewer broken or invented fixes reach Jenkins:

| Capability | What it does |
| --- | --- |
| **Syntax check after edits** | `pom.xml` and other XML, JSON, TOML and Python are parsed after each edit. An edit that breaks a file that used to parse is refused, and nothing is written. Java, Kotlin, JS/TS, Groovy, Go, C# and YAML get bracket, string and indentation checks, and problems come back as `syntax_warnings` for the next step. Proposed Jenkinsfiles must contain a `pipeline` or `node` block with `stages`. A run that ends with a broken hard-format file is `guard_rejected`. |
| **Build-log analyzer** | Maven, Gradle, javac, kotlinc, tsc, npm, Jest, pytest, Go and Docker output, and JUnit XML reports, are reduced to `{kind, file, line, test, message}`. Long evidence is replaced by this digest plus the last lines of the log. `analyze_build_log` digests a log or report directory inside the workspace. |
| **Vulnerability and version lookups** | `lookup_vulnerability` queries OSV.dev for advisories, affected ranges and fixed versions, and recommends the lowest published release that clears every advisory. `lookup_package_versions` lists real releases from Maven Central, npm, PyPI or the Go proxy. Kido is told never to use a version it has not looked up. |
| **Transitive dependencies** | `explain_dependency` shows how a package enters the build, from `package-lock.json`, `yarn.lock`, `poetry.lock`, `mvn dependency:tree` output, or a bounded walk of published POMs (labelled approximate). It advises the right override: npm `overrides`, yarn `resolutions`, or Maven `dependencyManagement`. |
| **Self-review and PR text** | After the agent finishes, one review call sees the goal, the evidence digest, the diff and the automatic checks. It can send the agent back once with concrete issues. It then writes a PR description (root cause, changes, risk, testing) returned as `RunResult.pr_description`. |
| **Native tool calling** | Providers that support function calling get tools through the API's `tools` field and can run several independent calls in one step. Kido falls back to the JSON text protocol automatically when a model or endpoint refuses tools. |

---

## Token Efficiency

Each step resends the whole conversation, so Kido keeps that conversation small:

| Technique | Effect |
| --- | --- |
| **Repository brief** | Autonomous runs start with one bounded overview: layout, languages, build tooling, Jenkinsfile stages, Dockerfile images, and the dependencies that match the task, with line numbers. Kido can go straight to the edit instead of spending steps exploring. |
| **Compact tool catalog** | Tools are listed one line each instead of as pretty-printed JSON schemas. This is about 70% smaller for the full tool set. |
| **Plain-text observations** | File bodies and diffs are passed raw, not JSON-escaped. Oversized output is cut with a hint on how to narrow the request. |
| **History compaction** | When the conversation passes `history_char_budget`, older tool outputs are replaced with one-line summaries in a single pass. Between passes the start of the conversation stays the same, so provider prompt caching keeps working. |
| **Evidence digests** | CI logs are replaced by a structured error list and the log's tail, often a small fraction of the raw size. |
| **Native tool calling** | Tool schemas travel in the API field rather than the prompt, and independent calls share one step. |
| **Targeted reads and edits** | Line-range reads, filtered dependency and search queries, and multi-replacement edits mean fewer and smaller round trips. |
| **Budgets and accounting** | Real token usage is recorded from the provider, or estimated when the provider reports none. `max_total_tokens` stops a run that reaches its cap; cached prompt tokens count at a tenth, as providers bill them (`usage.budget_tokens`). |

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
        CLA["Claude<br/>(Anthropic SDK, prompt caching)"]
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
| Model access | httpx (Ollama and OpenAI-compatible chat completions, streaming); `anthropic` SDK for Claude (optional extra) |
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
│   │   ├── engine.py           KidoAgent tool loop (native tool calling or JSON protocol)
│   │   ├── context.py          Repository brief, tool catalog, observations, compaction
│   │   ├── review.py           Self-review and PR description
│   │   ├── protocol.py         JSON action protocol
│   │   └── workflow.py         Task store, command runner, validation coordinator
│   ├── providers/              Ollama and OpenAI-compatible providers
│   ├── bench/                  kido bench: runner and scenarios; security/: PatchEval and Vul4J on Modal
│   ├── server/                 kido serve: HTTP/SSE app and run manager
│   └── tools/                  Workspace, filesystem, search, repository, project, ecosystems,
│                               modification, syntax, build logs, lookups, lockfiles, transitive dependencies,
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
  - Claude through Anthropic's API (install the `anthropic` extra, see [Claude](#claude))

### Install

```bash
python -m pip install -e .            # CLI
python -m pip install -e ".[server]"  # CLI + kido serve
python -m pip install -e ".[anthropic]"  # CLI + the Claude provider
python -m pip install -e ".[treesitter]"  # CLI + tree-sitter symbols, references and syntax checks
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
| `provider` | `ollama` | `ollama`, `openai-compatible`, `openai`, `openrouter`, `lm-studio` or `anthropic` |
| `model` | `qwen2.5-coder:3b` | Model name passed to the provider |
| `endpoint` | `http://127.0.0.1:11434` | Provider base URL. `host`, `host/v1`, `host/api/v1` and full `/chat/completions` URLs are all accepted |
| `api_key` | none | Bearer key for OpenAI-compatible endpoints. Set it globally or through `KIDO_API_KEY`, never in project TOML |
| `context_window` | `8192` | Ollama context window |
| `temperature` | `0.1` | Sampling temperature |
| `timeout` | `180` | Model request timeout in seconds |
| `max_retries` | `5` | Retries of a model request that failed with HTTP 408, 429, 500, 502, 503 or 504 or a network error. Waits follow `Retry-After` / `X-RateLimit-Reset`, otherwise double from 2 s up to 60 s (OpenAI-compatible providers) |
| `max_retry_wait` | `120` | Longest wait, in seconds, for one retry. A provider that asks for longer (for example a used-up daily quota) ends the request at once |
| `max_steps` | `10` | Tool-loop steps per turn (headless default: 40) |
| `max_history_turns` | `3` | Conversation turns kept in context |
| `max_observation_length` | `6000` | Tool output characters returned to the model |
| `max_output_tokens` | `1024` | Model output token limit, reasoning included (headless default: 16384). A reply cut off by the limit is retried with twice the room, up to 32768 |
| `reasoning_effort` | none (model default) | OpenRouter reasoning effort: `max`, `xhigh`, `high`, `medium`, `low`, `minimal` or `none`. For Claude, the effort level (`low`, `medium`, `high`, `xhigh` or `max`). Not read from a workspace `.kido.toml` in headless runs |
| `refusal_fallback` | `true` | Claude only: when a model that supports it declines a request, the API runs it on a fallback model instead |
| `history_char_budget` | `48000` | Conversation size that triggers compaction of older tool outputs (headless default: 60000) |
| `max_total_tokens` | `0` (no cap) | Prompt and completion tokens per run, cache reads counted at 10% (headless default: 400000) |
| `max_protocol_errors` | `2` | Consecutive malformed model replies before giving up (headless default: 3) |
| `context_budget` | `6000` | Characters of retrieved code excerpts added to a request (headless default: 3000) |
| `lookups` | `true` | Enable OSV and package-registry lookups (see [Security Model](#security-model)) |
| `tool_calling` | `auto` | `auto` (native for `openai`/`openrouter`/`anthropic`, JSON otherwise), `native` or `json` |
| `session_persistence` | `true` | Store conversations locally |
| `price_input` / `price_output` | none | Dollars per million prompt and completion tokens, for `usage.cost_usd`. Not read from a workspace `.kido.toml` in headless runs |
| `price_cache_read` / `price_cache_write` | `price_input` | Dollars per million prompt tokens read from or written to a provider's cache |
| `validation_commands` | `[]` (detect) | Test commands, each a string (`"pytest -q"`) or an argument list. `run_tests` and `/test` use the first one |
| `command_timeout` | `600` | Seconds before a test run or `/run` command is stopped |

| Environment variable | Purpose |
| --- | --- |
| `KIDO_PROVIDER` / `KIDO_MODEL` / `KIDO_ENDPOINT` / `KIDO_API_KEY` | Override provider settings |
| `KIDO_REASONING_EFFORT` | Override `reasoning_effort` |
| `KIDO_STATE_DIR` | Move all local state (index, tasks, sessions) into one directory |
| `KIDO_SERVICE_TOKEN` | Bearer token required by `kido serve` (at least 16 characters) |
| `KIDO_MAX_RUNS` | Maximum concurrent service runs (default `4`) |
| `KIDO_LOOKUPS` | Set to `0` to disable OSV and registry lookups |
| `PORT` / `KIDO_PORT` | Port for `kido serve` (Railway and similar platforms set `PORT`) |
| `KIDO_HOST` | Address for `kido serve` (`0.0.0.0` in the container image; `::` for IPv6 private networks) |
| `KIDO_PRICE_INPUT` / `KIDO_PRICE_OUTPUT` / `KIDO_PRICE_CACHE_READ` / `KIDO_PRICE_CACHE_WRITE` | Override the prices above |
| `KIDO_SANDBOX_IMAGE` | Give headless runs `run_command` in a throwaway container of this image, or `devcontainer` to use the workspace's `.devcontainer` image. Unset: no commands |
| `KIDO_SANDBOX_ENGINE` / `KIDO_SANDBOX_NETWORK` / `KIDO_SANDBOX_CPUS` / `KIDO_SANDBOX_MEMORY` | `docker` or `podman` (default: whichever is on `PATH`); `1` to allow network; container limits |
| `KIDO_STRONG_MODEL` | Default `strong_model` for service runs: a stronger model that takes over for a few steps when a run is stuck |
| `KIDO_PLANNER_MODEL` | Default `planner_model` for service runs: plans the first steps without editing |
| `KIDO_AUTO_RESUME` | Set to `0` so that `kido serve` does not resume interrupted runs at startup (they wait for `/resume`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Export OpenTelemetry traces from `kido serve` over OTLP/HTTP (needs the `otel` extra; other `OTEL_*` variables apply) |


### Claude

Set `provider = "anthropic"` (or `KIDO_PROVIDER=anthropic`) and install the extra:
`python -m pip install -e ".[anthropic]"`. The model defaults to `claude-opus-5-5`. The key comes
from `KIDO_API_KEY`, `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`, or, on your own machine, from
`ant auth login`.

- **Prompt caching.** The tools and system prompt are cached together, and the cache follows the
  conversation as it grows. Each step pays full price only for what it added. `usage` reports
  `cache_read_tokens` and `cache_write_tokens`.
- **Thinking.** Current Claude models always think, and `reasoning_effort` sets how much. Their
  thinking blocks are sent back unchanged. When history compaction rewrites an earlier message, the
  blocks after it are dropped, because the API rejects blocks whose earlier conversation has changed.
- **Output limit.** At least 64,000 tokens per reply, since thinking counts against it. Only generated
  tokens are billed.
- **Refusals.** With `refusal_fallback` on, a request the model declines is re-run on a fallback model
  by the API. A request that is still declined ends the run with an error.
- **Retries.** Rate limits, overload (HTTP 529) and dropped connections are retried as for other
  hosted providers.

---

## Headless API

```python
from kido.api import run_task
from kido.tools.executors import ContainerExecutor

result = run_task(
    "/path/to/checkout",
    "Upgrade log4j-core to a non-vulnerable version and keep the build green",
    evidence=ci_log,            # untrusted CI, deployment or verification output
    policy="remediation",       # or "interactive", "pipeline", or a policy dict
    budget={"max_steps": 40},
    self_review=True,           # one review pass and a PR description
    command_executor=ContainerExecutor("python:3.12"),  # optional: run_command in a throwaway container
    task_type="remediation",    # or "security_fix", "bug_fix", "feature"
)

result.status          # completed | no_change | escalated | guard_rejected | gave_up | budget_exhausted | cancelled | error
result.changed_files   # [{path, op, diff, content, before_sha}]
result.escalation      # proposed CI pipeline change, if any
result.violations      # test-integrity guard findings
result.usage           # model_calls, prompt_tokens, completion_tokens, total_tokens, estimated, cost_usd, cost_source
result.checks          # per-file syntax results: [{path, ok, kind, errors, hard}]
result.review          # {verdict: approve | revise | unavailable, issues, revisions}
result.pr_description  # markdown PR body, when the review succeeded
result.regression_test # {verified, command, tests, exit_with_fix, exit_without_fix}, with run_command
result.attempts        # with attempts=N: one summary per attempt; result.chosen_attempt is the one kept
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
| `GET` | `/v1/capabilities` | `{schema_version, run_options: {task_types, max_attempts, max_lessons, stop_when_proven}, sandbox: {ready, reason}}`. Without a ready sandbox, runs cannot execute tests, so they prove nothing. Versions without this route ignore the run options |
| `POST` | `/v1/runs` | Start a run: `{mode, repo: {clone_url, ref, sha, token}, goal, evidence, policy, budget, model, self_review, reviewer_model, task_type, lessons, attempts, stop_when_proven, strong_model, planner_model}` (see below) |
| `GET` | `/v1/runs/{id}` | Status and pending approvals |
| `GET` | `/v1/runs/{id}/events` | Server-sent events. Resume with `after` or `Last-Event-ID` |
| `GET` | `/v1/runs/{id}/result` | Result and net changed files |
| `POST` | `/v1/runs/{id}/messages` | Send the next turn of an interactive session |
| `POST` | `/v1/runs/{id}/approvals` | `{change_id, decision: approve \| reject \| session}` |
| `POST` | `/v1/runs/{id}/cancel` | Stop a run or close a session |
| `POST` | `/v1/runs/{id}/resume` | Continue an `interrupted` run: `{repo: {token}}` for a private repository |

**Run options.** These reach `run_task` (the [Headless API](#headless-api) and `run_task`'s docstring say what each does):

- `task_type`: `remediation` (default), `security_fix` (a vulnerability in the project's own code), `bug_fix`
  or `feature`.
- `lessons`: earlier runs' `result.lesson` values for the same repository, most relevant first (at most 6; each
  at most 4,000 characters of JSON, longer ones are dropped). Kido stores none itself: keep each finished run's
  `result.lesson` per repository and send it back. Never mix repositories or customers.
- `attempts` (1 to 3) and `stop_when_proven`. A run with several attempts is not checkpointed, so it is not
  resumed after a restart.
- `strong_model` and `planner_model`: model names on the service's configured backend. They default to the
  operator's `KIDO_STRONG_MODEL` and `KIDO_PLANNER_MODEL`.

Finished results are saved under `KIDO_STATE_DIR` for 24 hours, so a caller can still collect
them after the service restarts.

**Restarts.** Remediation and pipeline runs save a checkpoint after every step. A checkpoint holds the run's
request without its fetch token, the conversation, and each changed file. When the service starts, every
run that was in progress becomes `interrupted` and is resumed:

- Kido re-clones the exact commit, puts the changed files back and continues from the next step, so the
  caller keeps the same run ID.
- A private repository cannot be fetched without its token, which is never stored. Such a run stays
  `interrupted` until the caller sends `POST /v1/runs/{id}/resume` with `repo.token`.
- Event IDs of a resumed run jump forward, so a client reconnecting with `Last-Event-ID` receives only new
  events. Events from before the restart are not replayed.
- Interactive sessions are not checkpointed, because their approvals wait on a person. They are lost on a
  restart.

Checkpoints live next to results, so without a persistent `KIDO_STATE_DIR` they do not survive a container
restart.

**Cost and tracing.** `usage.cost_usd` is what a run cost: the provider's own figure where it reports one
(OpenRouter does), otherwise computed from the configured `price_*` settings, otherwise `null`. Each finished
run is logged with its tokens and cost. With the `otel` extra and `OTEL_EXPORTER_OTLP_ENDPOINT` set, `kido serve`
exports OpenTelemetry spans for each run, clone, step, model call and tool call. Spans carry IDs, counts,
statuses and tool names, never goals, evidence, paths or file contents. Running under
`opentelemetry-instrument` also works.

A container image is available through the included `Dockerfile`:

```bash
docker build -t kido .
docker run -e KIDO_SERVICE_TOKEN=... -e KIDO_PROVIDER=openrouter -e KIDO_MODEL=... -e KIDO_API_KEY=... \
  -e PORT=8765 -p 8765:8765 kido
```

The service checks its configuration at startup and exits with a clear message if the API key or model
is missing, or if a hosted provider points at a local endpoint. It logs the provider, model and endpoint,
never the key.

### Deploying to Railway (staging)

The repository includes `railway.toml`: Railway builds the `Dockerfile`, waits for `/v1/health` before
routing traffic, and restarts the service if it crashes. The service listens on the `PORT` Railway assigns.

1. Create a Railway project, add a service from the GitHub repository, and create a `staging` environment.
2. In the service's **Variables**, set:

   | Variable | Value |
   | --- | --- |
   | `KIDO_SERVICE_TOKEN` | A long random secret (at least 32 characters). Bankai sends it as `Authorization: Bearer …` |
   | `KIDO_PROVIDER` | `openrouter` (the endpoint `https://openrouter.ai/api/v1` is then filled in) |
   | `KIDO_MODEL` | An OpenRouter model ID that supports tool calling, for example `deepseek/deepseek-chat` |
   | `KIDO_API_KEY` | A dedicated staging OpenRouter key with a credit limit |
   | `KIDO_MAX_RUNS` | Optional; concurrent runs (default `4`). Each run holds a clone and a model stream |

3. Networking:
   - If Bankai's backend also runs on Railway, keep the service private and call it at
     `http://<service>.railway.internal:<PORT>`. Set `KIDO_HOST=::` so it listens on Railway's private
     IPv6 network.
   - Otherwise, generate a Railway domain and allow only Bankai to call it. The bearer token is the
     only gate, so keep it secret and rotate it if it leaks.
4. Optional persistence: attach a volume at `/var/lib/kido` so finished results survive a redeploy.
   Railway mounts volumes as root, so also set `RAILWAY_RUN_UID=0`. Without that, Kido logs a warning
   and keeps state in a temporary directory instead.
5. Point Bankai at the service: its URL plus the same `KIDO_SERVICE_TOKEN`.

Runs in progress when Railway redeploys or restarts the service are resumed from their last checkpoint
if a volume holds `KIDO_STATE_DIR` (step 4). Otherwise they are lost, and Bankai should start them again.
Finished results are kept for 24 hours. OpenRouter's activity page lists Kido's calls
under the app name "Kido".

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
- **Network lookups:** when `lookups` is on, package names, versions and advisory IDs are sent to
  `api.osv.dev`, `repo1.maven.org`, `registry.npmjs.org`, `pypi.org`, `proxy.golang.org`, `crates.io`,
  `rubygems.org`, `repo.packagist.org`, `api.nuget.org`, `pub.dev` and `hex.pm`. No other host is
  contacted, and no source code is sent. Responses are cached for 24 hours. Turn it
  off with `KIDO_LOOKUPS=0`.
- **Limits:** Kido does not promise complete secret detection or safe execution of arbitrary
  build scripts. Review diffs and commands before approving them.

---

## Benchmarks

`kido bench` runs Kido against twelve fixed scenarios across seven languages and scores the result with deterministic checks:

```bash
kido bench --list
kido bench --self-test                       # no model: originals fail, references pass
kido bench --model <model> --repeat 3 --json bench.json
kido bench --scenario log4j-maven-property --tool-calling native
```

| Scenario | Tests |
| --- | --- |
| `log4j-maven-property` | Bump through a shared Maven property to a version that clears every advisory |
| `lodash-npm-override` | Fix a transitive npm dependency with `overrides` |
| `requests-pip-pin` | Upgrade a pinned PyPI package past every advisory |
| `sqli-prepared-statement` | Replace string-built SQL with a `PreparedStatement` |
| `cmdi-node-execfile` | Replace shell `exec` with `execFile` and an argument list |
| `ci-test-failure-code-fix` | Fix the code after a failing test, without touching the test |
| `jenkinsfile-escalation` | Propose, not write, a Jenkinsfile fix under the remediation policy |
| `dockerfile-port-mismatch` | Align a container's port with the application after failed verification |
| `nuget-csproj-bump` | Upgrade a vulnerable NuGet package in a C# project |
| `php-sqli-pdo` | Replace an interpolated PDO query with a prepared statement |
| `gradle-version-catalog` | Bump Jackson through a Gradle version catalog in a Kotlin project |
| `rust-ci-code-fix` | Fix Rust code after a failing test, without ignoring the test |

OSV and registry answers come from per-scenario fixtures, so runs are repeatable; pass
`--live-lookups` to query the real services. The report shows pass or fail per check, status,
steps, tokens and time, plus the pass rate and median token use. A run that ended in an error (a
rate limit, a used-up quota, a network failure) is shown as `ERROR` with its reason and is not
scored: the pass rate and medians cover attempted runs, the errors are counted beside them, and
`pass_rate_all` in the JSON report is the strict rate over every run. The JSON report also keeps
each run's diff, any pipeline escalation, the self-review's issues and the full summary.

### External benchmarks (PatchEval-Verified, Vul4J, SWE-bench)

`python -m kido.bench.security` runs Kido on two public vulnerability-repair benchmarks and on SWE-bench. Each
patch is graded by that benchmark's own tests, in containers on [Modal](https://modal.com):

| Benchmark | Tasks | What Kido gets | Pass condition |
| --- | --- | --- | --- |
| [PatchEval-Verified](https://github.com/bytedance/PatchEval) | 230 CVEs (83 Go, 77 JavaScript, 70 Python) | The CVE description only, as in the official prompt | `fix-run.sh` exits 0: the patch applies and the PoC no longer works |
| [Vul4J](https://github.com/tuhh-softsec/vul4j) | 79 Java vulnerabilities with PoV tests | CVE, CWE and the failing PoV test names | `vul4j evaluate`: compiles, PoV tests pass, marked SpotBugs warnings gone |
| [SWE-bench Verified](https://www.swebench.com) | 500 Python GitHub issues | The issue text only | The official harness's report: FAIL_TO_PASS tests now pass and PASS_TO_PASS still do |

PatchEval and Vul4J run as `security_fix` tasks and SWE-bench as `bug_fix`.

**SWE-bench** needs `pip install -e ".[bench,swebench]"` (the official `swebench` package, version 5 or later,
which supplies each instance's image, eval script and log parser). Grading applies the patch with the
harness's own fallback chain in a fresh container of the instance image and scores the log with
`get_eval_report`. Kido works on `/testbed` without its Git history. Test files Kido changes or adds are left
out of the submitted patch (records list them as `test_files_not_submitted`): the benchmark applies its own
test patch, and Kido's tests are not what is graded. The reference patch, test names and eval script stay
on the host; the agent container never receives them. Commands (on by default) run in the instance
image with its conda environment active. `--control gold` checks the grader with the reference patch.

Each task runs in three short-lived containers:
1. **Prepare.** Copies the vulnerable project out of the benchmark image, with no network access.
2. **Agent.** Runs Kido. It can reach only `openrouter.ai`.
3. **Grade.** Runs the benchmark's own check in a fresh container from the untouched image.

Every container has a hard timeout and an idle timeout, and is shut down when its step ends.

**Keeping the reference fix hidden.** Kido never sees it. It works on a copy of the files with a new Git
repository holding one commit: the vulnerable code. Vul4J checkouts carry the human patch, and full
clones carry the fixing commit, so the copy leaves out the `VUL4J/` directory and the original history.
Advisory lookups are off.

**Several attempts (`--attempts N`).** Kido makes up to N independent fixes per task and submits the best by
its own checks (project check, finished run, verified regression test, review), never by the grader, so the
score stays honest. It stops early when an attempt passes them all. Model cost and agent time can grow up to
N times; `--max-cost` still caps the run. Records list every attempt and which one was submitted.

**Which patches count.** A patch is submitted when Kido shipped it (status `completed` or `escalated`), and
also, by default, when the run ran out of budget or gave up but left a change that passes Kido's own syntax
and test-integrity checks. Grading counts a missing patch as a failure either way. `--only-finished`
submits completed runs only; `--submit-any-diff` submits whatever is on disk. Each record says whether its
patch came from an unfinished run (`submitted_unfinished`), so both rates can be reported.

**Running commands (on by default for PatchEval and SWE-bench; `--no-commands` to turn off).** Kido gets a
`run_command` tool. Each command runs
in a separate container of the task's own image, with the project's dependencies installed and no network.
Before the first command, that container loses the grading script, the patch slot, every other top-level
`/workspace` entry and the project's Git history, so no command can read the test that scores the task or
the upstream fix. Kido's edits are copied in before every command; nothing a command changes comes back, so
the patch is still exactly Kido's own edits. Kido is told to reproduce the problem under `/tmp`, fix it,
and re-run the reproduction and the nearest tests; its first edit before any command is refused once. Runs
get 100 steps and 1.2M tokens, the agent container lives an hour, and the command container (1 CPU, 2 GiB)
is billed into each task's Modal estimate. `--no-commands` gives the older setup: 60 steps, 700k tokens and
no way to run anything. Vul4J commands run in the JDK and Maven or Gradle image the project declares (the same
images as the project check), with no network. Its dependencies are resolved first, by building the
vulnerable version once in a container that can reach only the package repositories, and that cache is copied
in, with Maven and Gradle set to offline. Only what the vulnerable build declares is downloaded, so a command
cannot fetch the fixed release. That build is billed into the task's Modal estimate. A run directory keeps the setup it started with:
resuming one with the other setup is refused, so results from before commands became the default need
`--no-commands` to resume.

**Model.** OpenRouter, pinned to one provider (`deepseek/deepseek-v4-flash-0731` on DeepInfra by default), so a
run does not mix prices or quantizations.

```bash
pip install -e ".[bench]" && modal setup
modal secret create kido-openrouter KIDO_API_KEY=sk-or-...
git clone https://github.com/bytedance/PatchEval   # for patcheval/datasets/patcheval_verified.json
git clone https://github.com/tuhh-softsec/vul4j      # Modal builds the grading image from its Dockerfile
DATA=PatchEval/patcheval/datasets/patcheval_verified.json

# 1. Check the grader, free of model calls: an empty patch must fail, the reference fix must pass.
python -m kido.bench.security patcheval --dataset $DATA --sample 2 --control empty --out runs/grader
python -m kido.bench.security patcheval --dataset $DATA --sample 12 --control gold --out runs/grader-gold
python -m kido.bench.security vul4j --build-from vul4j --ids VUL4J-10 --control gold --out runs/grader-vul4j
# 2. Pilot: 8 CVEs stratified by language plus 2 Vul4J tasks, with spend caps.
python -m kido.bench.security patcheval --dataset $DATA --sample 8 --seed 1 --max-cost 1 --max-modal-cost 2 --out runs/pilot --dry-run
python -m kido.bench.security patcheval --dataset $DATA --sample 8 --seed 1 --max-cost 1 --max-modal-cost 2 --out runs/pilot
python -m kido.bench.security vul4j --build-from vul4j --sample 2 --seed 1 --max-cost 1 --max-modal-cost 2 --out runs/pilot-vul4j
# 3. Full runs.
python -m kido.bench.security patcheval --dataset $DATA --concurrency 30 --max-cost 12 --max-modal-cost 17 --out runs/patcheval
python -m kido.bench.security report runs/patcheval
# SWE-bench: grader check, then a pilot (with commands, the default).
python -m kido.bench.security swebench --sample 2 --control gold --out runs/grader-swe
python -m kido.bench.security swebench --sample 10 --max-cost 2 --out runs/pilot-swe
```

**Attempts.** With commands, each task gets two attempts by default (`--attempts` to change), and their
reproduction and bypass checks judge each other's fixes. `--attempt-models a,b` gives successive attempts
different models. `--planner-model` names a model that plans each task's first steps.

**Parallel attempts and lessons.** A task's attempts run at the same time by default, each in its own copy of
the project and its own command container, so the agent container lives one attempt's time plus 30 minutes,
with 2 GiB of memory per attempt. `--lessons-from DIR` gives each task the lessons Kido recorded in an earlier
run on the same repository (or, stripped of commands, on the same CWE in another project). That run must share
no task with this one, which is refused otherwise, so a task is never solved with notes from itself. Lessons
are Kido's own records; reference fixes and grading logs never go into one. Records keep `lesson` and
`lessons_given`.

**Evaluation set and diagnostics.** `--eval` runs a fixed set: 30 tasks sampled with `--seed` (default 0), so
runs with different settings can be compared. Every report also measures, against the reference fix on the
host (the agent never sees it):
- localization: did Kido change the reference's files, and the same region (PatchEval: the dataset's vulnerable
  functions; SWE-bench: within 8 lines of a reference change; not measured for Vul4J);
- reproduction: in runs with commands, did a check run, and show the problem, before the first edit;
- failure mode of each failed task: `no_patch`, `out_of_budget`, `patch_did_not_apply`, `compile_error`,
  `wrong_spot` (another file) or `wrong_fix` (the right file). Each record has `localization` and
  `failure_mode`; `summary.json` has the rates under `diagnostics`.

`--strong-model` (with `--strong-provider-order`) names a stronger OpenRouter model for the steps where Kido
is stuck; its calls count toward the same token cap and spend cap.

**Spend caps.** `--max-cost` caps model spend; `--max-modal-cost` caps Modal spend, estimated at list prices.
A task starts only while the Modal spend so far, plus a reserve for every task still running, stays under the
cap, so a run stops early rather than overshoot. Modal's dashboard has the exact figure.

**Grader checks.** `--control gold` grades each task's reference fix. For PatchEval it applies the fix commit
from GitHub (the files the dataset names as fixed, plus source files the commit adds), or else rebuilds the
fixed functions from the dataset; tasks whose reference cannot be rebuilt exactly are reported as errors.
`tuhhsoftsec/vul4j:latest` predates `vul4j evaluate`, so `--build-from <vul4j clone>` has Modal build the
image from the repository's Dockerfile, without its final step that reproduces all 79 vulnerabilities (hours of
build time that only warms Maven's cache).

**Run directory contents:**
- `results.jsonl`: one record per task, with Kido's status, tokens, provider-reported cost, the diff, the
  grading log and an estimate of Modal cost. An interrupted run resumes from it. `--retry-errors` re-runs
  tasks that errored.
- `summary.json`: pass rate, both over scored tasks and over every task.
- The patches in the official format (`patcheval_patches.jsonl` / `vul4j_candidates.json`), for
  re-grading with the benchmark's own scripts.

`--max-cost` stops starting new tasks once model spend reaches the cap. `--local-agent` runs Kido on
this machine and uses Modal only to prepare and grade.

Report these results with three caveats:
- **Kido can't run commands in headless mode.** It edits without running the PoC.
- **The exploit test is PatchEval's only check.** It checks that the PoC no longer works, not that the
  program still behaves correctly.
- **Vul4J tells Kido which PoV tests fail.**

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
