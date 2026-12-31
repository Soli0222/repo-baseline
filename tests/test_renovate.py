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
        self.assertEqual(config["vulnerabilityAlerts"], {"labels": ["security"]})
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
        self.assertEqual(config["timezone"], "Asia/Tokyo")
        self.assertEqual(config["semanticCommits"], "enabled")
        self.assertEqual(config["rangeStrategy"], "bump")
        self.assertEqual(config["prConcurrentLimit"], 20)
        self.assertEqual(config["prHourlyLimit"], 10)
        # renovate@45 / config:recommended と重複する既定値は持たない。
        for key in ("assignees", "dependencyDashboard", "prCreation", "rebaseWhen",
                    "pinDigests", "automergeType", "platformAutomerge"):
            self.assertNotIn(key, config)
        self.assertNotIn("minimumReleaseAge", config["vulnerabilityAlerts"])

    def test_default_preset_automerges_non_major_and_holds_major_for_review(self):
        config = json.loads((ROOT / "default.json").read_text())
        self.assertIs(config["automerge"], True)
        # major は手動レビュー: packageRules の先頭で automerge を無効化しラベルを付ける。
        # 以降の cooldown・メッセージルールが automerge を上書きしないことも確認する。
        major = config["packageRules"][0]
        self.assertEqual(major["matchUpdateTypes"], ["major"])
        self.assertIs(major["automerge"], False)
        self.assertEqual(major["addLabels"], ["major-update"])
        for rule in config["packageRules"][1:]:
            self.assertNotIn("automerge", rule)
            self.assertNotIn("matchUpdateTypes", rule)

    def test_default_preset_unifies_commit_messages_across_managers(self):
        config = json.loads((ROOT / "default.json").read_text())
        rules = {(tuple(rule.get("matchManagers", [])), tuple(rule.get("matchDepNames", []))): rule
                 for rule in config["packageRules"] if "commitMessageTopic" in rule}
        self.assertEqual(rules[(("github-actions",), ())]["commitMessageTopic"],
                         "GitHub Action {{depName}}")
        expected_topics = {"gomod": "Go {{depName}}", "npm": "Node {{depName}}"}
        for manager, topic in expected_topics.items():
            with self.subTest(manager=manager):
                rule = rules[((manager,), ())]
                self.assertEqual(rule["commitMessageTopic"], topic)
                self.assertEqual(rule["semanticCommitType"], "fix")
        docker = rules[(("docker-compose", "dockerfile"), ("!node", "!golang", "!python"))]
        self.assertEqual(docker["commitMessageTopic"], "Docker {{depName}}")
        self.assertEqual(docker["semanticCommitType"], "fix")
        node = rules[((), ("node",))]
        self.assertEqual(node["groupName"], "node")
        self.assertEqual(node["commitMessageTopic"], "Node.js")
        self.assertEqual(node["semanticCommitType"], "fix")

    def test_chart_app_preset_automerges_chart_route_b_but_holds_major(self):
        config = json.loads((ROOT / "chart-app.json").read_text())
        self.assertEqual(config["helm-values"], {"enabled": False})
        managers = [cm for cm in config["customManagers"]
                    if "values\\.yaml" in cm["managerFilePatterns"][0]]
        self.assertTrue(managers[0]["matchStrings"][0].startswith("repository:"))
        self.assertEqual(config["bumpVersions"][0]["bumpType"], "patch")
        rules = config["packageRules"]
        route_b = rules[0]
        self.assertEqual(route_b["matchManagers"], ["custom.regex"])
        self.assertEqual(route_b["matchFileNames"], ["charts/**"])
        self.assertIs(route_b["automerge"], True)
        self.assertIs(route_b["platformAutomerge"], False)
        # chart major の手動レビューは、automerge する経路 B ルールより後に置く。
        chart_major = rules[1]
        self.assertEqual(chart_major["matchFileNames"], ["charts/**"])
        self.assertEqual(chart_major["matchUpdateTypes"], ["major"])
        self.assertIs(chart_major["automerge"], False)

    def test_node_track_preset_tracks_latest_stable_without_noops(self):
        config = json.loads((ROOT / "node-track.json").read_text())
        rules = config["packageRules"]
        self.assertEqual(len(rules), 3)
        for rule in rules:
            self.assertNotIn("enabled", rule)
            self.assertNotIn("ignoreUnstable", rule)
        latest = rules[0]
        self.assertEqual(latest["matchPackageNames"], ["node", "@types/node"])
        self.assertEqual(latest["versioning"], "npm")
        self.assertIs(latest["separateMajorMinor"], False)
        self.assertIs(latest["automerge"], True)
        security = rules[1]
        self.assertEqual(security["matchPackageNames"], ["node"])
        self.assertEqual(security["minimumReleaseAge"], "0 days")
        self.assertEqual(security["minimumReleaseAgeBehaviour"], "timestamp-optional")
        variant = rules[2]
        self.assertEqual(variant["matchDatasources"], ["docker"])
        self.assertIn("versionCompatibility", variant)

    def test_go_toolchain_preset_groups_go_updates_without_automerge(self):
        config = json.loads((ROOT / "go-toolchain.json").read_text())
        manager = config["customManagers"][0]
        self.assertEqual(manager["managerFilePatterns"], ["/go\\.mod$/"])
        self.assertEqual(manager["depNameTemplate"], "golang")
        self.assertEqual(manager["datasourceTemplate"], "golang-version")
        group = config["packageRules"][0]
        self.assertEqual(group["matchDepNames"], ["go", "toolchain", "golang"])
        self.assertEqual(group["groupName"], "golang version")
        self.assertEqual(group["commitMessageTopic"], "Go version")
        self.assertEqual(group["semanticCommitType"], "fix")
        self.assertNotIn("automerge", group)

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
