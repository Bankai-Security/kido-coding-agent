"""Select official runtime image tags from project pins and version constraints."""
import re
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from semantic_version import NpmSpec, Version as NodeVersion

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


# Concrete releases allow compatible-range checks without consulting a registry on the host.
PYTHON_RELEASES = ("3.11.11", "3.13.1", "3.12.8", "3.10.16", "3.9.21", "3.8.20", "3.7.17", "3.6.15", "3.14.0")
NODE_RELEASES = ("22.12.0", "24.0.0", "20.18.1", "18.20.5", "16.20.2", "14.21.3", "12.22.12", "10.24.1")


def project_runtime(metadata, root, language, manifest):
    python = language == "python"
    if python:
        config = tomllib.loads(metadata.get(root / "pyproject.toml", ""))
        constraint = config.get("project", {}).get("requires-python")
        if constraint is None:
            constraint = config.get("tool", {}).get("poetry", {}).get("dependencies", {}).get("python", "")
        constraint = str(constraint or "").strip()
        if constraint.startswith("^"):
            # Poetry caret ranges use the next nonzero component as the upper bound.
            parts = list(map(int, constraint[1:].split(".")))
            i = next((i for i, n in enumerate(parts) if n), len(parts) - 1)
            constraint = ">=" + constraint[1:] + ",<" + ".".join(map(str, parts[:i] + [parts[i] + 1]))
        if re.fullmatch(r"\d+(?:\.\d+){0,2}(?:\.\*)?", constraint):
            constraint = "==" + constraint
        spec = SpecifierSet("" if constraint == "*" else constraint)
        matches = lambda version: Version(version) in spec
        releases = PYTHON_RELEASES
        pins = (".python-version",)
    else:
        constraint = str(manifest.get("engines", {}).get("node", "*")).strip()
        spec = NpmSpec(constraint or "*")
        matches = lambda version: NodeVersion(version) in spec
        releases = NODE_RELEASES
        pins = (".nvmrc", ".node-version")

    for parent in (root, *root.parents):
        pin = next((metadata[parent / name].strip() for name in pins if parent / name in metadata), "")
        if not pin:
            tool = "python" if python else "nodejs"
            declared = re.search(r"(?m)^" + tool + r"\s+(\S+)", metadata.get(parent / ".tool-versions", ""))
            pin = declared[1] if declared else ""
        if pin:
            pin = pin.lstrip("v")
            if not re.fullmatch(r"\d+(?:\.\d+){0,2}", pin):
                raise ValueError(f"Unsupported {language} runtime pin {pin!r}")
            if constraint in {"", "*"}:
                return pin
            if pin.count(".") == 2:
                if matches(pin):
                    return pin
                raise ValueError(f"{language} pin {pin} conflicts with {constraint}")
            releases = tuple(r for r in releases if r.startswith(pin + "."))
            break
    else:
        pin = ""
        if constraint in {"", "*"}:
            return "3.11" if python else "22"

    literals = re.findall(r"\b\d+\.\d+\.\d+\b", constraint)
    for version in (*releases, *literals):
        if (not pin or version.startswith(pin + ".")) and matches(version):
            return version
    raise ValueError(f"No supported {language} image for {pin} {constraint}")
