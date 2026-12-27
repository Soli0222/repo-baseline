import json
from pathlib import Path
import sys
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from check_renovate_cutover import legacy_workflows


class RenovateTests(unittest.TestCase):
    def test_default_preset_cools_down_dependency_updates_but_not_alerts(self):
        config = json.loads((ROOT / "default.json").read_text())
        self.assertIn("security:minimumReleaseAgeNpm", config["extends"])
        self.assertIsNone(config["vulnerabilityAlerts"]["minimumReleaseAge"])
        rules = {tuple(rule["matchDatasources"]): rule
                 for rule in config["packageRules"] if "matchDatasources" in rule}
        for datasources in (("go",), ("github-tags", "github-releases"), ("docker",)):
            with self.subTest(datasources=datasources):
                rule = rules[datasources]
                self.assertEqual(rule["minimumReleaseAge"], "3 days")
                self.assertEqual(rule["internalChecksFilter"], "strict")
        self.assertEqual(rules[("github-tags", "github-releases")]["matchManagers"], ["github-actions"])
        self.assertEqual(rules[("docker",)]["minimumReleaseAgeBehaviour"], "timestamp-optional")

    def test_default_preset_shares_common_repository_settings(self):
        config = json.loads((ROOT / "default.json").read_text())
        self.assertEqual(config["dependencyDashboard"], {"enabled": True})
        self.assertEqual(
            config["vulnerabilityAlerts"], {"minimumReleaseAge": None, "labels": ["security"]})
        self.assertIs(config["pinDigests"], False)
        self.assertEqual(config["timezone"], "Asia/Tokyo")
        self.assertEqual(config["assignees"], ["Soli0222"])
        self.assertEqual(config["semanticCommits"], "enabled")
        self.assertEqual(config["prCreation"], "immediate")
        self.assertEqual(config["rebaseWhen"], "auto")

    def test_default_preset_automerges_non_major_and_holds_major_for_review(self):
        config = json.loads((ROOT / "default.json").read_text())
        self.assertIs(config["automerge"], True)
        self.assertEqual(config["automergeType"], "pr")
        self.assertIs(config["platformAutomerge"], True)
        # major は手動レビュー: packageRules の先頭で automerge を無効化しラベルを付ける。
        # 以降の cooldown ルールが automerge を上書きしないことも確認する。
        major = config["packageRules"][0]
        self.assertEqual(major["matchUpdateTypes"], ["major"])
        self.assertIs(major["automerge"], False)
        self.assertEqual(major["addLabels"], ["major-update"])
        for rule in config["packageRules"][1:]:
            self.assertNotIn("automerge", rule)
            self.assertNotIn("matchUpdateTypes", rule)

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
