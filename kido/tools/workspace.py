from pathlib import Path


class Workspace:

    IGNORED_DIRECTORIES = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "dist",
        "build"
    }
    PROTECTED_NAMES = {".env", ".env.local", ".env.production", "credentials", "secrets"}

    def __init__(self, root=None, policy=None):

        self.policy = policy
        self.root = Path(
            root or Path.cwd()
        ).resolve()

        if not self.root.is_dir():
            raise ValueError("Invalid workspace directory")

    def resolve(self, path="."):
        candidate = Path(path)
        if candidate.is_absolute():
            raise PermissionError("Absolute paths are prohibited")
        current = self.root
        for part in candidate.parts:
            if part == "..":
                current = (current / part).resolve()
            elif part != ".":
                current = current / part
                is_junction = getattr(current, "is_junction", lambda: False)
                if current.is_symlink() or is_junction():
                    raise PermissionError("Symlink paths are prohibited")
        target = current.resolve()

        if not target.is_relative_to(self.root):
            raise PermissionError(
                "Access outside workspace is prohibited"
            )

        return target

    def check_modifiable(self, path):
        target = self.resolve(path)
        if self.is_ignored(target):
            raise PermissionError("Protected metadata or dependency directory")
        parts = target.relative_to(self.root).parts
        if any(part.lower().startswith(".env") or part.lower() in {"credentials", "secrets"} for part in parts):
            raise PermissionError("Protected sensitive file")
        if self.policy is None:
            if target.name.lower() in {"pyproject.toml", "requirements.txt", "poetry.lock", "package-lock.json"}:
                raise PermissionError("Dependency manifests are protected")
            return target
        decision, reason = self.policy.classify(target.relative_to(self.root).as_posix())
        if decision != "allow":
            raise PermissionError(reason)
        return target

    def relative(self, target):
        return target.relative_to(self.root).as_posix()

    def is_ignored(self, path):

        relative = path.relative_to(self.root)

        if any(
            part in self.IGNORED_DIRECTORIES
            for part in relative.parts
        ):
            return True
        if any(part.lower().startswith(".env") or part.lower() in {"credentials", "secrets"} for part in relative.parts):
            return True
        return self.git_ignored(relative.as_posix())

    def _ignore_rules(self):
        # Parsed once per .gitignore change; this runs for every path a walk visits.
        ignore_file = self.root / ".gitignore"
        try:
            stamp = ignore_file.stat().st_mtime_ns
        except OSError:
            return []
        cached = getattr(self, "_ignore_cache", None)
        if cached and cached[0] == stamp:
            return cached[1]
        rules = []
        for raw in ignore_file.read_text(encoding="utf-8", errors="replace").splitlines():
            rule = raw.strip()
            if not rule or rule.startswith("#"):
                continue
            negate = rule.startswith("!")
            rules.append((negate, rule.lstrip("!").lstrip("/").rstrip("/") or rule))
        self._ignore_cache = (stamp, rules)
        return rules

    def git_ignored(self, relative_path):
        import fnmatch
        ignored = False
        for negate, rule in self._ignore_rules():
            if fnmatch.fnmatch(relative_path, rule) or any(fnmatch.fnmatch(p, rule) for p in Path(relative_path).parts):
                ignored = not negate
        return ignored
