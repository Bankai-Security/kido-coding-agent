import json
import tempfile
import unittest
from pathlib import Path

import httpx

from kido.tools.lookups import LookupClient, LookupError, LookupTool, OfflineLookupClient, recommend_version, version_key

L4J = "org.apache.logging.log4j:log4j-core"


def advisory(vuln_id, fixed, introduced="2.0", cve=None):
    return {"id": vuln_id, "aliases": [cve] if cve else [], "summary": f"advisory {vuln_id}",
            "affected": [{"package": {"name": L4J, "ecosystem": "Maven"},
                          "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": introduced}, {"fixed": fixed}]}]}]}


METADATA = """<metadata><versioning><versions>
<version>2.14.1</version><version>2.15.0</version><version>2.16.0</version><version>2.17.0</version>
<version>2.17.1</version><version>2.18.0-rc1</version><version>2.18.0</version>
</versions></versioning></metadata>"""


class Backend:
    def __init__(self):
        self.calls = []

    def __call__(self, request):
        self.calls.append(str(request.url))
        url = str(request.url)
        if url == "https://api.osv.dev/v1/query":
            body = json.loads(request.content)
            assert body["package"] == {"name": L4J, "ecosystem": "Maven"}
            return httpx.Response(200, json={"vulns": [advisory("GHSA-1", "2.15.0", cve="CVE-2021-44228"),
                                                       advisory("GHSA-2", "2.17.1")]})
        if url == "https://api.osv.dev/v1/vulns/CVE-2021-44228":
            return httpx.Response(200, json=advisory("GHSA-1", "2.15.0", cve="CVE-2021-44228"))
        if url.endswith("/org/apache/logging/log4j/log4j-core/maven-metadata.xml"):
            return httpx.Response(200, text=METADATA)
        if url == "https://registry.npmjs.org/lodash":
            return httpx.Response(200, json={"versions": {"4.17.15": {}, "4.17.21": {}, "5.0.0-beta.1": {}}})
        if url == "https://pypi.org/pypi/requests/json":
            return httpx.Response(200, json={"releases": {"2.31.0": [{"yanked": False}], "2.32.0": [{"yanked": True}],
                                                          "2.32.3": [{"yanked": False}]}})
        if url == "https://proxy.golang.org/github.com/!burnt!sushi/toml/@v/list":
            return httpx.Response(200, text="v1.2.0\nv1.3.2\n")
        return httpx.Response(404)


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = Backend()
        self.client = LookupClient(transport=httpx.MockTransport(self.backend),
                                   cache_path=Path(self.temp.name) / "cache.sqlite3")

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def tool(self, name):
        return LookupTool(self.client, name)

    def test_vulnerabilities_and_recommendation(self):
        result = self.tool("lookup_vulnerability").execute(package=L4J, ecosystem="maven", version="2.14.1")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["vulnerabilities"][0]["aliases"], ["CVE-2021-44228"])
        # Must clear both advisories, and must be a published release.
        self.assertEqual(result["recommended"], "2.17.1")

    def test_advisory_by_id(self):
        result = self.tool("lookup_vulnerability").execute(id="CVE-2021-44228")
        self.assertEqual(result["advisory"]["fixed"], ["2.15.0"])
        self.assertEqual(result["packages"], [L4J])

    def test_versions_per_registry(self):
        versions = self.tool("lookup_package_versions")
        maven = versions.execute(package=L4J, ecosystem="maven")
        self.assertEqual(maven["latest_release"], "2.18.0")
        self.assertIn("2.18.0-rc1", maven["prereleases"])
        self.assertEqual(versions.execute(package="lodash", ecosystem="npm")["latest_release"], "4.17.21")
        pypi = versions.execute(package="requests", ecosystem="pypi")
        self.assertNotIn("2.32.0", pypi["releases"])  # yanked
        self.assertEqual(versions.execute(package="github.com/BurntSushi/toml", ecosystem="go")["latest_release"], "v1.3.2")
        self.assertEqual(versions.execute(package="nope", ecosystem="npm")["status"], "failed")

    def test_cache_avoids_second_request(self):
        versions = self.tool("lookup_package_versions")
        versions.execute(package="lodash", ecosystem="npm")
        versions.execute(package="lodash", ecosystem="npm")
        self.assertEqual(sum("lodash" in call for call in self.backend.calls), 1)

    def test_only_allowlisted_https_hosts(self):
        with self.assertRaises(LookupError):
            self.client.get_text("https://evil.example.com/x")
        with self.assertRaises(LookupError):
            self.client.get_text("http://pypi.org/pypi/requests/json")

    def test_unreachable_service_is_reported_not_guessed(self):
        def down(request):
            raise httpx.ConnectError("offline")
        client = LookupClient(transport=httpx.MockTransport(down), cache_path=Path(self.temp.name) / "other.sqlite3")
        result = LookupTool(client, "lookup_package_versions").execute(package="lodash", ecosystem="npm")
        self.assertEqual(result["status"], "failed")
        self.assertIn("Do not guess", result["error"])
        client.close()

    def test_unknown_ecosystem(self):
        with self.assertRaises(ValueError):
            self.tool("lookup_package_versions").execute(package="x", ecosystem="cobol")


class OfflineAndVersionTests(unittest.TestCase):
    def test_offline_client_filters_by_version(self):
        client = OfflineLookupClient({f"vulns:Maven:{L4J}": [advisory("GHSA-1", "2.15.0")],
                                      f"versions:Maven:{L4J}": ["2.14.1", "2.15.0"]})
        tool = LookupTool(client, "lookup_vulnerability")
        self.assertEqual(tool.execute(package=L4J, ecosystem="maven", version="2.14.1")["recommended"], "2.15.0")
        self.assertEqual(tool.execute(package=L4J, ecosystem="maven", version="2.15.0")["count"], 0)

    def test_version_ordering(self):
        self.assertLess(version_key("2.0-rc1"), version_key("2.0"))
        self.assertLess(version_key("2.9.0"), version_key("2.10.0"))
        self.assertEqual(recommend_version("2.12.1", ["2.12.2", "2.15.0", "3.0.0"]), "2.12.2")
        self.assertEqual(recommend_version("2.14.1", ["2.3.1", "2.12.2", "2.15.0"]), "2.15.0")


if __name__ == "__main__":
    unittest.main()
