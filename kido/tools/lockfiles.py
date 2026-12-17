"""Dependency graphs from lockfiles and tool output for many ecosystems.

Every ``explain_*`` function returns ``{"paths": [[label, ...]], "resolved_versions": [...],
"declared_directly": bool}`` where a label is ``name@version``. Flat lockfiles (no graph)
return ``"paths": []`` plus ``resolved_versions`` and a ``direct`` flag when the file records it.
"""

import json
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from collections import deque

MAX_PATHS = 5


def shortest_paths(roots, edges, matches, limit=MAX_PATHS):
    paths, queue, seen = [], deque((root, [root]) for root in roots), set()
    while queue and len(paths) < limit:
        node, path = queue.popleft()
        if matches(node):
            paths.append(path)
            continue
        if node in seen or len(path) > 12:
            continue
        seen.add(node)
        for child in edges.get(node, ()):
            if child not in path:
                queue.append((child, path + [child]))
    return paths


def _graph_result(nodes, edges, roots, package, direct_names, normalize=lambda n: n):
    """``nodes``: key -> (name, version)."""
    target = normalize(package)
    paths = shortest_paths(roots, edges, lambda key: key in nodes and normalize(nodes[key][0]) == target)
    label = lambda key: f"{nodes[key][0]}@{nodes[key][1]}" if key in nodes else key
    versions = sorted({v for n, v in nodes.values() if normalize(n) == target and v})
    return {"paths": [[label(k) for k in p] for p in paths], "resolved_versions": versions,
            "declared_directly": target in {normalize(n) for n in direct_names}}


# ----------------------------------------------------------------------- Cargo

def explain_cargo_lock(text, package):
    data = tomllib.loads(text)
    packages = data.get("package", [])
    nodes, by_name = {}, {}
    for entry in packages:
        key = f"{entry['name']}@{entry['version']}"
        nodes[key] = (entry["name"], entry["version"])
        by_name.setdefault(entry["name"], []).append(key)
    edges = {}
    for entry in packages:
        children = []
        for dep in entry.get("dependencies", []):
            parts = dep.split(" ")
            candidates = by_name.get(parts[0], [])
            if len(parts) > 1:
                candidates = [c for c in candidates if nodes[c][1] == parts[1]] or candidates
            children.extend(candidates[:1])
        edges[f"{entry['name']}@{entry['version']}"] = children
    members = [f"{e['name']}@{e['version']}" for e in packages if not e.get("source")]
    roots = [child for member in members for child in edges.get(member, [])]
    direct = {nodes[k][0] for k in roots}
    return _graph_result(nodes, edges, roots, package, direct)


# ---------------------------------------------------------------------- Bundler

def explain_gemfile_lock(text, package):
    nodes, edges, direct, current, section = {}, {}, set(), None, None
    for line in text.splitlines():
        if line and not line.startswith(" "):
            section = line.strip()
            continue
        if section == "DEPENDENCIES":
            match = re.match(r"^  ([^\s!(]+)", line)
            if match:
                direct.add(match.group(1))
            continue
        spec = re.match(r"^    ([^\s(]+) \(([^)]+)\)$", line)
        if spec:
            # Platform gems carry a suffix: nokogiri (1.15.4-x86_64-linux).
            name = spec.group(1)
            version = re.sub(r"-(x86|x64|arm|aarch|java|universal|mingw|mswin|darwin|linux)\S*$", "", spec.group(2))
            current = name
            nodes[name] = (name, version)
            edges.setdefault(name, [])
            continue
        dep = re.match(r"^      ([^\s(]+)", line)
        if dep and current:
            edges[current].append(dep.group(1))
    roots = sorted(direct & set(nodes))
    return _graph_result(nodes, edges, roots, package, direct)


# --------------------------------------------------------------------- Composer

def explain_composer_lock(text, package, root_requires):
    data = json.loads(text)
    nodes, edges = {}, {}
    for entry in data.get("packages", []) + data.get("packages-dev", []):
        name = entry["name"].lower()
        nodes[name] = (entry["name"], entry.get("version", "").lstrip("v"))
        edges[name] = [dep.lower() for dep in (entry.get("require") or {}) if "/" in dep]
    roots = [n.lower() for n in root_requires if n.lower() in nodes]
    return _graph_result(nodes, edges, roots, package, root_requires, normalize=str.lower)


# ------------------------------------------------------------------------ NuGet

def explain_nuget_lock(text, package):
    data = json.loads(text)
    nodes, edges, direct = {}, {}, set()
    for framework in (data.get("dependencies") or {}).values():
        for name, info in framework.items():
            key = name.lower()
            nodes[key] = (name, info.get("resolved"))
            edges.setdefault(key, [])
            edges[key] = sorted(set(edges[key]) | {d.lower() for d in (info.get("dependencies") or {})})
            if info.get("type") in {"Direct", "Project"}:
                direct.add(name)
    roots = sorted(d.lower() for d in direct)
    return _graph_result(nodes, edges, roots, package, direct, normalize=str.lower)


# --------------------------------------------------------------------------- uv

def explain_uv_lock(text, package):
    data = tomllib.loads(text)
    norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
    nodes, edges, roots = {}, {}, []
    for entry in data.get("package", []):
        key = norm(entry["name"])
        nodes[key] = (entry["name"], entry.get("version"))
        deps = [norm(d["name"]) for d in entry.get("dependencies", [])]
        for group in list((entry.get("optional-dependencies") or {}).values()) + list((entry.get("dev-dependencies") or {}).values()):
            deps += [norm(d["name"]) for d in group]
        edges[key] = deps
        source = entry.get("source") or {}
        if source.get("virtual") == "." or source.get("editable") == ".":
            roots.extend(deps)
    direct = {nodes[r][0] for r in roots if r in nodes}
    return _graph_result(nodes, edges, roots, package, direct, normalize=norm)


# ------------------------------------------------------------------------- pnpm

def _yaml_mapping(text):
    """Nested dicts from the simple YAML pnpm writes (block mappings and scalars; lists ignored)."""
    root, stack = {}, [(-1, None)]
    stack[0] = (-1, root)
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith(("#", "- ")):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        match = re.match(r"^\s*('(?:[^']|'')*'|\"[^\"]*\"|[^:]+?):(?:\s+(.*))?$", raw)
        if not match:
            continue
        key = match.group(1).strip("'\"")
        value = (match.group(2) or "").strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if not isinstance(parent, dict):
            continue
        if value and not value.startswith(("{", "[")):
            parent[key] = value.strip("'\"")
        elif value:
            parent[key] = value
        else:
            parent[key] = {}
            stack.append((indent, parent[key]))
    return root


def _peerless(version):
    return re.sub(r"\(.*$", "", version)


def _pnpm_key(key):
    key = key.lstrip("/")
    key = re.sub(r"\(.*$", "", key)          # peer suffix: 1.0.0(react@18.0.0)
    at = key.rfind("@")
    return (key[:at], key[at + 1:]) if at > 0 else (key, "")


def explain_pnpm_lock(text, package):
    data = _yaml_mapping(text)
    nodes, edges = {}, {}
    for section in ("packages", "snapshots"):
        for raw_key, info in (data.get(section) or {}).items():
            name, version = _pnpm_key(raw_key)
            key = f"{name}@{version}"
            nodes[key] = (name, version)
            deps = edges.setdefault(key, [])
            if isinstance(info, dict):
                for group in ("dependencies", "optionalDependencies"):
                    for dep, dep_version in (info.get(group) or {}).items():
                        if isinstance(dep_version, str):
                            target = f"{dep}@{_peerless(dep_version)}"
                            if target not in deps:
                                deps.append(target)
    importers = data.get("importers") or {".": data}
    roots, direct = [], set()
    for importer in importers.values():
        if not isinstance(importer, dict):
            continue
        for group in ("dependencies", "devDependencies", "optionalDependencies"):
            for name, spec in (importer.get(group) or {}).items():
                version = spec.get("version") if isinstance(spec, dict) else spec
                if isinstance(version, str) and not version.startswith("link:"):
                    roots.append(f"{name}@{_peerless(version)}")
                    direct.add(name)
    return _graph_result(nodes, edges, roots, package, direct)


# ----------------------------------------------------------- Gradle tree output

GRADLE_LINE = re.compile(r"^([| +\\-]*?)[+\\]--- ([\w.\-]+):([\w.\-]+)(?::([^\s]+))?(?: -> ([\w.\-]+))?(?: \((\*|c|n)\))?\s*$")


def looks_like_gradle_tree(text):
    return bool(re.search(r"^[+\\]--- [\w.\-]+:[\w.\-]+", text or "", re.M))


def explain_gradle_tree(text, artifact):
    stack, paths, versions, seen = [], [], set(), set()
    for line in text.splitlines():
        match = GRADLE_LINE.match(line.rstrip())
        if not match:
            if line.strip() and not line.startswith(("|", "+", "\\", " ")):
                stack = []  # a new configuration block
            continue
        depth = len(match.group(1)) // 5
        if match.group(6) in {"c", "n"}:
            continue  # (c) is a constraint, (n) was not resolved: neither brings the module in
        version = match.group(5) or match.group(4) or "?"
        coordinate = f"{match.group(2)}:{match.group(3)}"
        del stack[depth:]
        stack.append(f"{coordinate}@{version}")
        if artifact in (coordinate, match.group(3)):
            versions.add(version)
            key = tuple(stack)
            if key not in seen and len(paths) < MAX_PATHS:
                seen.add(key)
                paths.append(list(stack))
    return {"paths": paths, "resolved_versions": sorted(versions), "declared_directly": any(len(p) == 1 for p in paths)}


# ----------------------------------------------------------------- go mod graph

def looks_like_go_graph(text):
    return bool(re.search(r"^\S+ \S+@v\d", text or "", re.M))


def explain_go_graph(text, module):
    nodes, edges, root = {}, {}, None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2 or "@" not in parts[1]:
            continue
        for part in parts:
            name, _, version = part.partition("@")
            nodes[part] = (name, version)
        if "@" not in parts[0]:
            root = root or parts[0]
        edges.setdefault(parts[0], []).append(parts[1])
    roots = edges.get(root, []) if root else []
    direct = {nodes[r][0] for r in roots}
    return _graph_result(nodes, edges, roots, module, direct)


# --------------------------------------------------------------- flat lockfiles

def flat_go_mod(text, module):
    versions, direct = [], None
    for line in text.splitlines():
        match = re.match(r"^\s*(?:require\s+)?(\S+)\s+(v\S+)(\s*//\s*indirect)?", line)
        if match and match.group(1) == module:
            versions.append(match.group(2))
            direct = not match.group(3)
    return {"paths": [], "resolved_versions": versions, "declared_directly": bool(direct),
            **({"direct": direct} if direct is not None else {})}


def flat_pipfile_lock(text, package):
    data = json.loads(text)
    norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
    for section in ("default", "develop"):
        for name, info in (data.get(section) or {}).items():
            if norm(name) == norm(package):
                return {"paths": [], "resolved_versions": [(info.get("version") or "").lstrip("=")], "section": section,
                        "declared_directly": False}
    return {"paths": [], "resolved_versions": [], "declared_directly": False}


def flat_pubspec_lock(text, package):
    data = _yaml_mapping(text).get("packages") or {}
    info = data.get(package)
    if not isinstance(info, dict):
        return {"paths": [], "resolved_versions": [], "declared_directly": False}
    kind = info.get("dependency", "")
    return {"paths": [], "resolved_versions": [info.get("version", "")], "direct": "direct" in kind,
            "declared_directly": "direct" in kind, "dependency": kind}


def flat_package_resolved(text, package):
    data = json.loads(text)
    pins = data.get("pins") or (data.get("object") or {}).get("pins") or []
    for pin in pins:
        names = {str(pin.get(k, "")).lower() for k in ("identity", "package", "location", "repositoryURL")}
        if package.lower() in names or any(n.removesuffix(".git").endswith("/" + package.lower()) for n in names):
            return {"paths": [], "resolved_versions": [(pin.get("state") or {}).get("version") or ""],
                    "declared_directly": False}
    return {"paths": [], "resolved_versions": [], "declared_directly": False}


def flat_gradle_lockfile(text, artifact):
    versions = []
    for line in text.splitlines():
        match = re.match(r"^([\w.\-]+):([\w.\-]+):([\w.\-]+)=", line)
        if match and artifact in (f"{match.group(1)}:{match.group(2)}", match.group(2)):
            versions.append(match.group(3))
    return {"paths": [], "resolved_versions": sorted(set(versions)), "declared_directly": False}


def flat_mix_lock(text, package):
    match = re.search(rf'"{re.escape(package)}":\s*\{{:hex,\s*:\w+,\s*"([^"]+)"', text)
    return {"paths": [], "resolved_versions": [match.group(1)] if match else [], "declared_directly": False}


# --------------------------------------------------------------------- advice

ADVICE = {
    "npm": "Upgrade the direct dependency that pulls it in, or pin it with package.json \"overrides\": "
           "{\"<name>\": \"<fixed version>\"} (npm 8.3+). package-lock.json must then be regenerated (npm install).",
    "yarn": "Upgrade the direct dependency, or pin it with package.json \"resolutions\": {\"<name>\": \"<fixed version>\"}; "
            "regenerate yarn.lock.",
    "pnpm": "Upgrade the direct dependency, or pin it with package.json \"pnpm\": {\"overrides\": {\"<name>\": "
            "\"<fixed version>\"}} (pnpm 10 also reads overrides from pnpm-workspace.yaml); regenerate pnpm-lock.yaml.",
    "poetry": "Add a direct constraint in pyproject.toml (for example <name> = \">=<fixed version>\") and relock.",
    "uv": "Add a constraint ([tool.uv] constraint-dependencies = [\"<name>>=<fixed>\"]) or a direct dependency in "
          "pyproject.toml, then relock (uv lock --upgrade-package <name>).",
    "pipenv": "Pin it in Pipfile [packages] (<name> = \">=<fixed>\") and relock (pipenv lock).",
    "maven": "Pin it in <dependencyManagement> with the fixed version (this controls transitive versions), or upgrade "
             "the direct dependency that brings it in. Use <exclusions> plus a direct dependency only as a last resort.",
    "gradle": "Add a dependency constraint (dependencies { constraints { implementation(\"<group>:<name>:<fixed>\") } }), "
              "raise the version in gradle/libs.versions.toml, or upgrade the BOM/platform that manages it. Regenerate "
              "gradle.lockfile if the build uses dependency locking.",
    "cargo": "Raise the requirement of the direct dependency in Cargo.toml so the fixed version is selected, or add the "
             "crate directly with a minimum version. Cargo.lock must then be regenerated (cargo update -p <name> "
             "--precise <fixed>).",
    "bundler": "Add or tighten a constraint in the Gemfile (gem \"<name>\", \">= <fixed>\"), or upgrade the gem that "
               "depends on it. Gemfile.lock must then be regenerated (bundle update <name> --conservative).",
    "composer": "Require it explicitly in composer.json at the fixed version, or upgrade the parent package. "
                "composer.lock carries a content hash and must be regenerated (composer update <name>).",
    "nuget": "Add a direct PackageReference at the fixed version (with central package management, a PackageVersion "
             "plus CentralPackageTransitivePinningEnabled). Regenerate packages.lock.json (dotnet restore "
             "--force-evaluate) if the project uses one.",
    "go": "Add or raise a require line for the module at the fixed version in go.mod (it is marked // indirect). "
          "go.sum must then be updated (go mod tidy).",
    "pub": "Raise the constraint on the direct dependency in pubspec.yaml; use dependency_overrides only as a last "
           "resort. Regenerate pubspec.lock (dart pub upgrade <name>).",
    "swift": "Raise the minimum version of the direct package in Package.swift; Package.resolved must be regenerated.",
    "hex": "Upgrade the parent dependency in mix.exs, or add {:<name>, \"~> <fixed>\", override: true} as a last resort; "
           "regenerate mix.lock (mix deps.update <name>).",
}

LOCKFILE_NOTE = ("Kido cannot run package managers. When a lockfile must be regenerated, say so in the summary so CI "
                 "or a maintainer runs the command; a manifest that no longer matches its lockfile fails frozen installs "
                 "(npm ci, --frozen-lockfile, --locked).")
