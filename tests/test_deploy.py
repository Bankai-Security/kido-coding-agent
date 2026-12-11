"""Container and hosting behaviour: endpoint defaults, startup checks and writable directories."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kido.configuration import check_service_config, load_config
from kido.providers.openai_compatible import OpenAICompatibleProvider
from kido.server.app import prepare_runtime

CLEAN = {k: "" for k in ("KIDO_PROVIDER", "KIDO_MODEL", "KIDO_ENDPOINT", "KIDO_API_KEY")}


class DeployTests(unittest.TestCase):
    def config(self, **env):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {**CLEAN, "APPDATA": home, **env}):
            return load_config(home, trust_workspace=False)

    def test_openrouter_gets_its_endpoint(self):
        config = self.config(KIDO_PROVIDER="openrouter", KIDO_MODEL="deepseek/deepseek-chat", KIDO_API_KEY="k" * 20)
        self.assertEqual(config["endpoint"], "https://openrouter.ai/api/v1")
        self.assertEqual(check_service_config(config), [])

    def test_explicit_endpoint_wins(self):
        config = self.config(KIDO_PROVIDER="openrouter", KIDO_ENDPOINT="https://proxy.example.com/v1")
        self.assertEqual(config["endpoint"], "https://proxy.example.com/v1")

    def test_startup_problems_are_reported(self):
        problems = check_service_config(self.config(KIDO_PROVIDER="openrouter"))
        self.assertTrue(any("KIDO_API_KEY" in p for p in problems))
        self.assertTrue(any("KIDO_MODEL" in p for p in problems))
        local = check_service_config(self.config(KIDO_PROVIDER="openrouter", KIDO_ENDPOINT="http://localhost:1234",
                                                 KIDO_MODEL="m", KIDO_API_KEY="k"))
        self.assertTrue(any("hosted" in p for p in local))
        self.assertEqual(check_service_config(self.config()), [])  # local Ollama needs no key

    def test_unwritable_state_dir_falls_back(self):
        with tempfile.TemporaryDirectory() as temp:
            blocker = Path(temp) / "not-a-directory"
            blocker.write_text("x", encoding="utf-8")
            with mock.patch.dict(os.environ, {"KIDO_STATE_DIR": str(blocker / "state"), "TMPDIR": str(blocker / "tmp")}), \
                    mock.patch("tempfile.gettempdir", return_value=temp):
                prepare_runtime()
                self.assertEqual(os.environ["KIDO_STATE_DIR"], os.path.join(temp, "kido-state"))
                self.assertTrue(Path(os.environ["TMPDIR"]).is_dir())

    def test_writable_dirs_are_created(self):
        with tempfile.TemporaryDirectory() as temp:
            state, tmp = os.path.join(temp, "state"), os.path.join(temp, "state", "tmp")
            with mock.patch.dict(os.environ, {"KIDO_STATE_DIR": state, "TMPDIR": tmp}):
                prepare_runtime()
                self.assertEqual(os.environ["KIDO_STATE_DIR"], state)
                self.assertTrue(os.path.isdir(tmp))

    def test_openrouter_attribution_header(self):
        self.assertEqual(OpenAICompatibleProvider("https://openrouter.ai/api/v1", "m").extra_headers, {"X-Title": "Kido"})
        self.assertEqual(OpenAICompatibleProvider("http://127.0.0.1:1234/v1", "m").extra_headers, {})


if __name__ == "__main__":
    unittest.main()
