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


NOTES_TOOL = "update_notes"
# Tools whose arguments carry file content. Once the edit is old, the file itself holds the result.
SHRINK_TOOLS = {"create_file", "edit_file", "apply_patch", "propose_pipeline_change"}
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


def compact_history(messages, observation_index, budget, keep_recent=3, target=COMPACT_TO):
    """Elide older tool observations, oldest first, once the conversation exceeds ``budget`` chars.

    Rewriting an earlier message ends the provider's prompt cache at that message (and Claude's thinking
    blocks after it are dropped), so compaction runs rarely and in one batch: once over budget, it elides
    observations oldest first until history is down to ``target`` of the budget. Superseded notes go first;
    the latest notes and the ``keep_recent`` newest observations always stay. Edit calls older than an
    elided observation lose their file content in the same pass (the file itself holds the result).

    ``observation_index`` maps message positions to ``(tool, signature, summary)``. Returns the signatures
    whose output was dropped, so the caller can allow those tool calls again.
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
        text = (f"{ELIDED_PREFIX}: earlier notes, replaced by a later update_notes call." if tool == NOTES_TOOL else
                f"{ELIDED_PREFIX}: {summary} ({len(content)} chars). Call the tool again if you still need it.")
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


def source_locations(index, evidence):
    """Rank indexed declarations by the identifiers and words in the reported problem."""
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

    for path, name, line in index.db.execute("SELECT path,name,start FROM symbols ORDER BY path,start,name"):
        parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|[0-9]+", name)
        hits = words.intersection(part.lower() for part in parts)
        exact = name.lower() in words
        if exact or hits:
            score = 2 * len(hits) + 5 * exact
            add(path, line, "declaration", score, name, name if exact else ", ".join(sorted(hits)))
            names[name] = max(names.get(name, 0), score)

    terms = sorted(words - {"cve", "cwe", "repository", "finding"}, key=lambda w: (-len(w), w))[:16]
    for hit in index.search(" ".join(terms), limit=16):
        path = hit["path"]
        if path.lower().endswith((".go", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs", ".py", ".java")):
            best = []
            for line, content in enumerate(lines(path), 1):
                hits = words.intersection(re.findall(r"[a-z_][a-z_0-9]*", content.lower()))
                if hits:
                    best.append((-len(hits), line, content.strip()[:100], ", ".join(sorted(hits)[:3])))
            for negative_count, line, content, reason in sorted(best)[:4]:
                add(path, line, "source", -3 * negative_count, content, reason)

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
            _, label, reason = signals.get("reference") or signals["source"]
            detail = f"{label} ({reason})"
        ranked.append((-score, path, line, detail))
    return [f"{path}:{line} {detail}" for _, path, line, detail in sorted(ranked)[:6]]


def build_repo_brief(workspace, index, goal="", evidence="", budget=4000):
    """One bounded overview of layout, dependencies and CI, tuned to the task."""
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
    repair = bool(evidence and re.search(r"CVE-|vulnerab", f"{goal} {evidence}", re.I))
    if repair:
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
