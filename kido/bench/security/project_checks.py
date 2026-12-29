"""Choose project checks from the untouched repository. All build execution belongs in the validator sandbox."""
import io
import json
import re
import shlex
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import PurePosixPath as Path
from xml.etree import ElementTree

from kido.agent.localize import JS_EXTENSIONS, import_matches, ordinary_test, source_imports  # noqa: F401
from kido.bench.security.runtime import project_runtime, tomllib


@dataclass(frozen=True)
class Check:
    image: str
    root: str
    command: str
    label: str
    domains: tuple
    setup: str = ""
    java_tests: tuple = ()


class Project:
    def __init__(self, source, java_sources=True):
        self.java_sources = {}
        self.junit_sources = set()
        self.files = set()
        self.metadata = {}
        self.imports = {}
        with tarfile.open(fileobj=io.BytesIO(source), mode="r:gz") as archive:
            for entry in archive:
                path = Path(entry.name)
                if not entry.isfile() or path.is_absolute() or ".." in path.parts:
                    continue
                self.files.add(path)
                if ordinary_test(path) and entry.size < 1_000_000:
                    text = archive.extractfile(entry).read().decode("utf-8", "replace")
                    self.imports[path] = source_imports(path, text)
                if java_sources and path.suffix == ".java" and entry.size < 1_000_000:
                    text = archive.extractfile(entry).read().decode("utf-8", "replace")
                    text = re.sub(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|\x27(?:\\.|[^\x27\\])*\x27""", " ", text)
                    if re.search(r"@(?:[\w.]+\.)?(?:Test|ParameterizedTest)\b", text):
                        self.junit_sources.add(path)
                    package = re.search(r"(?m)^\s*package\s+([\w.]+)\s*;", text)
                    imports = frozenset(re.findall(r"(?m)^\s*import\s+(?:static\s+)?([\w.*]+)\s*;", text))
                    text = re.sub(r"(?m)^\s*(?:import|package)\s+[^;]+;", " ", text)
                    types = frozenset(re.findall(r"\b[A-Z][\w$]*\b", text))
                    qualified = frozenset(re.findall(r"\b(?:[a-z_]\w*\.)+[A-Z][\w$]*\b", text))
                    self.java_sources[path] = (package[1] if package else "", imports, types, qualified)
                if path.name in {"pom.xml", "build.gradle", "build.gradle.kts", ".java-version",
                                 "go.mod", "package.json", "pyproject.toml", ".nvmrc", ".node-version",
                                 ".python-version", ".tool-versions", "settings.gradle", "settings.gradle.kts"} and entry.size < 1_000_000:
                    self.metadata[path] = archive.extractfile(entry).read().decode("utf-8", "replace")

    def nearest(self, path, names):
        return next((root for root in path.parents if any(root / n in self.files for n in names)), None)

    def java_test_classes(self, changed, excluded):
        """Select existing tests of edited types and their direct users in the exported project."""
        def qualified(path):
            package = self.java_sources[path][0]
            return (package + "." if package else "") + path.stem

        def uses(path, targets):
            package, imports, types, qualified_names = self.java_sources[path]
            for name in types.intersection(targets):
                for owner in targets[name]:
                    target = f"{owner}.{name}"
                    if package == owner or target in imports or target in qualified_names or f"{owner}.*" in imports:
                        return True
            return False

        def is_test(path):
            return "test" in path.parts[:-1] or "tests" in path.parts[:-1]

        edited = {p for p in changed if p in self.java_sources and not is_test(p)}
        targets = {}
        for path in edited:
            targets.setdefault(path.stem, set()).add(self.java_sources[path][0])
        callers = {p for p in self.java_sources if not is_test(p) and uses(p, targets)} - edited
        caller_types = {}
        for path in callers:
            caller_types.setdefault(path.stem, set()).add(self.java_sources[path][0])

        # Exclude whole PoV classes even when the benchmark names just one method.
        excluded_text = " ".join(excluded).replace("$", ".")
        excluded_names = set(re.findall(r"[\w.]+", excluded_text))
        ranked = []
        fallback = []
        manifests = ("pom.xml", "build.gradle", "build.gradle.kts")
        edited_owners = {self.nearest(path, manifests) for path in changed}
        for path in self.java_sources:
            if not is_test(path):
                continue
            name = path.stem
            if any(item == name or item == qualified(path) or item.startswith(qualified(path) + ".")
                   for item in excluded_names):
                continue
            if not (path in self.junit_sources or name.startswith("Test") or name.endswith(("Test", "Tests", "TestCase"))):
                continue
            subject = re.sub(r"^Test|(?:Tests?|TestCase)$", "", name)
            package = self.java_sources[path][0]
            if package in targets.get(subject, set()) or uses(path, targets):
                priority = 0
            elif package in caller_types.get(subject, set()) or uses(path, caller_types):
                priority = 1
            else:
                if self.nearest(path, manifests) in edited_owners:
                    fallback.append((2, path, qualified(path)))
                continue
            ranked.append((priority, path, qualified(path)))
        return [(p, name) for _, p, name in sorted(ranked or fallback)[:4]]

    def java(self, changed, excluded=()):
        manifests = ("pom.xml", "build.gradle", "build.gradle.kts")
        owners = {self.nearest(path, manifests) for path in changed}
        selected = {}
        for path, name in self.java_test_classes(changed, excluded):
            owner = self.nearest(path, manifests)
            if owner is not None:
                selected.setdefault(owner, []).append(name)
        owners.update(selected)
        owners.discard(None)
        if not owners:
            return []
        checks = []
        regressions = []
        for owner in sorted(owners):
            maven = owner / "pom.xml" in self.files
            root = owner
            if maven:
                # Walk only aggregators that actually declare this child module.
                for parent in owner.parents:
                    manifest = self.metadata.get(parent / "pom.xml", "")
                    if manifest and root.relative_to(parent).as_posix() in maven_modules(manifest):
                        root = parent
            else:
                root = self.nearest(owner / "build.gradle", ("settings.gradle", "settings.gradle.kts")) or owner
            major = java_major(self.metadata, owner, maven)
            if not major:
                raise ValueError("Could not resolve the declared Java toolchain")
            domains = ("repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org", "repo.gradle.org",
                       "services.gradle.org", "downloads.gradle.org", "github.com", "release-assets.githubusercontent.com")
            if maven:
                image = f"maven:3.9-eclipse-temurin-{major}"
                command = "sh ./mvnw" if root / "mvnw" in self.files else "mvn"
                if root != owner:
                    command += " -pl " + shlex.quote(owner.relative_to(root).as_posix()) + " -am"
                build = command + " -B -Dstyle.color=never"
                command = build + " compile"
                tests = selected.get(owner, [])
                if tests:
                    test_command = (build + " -Dsurefire.failIfNoSpecifiedTests=false "
                                    + shlex.quote("-Dtest=" + ",".join(tests)) + " test")
            else:
                wrapper = root / "gradlew" in self.files
                gradle = "7" if major <= 17 else "8"
                image = f"gradle:{gradle}-jdk{major}"
                command = "sh ./gradlew" if wrapper else "gradle"
                task_name = "classes"
                if root != owner:
                    module = ":" + ":".join(owner.relative_to(root).parts)
                    settings = self.metadata.get(root / "settings.gradle", "") + self.metadata.get(root / "settings.gradle.kts", "")
                    if "projectDir" not in settings and re.search(
                            r"""["']:?""" + re.escape(module[1:]) + r"""["']""", settings):
                        task_name = module + ":classes"
                build = command + " --no-daemon "
                command = build + shlex.quote(task_name)
                tests = selected.get(owner, [])
                if tests:
                    test_command = build + shlex.quote(task_name.removesuffix("classes") + "test")
                    test_command += "".join(" --tests " + shlex.quote(name) for name in tests)
            check = Check(image, str(root), command, "Java compile", domains)
            if check not in checks:
                checks.append(check)
            if tests:
                regressions.append(Check(image, str(root), test_command, "Java tests " + ", ".join(tests),
                                         domains, java_tests=tuple(tests)))
        return checks + regressions

    def focused(self, changed, language):
        checks = []
        for path in changed:
            if language.lower() == "go" and path.suffix == ".go":
                root = self.nearest(path, ("go.mod",))
                if root is None:
                    continue
                version = re.search(r"(?m)^go\s+(\d+\.\d+)", self.metadata.get(root / "go.mod", ""))
                package = "./" + path.parent.relative_to(root).as_posix()
                image = "golang:" + (version[1] if version else "1")
                domains = ("proxy.golang.org", "sum.golang.org", "storage.googleapis.com")
                if any(p.parent == path.parent and p.name.endswith("_test.go") for p in self.files):
                    check = Check(image, str(root), "go test -count=1 " + shlex.quote(package),
                                  f"Go tests {package}", domains)
                elif any(p.is_relative_to(root / "pkg") and p.name.endswith("_test.go") for p in self.files):
                    check = Check(image, str(root), "go test -count=1 " + shlex.quote(package) + " ./pkg/...",
                                  f"Go tests {package} and ./pkg/...", domains)
                else:
                    # No tests to run here, but the compiler still catches the type and import errors
                    # that PatchEval grades as compilation failures.
                    check = Check(image, str(root), "go build -o /dev/null " + shlex.quote(package),
                                  f"Go build {package}", domains)
            elif language.lower() == "python" and path.suffix == ".py":
                root = self.nearest(path, ("pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "requirements.txt")) or Path(".")
                names = {f"test_{path.stem}.py", f"{path.stem}_test.py"}
                targets = self.test_targets(path, root, names)
                image = "python:" + project_runtime(self.metadata, root, "python", {})
                runner, setup = self.python_commands(root)
                check = Check(image, str(root), shlex.join([*runner.split(), "-q", "-x", *targets]),
                              "pytest " + targets[0] if targets else "pytest", ("pypi.org", "files.pythonhosted.org"), setup)
            elif language.lower() in {"javascript", "typescript"} and path.suffix in JS_EXTENSIONS:
                root = self.nearest(path, ("package.json",))
                if root is None:
                    continue
                names = {path.stem + tag + ext for tag in (".spec", ".test") for ext in JS_EXTENSIONS}
                targets = self.test_targets(path, root, names)
                if not targets:
                    targets = self.related(path, root, {path.stem + ext for ext in JS_EXTENSIONS}, tests_only=True)
                manifest = json.loads(self.metadata[root / "package.json"])
                owner = self.nearest(path, ("pnpm-lock.yaml", "yarn.lock", "package-lock.json", "npm-shrinkwrap.json")) or root
                workspace = json.loads(self.metadata.get(owner / "package.json", "{}"))
                deps = {**workspace.get("dependencies", {}), **workspace.get("devDependencies", {}),
                        **manifest.get("dependencies", {}), **manifest.get("devDependencies", {})}
                scripts = manifest.get("scripts", {}).get("test") or workspace.get("scripts", {}).get("test", "")
                if not targets and manifest.get("scripts", {}).get("test"):
                    runner = "npm test"
                elif not targets:
                    continue
                elif "jest" in deps:
                    runner = "./node_modules/.bin/jest --runInBand --runTestsByPath"
                elif "vitest" in deps:
                    runner = "./node_modules/.bin/vitest run"
                elif "mocha" in deps:
                    runner = "./node_modules/.bin/mocha"
                elif "node --test" in scripts:
                    runner = "node --test"
                elif manifest.get("scripts", {}).get("test"):
                    runner, targets = "npm test", []
                else:
                    continue
                image = "node:" + project_runtime(self.metadata, root, "node", {**workspace, **manifest})
                execute, setup = self.node_commands(root, manifest)
                if runner.startswith("./node_modules/.bin/"):
                    runner = runner.replace("./node_modules/.bin/", execute, 1)
                check = Check(image, str(root), (runner + " " + shlex.join(targets)).rstrip(),
                              "JS tests " + targets[0] if targets else runner,
                              ("registry.npmjs.org", "registry.yarnpkg.com"), setup)
            else:
                continue
            if check not in checks:
                checks.append(check)
        return checks

    def python_commands(self, root):
        if root / "uv.lock" in self.files:
            return "uv run --no-sync python -m pytest", "python -m pip install uv && uv sync --frozen"
        if root / "poetry.lock" in self.files:
            return "poetry run python -m pytest", "python -m pip install poetry && poetry install --no-interaction"
        if root / "Pipfile.lock" in self.files:
            return "pipenv run python -m pytest", "python -m pip install pipenv && pipenv sync --dev"
        setup = ["python -m pip install pytest"]
        for req in ("requirements.txt", "requirements-test.txt", "requirements-dev.txt"):
            if root / req in self.files:
                setup.append("python -m pip install -r " + req)
        if any(root / f in self.files for f in ("pyproject.toml", "setup.py")):
            config = tomllib.loads(self.metadata.get(root / "pyproject.toml", ""))
            extras = config.get("project", {}).get("optional-dependencies", {})
            extra = next((x for x in ("test", "tests", "testing", "dev") if x in extras), None)
            setup.append("python -m pip install -e " + shlex.quote(f".[{extra}]" if extra else "."))
        return "python -m pytest", " && ".join(setup)

    def node_commands(self, root, manifest):
        locks = {"pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "package-lock.json": "npm",
                 "npm-shrinkwrap.json": "npm"}
        owner = self.nearest(root / "package.json", locks) or root
        package = json.loads(self.metadata.get(owner / "package.json", "{}"))
        declared = manifest.get("packageManager") or package.get("packageManager")
        manager = next((m for lock, m in locks.items() if owner / lock in self.files), "npm")
        if declared:
            match = re.fullmatch(r"(npm|pnpm|yarn)@(\d+\.\d+\.\d+)(?:\+[\w.-]+)?", declared)
            if not match:
                raise ValueError(f"Unsupported packageManager {declared!r}")
            manager, version = match.groups()
        else:
            version = None
        if manager == "npm":
            install = f"npx --yes npm@{version}" if version else "npm"
            locked = any(owner / f in self.files for f in ("package-lock.json", "npm-shrinkwrap.json"))
            setup = install + (" ci" if locked else " install") + " --no-audit --no-fund"
            execute = "./node_modules/.bin/" if owner == root else "npm exec --offline -- "
        else:
            prefix = "corepack " + manager
            setup = "(command -v corepack >/dev/null || npm install -g corepack) && "
            if manager == "pnpm":
                setup += prefix + " install --frozen-lockfile"
                execute = prefix + " exec "
            else:
                classic = version.startswith("1.") if version else owner / ".yarnrc.yml" not in self.files
                setup += prefix + (" install --frozen-lockfile" if classic else " install --immutable")
                execute = prefix + " exec "
        if owner != root:
            setup = "(cd " + shlex.quote("/".join(".." for _ in root.relative_to(owner).parts)) + " && " + setup + ")"
        return execute, setup

    def test_targets(self, path, root, names):
        direct = []
        for candidate, imports in self.imports.items():
            if not candidate.is_relative_to(root) or not ordinary_test(candidate):
                continue
            if any(import_matches(candidate, spec, path, root) for spec in imports):
                direct.append("./" + candidate.relative_to(root).as_posix())
        return list(dict.fromkeys(sorted(direct) + self.related(path, root, names)))[:3]

    def related(self, path, root, names, tests_only=False):
        matches = [p for p in self.files if p.name in names and p.is_relative_to(root)]
        if tests_only:
            matches = [p for p in matches if {"test", "tests", "__tests__"}.intersection(p.relative_to(root).parts[:-1])]
        matches.sort(key=lambda p: (-len(set(path.parent.parts) & set(p.parent.parts)), str(p)))
        return ["./" + p.relative_to(root).as_posix() for p in matches[:3]]


def changed_paths(patch):
    result = subprocess.run(["git", "apply", "--numstat", "-z", "--"], input=patch.encode(),
                            capture_output=True, check=True)
    return [Path(row.split(b"\t", 2)[2].decode()) for row in result.stdout.split(b"\0") if row]


def maven_modules(manifest):
    pom = ElementTree.fromstring(manifest)
    return {str(Path(node.text.strip())) for node in pom.findall("./{*}modules/{*}module") if node.text}


def java_major(metadata, owner, maven):
    roots = (owner, *owner.parents)
    for root in roots:
        value = metadata.get(root / ".java-version", "").strip()
        if value:
            match = re.match(r"(?:1\.)?(\d+)", value)
            return int(match[1]) if match else None
    if maven:
        props = {}
        for root in reversed(roots):
            manifest = metadata.get(root / "pom.xml")
            if manifest:
                pom = ElementTree.fromstring(manifest)
                props.update({p.tag.split("}")[-1]: (p.text or "").strip()
                              for p in pom.findall("./{*}properties/*")})
                for plugin in pom.findall("./{*}build/{*}plugins/{*}plugin"):
                    if plugin.findtext("{*}artifactId") == "maven-compiler-plugin":
                        for key in ("release", "source", "target"):
                            value = plugin.findtext("{*}configuration/{*}" + key)
                            if value:
                                props["maven.compiler." + key] = value.strip()
        value = next((props[k] for k in ("maven.compiler.release", "java.version", "maven.compiler.source",
                                         "maven.compiler.target") if k in props), "")
        if value.startswith("${"):
            value = props.get(value[2:-1], "unknown")
    else:
        value = ""
        for root in roots:
            build = metadata.get(root / "build.gradle", "") + metadata.get(root / "build.gradle.kts", "")
            match = re.search(r"(?:JavaLanguageVersion\.of\(|sourceCompatibility\s*=?\s*)"
                              r"""["']?(?:JavaVersion\.VERSION_)?(?:1[._])?(\d+)""", build)
            if match:
                value = match[1]
                break
    if not value:
        return 8  # Legacy projects often omit a JDK. A green baseline is still required.
    match = re.fullmatch(r"(?:1\.)?(\d+)", value)
    return max(8, int(match[1])) if match else None
