import json
from pathlib import Path
import sys
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from check_renovate_cutover import legacy_workflows


class RenovateTests(unittest.TestCase):
    def test_global_selection_contract(self):
        config = json.loads((ROOT / "renovate-global.json").read_text())
        self.assertEqual(config["platform"], "github")
        self.assertIs(config["autodiscover"], True)
        self.assertEqual(config["autodiscoverFilter"], ["Soli0222/*"])
        self.assertEqual(config["autodiscoverTopics"], ["repo-baseline"])
        self.assertEqual(config["requireConfig"], "required")
        self.assertIs(config["onboarding"], False)
        self.assertEqual(config["forkProcessing"], "enabled")

    def test_legacy_workflow_blocks_cutover(self):
        class Fake:
            def request(self, method, path):
                if path.endswith(".yaml"):
                    return {}, {}
                raise urllib.error.HTTPError(path, 404, "not found", {}, None)
        self.assertEqual(legacy_workflows(Fake(), "Soli0222", [{"name": "example"}]), [
            "Soli0222/example/.github/workflows/renovate.yaml"])

    def test_missing_workflows_allow_cutover(self):
        class Fake:
            def request(self, method, path):
                raise urllib.error.HTTPError(path, 404, "not found", {}, None)
        self.assertEqual(legacy_workflows(Fake(), "Soli0222", [{"name": "example"}]), [])

    def test_permission_error_does_not_allow_cutover(self):
        class Fake:
            def request(self, method, path):
                raise urllib.error.HTTPError(path, 403, "forbidden", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            legacy_workflows(Fake(), "Soli0222", [{"name": "example"}])
