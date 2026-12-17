"""Project understanding: directory tree, dependency manifests and build/CI files.

Every function returns compact, bounded output with line numbers, so the model
can go straight to an edit instead of reading whole files.
"""

import json
import os
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
import xml.etree.ElementTree as ElementTree
from pathlib import Path, PurePosixPath

from kido.tools.base import BaseTool
from kido.tools.ecosystems import LOOKUP_ECOSYSTEM, ecosystem_parser
from kido.tools.search import walk_files

MAX_MANIFEST_BYTES = 1_000_000


# --------------------------------------------------------------------------- tree

def directory_tree(workspace, path=".", depth=3, max_entries=250, per_directory=25):
    """Indented tree. Large directories are summarised instead of listed."""
    root = workspace.resolve(path)
    if not root.is_dir():
        raise ValueError("Not a directory")
    depth = max(1, min(int(depth), 8))
    lines, shown = [], 0

    def visible(entry):
        return not entry.is_symlink() and entry.name not in workspace.IGNORED_DIRECTORIES and not workspace.is_ignored(entry)

    def count_files(directory):
        total = 0
        for base, dirs, files in os.walk(directory):
            dirs[:] = [d for d in dirs if visible(Path(base) / d)]
            total += sum(1 for f in files if visible(Path(base) / f))
            if total >= 10_000:
                break
        return total

    def walk(directory, level):
        nonlocal shown
        try:
            entries = sorted((e for e in directory.iterdir() if visible(e)), key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            return
        indent = "  " * level
        for position, entry in enumerate(entries):
            if shown >= max_entries:
                lines.append(f"{indent}… output limit reached; call again on a subdirectory")
                return
            if position >= per_directory:
                rest = entries[position:]
                dirs = sum(e.is_dir() for e in rest)
                lines.append(f"{indent}… {len(rest) - dirs} more files, {dirs} more directories")
                return
            if entry.is_dir():
                if level + 1 >= depth:
                    lines.append(f"{indent}{entry.name}/ ({count_files(entry)} files)")
                else:
                    lines.append(f"{indent}{entry.name}/")
                    shown += 1
                    walk(entry, level + 1)
                    continue
            else:
                lines.append(f"{indent}{entry.name}")
            shown += 1

    walk(root, 0)
    label = workspace.relative(root) if root != workspace.root else "."
    return f"{label}/\n" + "\n".join(lines)


# ------------------------------------------------------------------- dependencies

def _line_of(lines, *needles, start=0):
    for index in range(start, len(lines)):
        if all(n in lines[index] for n in needles):
            return index + 1
    return None


def _strip_ns(tag):
    return tag.split("}", 1)[-1]


def parse_maven(text):
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        return {"error": f"Invalid pom.xml: {error}"}
    lines = text.splitlines()

    def child(node, name):
        for item in node:
            if _strip_ns(item.tag) == name:
                return item
        return None

    def text_of(node, name):
        found = child(node, name) if node is not None else None
        return found.text.strip() if found is not None and found.text else None

    properties = {}
    props_node = child(root, "properties")
    if props_node is not None:
        for item in props_node:
            if item.text:
                properties[_strip_ns(item.tag)] = item.text.strip()

    def resolve(value):
        if not value:
            return value
        return re.sub(r"\$\{([^}]+)\}", lambda m: properties.get(m.group(1), m.group(0)), value)

    deps = []

    def collect(container, section):
        if container is None:
            return
        for dep in container:
            if _strip_ns(dep.tag) not in {"dependency", "plugin"}:
                continue
            group, artifact = text_of(dep, "groupId"), text_of(dep, "artifactId")
            raw = text_of(dep, "version")
            entry = {"name": f"{group}:{artifact}" if group else artifact, "version": resolve(raw),
                     "scope": text_of(dep, "scope") or section,
                     "line": _line_of(lines, f"<artifactId>{artifact}</artifactId>")}
            match = re.fullmatch(r"\$\{([^}]+)\}", raw or "")
            if match:
                entry["version_property"] = match.group(1)
                entry["property_line"] = _line_of(lines, f"<{match.group(1)}>")
            deps.append(entry)

    collect(child(root, "dependencies"), "compile")
    management = child(root, "dependencyManagement")
    if management is not None:
        collect(child(management, "dependencies"), "managed")
    build = child(root, "build")
    if build is not None:
        collect(child(build, "plugins"), "plugin")
    parent = child(root, "parent")
    info = {"ecosystem": "maven", "dependencies": deps}
    if parent is not None:
        info["parent"] = f"{text_of(parent, 'groupId')}:{text_of(parent, 'artifactId')}:{text_of(parent, 'version')}"
    java = properties.get("maven.compiler.release") or properties.get("maven.compiler.source") or properties.get("java.version")
    if java:
        info["java"] = java
    return info


def parse_package_json(text):
    try:
        data = json.loads(text)
    except ValueError as error:
        return {"error": f"Invalid package.json: {error}"}
    lines = text.splitlines()
    deps = []
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies", "overrides", "resolutions"):
        for name, version in (data.get(section) or {}).items():
            deps.append({"name": name, "version": version if isinstance(version, str) else json.dumps(version),
                         "scope": section, "line": _line_of(lines, f'"{name}"')})
    info = {"ecosystem": "npm", "dependencies": deps}
    if data.get("scripts"):
        info["scripts"] = {k: v[:160] for k, v in list(data["scripts"].items())[:15]}
    return info


REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*([<>=!~].*?)?\s*(;.*)?$")


def parse_requirements(text):
    deps = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith(("-", "git+", "http")):
            continue
        match = REQUIREMENT.match(line)
        if match:
            deps.append({"name": match.group(1), "version": (match.group(3) or "").strip() or None,
                         "scope": "runtime", "line": number})
    return {"ecosystem": "pypi", "dependencies": deps}


def parse_pyproject(text):
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return {"error": f"Invalid pyproject.toml: {error}"}
    lines = text.splitlines()
    deps = []

    def add(spec, scope):
        match = REQUIREMENT.match(spec)
        if match:
            deps.append({"name": match.group(1), "version": (match.group(3) or "").strip() or None, "scope": scope,
                         "line": _line_of(lines, match.group(1))})

    project = data.get("project", {})
    for spec in project.get("dependencies", []):
        add(spec, "runtime")
    for group, specs in project.get("optional-dependencies", {}).items():
        for spec in specs:
            add(spec, f"extra:{group}")
    poetry = data.get("tool", {}).get("poetry", {})
    for scope, table in (("runtime", poetry.get("dependencies", {})), ("dev", poetry.get("dev-dependencies", {}))):
        for name, version in table.items():
            if name != "python":
                deps.append({"name": name, "version": version if isinstance(version, str) else json.dumps(version),
                             "scope": scope, "line": _line_of(lines, name)})
    info = {"ecosystem": "pypi", "dependencies": deps}
    if project.get("requires-python"):
        info["python"] = project["requires-python"]
    return info


def parse_go_mod(text):
    deps, in_block = [], False
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("//", 1)[0].strip()
        if line.startswith("require ("):
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        parts = line.removeprefix("require ").split() if (in_block or line.startswith("require ")) else []
        if len(parts) >= 2:
            deps.append({"name": parts[0], "version": parts[1], "scope": "indirect" if "indirect" in raw else "direct",
                         "line": number})
    return {"ecosystem": "go", "dependencies": deps}


GRADLE_DEP = re.compile(r"\b(implementation|api|compileOnly|runtimeOnly|testImplementation|testRuntimeOnly|compile|classpath|annotationProcessor)\s*\(?\s*[\"']([^:\"']+):([^:\"']+):?([^\"']*)[\"']")


def parse_gradle(text):
    deps = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in GRADLE_DEP.finditer(line):
            deps.append({"name": f"{match.group(2)}:{match.group(3)}", "version": match.group(4) or None,
                         "scope": match.group(1), "line": number})
    return {"ecosystem": "gradle", "dependencies": deps}


def parse_cargo(text):
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return {"error": f"Invalid Cargo.toml: {error}"}
    lines = text.splitlines()
    deps = []
    for scope in ("dependencies", "dev-dependencies", "build-dependencies"):
        for name, spec in data.get(scope, {}).items():
            version = spec if isinstance(spec, str) else spec.get("version") if isinstance(spec, dict) else None
            deps.append({"name": name, "version": version, "scope": scope, "line": _line_of(lines, name)})
    return {"ecosystem": "cargo", "dependencies": deps}


def manifest_parser(name):
    lower = name.lower()
    if lower == "pom.xml":
        return parse_maven
    if lower == "package.json":
        return parse_package_json
    if lower.startswith("requirements") and lower.endswith(".txt"):
        return parse_requirements
    if lower == "pyproject.toml":
        return parse_pyproject
    if lower == "go.mod":
        return parse_go_mod
    if lower in {"build.gradle", "build.gradle.kts"}:
        return parse_gradle
    if lower == "cargo.toml":
        return parse_cargo
    return ecosystem_parser(name)


def find_manifests(workspace, limit=40):
    found = []
    for file in walk_files(workspace):
        if manifest_parser(file.name):
            found.append(file)
            if len(found) >= limit:
                break
    return sorted(found, key=lambda f: (len(f.relative_to(workspace.root).parts), str(f)))


def project_dependencies(workspace, name=None, manifest=None, limit=150):
    """Dependencies declared across the repository's manifests, filtered by ``name`` substring."""
    files = [workspace.resolve(manifest)] if manifest else find_manifests(workspace)
    needle = (name or "").lower()
    results, total = [], 0
    for file in files:
        parser = manifest_parser(file.name)
        if not parser or not file.is_file() or file.stat().st_size > MAX_MANIFEST_BYTES:
            continue
        info = parser(file.read_text(encoding="utf-8", errors="replace"))
        deps = info.pop("dependencies", [])
        if needle:
            deps = [d for d in deps if needle in (d.get("name") or "").lower()]
            if not deps:
                continue
        total += len(deps)
        room = max(0, limit - sum(len(r["dependencies"]) for r in results))
        if info.get("ecosystem") in LOOKUP_ECOSYSTEM and "error" not in info:
            info["lookup_ecosystem"] = LOOKUP_ECOSYSTEM[info["ecosystem"]]
        results.append({"manifest": workspace.relative(file), **info, "dependencies": deps[:room]})
    payload = {"manifests": results}
    if total > limit:
        payload["note"] = f"{total - limit} more dependencies omitted; filter with name or manifest"
    if not results:
        payload["note"] = "No matching dependency declarations found" if needle else "No supported manifests found"
    return payload


# ---------------------------------------------------------------- build / CI files

BUILD_FILE_PATTERNS = ("Jenkinsfile", "Jenkinsfile.*", "*.jenkinsfile", "Dockerfile", "Dockerfile.*", "*.dockerfile",
                       "docker-compose*.yml", "docker-compose*.yaml", "compose.yml", "compose.yaml", ".gitlab-ci.yml",
                       "azure-pipelines.yml", "Makefile")


def is_build_file(relative):
    pure = PurePosixPath(relative)
    if len(pure.parts) >= 3 and pure.parts[0] == ".github" and pure.parts[1] == "workflows":
        return pure.suffix in {".yml", ".yaml"}
    return any(pure.match(pattern) for pattern in BUILD_FILE_PATTERNS)


def summarize_jenkinsfile(text):
    lines = text.splitlines()
    summary = {"kind": "jenkinsfile", "style": "declarative" if re.search(r"^\s*pipeline\s*\{", text, re.M) else "scripted"}
    agent = re.search(r"\bagent\s*\{\s*(?:label\s+)?['\"]?([^'\"}\n]+)", text) or re.search(r"\bagent\s+(any|none)\b", text)
    if agent:
        summary["agent"] = agent.group(1).strip()
    summary["parameters"] = re.findall(r"\b(?:string|booleanParam|choice|text|password)\s*\(\s*name:\s*['\"]([^'\"]+)", text)
    environment = re.search(r"\benvironment\s*\{([^}]*)\}", text)
    if environment:
        summary["environment"] = re.findall(r"^\s*([A-Z_][A-Z0-9_]*)\s*=", environment.group(1), re.M)
    stages, current = [], None
    for number, line in enumerate(lines, 1):
        stage = re.search(r"\bstage\s*\(\s*['\"]([^'\"]+)['\"]", line)
        if stage:
            current = {"name": stage.group(1), "line": number, "steps": []}
            stages.append(current)
            continue
        step = re.search(r"\b(sh|bat|powershell)\s*(?:\(\s*)?(?:script:\s*)?(['\"]{1,3})(.*)", line)
        if step and current is not None and len(current["steps"]) < 6:
            command = step.group(3).rstrip("')\" ")
            current["steps"].append(f"L{number} {step.group(1)}: {command[:160]}")
        when = re.search(r"\bwhen\s*\{", line)
        if when and current is not None:
            current["conditional"] = True
    summary["stages"] = stages
    post = re.findall(r"\b(always|success|failure|unstable|cleanup)\s*\{", text)
    if post:
        summary["post"] = sorted(set(post))
    return summary


def summarize_dockerfile(text):
    instructions, stages = [], []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        keyword = line.split(None, 1)[0].upper()
        if keyword == "FROM":
            match = re.match(r"FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
            if match:
                stages.append({"image": match.group(1), "name": match.group(2), "line": number})
        if keyword in {"FROM", "RUN", "COPY", "ADD", "EXPOSE", "ENTRYPOINT", "CMD", "USER", "WORKDIR", "ARG", "ENV",
                       "HEALTHCHECK"}:
            instructions.append(f"L{number} {line[:160]}")
    return {"kind": "dockerfile", "stages": stages, "instructions": instructions[:60]}


def summarize_workflow(text):
    lines = text.splitlines()
    jobs, current, in_jobs = [], None, False
    for number, line in enumerate(lines, 1):
        if re.match(r"^jobs:\s*$", line):
            in_jobs = True
            continue
        if in_jobs:
            job = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
            if job:
                current = {"name": job.group(1), "line": number, "steps": []}
                jobs.append(current)
                continue
            if current is None:
                continue
            runs_on = re.match(r"^\s+runs-on:\s*(.+)$", line)
            if runs_on:
                current["runs_on"] = runs_on.group(1).strip()
            step = re.match(r"^\s+-?\s*(uses|run):\s*(.+)$", line)
            if step and len(current["steps"]) < 12:
                current["steps"].append(f"L{number} {step.group(1)}: {step.group(2).strip()[:140]}")
    triggers = re.search(r"^on:\s*(.+)$", text, re.M)
    return {"kind": "github_workflow", "on": triggers.group(1).strip() if triggers else None, "jobs": jobs}


def summarize_compose(text):
    services = re.findall(r"^  ([A-Za-z0-9_.-]+):\s*$", text, re.M)
    images = re.findall(r"^\s+image:\s*(\S+)", text, re.M)
    return {"kind": "compose", "services": services[:30], "images": images[:30]}


def summarize_makefile(text):
    targets = re.findall(r"^([A-Za-z0-9_.-]+):(?!=)", text, re.M)
    return {"kind": "makefile", "targets": targets[:40]}


def summarize_build_file(relative, text):
    name = PurePosixPath(relative).name.lower()
    if "jenkinsfile" in name:
        return summarize_jenkinsfile(text)
    if name.startswith("dockerfile") or name.endswith(".dockerfile"):
        return summarize_dockerfile(text)
    if relative.startswith(".github/workflows/") or name in {".gitlab-ci.yml", "azure-pipelines.yml"}:
        return summarize_workflow(text)
    if "compose" in name:
        return summarize_compose(text)
    if name == "makefile":
        return summarize_makefile(text)
    return {"kind": "unknown"}


def build_configuration(workspace, path=None, limit=12):
    """Structure of CI, container and build files, with line numbers."""
    if path:
        files = [workspace.resolve(path)]
    else:
        files = [f for f in walk_files(workspace) if is_build_file(workspace.relative(f))][:limit]
    summaries = []
    for file in files:
        if not file.is_file() or file.stat().st_size > MAX_MANIFEST_BYTES:
            continue
        relative = workspace.relative(file)
        summaries.append({"path": relative, **summarize_build_file(relative, file.read_text(encoding="utf-8", errors="replace"))})
    tooling = []
    for marker, tool in (("mvnw", "Maven wrapper (./mvnw)"), ("pom.xml", "Maven"), ("gradlew", "Gradle wrapper (./gradlew)"),
                         ("package.json", "npm"), ("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "Yarn"), ("bun.lock", "Bun"),
                         ("pyproject.toml", "Python (pyproject)"), ("requirements.txt", "pip"), ("Pipfile", "Pipenv"),
                         ("go.mod", "Go modules"), ("Cargo.toml", "Cargo"), ("Gemfile", "Bundler (Ruby)"),
                         ("composer.json", "Composer (PHP)"), ("Package.swift", "Swift Package Manager"),
                         ("pubspec.yaml", "Dart/Flutter pub"), ("mix.exs", "Mix (Elixir)"), ("build.sbt", "sbt (Scala)"),
                         ("CMakeLists.txt", "CMake"), ("conanfile.txt", "Conan"), ("conanfile.py", "Conan"),
                         ("vcpkg.json", "vcpkg"), ("meson.build", "Meson"), ("stack.yaml", "Stack (Haskell)"),
                         ("DESCRIPTION", "R package")):
        if (workspace.root / marker).exists():
            tooling.append(tool)
    if any(p.suffix.lower() in {".sln", ".csproj", ".fsproj", ".vbproj"} for p in workspace.root.iterdir() if p.is_file()):
        tooling.append(".NET (dotnet)")
    return {"build_tooling": tooling, "files": summaries,
            **({"note": "No CI, container or build files found"} if not summaries else {})}


# --------------------------------------------------------------------------- tools

class ProjectTool(BaseTool):
    SPECS = {
        "get_directory_tree": (
            "Compact directory tree; large folders are summarised. Use before exploring.",
            {"path": {"type": "string"}, "depth": {"type": "integer"}}, []),
        "list_project_dependencies": (
            "Dependencies declared in the repository's manifests (Maven, Gradle and version catalogs, sbt, npm, pip, "
            "pyproject, Pipfile, Go, Cargo, Bundler, Composer, NuGet/.csproj, SwiftPM, pub, mix, Conan, vcpkg) with "
            "versions, scopes and line numbers; properties and version refs resolved. Filter by name.",
            {"name": {"type": "string"}, "manifest": {"type": "string"}}, []),
        "get_build_configuration": (
            "Structure of Jenkinsfiles, Dockerfiles, GitHub workflows, compose files and Makefiles: agents, stages, "
            "commands, images, with line numbers.",
            {"path": {"type": "string"}}, []),
    }

    def __init__(self, workspace, name):
        self.workspace = workspace
        self.name = name
        description, properties, required = self.SPECS[name]
        self.description = description
        self.parameters = {"type": "object", "properties": properties, "required": required}

    def execute(self, **kwargs):
        if self.name == "get_directory_tree":
            return {"tree": directory_tree(self.workspace, kwargs.get("path") or ".", kwargs.get("depth") or 3)}
        if self.name == "list_project_dependencies":
            return project_dependencies(self.workspace, kwargs.get("name"), kwargs.get("manifest"))
        return build_configuration(self.workspace, kwargs.get("path"))
