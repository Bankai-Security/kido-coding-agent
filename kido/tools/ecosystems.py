"""Manifest parsers for the ecosystems beyond Maven, npm, Python, Go, Gradle and Cargo.

Each parser takes the file text and returns ``{"ecosystem", "dependencies": [{name, version, scope, line}]}``
or ``{"error"}``. They are tolerant line-based readers: nothing is executed (Gemfile, mix.exs, Package.swift
and build.sbt are code, so only their literal declarations are read).
"""

import json
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
import xml.etree.ElementTree as ElementTree


def _line_of(lines, needle, start=0):
    for index in range(start, len(lines)):
        if needle in lines[index]:
            return index + 1
    return None


def _strip_ns(tag):
    return tag.split("}", 1)[-1]


# ------------------------------------------------------------------------- Ruby

GEM = re.compile(r"""^\s*gem\s+['"]([^'"]+)['"](?:\s*,\s*['"]([^'"]+)['"])?(?:\s*,\s*['"]([^'"]+)['"])?""")


def parse_gemfile(text):
    deps, group = [], None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0]
        group_match = re.match(r"\s*group\s+(.+?)\s+do\b", line)
        if group_match:
            group = re.sub(r"[:\s]", "", group_match.group(1))
            continue
        if re.match(r"\s*end\b", line):
            group = None
            continue
        match = GEM.match(line)
        if match:
            version = ", ".join(v for v in (match.group(2), match.group(3)) if v) or None
            deps.append({"name": match.group(1), "version": version, "scope": group or "default", "line": number})
    return {"ecosystem": "rubygems", "dependencies": deps}


# -------------------------------------------------------------------------- PHP

def parse_composer(text):
    try:
        data = json.loads(text)
    except ValueError as error:
        return {"error": f"Invalid composer.json: {error}"}
    lines = text.splitlines()
    deps = []
    for section in ("require", "require-dev"):
        for name, version in (data.get(section) or {}).items():
            if name == "php" or name.startswith("ext-"):
                continue
            deps.append({"name": name, "version": version, "scope": section, "line": _line_of(lines, f'"{name}"')})
    info = {"ecosystem": "composer", "dependencies": deps}
    if data.get("scripts"):
        info["scripts"] = {k: (v if isinstance(v, str) else json.dumps(v))[:160] for k, v in list(data["scripts"].items())[:15]}
    return info


# ------------------------------------------------------------------------- .NET

def parse_msbuild(text):
    """*.csproj, *.fsproj, *.vbproj, Directory.Packages.props and Directory.Build.props."""
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        return {"error": f"Invalid project file: {error}"}
    lines = text.splitlines()
    properties = {}
    for group in root.iter():
        if _strip_ns(group.tag) == "PropertyGroup":
            for prop in group:
                properties[_strip_ns(prop.tag)] = (prop.text or "").strip()
    deps = []
    for element in root.iter():
        tag = _strip_ns(element.tag)
        if tag not in {"PackageReference", "PackageVersion", "GlobalPackageReference"}:
            continue
        name = element.get("Include") or element.get("Update")
        if not name:
            continue
        version = element.get("Version") or element.get("VersionOverride")
        if version is None:
            child = next((c for c in element if _strip_ns(c.tag) in {"Version", "VersionOverride"}), None)
            version = (child.text or "").strip() if child is not None else None
        entry = {"name": name, "version": version, "scope": "central" if tag == "PackageVersion" else "package",
                 "line": _line_of(lines, f'"{name}"')}
        property_name = re.fullmatch(r"\$\((\w[\w.-]*)\)", version or "")
        if property_name and property_name.group(1) in properties:
            entry["version"] = properties[property_name.group(1)]
            entry["version_property"] = property_name.group(1)
            entry["property_line"] = _line_of(lines, f"<{property_name.group(1)}>")
        if version is None and tag == "PackageReference":
            entry["note"] = "version managed centrally (Directory.Packages.props)"
        deps.append(entry)
    info = {"ecosystem": "nuget", "dependencies": deps}
    framework = properties.get("TargetFramework") or properties.get("TargetFrameworks")
    if framework:
        info["target_framework"] = framework
    return info


def parse_packages_config(text):
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        return {"error": f"Invalid packages.config: {error}"}
    lines = text.splitlines()
    deps = [{"name": p.get("id"), "version": p.get("version"), "scope": "package", "line": _line_of(lines, f'"{p.get("id")}"')}
            for p in root.iter("package") if p.get("id")]
    return {"ecosystem": "nuget", "dependencies": deps}


# ------------------------------------------------------------------------ Swift

SWIFT_PACKAGE = re.compile(r"""\.package\s*\(\s*(?:name:\s*"[^"]*"\s*,\s*)?url:\s*"([^"]+)"\s*,\s*(.*?)\)\s*[,\]]""", re.S)


def parse_package_swift(text):
    deps = []
    for match in SWIFT_PACKAGE.finditer(text):
        requirement = re.sub(r"\s+", " ", match.group(2)).strip()
        version = re.search(r'"([^"]+)"', requirement)
        deps.append({"name": match.group(1).removesuffix(".git"), "version": version.group(1) if version else None,
                     "requirement": requirement[:80], "scope": "package", "line": text.count("\n", 0, match.start()) + 1})
    return {"ecosystem": "swift", "dependencies": deps}


# ------------------------------------------------------------------- Dart/Flutter

def parse_pubspec(text):
    deps, section = [], None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        top = re.match(r"^([\w_]+):\s*(.*)$", line)
        if top:
            section = top.group(1) if top.group(1) in {"dependencies", "dev_dependencies", "dependency_overrides"} else None
            continue
        entry = re.match(r"^  ([\w_]+):\s*(.*)$", line)
        if section and entry:
            value = entry.group(2).strip().strip("'\"") or None
            deps.append({"name": entry.group(1), "version": value, "scope": section, "line": number})
        elif section and deps and re.match(r"^    version:\s*(.+)$", line):
            deps[-1]["version"] = line.split(":", 1)[1].strip().strip("'\"")
    return {"ecosystem": "pub", "dependencies": deps}


# ----------------------------------------------------------------------- Elixir

MIX_DEP = re.compile(r"""\{\s*:([\w_]+)\s*,\s*(?:"([^"]+)"|[^}]*?(?:github|git|path):)""")


def parse_mix(text):
    deps = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in MIX_DEP.finditer(line):
            only = re.search(r"only:\s*(\[[^\]]*\]|:\w+)", line)
            deps.append({"name": match.group(1), "version": match.group(2), "scope": only.group(1) if only else "default",
                         "line": number})
    return {"ecosystem": "hex", "dependencies": deps}


# ------------------------------------------------------------------------ Scala

SBT_DEP = re.compile(r'''"([\w.\-]+)"\s*(%%%?|%)\s*"([\w.\-]+)"\s*%\s*(?:"([\w.\-]+)"|([\w.]+))(?:\s*%\s*"?(\w+)"?)?''')


def parse_sbt(text):
    lines = text.splitlines()
    variables = dict(re.findall(r'\bval\s+(\w+)\s*=\s*"([\w.\-]+)"', text))
    deps = []
    for number, line in enumerate(lines, 1):
        for match in SBT_DEP.finditer(line):
            version = match.group(4) or variables.get(match.group(5) or "")
            entry = {"name": f"{match.group(1)}:{match.group(3)}", "version": version, "scope": match.group(6) or "compile",
                     "line": number, "cross_version": match.group(2) != "%"}
            if match.group(5):
                entry["version_variable"] = match.group(5)
                entry["variable_line"] = _line_of(lines, f"val {match.group(5)}")
            deps.append(entry)
    return {"ecosystem": "maven", "build": "sbt", "dependencies": deps,
            "note": "%% appends the Scala binary version to the artifact name (for example _2.13)"}


# --------------------------------------------------------------- Gradle catalogs

def parse_version_catalog(text):
    """gradle/libs.versions.toml."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return {"error": f"Invalid version catalog: {error}"}
    lines = text.splitlines()
    versions = data.get("versions", {})
    deps = []
    for alias, spec in (data.get("libraries") or {}).items():
        if isinstance(spec, str):
            group, name, *rest = spec.split(":") + [None]
            module, version, ref = f"{group}:{name}", rest[0], None
        else:
            module = spec.get("module") or f"{spec.get('group')}:{spec.get('name')}"
            raw = spec.get("version")
            ref = raw.get("ref") if isinstance(raw, dict) else spec.get("version.ref")
            version = versions.get(ref) if ref else raw if isinstance(raw, str) else (raw or {}).get("strictly") or (raw or {}).get("require")
        entry = {"name": module, "version": version, "scope": f"libs.{alias}", "line": _line_of(lines, alias)}
        if ref:
            entry["version_ref"] = ref
            entry["ref_line"] = _line_of(lines, f"{ref} =") or _line_of(lines, ref)
        deps.append(entry)
    return {"ecosystem": "maven", "build": "gradle-catalog", "dependencies": deps}


# ----------------------------------------------------------------------- Python

def parse_pipfile(text):
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return {"error": f"Invalid Pipfile: {error}"}
    lines = text.splitlines()
    deps = []
    for section in ("packages", "dev-packages"):
        for name, spec in (data.get(section) or {}).items():
            version = spec if isinstance(spec, str) else spec.get("version") if isinstance(spec, dict) else None
            deps.append({"name": name, "version": version, "scope": section, "line": _line_of(lines, name)})
    return {"ecosystem": "pypi", "dependencies": deps}


# ------------------------------------------------------------------------ C/C++

def parse_conanfile_txt(text):
    deps, section = [], None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if line.startswith("["):
            section = line.strip("[]")
            continue
        if section in {"requires", "tool_requires", "build_requires", "test_requires"} and "/" in line:
            name, version = line.split("/", 1)
            deps.append({"name": name, "version": version.split("@")[0], "scope": section, "line": number})
    return {"ecosystem": "conan", "dependencies": deps}


def parse_vcpkg(text):
    try:
        data = json.loads(text)
    except ValueError as error:
        return {"error": f"Invalid vcpkg.json: {error}"}
    lines = text.splitlines()
    overrides = {o.get("name"): o.get("version") or o.get("version-string") for o in data.get("overrides", []) if isinstance(o, dict)}
    deps = []
    for dep in data.get("dependencies", []):
        name = dep if isinstance(dep, str) else dep.get("name")
        minimum = None if isinstance(dep, str) else dep.get("version>=")
        deps.append({"name": name, "version": overrides.get(name) or minimum, "scope": "dependency",
                     "line": _line_of(lines, f'"{name}"')})
    info = {"ecosystem": "vcpkg", "dependencies": deps}
    if data.get("builtin-baseline"):
        info["baseline"] = data["builtin-baseline"]
    return info


MSBUILD_SUFFIXES = (".csproj", ".fsproj", ".vbproj")


def ecosystem_parser(name):
    lower = name.lower()
    if lower == "gemfile":
        return parse_gemfile
    if lower == "composer.json":
        return parse_composer
    if lower.endswith(MSBUILD_SUFFIXES) or lower in {"directory.packages.props", "directory.build.props"}:
        return parse_msbuild
    if lower == "packages.config":
        return parse_packages_config
    if lower == "package.swift":
        return parse_package_swift
    if lower == "pubspec.yaml":
        return parse_pubspec
    if lower == "mix.exs":
        return parse_mix
    if lower == "build.sbt":
        return parse_sbt
    if lower == "libs.versions.toml":
        return parse_version_catalog
    if lower == "pipfile":
        return parse_pipfile
    if lower == "conanfile.txt":
        return parse_conanfile_txt
    if lower == "vcpkg.json":
        return parse_vcpkg
    return None


# Which ecosystem name the lookup tools expect for each manifest ecosystem.
LOOKUP_ECOSYSTEM = {"maven": "maven", "gradle": "maven", "npm": "npm", "pypi": "pypi", "python": "pypi", "go": "go",
                    "cargo": "cargo", "rubygems": "rubygems", "composer": "packagist", "nuget": "nuget", "pub": "pub",
                    "hex": "hex", "swift": "swift"}
