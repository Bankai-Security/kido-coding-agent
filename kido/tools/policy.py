"""Edit policies that replace interactive approval when Kido runs headless.

A policy decides, per workspace-relative path, whether Kido may write it
("allow"), must never write it ("deny"), or may only propose a change that a
human merges through another channel ("escalate"). Secrets and VCS metadata
are always denied by ``Workspace`` before a policy is consulted.
"""

from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import PurePosixPath

MODES = {"interactive", "remediation", "pipeline"}
PIPELINE_ACTIONS = {"deny", "escalate", "allow"}

# Files that define what CI runs. A change to one of these executes on the
# user's build infrastructure, so headless remediation never writes them.
PIPELINE_GLOBS = (
    "Jenkinsfile",
    "Jenkinsfile.*",
    "*.jenkinsfile",
    ".github/workflows/*",
    ".gitlab-ci.yml",
    "azure-pipelines.yml",
    "bitbucket-pipelines.yml",
    ".circleci/*",
)

# Dependency manifests. The CLI protects them by default; remediation needs
# them because bumping a vulnerable dependency is the most common fix.
MANIFEST_NAMES = {
    # Python
    "pyproject.toml", "poetry.lock", "pipfile", "pipfile.lock", "uv.lock", "pdm.lock", "setup.cfg", "setup.py",
    # JavaScript
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb",
    # JVM
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.properties",
    "libs.versions.toml", "gradle.lockfile", "build.sbt",
    # Go, Rust, Ruby, PHP
    "go.mod", "go.sum", "cargo.toml", "cargo.lock", "gemfile", "gemfile.lock", "composer.json", "composer.lock",
    # .NET
    "packages.config", "packages.lock.json", "directory.packages.props", "directory.build.props", "global.json",
    # Swift, Dart, Elixir, C/C++, Haskell, R
    "package.swift", "package.resolved", "podfile", "podfile.lock", "pubspec.yaml", "pubspec.lock", "mix.exs",
    "mix.lock", "conanfile.txt", "conanfile.py", "vcpkg.json", "stack.yaml", "cabal.project", "renv.lock",
}
MANIFEST_SUFFIXES = (".csproj", ".fsproj", ".vbproj", ".gemspec", ".cabal")
CLI_PROTECTED_MANIFESTS = {"pyproject.toml", "requirements.txt", "poetry.lock", "package-lock.json"}


def _matches(path, patterns):
    pure = PurePosixPath(path)
    return any(fnmatch(path, pattern) or fnmatch(pure.name, pattern) and "/" not in pattern for pattern in patterns)


def is_pipeline_file(path):
    return _matches(path, PIPELINE_GLOBS)


def is_manifest(path):
    name = PurePosixPath(path).name.lower()
    return (name in MANIFEST_NAMES or name.endswith(MANIFEST_SUFFIXES)
            or (name.startswith("requirements") and name.endswith((".txt", ".in"))))


@dataclass(frozen=True)
class EditPolicy:
    mode: str = "interactive"
    allow_globs: tuple = ()
    deny_globs: tuple = ()
    allow_manifests: bool = False
    pipeline_files: str = "deny"
    extra: dict = field(default_factory=dict, compare=False)

    def __post_init__(self):
        if self.mode not in MODES:
            raise ValueError(f"Unknown policy mode: {self.mode}")
        if self.pipeline_files not in PIPELINE_ACTIONS:
            raise ValueError(f"Unknown pipeline_files action: {self.pipeline_files}")

    @classmethod
    def for_mode(cls, mode, **overrides):
        defaults = {
            "interactive": {"allow_manifests": True, "pipeline_files": "allow"},
            "remediation": {"allow_manifests": True, "pipeline_files": "escalate"},
            "pipeline": {"allow_manifests": False, "pipeline_files": "allow"},
        }
        if mode not in defaults:
            raise ValueError(f"Unknown policy mode: {mode}")
        values = {"mode": mode, **defaults[mode], **overrides}
        values["allow_globs"] = tuple(values.get("allow_globs") or ())
        values["deny_globs"] = tuple(values.get("deny_globs") or ())
        return cls(**values)

    @classmethod
    def from_dict(cls, data, default_mode="interactive"):
        data = dict(data or {})
        mode = data.pop("mode", default_mode)
        allowed = {"allow_globs", "deny_globs", "allow_manifests", "pipeline_files"}
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"Unknown policy fields: {', '.join(sorted(unknown))}")
        return cls.for_mode(mode, **data)

    def to_dict(self):
        return {"mode": self.mode, "allow_globs": list(self.allow_globs), "deny_globs": list(self.deny_globs),
                "allow_manifests": self.allow_manifests, "pipeline_files": self.pipeline_files}

    def classify(self, path):
        """Return ``(decision, reason)`` for a workspace-relative POSIX path."""
        if self.deny_globs and _matches(path, self.deny_globs):
            return "deny", "Path is denied by policy"
        if is_pipeline_file(path):
            if self.pipeline_files == "allow":
                return "allow", ""
            if self.pipeline_files == "escalate":
                return "escalate", "CI pipeline files cannot be edited here; use propose_pipeline_change"
            return "deny", "CI pipeline files are protected"
        if self.mode == "pipeline":
            # Pipeline mode exists to repair CI definitions and container builds only.
            name = PurePosixPath(path).name
            if not (name == "Dockerfile" or name.startswith("Dockerfile.") or name == ".dockerignore"):
                return "deny", "Pipeline mode may only edit pipeline and container files"
        if is_manifest(path) and not self.allow_manifests:
            return "deny", "Dependency manifests are protected"
        if self.allow_globs and not _matches(path, self.allow_globs):
            return "deny", "Path is outside the policy's allowed paths"
        return "allow", ""

    def approver(self):
        """Permission prompt that approves anything the workspace already admitted."""
        return lambda operation, path, diff: "approve"
