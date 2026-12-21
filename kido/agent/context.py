"""Token-efficient context: tool catalog, repository brief, observations, history compaction.

Principles:
- Say things once. Tools are listed as one line each, not pretty-printed JSON schemas.
- Front-load what an agent always needs (layout, manifests, CI files) in one bounded brief,
  so it does not spend steps and tokens rediscovering it.
- Keep tool output as plain text; JSON-escaping file bodies inflates them and hurts reading.
- Compact old observations in one block when history passes a budget, so the stable prefix
  of the conversation stays cacheable between compactions. The latest working notes
  (update_notes) are never compacted, and the bulky arguments of old edits are shrunk too.
"""

import json
import re

from kido.tools.project import build_configuration, directory_tree, project_dependencies

CHARS_PER_TOKEN = 4
ELIDED_PREFIX = "Tool observation elided to save context"


def estimate_tokens(text):
    return max(1, len(text) // CHARS_PER_TOKEN)


# The history budget for a model with a known context window: this share of the window, so the system prompt,
# the brief, the reply and the model's reasoning still fit beside it. It is capped because every step resends
# the history: the cap keeps a 100-step run's cost and token budget in proportion even on a 1M-token model.
HISTORY_SHARE = 0.5
HISTORY_MIN_CHARS = 8000
# About 30k tokens. Most of a run's cost is the history resent on each step (cached, but still billed), and a
# larger cap was almost never reached, so history only grew; elided observations can be recalled.
HISTORY_MAX_CHARS = 120000


def history_budget(context_tokens, fallback):
    """History characters for a context window of ``context_tokens``; ``fallback`` when it is unknown."""
    try:
        tokens = int(context_tokens or 0)
    except (TypeError, ValueError):
        tokens = 0
    if tokens <= 0:
        return fallback
    return int(min(HISTORY_MAX_CHARS, max(HISTORY_MIN_CHARS, tokens * CHARS_PER_TOKEN * HISTORY_SHARE)))


NOTES_TOOL = "update_notes"
# Tools whose arguments carry file content. Once the edit is old, the file itself holds the result.
SHRINK_TOOLS = {"create_file", "edit_file", "apply_patch", "propose_pipeline_change", "replace_symbol"}
SHRINK_MIN_CHARS = 400


def messages_chars(messages):
    """Characters of history that compaction can reduce: message text and tool-call arguments.

    The model's replayed reasoning is left out on purpose. It cannot be trimmed (DeepSeek rejects a tool
    loop without it), so counting it would only keep eliding observations without shrinking it; the run's
    token budget still bounds what it costs."""
    total = 0
    for message in messages:
        blocks = message.get("provider_blocks")
        if isinstance(blocks, list):  # Claude's content blocks are what is sent, in place of content and calls
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "text":
                    total += len(block.get("text") or "")
                elif isinstance(block, dict) and block.get("type") == "tool_use":
                    total += len(json.dumps(block.get("input"), default=str))
            continue
        total += len(message.get("content") or "")
        for call in message.get("tool_calls") or []:
            total += len((call.get("function") or {}).get("arguments") or "")
    return total


# ------------------------------------------------------------------ replayed reasoning

# Reasoning of replies before the latest user message, gathered before it is set aside in one batch.
REASONING_TRIM_CHARS = 30000
TRIMMED_KEY = "trimmed_blocks"


def _reasoning_chars(blocks):
    return sum(len(str(value or "")) for value in blocks.values()) if isinstance(blocks, dict) else 0


def trim_reasoning(messages, threshold=REASONING_TRIM_CHARS):
    """Stop sending the reasoning of replies from earlier turns; returns the characters set aside.

    An OpenAI-compatible model's reasoning goes back with each reply (``provider_blocks``, a dict), and without
    this the whole run's reasoning is resent on every step. Reasoning models need it back only within the
    current turn, the replies after the latest user message (DeepSeek rejects a tool loop without it), so the
    replies before that message can go without it. Rewriting an earlier message ends the prompt cache there, so
    nothing moves until those replies carry ``threshold`` characters of reasoning, and then all of them move at
    once. The reasoning is kept under ``TRIMMED_KEY``: a provider that refuses the trimmed history sends it again.
    Claude's content blocks (a list) are left alone; that API drops earlier turns' thinking itself."""
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    earlier = [i for i in range(last_user) if messages[i].get("role") == "assistant"
               and isinstance(messages[i].get("provider_blocks"), dict)]
    total = sum(_reasoning_chars(messages[i]["provider_blocks"]) for i in earlier)
    if total < threshold:
        return 0
    for i in earlier:
        message = dict(messages[i])
        message[TRIMMED_KEY] = message.pop("provider_blocks")
        messages[i] = message
    return total


# ------------------------------------------------------------------ tool catalog

def render_tool_catalog(schemas):
    lines = []
    for schema in schemas:
        function = schema["function"]
        params = function.get("parameters", {})
        required = set(params.get("required", []))
        args = ", ".join(f"{name}{'' if name in required else '?'}: {spec.get('type', 'any')}"
                         for name, spec in params.get("properties", {}).items())
        lines.append(f"- {function['name']}({args}): {function['description']}")
    return "\n".join(lines)


# --------------------------------------------------------------- observations

LONG_TEXT = 240


def format_observation(result, limit):
    """Render a registry result compactly: small fields as JSON, long text bodies raw."""
    payload = result.get("result") if result.get("success") else None
    header = {"success": result["success"]}
    if "error" in result:
        header["error"] = result["error"]
    bodies = []
    if isinstance(payload, dict):
        small = {}
        for key, value in payload.items():
            if isinstance(value, str) and (len(value) > LONG_TEXT or "\n" in value):
                bodies.append((key, value))
            else:
                small[key] = value
        if small:
            header["result"] = small
    elif isinstance(payload, list) and payload and all(isinstance(item, str) for item in payload):
        bodies.append(("items", "\n".join(payload)))
    elif payload is not None:
        header["result"] = payload
    if result.get("note"):
        header["note"] = result["note"]
    text = json.dumps(header, ensure_ascii=False, separators=(",", ":"), default=str)
    for key, value in bodies:
        text += f"\n--- {key} ---\n{value}"
    if len(text) > limit:
        cut = len(text) - limit
        text = text[:limit] + f"\n… [truncated {cut} chars; narrow the request, e.g. read_file start/end or a filter]"
    return text


# ------------------------------------------------------------ history compaction

# After compacting, history is at most this share of its budget, so the next compaction is many steps away.
COMPACT_TO = 0.6


def compact_history(messages, observation_index, budget, keep_recent=3, target=COMPACT_TO, store=None):
    """Elide older tool observations, oldest first, once the conversation exceeds ``budget`` chars.

    Rewriting an earlier message ends the provider's prompt cache at that message (and Claude's thinking
    blocks after it are dropped), so compaction runs rarely and in one batch: once over budget, it elides
    observations oldest first until history is down to ``target`` of the budget. Superseded notes go first;
    the latest notes and the ``keep_recent`` newest observations always stay. Edit calls older than an
    elided observation lose their file content in the same pass (the file itself holds the result).

    ``observation_index`` maps message positions to ``(tool, signature, summary)``. Returns the signatures
    whose output was dropped, so the caller can allow those tool calls again. With ``store`` (a dict), each
    elided observation is kept there under its message position, and the note names that id, so the model can
    bring it back with recall_observation instead of running the tool again.
    """
    total = messages_chars(messages)
    if total <= budget:
        return []
    goal = budget * target
    positions = sorted(observation_index)
    kept = set(positions[-keep_recent:]) if keep_recent else set()
    notes = [p for p in positions if observation_index[p][0] == NOTES_TOOL]
    pinned = notes[-1] if notes else None
    superseded = [p for p in notes if p != pinned]
    others = [p for p in positions if p not in kept and p != pinned and p not in superseded]
    dropped = []
    shrunk_to = 0

    def size(message):
        return messages_chars([message])

    for position in superseded + others:
        if position in others and total <= goal:
            break
        content = messages[position]["content"] or ""
        if content.startswith(ELIDED_PREFIX):
            continue
        tool, signature, summary = observation_index[position]
        if tool == NOTES_TOOL:
            text = f"{ELIDED_PREFIX}: earlier notes, replaced by a later update_notes call."
        elif store is not None:
            store[position] = content
            text = (f"{ELIDED_PREFIX}: {summary} ({len(content)} chars). recall_observation(id={position}) shows it "
                    "as it was; calling the tool again gives a fresh result.")
        else:
            text = f"{ELIDED_PREFIX}: {summary} ({len(content)} chars). Call the tool again if you still need it."
        before = size(messages[position])
        messages[position] = {**messages[position], "content": text}
        total -= before - size(messages[position])
        dropped.append(signature)
        if tool != NOTES_TOOL:
            # The call that produced this observation, and every one before it, is now old.
            for index in range(shrunk_to, position):
                before = size(messages[index])
                messages[index] = shrink_arguments(messages[index])
                total -= before - size(messages[index])
            shrunk_to = max(shrunk_to, position)
    return dropped


def _elided_arguments(arguments, size):
    path = arguments.get("path") if isinstance(arguments, dict) else None
    return {**({"path": path} if path else {}),
            "elided": f"arguments elided to save context ({size} chars); the file now holds the result"}


def shrink_arguments(message):
    """The message with the file content in old edit calls replaced by a note; unchanged if there is none."""
    if message.get("role") != "assistant":
        return message
    changed = False
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments") or ""
        if function.get("name") in SHRINK_TOOLS and len(arguments) > SHRINK_MIN_CHARS:
            try:
                parsed = json.loads(arguments)
            except ValueError:
                parsed = None
            call = {**call, "function": {**function, "arguments": json.dumps(_elided_arguments(parsed, len(arguments)))}}
            changed = True
        calls.append(call)
    blocks = message.get("provider_blocks")
    if isinstance(blocks, list):
        shrunk = []
        for block in blocks:
            if (isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in SHRINK_TOOLS
                    and len(json.dumps(block.get("input"), default=str)) > SHRINK_MIN_CHARS):
                size = len(json.dumps(block.get("input"), default=str))
                block = {**block, "input": _elided_arguments(block.get("input"), size)}
                changed = True
            shrunk.append(block)
        blocks = shrunk
    content = message.get("content")
    if not message.get("tool_calls") and isinstance(content, str) and len(content) > SHRINK_MIN_CHARS:
        # The JSON protocol: the call is the reply text itself.
        try:
            action = json.loads(content)
        except ValueError:
            action = None
        if isinstance(action, dict) and action.get("action") == "tool" and action.get("tool") in SHRINK_TOOLS:
            content = json.dumps({"action": "tool", "tool": action["tool"],
                                  "arguments": _elided_arguments(action.get("arguments"), len(content))})
            changed = True
    if not changed:
        return message
    result = {**message, "content": content}
    if message.get("tool_calls"):
        result["tool_calls"] = calls
    if isinstance(blocks, list):
        result["provider_blocks"] = blocks
    return result


def summarize_call(tool, arguments, result):
    target = arguments.get("path") or arguments.get("query") or arguments.get("name") or arguments.get("pattern") or ""
    outcome = "ok" if result.get("success") else f"failed: {str(result.get('error', ''))[:80]}"
    summary = f"{tool}({str(target)[:80]}) {outcome}"
    payload = result.get("result")
    if isinstance(payload, list):
        facts = []
        for item in payload[:3]:
            if isinstance(item, dict):
                path = item.get("file") or item.get("path")
                if path:
                    facts.append(f"{path}:{item.get('line') or item.get('start') or '?'} "
                                 f"{item.get('name') or item.get('content') or ''}"[:150])
            elif isinstance(item, str):
                facts.append(item[:120])
        if facts:
            summary += " | " + " | ".join(facts)
    elif isinstance(payload, dict):
        for key in ("status", "error", "output", "path", "symbol", "lines"):
            if payload.get(key):
                summary += f" {key}={str(payload[key])[:160]}"
    return summary[:550]


# ------------------------------------------------------------- repository brief

def _relevant_terms(*texts):
    terms = set()
    for text in texts:
        for word in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{2,}", str(text or "")):
            for part in re.split(r"[:./_-]", word.lower()):
                if len(part) >= 4 and part not in {"java", "file", "with", "from", "that", "this", "test", "build",
                                                  "error", "fail", "failed", "version", "main", "true", "false"}:
                    terms.add(part)
    return terms


SOURCE_SUFFIXES = (".go", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".py", ".java", ".kt", ".scala", ".rb",
                   ".php", ".cs", ".rs", ".c", ".cc", ".cpp", ".h", ".hpp", ".swift", ".vue", ".svelte")
# Sink lines kept per file: enough to show the dangerous operations, few enough not to crowd out the rest.
SINK_LINES_PER_FILE = 3


def enclosing_symbol(index, path, line):
    """``name L<start>-<end>`` of the innermost function, method or class around ``path:line``, or ''."""
    try:
        rows = index.db.execute("SELECT name,kind,start,end,parent FROM symbols WHERE path=? AND start<=? "
                                "ORDER BY start DESC", (path, line)).fetchall()
    except Exception:
        return ""
    for name, kind, first, last, parent in rows:
        if last and last >= line or (not last or last == first) and kind != "class":
            label = f"{parent}.{name}" if parent and parent != name else name
            return f"{label} L{first}" + (f"-{last}" if last and last > first else "")
    return ""


def rank_locations(index, evidence, sink_patterns=(), limit=6):
    """Indexed code ranked by the reported problem: ``[(path, line, detail)]``, best first.

    Signals, combined per line: declarations whose names match words or identifiers in the text, lines in the
    files search ranks highest that contain those words, places that use the named declarations (the
    analyzer's references), and, for a vulnerability class (``sink_patterns``: ``[(title, regex)]``), lines in
    those files that perform the operation the class abuses. A line with several signals ranks higher."""
    words = set(re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", str(evidence or "").lower()))
    words -= set("the and with from this that which when test tests security vulnerability failing "
                 "affected allows attacker function method class version before after".split())
    if not words:
        return []
    # Combine evidence at a file/line, so a declaration and its text cannot occupy two slots.
    candidates = {}
    names = {word: 3 for word in re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", str(evidence))
             if word.lower() in words}
    contents = {}

    def lines(path):
        if path not in contents:
            row = index.db.execute("SELECT content FROM files WHERE path=?", (path,)).fetchone()
            contents[path] = (row[0] or "").splitlines() if row else []
        return contents[path]

    def add(path, line, kind, score, label, reason):
        signals = candidates.setdefault((path, line), {})
        if kind not in signals or score > signals[kind][0]:
            signals[kind] = (score, label, reason)

    declared = {}
    for path, name, line in index.db.execute("SELECT path,name,start FROM symbols ORDER BY path,start,name"):
        parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|[0-9]+", name)
        hits = words.intersection(part.lower() for part in parts)
        exact = name.lower() in words
        if exact or hits:
            score = 2 * len(hits) + 5 * exact
            add(path, line, "declaration", score, name, name if exact else ", ".join(sorted(hits)))
            names[name] = max(names.get(name, 0), score)
            declared[path] = max(declared.get(path, 0), score)

    terms = sorted(words - {"cve", "cwe", "repository", "finding"}, key=lambda w: (-len(w), w))[:16]
    searched = [hit["path"] for hit in index.search(" ".join(terms), limit=16)]
    # Files the text points at: search hits, then files that declare matching names, best first.
    files = list(dict.fromkeys(searched + sorted(declared, key=lambda p: -declared[p])))
    for path in files:
        if not path.lower().endswith(SOURCE_SUFFIXES):
            continue
        best, sinks = [], []
        for line, content in enumerate(lines(path), 1):
            hits = words.intersection(re.findall(r"[a-z_][a-z_0-9]*", content.lower()))
            if hits and path in searched:
                best.append((-len(hits), line, content.strip()[:100], ", ".join(sorted(hits)[:3])))
            for title, pattern in sink_patterns:
                if pattern.search(content) and not content.strip().startswith(("#", "//", "*", "/*", "import ")):
                    sinks.append((-len(hits), line, content.strip()[:100], title))
                    break
        for negative_count, line, content, reason in sorted(best)[:4]:
            add(path, line, "source", -3 * negative_count, content, reason)
        for negative_count, line, content, title in sorted(sinks)[:SINK_LINES_PER_FILE]:
            add(path, line, "sink", 4 - negative_count, content, f"{title} sink")

    usages = {}
    for name in sorted(names, key=lambda n: (-names[n], n))[:24]:
        for path, line in index.db.execute("SELECT DISTINCT path,line FROM refs WHERE name=? ORDER BY path,line LIMIT 12", (name,)):
            source = lines(path)
            if not 0 < line <= len(source) or "declaration" in candidates.get((path, line), {}):
                continue
            snippet = source[line - 1].strip()[:100]
            add(path, line, "reference", names[name], snippet, "uses " + name)
            usages.setdefault(name, f"{path}:{line}")

    ranked = []
    for (path, line), signals in candidates.items():
        score = max(item[0] for item in signals.values()) + 2 * (len(signals) - 1)
        if "declaration" in signals:
            _, label, reason = signals["declaration"]
            usage = usages.get(label)
            score += bool(usage)
            detail = f"{label} (matches {reason})" + (f"; used at {usage}" if usage else "")
        else:
            _, label, reason = signals.get("reference") or signals.get("source") or signals["sink"]
            reasons = [reason] + [signals[k][2] for k in ("source", "sink") if k in signals and signals[k][2] != reason]
            detail = f"{label} ({'; '.join(reasons)})"
        ranked.append((-score, path, line, detail))
    chosen = sorted(ranked)[:limit]
    result = []
    for _, path, line, detail in chosen:
        if " (matches " not in detail:
            around = enclosing_symbol(index, path, line)
            if around:
                detail += f" in {around}"
        result.append((path, line, detail))
    return result


def source_locations(index, evidence, sink_patterns=(), limit=6):
    """``rank_locations`` as ``path:line detail`` lines."""
    return [f"{path}:{line} {detail}" for path, line, detail in rank_locations(index, evidence, sink_patterns, limit)]


def file_outline(index, paths, budget=2400, per_file=24):
    """One line per file: its classes, functions and methods with line spans, within ``budget`` characters."""
    lines, used = [], 0
    for path in paths:
        try:
            rows = index.db.execute("SELECT name,kind,start,end,parent FROM symbols WHERE path=? ORDER BY start,name",
                                    (path,)).fetchall()
        except Exception:
            rows = []
        if not rows:
            continue
        items = []
        for name, kind, first, last, parent in rows[:per_file]:
            label = f"class {name}" if kind == "class" else (f"{parent}.{name}" if parent and parent != name else name)
            items.append(f"{label} L{first}" + (f"-{last}" if last and last > first else ""))
        entry = f"{path}: " + ", ".join(items) + (f", +{len(rows) - per_file} more" if len(rows) > per_file else "")
        if used + len(entry) > budget:
            if not lines:
                lines.append(entry[:budget] + "…")
            break
        lines.append(entry)
        used += len(entry) + 1
    return lines


TYPED_TASKS = {"security_fix", "bug_fix", "feature"}
SUSPECT_LIMIT = 8
OUTLINE_FILES = 6


def build_repo_brief(workspace, index, goal="", evidence="", budget=4000, task_type=None, narrow=None):
    """One bounded overview of layout, dependencies and CI, tuned to the task.

    For a typed task (``security_fix``, ``bug_fix``, ``feature``) it leads with ranked suspect locations and an
    outline of the files they are in, and asks the model to choose one before editing. ``narrow(ranked,
    outline)`` may return a model's reading of those suspects (see ``kido.agent.narrow``), added as leads."""
    sections = []
    try:
        languages = index.db.execute(
            "SELECT language, count(*) FROM files GROUP BY language ORDER BY count(*) DESC LIMIT 8").fetchall()
        if languages:
            sections.append("Languages: " + ", ".join(f"{name} {count}" for name, count in languages))
    except Exception:
        pass

    if evidence:
        from kido.agent.localize import evidence_locations
        try:
            known = [row[0] for row in index.db.execute("SELECT path FROM files")]
            located = evidence_locations(evidence, known, lambda path: workspace.resolve(path).read_text(
                encoding="utf-8", errors="replace"))
        except Exception:
            located = []
        if located:
            sections.append("Locations the evidence points at (stack frames resolved to this repository, failing "
                            "tests and the code they exercise). Read them first, and confirm the location before "
                            "editing:\n" + "\n".join(located))
    else:
        located = []
    typed = task_type in TYPED_TASKS
    if task_type == "security_fix":
        from kido.agent.advisory import index_lookup, render as render_advisory
        try:
            reading = render_advisory(f"{goal}\n{str(evidence or '')[:4000]}", index_lookup(index))
        except Exception:
            reading = ""
        if reading:
            sections.append(reading)
    repair = bool(evidence and re.search(r"CVE-|vulnerab", f"{goal} {evidence}", re.I))
    if typed:
        from kido.agent.playbooks import sinks
        patterns = sinks(goal, evidence) if task_type == "security_fix" else []
        ranked = rank_locations(index, evidence or goal, patterns, limit=SUSPECT_LIMIT)
        if ranked:
            basis = "names and words in the task, where those names are used"
            if patterns:
                basis += ", and code typical of " + " and ".join(title.lower() for title, _ in patterns)
            sections.append(f"Suspect locations, best first (ranked by {basis}). Read the top ones, then record in "
                            "update_notes which one you believe is the cause and why before editing:\n"
                            + "\n".join(f"{i}. {path}:{line} {detail}" for i, (path, line, detail) in enumerate(ranked, 1)))
        paths = [re.match(r"([^\s:]+)", item).group(1) for item in located]
        paths += [m.group(1) for item in located for m in [re.search(r"exercises (\S+)", item)] if m]
        paths += [path for path, _, _ in ranked]
        outline = file_outline(index, [p for p in dict.fromkeys(paths) if p.lower().endswith(SOURCE_SUFFIXES)][:OUTLINE_FILES])
        if outline:
            sections.append("Outline of those files (symbols with line spans; get_symbol_definition reads one):\n"
                            + "\n".join(outline))
        narrowed = []
        if narrow is not None and ranked:
            try:
                narrowed = narrow(ranked, outline) or []
            except Exception:
                narrowed = []
        if narrowed:
            sections.insert(len(sections) - (2 if outline else 1),
                            "A first reading of the suspects (one model call over their code, before any "
                            "investigation; leads to confirm by reading, not findings):\n" + "\n".join(narrowed))
    elif repair:
        locations = source_locations(index, evidence)
        if locations:
            sections.append("Candidate source locations:\n" + "\n".join(locations))

    tree = directory_tree(workspace, ".", depth=2, max_entries=60, per_directory=15)
    sections.append("Layout (depth 2):\n" + tree)

    build = build_configuration(workspace, limit=6)
    if build["build_tooling"]:
        sections.append("Build tooling: " + ", ".join(build["build_tooling"]))
    for item in build["files"]:
        if item["kind"] == "jenkinsfile":
            stages = "; ".join(f"{s['name']} L{s['line']}" + (f" [{s['steps'][0].split(' ', 1)[1][:70]}]" if s["steps"] else "")
                               for s in item.get("stages", [])[:10])
            sections.append(f"{item['path']}: {item['style']} pipeline, agent {item.get('agent', '?')}; stages: {stages}")
        elif item["kind"] == "dockerfile":
            stages = ", ".join(s["image"] + (f" as {s['name']}" if s.get("name") else "") for s in item["stages"])
            tail = [line for line in item["instructions"] if line.split(" ", 2)[1].upper() in {"EXPOSE", "CMD", "ENTRYPOINT", "USER"}]
            sections.append(f"{item['path']}: FROM {stages}; " + "; ".join(t.split(' ', 1)[1] for t in tail[:4]))
        elif item["kind"] == "github_workflow":
            sections.append(f"{item['path']}: jobs " + ", ".join(j["name"] for j in item["jobs"][:8]))
        else:
            sections.append(f"{item['path']}: {item['kind']}")

    terms = _relevant_terms(goal, evidence)
    deps = project_dependencies(workspace, limit=400)
    lines, any_relevant = [], False
    for manifest in deps["manifests"]:
        chosen = [d for d in manifest["dependencies"]
                  if terms & set(re.split(r"[:./_-]", (d.get("name") or "").lower()))]
        extra = {k: v for k, v in manifest.items() if k in {"parent", "java", "python"}}
        label = f"{manifest['manifest']} ({manifest['ecosystem']}, {len(manifest['dependencies'])} deps"
        label += "".join(f", {k} {v}" for k, v in extra.items()) + ")"
        lines.append(label)
        any_relevant = any_relevant or bool(chosen)
        for dep in (chosen or manifest["dependencies"][:8])[:12]:
            where = f" L{dep['line']}" if dep.get("line") else ""
            prop = f" via ${{{dep['version_property']}}} L{dep.get('property_line')}" if dep.get("version_property") else ""
            lines.append(f"  {dep['name']} {dep.get('version') or ''} [{dep.get('scope')}]{where}{prop}".rstrip())
    if lines:
        sections.append("Dependencies (task-relevant first; list_project_dependencies for more):\n" + "\n".join(lines))
        if terms and not any_relevant and re.search(r"dependency|package|upgrade|bump", f"{goal} {evidence}", re.I):
            sections.append("No task-relevant dependency is declared directly; it may be transitive. "
                            "Use explain_dependency to find what pulls it in.")
        sections.append("Before choosing a version, confirm it with lookup_vulnerability / lookup_package_versions "
                        "when those tools are available.")

    brief = "\n\n".join(sections)
    if len(brief) > budget:
        brief = brief[:budget] + "\n… [brief truncated]"
    return "Repository brief (generated from the files; verify before editing):\n" + brief
