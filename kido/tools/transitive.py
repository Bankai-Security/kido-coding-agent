"""Explain how a (possibly transitive) dependency enters the project and how to override it."""

import json
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
import xml.etree.ElementTree as ElementTree
from collections import deque

from kido.tools.base import BaseTool
from kido.tools.lockfiles import (ADVICE as LOCK_ADVICE, LOCKFILE_NOTE, explain_cargo_lock, explain_composer_lock,
                                  explain_gemfile_lock, explain_go_graph, explain_gradle_tree, explain_nuget_lock,
                                  explain_pnpm_lock, explain_uv_lock, flat_go_mod, flat_gradle_lockfile, flat_mix_lock,
                                  flat_package_resolved, flat_pipfile_lock, flat_pubspec_lock, looks_like_go_graph,
                                  looks_like_gradle_tree)
from kido.tools.project import find_manifests, parse_maven
from kido.tools.search import walk_files

MAX_PATHS = 5
MAX_POMS = 60
MAX_DEPTH = 3

ADVICE = LOCK_ADVICE


def _shortest_paths(roots, edges, matches, limit=MAX_PATHS):
    """BFS from the root's direct dependencies to every node satisfying ``matches``."""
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


# ------------------------------------------------------------------------- npm

def _npm_name(key):
    parts = key.split("node_modules/")
    return parts[-1].rstrip("/") if len(parts) > 1 else ""


def explain_npm_lock(text, package):
    data = json.loads(text)
    nodes = {}
    if "packages" in data:
        for key, info in data["packages"].items():
            nodes[key] = {"name": info.get("name") or _npm_name(key) or "(root)", "version": info.get("version"),
                          "deps": {**(info.get("dependencies") or {}), **(info.get("optionalDependencies") or {}),
                                   **({} if key else info.get("devDependencies") or {})},
                          "dev": info.get("dev", False)}
    else:  # lockfile v1: nested "dependencies" with "requires"
        def walk(tree, prefix):
            for name, info in (tree or {}).items():
                key = f"{prefix}node_modules/{name}"
                nodes[key] = {"name": name, "version": info.get("version"), "deps": info.get("requires") or {},
                              "dev": info.get("dev", False)}
                walk(info.get("dependencies"), key + "/")
        nodes[""] = {"name": "(root)", "version": data.get("version"), "deps": {}, "dev": False}
        walk(data.get("dependencies"), "")
        nodes[""]["deps"] = {n["name"]: "*" for k, n in nodes.items() if k.count("node_modules/") == 1}

    def resolve(from_key, name):
        base = from_key
        while True:
            candidate = f"{base}/node_modules/{name}" if base else f"node_modules/{name}"
            if candidate in nodes:
                return candidate
            if not base:
                return None
            cut = base.rfind("/node_modules/")
            base = base[:cut] if cut != -1 else ""

    edges = {key: [c for c in (resolve(key, dep) for dep in node["deps"]) if c] for key, node in nodes.items()}
    roots = edges.get("", [])
    paths = _shortest_paths(roots, edges, lambda key: nodes[key]["name"] == package)
    versions = sorted({n["version"] for n in nodes.values() if n["name"] == package and n["version"]})
    direct = package in nodes.get("", {}).get("deps", {})
    return {"paths": [[f"{nodes[k]['name']}@{nodes[k]['version']}" for k in p] for p in paths],
            "resolved_versions": versions, "declared_directly": direct,
            "dev_only": bool(paths) and all(nodes[p[-1]]["dev"] for p in paths)}


def explain_yarn_lock(text, package, root_deps):
    entries, current = {}, None
    for line in text.splitlines():
        if line and not line.startswith((" ", "#")) and line.rstrip().endswith(":"):
            specs = [s.strip().strip('"') for s in line.rstrip(":").split(",")]
            current = {"specs": specs, "version": None, "deps": []}
            for spec in specs:
                entries[spec] = current
        elif current is not None:
            match = re.match(r'^\s{2}version "?([^"\s]+)"?', line)
            if match:
                current["version"] = match.group(1)
            dep = re.match(r'^\s{4}"?([^"\s]+)"?\s+"?([^"]+?)"?\s*$', line)
            if dep:
                current["deps"].append(f"{dep.group(1)}@{dep.group(2)}")

    def name_of(spec):
        return spec.rsplit("@", 1)[0] if spec.count("@") > (1 if spec.startswith("@") else 0) else spec

    edges = {spec: entry["deps"] for spec, entry in entries.items()}
    roots = [f"{n}@{v}" for n, v in root_deps.items() if f"{n}@{v}" in entries]
    paths = _shortest_paths(roots, edges, lambda spec: name_of(spec) == package)
    label = lambda spec: f"{name_of(spec)}@{entries[spec]['version']}" if spec in entries else spec
    versions = sorted({e["version"] for s, e in entries.items() if name_of(s) == package and e["version"]})
    return {"paths": [[label(s) for s in p] for p in paths], "resolved_versions": versions,
            "declared_directly": package in root_deps}


# ---------------------------------------------------------------------- poetry

def explain_poetry_lock(text, package, root_deps):
    data = tomllib.loads(text)
    norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
    packages = {norm(p["name"]): p for p in data.get("package", [])}
    edges = {name: [norm(d) for d in (info.get("dependencies") or {})] for name, info in packages.items()}
    roots = [norm(n) for n in root_deps if norm(n) in packages]
    target = norm(package)
    paths = _shortest_paths(roots, edges, lambda name: name == target)
    label = lambda name: f"{packages[name]['name']}@{packages[name]['version']}" if name in packages else name
    return {"paths": [[label(n) for n in p] for p in paths],
            "resolved_versions": [packages[target]["version"]] if target in packages else [],
            "declared_directly": target in {norm(n) for n in root_deps}}


# ----------------------------------------------------------------------- maven

TREE_LINE = re.compile(r"^(?:\[INFO\]\s)?([| +\\-]*)([\w.\-]+(?::[\w.\-]+){3,5})")


def _tree_coordinate(token):
    """g:a:type:version, g:a:type:version:scope or g:a:type:classifier:version:scope."""
    parts = token.split(":")
    version = parts[4] if len(parts) == 6 else parts[3]
    return parts[0], parts[1], version


def explain_maven_tree(text, artifact):
    """Parse `mvn dependency:tree` output and find paths to groupId:artifactId (or artifactId)."""
    stack, paths, versions = [], [], set()
    for line in text.splitlines():
        match = TREE_LINE.match(line)
        if not match:
            continue
        depth = len(match.group(1)) // 3
        group, name, version = _tree_coordinate(match.group(2))
        coordinate = f"{group}:{name}"
        node = f"{coordinate}@{version}"
        del stack[depth:]
        stack.append(node)
        if artifact in (coordinate, name):
            versions.add(version)
            if len(paths) < MAX_PATHS:
                paths.append(list(stack[1:]) if len(stack) > 1 else list(stack))
    return {"paths": paths, "resolved_versions": sorted(versions), "declared_directly": any(len(p) == 1 for p in paths)}


def explain_maven_poms(root_pom, artifact, client):
    """Approximate: walk published POMs of direct dependencies (compile/runtime, non-optional)."""
    info = parse_maven(root_pom)
    if "error" in info:
        return {"error": info["error"]}
    direct = [d for d in info["dependencies"] if d["scope"] in {"compile", "runtime", None} and d.get("version")]
    fetched = {"count": 0}

    def children(coordinate):
        group, name, version = coordinate.split(":")
        if fetched["count"] >= MAX_POMS:
            return []
        fetched["count"] += 1
        text = client.pom(group, name, version)
        if not text:
            return []
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError:
            return []
        strip = lambda tag: tag.split("}", 1)[-1]
        find = lambda node, tag: next((c for c in node if strip(c.tag) == tag), None)
        value = lambda node, tag: (find(node, tag).text or "").strip() if node is not None and find(node, tag) is not None else None
        properties = find(root, "properties")
        props = {strip(p.tag): (p.text or "").strip() for p in (properties if properties is not None else [])}
        props["project.version"] = value(root, "version") or value(find(root, "parent"), "version") or version
        props["project.parent.version"] = value(find(root, "parent"), "version") or ""
        resolve = lambda v: re.sub(r"\$\{([^}]+)\}", lambda m: props.get(m.group(1), m.group(0)), v or "")
        result = []
        dependencies = find(root, "dependencies")
        for dep in (dependencies if dependencies is not None else []):
            if value(dep, "optional") == "true" or (value(dep, "scope") or "compile") not in {"compile", "runtime"}:
                continue
            dep_version = resolve(value(dep, "version"))
            if dep_version and "${" not in dep_version:
                result.append(f"{resolve(value(dep, 'groupId'))}:{value(dep, 'artifactId')}:{dep_version}")
        return result

    paths, queue, versions = [], deque([[f"{d['name']}:{d['version']}"] for d in direct]), set()
    while queue and len(paths) < MAX_PATHS:
        path = queue.popleft()
        group_artifact = path[-1].rsplit(":", 1)[0]
        if artifact in (group_artifact, group_artifact.split(":")[-1]):
            paths.append(path)
            versions.add(path[-1].rsplit(":", 1)[1])
            continue
        if len(path) <= MAX_DEPTH:
            for child in children(path[-1]):
                if child not in path:
                    queue.append(path + [child])
    label = lambda c: "{}:{}@{}".format(*c.split(":"))
    return {"paths": [[label(c) for c in p] for p in paths], "resolved_versions": sorted(versions),
            "declared_directly": any(len(p) == 1 for p in paths), "approximate": True,
            "note": f"Built from {fetched['count']} published POMs (depth {MAX_DEPTH}); BOM imports and parent "
                    "dependencyManagement are not resolved."}


# ------------------------------------------------------------------------ tool

LOCKFILES = {
    "package-lock.json": "npm", "npm-shrinkwrap.json": "npm", "yarn.lock": "yarn", "pnpm-lock.yaml": "pnpm",
    "poetry.lock": "poetry", "uv.lock": "uv", "pipfile.lock": "pipenv", "cargo.lock": "cargo",
    "gemfile.lock": "bundler", "composer.lock": "composer", "packages.lock.json": "nuget", "pubspec.lock": "pub",
    "package.resolved": "swift", "gradle.lockfile": "gradle", "mix.lock": "hex",
}
# Manifests whose graph comes from tool output rather than a lockfile.
TREE_MANIFESTS = {"pom.xml": "maven", "build.gradle": "gradle", "build.gradle.kts": "gradle", "go.mod": "go"}


class ExplainDependencyTool(BaseTool):
    name = "explain_dependency"
    description = ("Show how a dependency (direct or transitive) enters the project: paths from the project's direct "
                   "dependencies, resolved versions, and how to override it. Reads lockfiles (npm, yarn, pnpm, poetry, "
                   "uv, Pipenv, Cargo, Bundler, Composer, NuGet, pub, SwiftPM, Gradle, mix), Maven dependency:tree, "
                   "Gradle dependencies and go mod graph output (from evidence), or published POMs.")
    parameters = {"type": "object", "properties": {"name": {"type": "string"}, "manifest": {"type": "string"}},
                  "required": ["name"]}

    def __init__(self, workspace, lookup_client=None, evidence_source=None):
        self.workspace = workspace
        self.lookup_client = lookup_client
        self.evidence_source = evidence_source or (lambda: "")

    def _read(self, relative):
        target = self.workspace.root / relative
        return target.read_text(encoding="utf-8", errors="replace") if target.is_file() and target.stat().st_size < 20_000_000 else None

    def _candidates(self):
        files = {f for f in find_manifests(self.workspace, limit=80) if f.name.lower() in TREE_MANIFESTS}
        for file in walk_files(self.workspace):
            if file.name.lower() in LOCKFILES:
                files.add(file)
            if len(files) >= 80:
                break
        return sorted(files, key=lambda f: (len(f.relative_to(self.workspace.root).parts), str(f)))

    def execute(self, name, manifest=None):
        files = [self.workspace.resolve(manifest)] if manifest else self._candidates()
        results = []
        for file in files:
            relative = self.workspace.relative(file)
            try:
                entry = self._explain(file, name)
            except (ValueError, KeyError, TypeError, tomllib.TOMLDecodeError) as error:
                entry = {"error": f"Could not analyse: {error}"}
            if entry is not None:
                results.append({"manifest": relative, **entry})
        found = [r for r in results if r.get("paths") or r.get("resolved_versions")]
        if not results:
            return {"status": "failed", "error": "No lockfile, dependency tree or resolvable manifest found for this project"}
        return {"package": name, "results": found or results,
                **({"lockfile_note": LOCKFILE_NOTE} if found else {"note": f"{name} was not found in any dependency graph"})}

    def _explain(self, file, name):
        lower = file.name.lower()
        directory = file.parent
        text = lambda: file.read_text(encoding="utf-8", errors="replace")
        sibling = lambda n: (directory / n).read_text(encoding="utf-8") if (directory / n).is_file() else None
        kind = LOCKFILES.get(lower) or TREE_MANIFESTS.get(lower)

        def result(ecosystem, data, **extra):
            return {"ecosystem": ecosystem, **data, **extra, "advice": ADVICE[ecosystem]}

        if kind == "npm":
            return result("npm", explain_npm_lock(text(), name))
        if kind == "yarn":
            package_json = json.loads(sibling("package.json") or "{}")
            roots = {**package_json.get("dependencies", {}), **package_json.get("devDependencies", {})}
            return result("yarn", explain_yarn_lock(text(), name, roots))
        if kind == "pnpm":
            return result("pnpm", explain_pnpm_lock(text(), name))
        if kind == "poetry":
            project = tomllib.loads(sibling("pyproject.toml") or "")
            roots = dict(project.get("tool", {}).get("poetry", {}).get("dependencies", {}))
            for group in project.get("tool", {}).get("poetry", {}).get("group", {}).values():
                roots.update(group.get("dependencies", {}))
            for spec in project.get("project", {}).get("dependencies", []):
                roots[re.split(r"[<>=!~\[; ]", spec, 1)[0]] = spec
            roots.pop("python", None)
            return result("poetry", explain_poetry_lock(text(), name, roots))
        if kind == "uv":
            return result("uv", explain_uv_lock(text(), name))
        if kind == "pipenv":
            return result("pipenv", flat_pipfile_lock(text(), name))
        if kind == "cargo":
            return result("cargo", explain_cargo_lock(text(), name))
        if kind == "bundler":
            return result("bundler", explain_gemfile_lock(text(), name))
        if kind == "composer":
            composer = json.loads(sibling("composer.json") or "{}")
            roots = [n for n in {**composer.get("require", {}), **composer.get("require-dev", {})} if "/" in n]
            return result("composer", explain_composer_lock(text(), name, roots))
        if kind == "nuget":
            return result("nuget", explain_nuget_lock(text(), name))
        if kind == "pub":
            return result("pub", flat_pubspec_lock(text(), name))
        if kind == "swift":
            return result("swift", flat_package_resolved(text(), name))
        if kind == "hex":
            return result("hex", flat_mix_lock(text(), name))
        if kind == "gradle" and lower == "gradle.lockfile":
            return result("gradle", flat_gradle_lockfile(text(), name))
        if kind == "gradle":
            tree = self._find_tree(looks_like_gradle_tree, ("dependencies.txt", "build/dependencies.txt"))
            return result("gradle", explain_gradle_tree(tree, name), source="gradle dependencies") if tree else None
        if kind == "go":
            graph = self._find_tree(looks_like_go_graph, ("go-mod-graph.txt", "modgraph.txt"))
            if graph:
                return result("go", explain_go_graph(graph, name), source="go mod graph")
            return result("go", flat_go_mod(text(), name), source="go.mod")
        if kind == "maven":
            tree = self._find_maven_tree()
            if tree:
                return result("maven", explain_maven_tree(tree, name), source="dependency:tree")
            if self.lookup_client is not None:
                return result("maven", explain_maven_poms(text(), name, self.lookup_client), source="published POMs")
        return None

    def _find_tree(self, detector, candidates):
        evidence = self.evidence_source() or ""
        if detector(evidence):
            return evidence
        for candidate in candidates:
            content = self._read(candidate)
            if content and detector(content):
                return content
        return None

    def _find_maven_tree(self):
        return self._find_tree(lambda t: bool(TREE_LINE.search(t or "")) and ("+- " in t or "\\- " in t),
                               ("dependency-tree.txt", "target/dependency-tree.txt", "deps.txt"))
