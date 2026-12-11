"""Vulnerability and package-version lookups, so Kido never invents a version.

Only a fixed allowlist of public hosts is contacted. Responses are cached for a
day. Package names and versions are sent to these services; disable with the
``lookups`` config key or ``KIDO_LOOKUPS=0``.
"""

import hashlib
from contextlib import closing
import json
import re
import sqlite3
import time
import xml.etree.ElementTree as ElementTree
from urllib.parse import quote, urlparse

import httpx

from kido.tools.base import BaseTool

ALLOWED_HOSTS = {"api.osv.dev", "repo1.maven.org", "registry.npmjs.org", "pypi.org", "proxy.golang.org", "crates.io",
                 "rubygems.org", "repo.packagist.org", "api.nuget.org", "pub.dev", "hex.pm"}
# Aliases -> OSV ecosystem names.
ECOSYSTEMS = {
    "maven": "Maven", "java": "Maven", "gradle": "Maven", "kotlin": "Maven", "scala": "Maven", "sbt": "Maven",
    "npm": "npm", "node": "npm", "javascript": "npm", "typescript": "npm", "yarn": "npm", "pnpm": "npm",
    "pypi": "PyPI", "pip": "PyPI", "python": "PyPI", "poetry": "PyPI", "pipenv": "PyPI",
    "go": "Go", "golang": "Go",
    "cargo": "crates.io", "rust": "crates.io", "crates.io": "crates.io", "crates": "crates.io",
    "rubygems": "RubyGems", "ruby": "RubyGems", "gem": "RubyGems", "bundler": "RubyGems",
    "packagist": "Packagist", "composer": "Packagist", "php": "Packagist",
    "nuget": "NuGet", "dotnet": "NuGet", ".net": "NuGet", "csharp": "NuGet", "c#": "NuGet", "fsharp": "NuGet",
    "pub": "Pub", "dart": "Pub", "flutter": "Pub",
    "hex": "Hex", "elixir": "Hex", "erlang": "Hex",
    "swift": "SwiftURL", "swifturl": "SwiftURL", "swiftpm": "SwiftURL",
}
PRERELEASE = re.compile(r"(alpha|beta|rc|cr|milestone|snapshot|preview|pre|dev|canary|next|[-.]m\d|ea\b|\d{14}-[0-9a-f]{12})", re.I)


class LookupError(Exception):
    pass


def ecosystem_name(value):
    name = ECOSYSTEMS.get(str(value or "").strip().lower())
    if not name:
        raise ValueError(f"Unsupported ecosystem '{value}'; use maven, npm, pypi, go, cargo, rubygems, packagist, "
                         "nuget, pub, hex or swift")
    return name


def version_key(version):
    # Go modules and many git tags use a leading v (v1.2.3).
    parts = re.split(r"[.\-+_]", re.sub(r"^v(?=\d)", "", str(version).strip()))
    key = []
    for part in parts:
        if part.isdigit():
            key.append((1, int(part), ""))
        else:
            match = re.match(r"(\d+)(.*)", part)
            if match:
                key.append((1, int(match.group(1)), ""))
                key.append((0, 0, match.group(2).lower()))
            else:
                # Qualifiers sort below a plain release: 2.0-rc1 < 2.0.
                key.append((0, 0, part.lower()))
    # A terminator above any qualifier and below any number: 2.0-rc1 < 2.0 < 2.0.1.
    key.append((0, 1, ""))
    return key


def is_prerelease(version):
    return bool(PRERELEASE.search(str(version)))


def major_of(version):
    match = re.match(r"v?(\d+)", str(version))
    return int(match.group(1)) if match else None


def recommend_version(current, fixed_versions, available=None):
    """Lowest fixed release at or above ``current``, preferring the current major line."""
    candidates = [v for v in fixed_versions if v and not is_prerelease(v)]
    if available:
        known = set(available)
        candidates = [v for v in candidates if v in known] or candidates
    if current:
        candidates = [v for v in candidates if version_key(v) >= version_key(current)] or candidates
    if not candidates:
        return None
    same_major = [v for v in candidates if major_of(v) == major_of(current)] if current else []
    return min(same_major or candidates, key=version_key)


class LookupClient:
    def __init__(self, transport=None, cache_path=None, ttl=86400, timeout=10.0):
        self._transport, self._timeout, self._client = transport, timeout, None
        if cache_path is None:
            from kido.paths import state_dir
            cache_path = state_dir("lookups") / "cache.sqlite3"
        self.cache_path = str(cache_path)
        self.ttl = ttl
        with closing(sqlite3.connect(self.cache_path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, fetched REAL, body TEXT)")

    # -- transport -----------------------------------------------------------------

    def client(self):
        # Built on first use: loading TLS certificates is slow and most runs never look anything up.
        if self._client is None:
            self._client = httpx.Client(transport=self._transport, timeout=self._timeout, follow_redirects=False,
                                        headers={"User-Agent": "kido-coding-agent"})
        return self._client

    def _request(self, method, url, body=None, headers=None):
        host = urlparse(url).hostname
        if urlparse(url).scheme != "https" or host not in ALLOWED_HOSTS:
            raise LookupError(f"Host not allowed: {host}")
        key = hashlib.sha256(f"{method} {url} {json.dumps(body, sort_keys=True)}".encode()).hexdigest()
        with closing(sqlite3.connect(self.cache_path)) as db, db:
            row = db.execute("SELECT fetched, body FROM cache WHERE key=?", (key,)).fetchone()
        if row and time.time() - row[0] < self.ttl:
            return json.loads(row[1])
        try:
            response = self.client().request(method, url, json=body, headers=headers)
        except httpx.HTTPError as error:
            raise LookupError(f"{host} unreachable: {error}") from error
        if response.status_code == 404:
            payload = {"status": 404}
        elif response.is_success:
            payload = {"status": 200, "text": response.text}
        else:
            raise LookupError(f"{host} returned HTTP {response.status_code}")
        if len(payload.get("text", "")) <= 5_000_000:
            with closing(sqlite3.connect(self.cache_path)) as db, db:
                db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)", (key, time.time(), json.dumps(payload)))
        return payload

    def get_text(self, url, headers=None):
        payload = self._request("GET", url, headers=headers)
        return None if payload["status"] == 404 else payload["text"]

    def get_json(self, url, headers=None):
        text = self.get_text(url, headers)
        return None if text is None else json.loads(text)

    def post_json(self, url, body):
        payload = self._request("POST", url, body)
        return None if payload["status"] == 404 else json.loads(payload["text"])

    # -- OSV -----------------------------------------------------------------------

    def vulnerabilities(self, package, ecosystem, version=None):
        query = {"package": {"name": package, "ecosystem": ecosystem}}
        if version:
            query["version"] = version
        data = self.post_json("https://api.osv.dev/v1/query", query) or {}
        return data.get("vulns", [])

    def vulnerability(self, vuln_id):
        return self.get_json(f"https://api.osv.dev/v1/vulns/{quote(vuln_id, safe='')}")

    # -- registries ----------------------------------------------------------------

    def versions(self, package, ecosystem):
        if ecosystem == "Maven":
            if ":" not in package:
                raise ValueError("Maven packages are groupId:artifactId")
            group, artifact = package.split(":", 1)
            text = self.get_text(f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/maven-metadata.xml")
            if text is None:
                return None
            root = ElementTree.fromstring(text)
            return [v.text.strip() for v in root.iter("version") if v.text]
        if ecosystem == "npm":
            data = self.get_json(f"https://registry.npmjs.org/{quote(package, safe='@')}",
                                 headers={"Accept": "application/vnd.npm.install-v1+json"})
            return None if data is None else list((data.get("versions") or {}).keys())
        if ecosystem == "PyPI":
            data = self.get_json(f"https://pypi.org/pypi/{quote(package)}/json")
            if data is None:
                return None
            return [v for v, files in (data.get("releases") or {}).items()
                    if not files or not all(f.get("yanked") for f in files)]
        if ecosystem == "Go":
            escaped = re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), package)
            text = self.get_text(f"https://proxy.golang.org/{escaped}/@v/list")
            return None if text is None else [line.strip() for line in text.splitlines() if line.strip()]
        if ecosystem == "crates.io":
            data = self.get_json(f"https://crates.io/api/v1/crates/{quote(package)}")
            return None if data is None else [v["num"] for v in data.get("versions", []) if not v.get("yanked")]
        if ecosystem == "RubyGems":
            data = self.get_json(f"https://rubygems.org/api/v1/versions/{quote(package)}.json")
            return None if data is None else [v["number"] for v in data if isinstance(v, dict) and v.get("number")]
        if ecosystem == "Packagist":
            if "/" not in package:
                raise ValueError("Packagist packages are vendor/name")
            data = self.get_json(f"https://repo.packagist.org/p2/{quote(package.lower(), safe='/')}.json")
            if data is None:
                return None
            return [v["version"] for v in (data.get("packages") or {}).get(package.lower(), []) if v.get("version")]
        if ecosystem == "NuGet":
            data = self.get_json(f"https://api.nuget.org/v3-flatcontainer/{quote(package.lower())}/index.json")
            return None if data is None else list(data.get("versions", []))
        if ecosystem == "Pub":
            data = self.get_json(f"https://pub.dev/api/packages/{quote(package)}")
            return None if data is None else [v["version"] for v in data.get("versions", []) if not v.get("retracted")]
        if ecosystem == "Hex":
            data = self.get_json(f"https://hex.pm/api/packages/{quote(package)}")
            if data is None:
                return None
            retired = set((data.get("retirements") or {}).keys())
            return [r["version"] for r in data.get("releases", []) if r.get("version") not in retired]
        if ecosystem == "SwiftURL":
            raise ValueError("Swift packages have no registry here; versions are the package repository's git tags")
        raise ValueError(f"No registry for {ecosystem}")

    def pom(self, group, artifact, version):
        return self.get_text(f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom")

    def close(self):
        if self._client is not None:
            self._client.close()
            self._client = None


class OfflineLookupClient(LookupClient):
    """Serves fixture answers; used by benchmarks and tests. Keys:
    ``vulns:<Ecosystem>:<package>``, ``vuln:<id>``, ``versions:<Ecosystem>:<package>``,
    ``pom:<group>:<artifact>:<version>``."""

    def __init__(self, fixtures):
        self.fixtures = fixtures

    def vulnerabilities(self, package, ecosystem, version=None):
        vulns = self.fixtures.get(f"vulns:{ecosystem}:{package}", [])
        if version:
            vulns = [v for v in vulns if _affects(v, package, version)]
        return vulns

    def vulnerability(self, vuln_id):
        return self.fixtures.get(f"vuln:{vuln_id}")

    def versions(self, package, ecosystem):
        return self.fixtures.get(f"versions:{ecosystem}:{package}")

    def pom(self, group, artifact, version):
        return self.fixtures.get(f"pom:{group}:{artifact}:{version}")

    def close(self):
        pass


def _affects(vuln, package, version):
    for affected in vuln.get("affected", []):
        if affected.get("package", {}).get("name") != package:
            continue
        if version in affected.get("versions", []):
            return True
        for rng in affected.get("ranges", []):
            introduced, fixed = None, None
            for event in rng.get("events", []):
                introduced = event.get("introduced", introduced)
                fixed = event.get("fixed", fixed)
            if introduced is not None and version_key(version) >= version_key(introduced if introduced != "0" else "0") \
                    and (fixed is None or version_key(version) < version_key(fixed)):
                return True
    return False


def summarize_vulnerability(vuln, package):
    fixed, ranges = [], []
    for affected in vuln.get("affected", []):
        if affected.get("package", {}).get("name") != package:
            continue
        for rng in affected.get("ranges", []):
            events = rng.get("events", [])
            introduced = next((e["introduced"] for e in events if "introduced" in e), None)
            fix = next((e["fixed"] for e in events if "fixed" in e), None)
            last = next((e["last_affected"] for e in events if "last_affected" in e), None)
            if fix:
                fixed.append(fix)
            ranges.append(f">= {introduced}" + (f", < {fix}" if fix else f", <= {last}" if last else ""))
    severity = (vuln.get("database_specific") or {}).get("severity")
    return {"id": vuln.get("id"), "aliases": [a for a in vuln.get("aliases", []) if a.startswith("CVE-")][:3],
            "summary": (vuln.get("summary") or vuln.get("details") or "")[:200], "severity": severity,
            "affected": ranges[:4], "fixed": sorted(set(fixed), key=version_key)}


class LookupTool(BaseTool):
    SPECS = {
        "lookup_vulnerability": (
            "Known vulnerabilities for a package (OSV.dev, all major ecosystems): IDs, CVEs, affected ranges and FIXED "
            "versions. Ecosystem: maven, npm, pypi, go, cargo, rubygems, packagist, nuget, pub, hex or swift. Give version "
            "to see only what affects it and get a recommended upgrade; or give id (CVE/GHSA) for one advisory.",
            {"package": {"type": "string"}, "ecosystem": {"type": "string"}, "version": {"type": "string"},
             "id": {"type": "string"}}, []),
        "lookup_package_versions": (
            "Real released versions of a package from its registry (Maven Central, npm, PyPI, Go proxy, crates.io, "
            "RubyGems, Packagist, NuGet, pub.dev, Hex), newest first. Maven packages are groupId:artifactId, "
            "Packagist vendor/name. Use prefix (e.g. '2.') to narrow.",
            {"package": {"type": "string"}, "ecosystem": {"type": "string"}, "prefix": {"type": "string"}},
            ["package", "ecosystem"]),
    }

    def __init__(self, client, name):
        self.client = client
        self.name = name
        description, properties, required = self.SPECS[name]
        self.description = description
        self.parameters = {"type": "object", "properties": properties, "required": required}

    def execute(self, package=None, ecosystem=None, version=None, id=None, prefix=None):
        try:
            if self.name == "lookup_package_versions":
                return self._versions(package, ecosystem_name(ecosystem), prefix)
            return self._vulnerabilities(package, ecosystem, version, id)
        except LookupError as error:
            return {"status": "failed", "error": f"Lookup unavailable: {error}. Do not guess a version; say so instead."}

    def _versions(self, package, ecosystem, prefix):
        versions = self.client.versions(package, ecosystem)
        if versions is None:
            return {"status": "failed", "error": f"{package} not found in the {ecosystem} registry"}
        ordered = sorted(set(versions), key=version_key, reverse=True)
        if prefix:
            ordered = [v for v in ordered if v.startswith(prefix)]
        releases = [v for v in ordered if not is_prerelease(v)]
        return {"package": package, "ecosystem": ecosystem, "latest_release": releases[0] if releases else None,
                "releases": releases[:30], "prereleases": [v for v in ordered if is_prerelease(v)][:5],
                "total": len(ordered)}

    def _vulnerabilities(self, package, ecosystem, version, vuln_id):
        if vuln_id and not package:
            vuln = self.client.vulnerability(vuln_id)
            if not vuln:
                return {"status": "failed", "error": f"No advisory {vuln_id}"}
            packages = sorted({a.get("package", {}).get("name") for a in vuln.get("affected", [])} - {None})
            return {"advisory": summarize_vulnerability(vuln, packages[0] if packages else ""), "packages": packages[:10]}
        if not package or not ecosystem:
            raise ValueError("Pass package and ecosystem, or id")
        ecosystem = ecosystem_name(ecosystem)
        vulns = self.client.vulnerabilities(package, ecosystem, version)
        if vuln_id:
            vulns = [v for v in vulns if v.get("id") == vuln_id or vuln_id in v.get("aliases", [])]
        summaries = [summarize_vulnerability(v, package) for v in vulns][:15]
        result = {"package": package, "ecosystem": ecosystem, "version": version, "count": len(vulns),
                  "vulnerabilities": summaries}
        if version:
            if not summaries:
                result["note"] = "No known vulnerabilities affect this version."
                return result
            # One upgrade must clear every advisory: the floor is the highest per-advisory minimum fix.
            per_advisory = [recommend_version(version, s["fixed"]) for s in summaries if s["fixed"]]
            floor = max((v for v in per_advisory if v), key=version_key, default=None)
            if floor is None:
                result["note"] = "No fixed version is published for at least one advisory; consider replacing the package."
                return result
            try:
                available = self.client.versions(package, ecosystem) or []
            except (LookupError, ValueError):
                available = []
            published = sorted((v for v in available if not is_prerelease(v) and version_key(v) >= version_key(floor)),
                               key=version_key)
            result["recommended"] = published[0] if published else floor
            if available and not published:
                result["note"] = "The fixed version could not be confirmed in the registry."
        return result
