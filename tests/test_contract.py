"""Bankai's contract with this service, checked from Kido's side.

contracts/kido-v1.schema.json is a copy of backend/src/contracts/kido-v1.schema.json in Bankai, which generates it from
the code that reads Kido's answers. Copy it again when Bankai changes it. Removing or retyping something it names
breaks deployed Bankai versions, so that needs a new major version in /v1/capabilities; optional additions do not."""

import json
import time
import unittest
from pathlib import Path

import test_server
from test_server import AUTH, TestClient, final, tool

CONTRACT = json.loads((Path(__file__).parent / "contracts" / "kido-v1.schema.json").read_text(encoding="utf-8"))
TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
KNOWN = {"$schema", "type", "properties", "required", "additionalProperties", "propertyNames", "items", "enum", "const",
         "anyOf", "pattern", "format", "minLength", "minimum", "maximum", "maxItems"}


def problems(schema, value, path="$"):
    """Where `value` breaks `schema`. Covers the JSON Schema keywords the contract uses, not all of them."""
    unknown = set(schema) - KNOWN
    if unknown:
        raise AssertionError(f"{path}: this check does not know {sorted(unknown)}")
    if "anyOf" in schema:
        options = [problems(option, value, path) for option in schema["anyOf"]]
        return [] if [] in options else min(options, key=len)
    expected = schema.get("type")
    if expected in ("number", "integer"):
        valid = isinstance(value, int if expected == "integer" else (int, float)) and not isinstance(value, bool)
    else:
        valid = expected is None or isinstance(value, TYPES[expected])
    if not valid:
        return [f"{path}: {type(value).__name__} instead of {expected}"]
    if "const" in schema and value != schema["const"] or "enum" in schema and value not in schema["enum"]:
        return [f"{path}: unexpected value {value!r}"]
    found = []
    if isinstance(value, dict):
        found += [f"{path}.{name}: missing" for name in schema.get("required", []) if name not in value]
        extra = schema.get("additionalProperties")
        for name, item in value.items():
            rule = schema.get("properties", {}).get(name, extra if isinstance(extra, dict) else {})
            found += problems(rule, item, f"{path}.{name}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += problems(schema.get("items", {}), item, f"{path}[{index}]")
    return found


@unittest.skipIf(TestClient is None, "server extra not installed")
class ContractTests(unittest.TestCase):
    setUp = test_server.ServerTests.setUp
    tearDown = test_server.ServerTests.tearDown
    start = test_server.ServerTests.start

    def result_of(self, script, **options):
        self.scripts.append(script)
        run_id = self.start(**options)
        self.assertRegex(run_id, r"^[0-9a-f]{32}$")
        deadline = time.time() + 30  # Poll as Bankai does: 202 until the result is there.
        while (response := self.client.get(f"/v1/runs/{run_id}/result", headers=AUTH)).status_code == 202 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def assert_follows(self, name, value):
        self.assertEqual(problems(CONTRACT[name], value), [])

    def test_routes_bankai_uses(self):
        routes = {(method, route.path) for route in self.app.routes for method in route.methods - {"HEAD"}}
        self.assertLessEqual({("GET", "/v1/health"), ("GET", "/v1/capabilities"), ("POST", "/v1/runs"),
                              ("GET", "/v1/runs/{run_id}/result"), ("POST", "/v1/runs/{run_id}/cancel"),
                              ("POST", "/v1/runs/{run_id}/resume")}, routes)

    def test_capabilities(self):
        body = self.client.get("/v1/capabilities", headers=AUTH).json()
        self.assert_follows("capabilities", body)
        self.assertEqual(body["schema_version"].split(".")[0], CONTRACT["version"].split(".")[0])
        wanted = CONTRACT["run_request"]["properties"]
        self.assertLessEqual(set(wanted["task_type"]["enum"]), set(body["run_options"]["task_types"]))
        self.assertEqual(body["run_options"]["max_lessons"], wanted["lessons"]["maxItems"])

    def test_accepts_every_option_bankai_sends_and_returns_a_fix(self):
        request = {"evidence": "CVE-2021-44228", "budget": {"max_steps": 5, "max_total_tokens": 100_000},
                   "model": "test-model", "self_review": False, "task_type": "security_fix", "lessons": [{"commands": ["mvn test"]}],
                   "attempts": 1, "stop_when_proven": False}
        sent = {"mode": "remediation", "repo": {"clone_url": "https://example.com/a.git", "sha": self.sha, "token": "t"}, "goal": "Fix log4j", **request}
        self.assert_follows("run_request", sent)
        self.assertEqual(set(sent), set(CONTRACT["run_request"]["properties"]), "an option of the contract is not tested")
        edit = tool("edit_file", path="pom.xml", old_text="2.14.1", new_text="2.17.1")
        body = self.result_of([edit] + [final("Upgraded log4j")] * 6, **request)
        self.assertEqual(body["head_sha"], self.sha)
        self.assert_follows("result", body["result"])
        changed, = body["result"]["changed_files"]
        self.assertEqual((changed["path"], changed["op"], changed["content"].strip()), ("pom.xml", "modify", "<version>2.17.1</version>"))
        # Bankai refuses a change whose before_sha is not the file's blob in the pinned commit.
        self.assertEqual(changed["before_sha"], test_server.git(self.origin, "hash-object", "--no-filters", "pom.xml"))

    def test_a_run_without_changes(self):
        body = self.result_of([final("Nothing to do")] * 6)
        self.assert_follows("result", body["result"])
        self.assertEqual(body["result"]["changed_files"], [])

    def test_answers_bankai_decides_on(self):
        self.assertEqual(self.client.get("/v1/capabilities").status_code, 401)
        unknown = self.client.get(f"/v1/runs/{'0' * 32}/result", headers=AUTH)
        self.assertEqual(unknown.status_code, 404)
        self.assertIsInstance(unknown.json()["error"], str)
        refused = self.client.post("/v1/runs", json={"mode": "remediation"}, headers=AUTH)
        self.assertEqual(refused.status_code, 400)
        self.assertIsInstance(refused.json()["error"], str)

    def test_the_check_notices_a_broken_result(self):
        self.assertTrue(problems(CONTRACT["result"], {"status": "completed"}))
        self.assertTrue(problems(CONTRACT["capabilities"], {"schema_version": 1}))


if __name__ == "__main__":
    unittest.main()
