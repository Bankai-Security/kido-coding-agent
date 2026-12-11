"""Token-efficient context: tool catalog, repository brief, observations, history compaction.

Principles:
- Say things once. Tools are listed as one line each, not pretty-printed JSON schemas.
- Front-load what an agent always needs (layout, manifests, CI files) in one bounded brief,
  so it does not spend steps and tokens rediscovering it.
- Keep tool output as plain text; JSON-escaping file bodies inflates them and hurts reading.
- Compact old observations in one block when history passes a budget, so the stable prefix
  of the conversation stays cacheable between compactions.
"""

import json
import re

from kido.tools.project import build_configuration, directory_tree, project_dependencies

CHARS_PER_TOKEN = 4
ELIDED_PREFIX = "Tool observation elided to save context"


def estimate_tokens(text):
    return max(1, len(text) // CHARS_PER_TOKEN)


def messages_chars(messages):
    return sum(len(m.get("content") or "") for m in messages)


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
    text = json.dumps(header, ensure_ascii=False, separators=(",", ":"), default=str)
    for key, value in bodies:
        text += f"\n--- {key} ---\n{value}"
    if len(text) > limit:
        cut = len(text) - limit
        text = text[:limit] + f"\n… [truncated {cut} chars; narrow the request, e.g. read_file start/end or a filter]"
    return text


# ------------------------------------------------------------ history compaction

def compact_history(messages, observation_index, budget, keep_recent=3):
    """Elide older tool observations once the conversation exceeds ``budget`` chars.

    ``observation_index`` maps message positions to ``(tool, signature, summary)``.
    Returns the signatures whose output was dropped, so the caller can allow
    those tool calls again.
    """
    if messages_chars(messages) <= budget:
        return []
    positions = sorted(observation_index)
    dropped = []
    for position in positions[:-keep_recent] if keep_recent else positions:
        content = messages[position]["content"] or ""
        if content.startswith(ELIDED_PREFIX):
            continue
        tool, signature, summary = observation_index[position]
        messages[position] = {**messages[position], "content": (
            f"{ELIDED_PREFIX}: {summary} ({len(content)} chars). Call the tool again if you still need it.")}
        dropped.append(signature)
    return dropped


def summarize_call(tool, arguments, result):
    target = arguments.get("path") or arguments.get("query") or arguments.get("name") or arguments.get("pattern") or ""
    outcome = "ok" if result.get("success") else f"failed: {str(result.get('error', ''))[:80]}"
    return f"{tool}({str(target)[:80]}) {outcome}"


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
        if terms and not any_relevant and re.search(r"CVE-|GHSA-|vulnerab|upgrade|bump", f"{goal} {evidence}", re.I):
            sections.append("No task-relevant dependency is declared directly; it may be transitive. "
                            "Use explain_dependency to find what pulls it in.")
        sections.append("Before choosing a version, confirm it with lookup_vulnerability / lookup_package_versions "
                        "when those tools are available.")

    brief = "\n\n".join(sections)
    if len(brief) > budget:
        brief = brief[:budget] + "\n… [brief truncated]"
    return "Repository brief (generated from the files; verify before editing):\n" + brief
