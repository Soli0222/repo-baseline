import base64
import contextlib
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import releases

PR = {
    "number": 42, "headRefName": "release-please--branches--main--components--app",
    "isDraft": False, "author": {"login": "release-app[bot]", "is_bot": True},
}
VIEW = {
    "headRefOid": "abc123", "mergeStateStatus": "CLEAN",
    "statusCheckRollup": [{"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
}


class Fake:
    def __init__(self, workflows):
        self.workflows = workflows

    def request(self, method, path):
        if "/.github/workflows?" in path:
            return [{"name": name, "path": f".github/workflows/{name}"} for name in self.workflows], {}
        name = path.split("/")[-1].split("?")[0]
        return {"content": base64.b64encode(self.workflows[name].encode()).decode()}, {}


class ReleasesTest(unittest.TestCase):
    def test_candidate_branch_and_authors(self):
        for branch in ("main", "master", "feature/release"):
            for suffix in ("", "--components--app"):
                for author in ("release-app[bot]", "app/release-app", "pke-renovate[bot]"):
                    pr = deepcopy(PR)
                    pr["headRefName"] = f"release-please--branches--{branch}{suffix}"
                    pr["author"]["login"] = author
                    self.assertTrue(releases.candidate(pr, branch, "release-app"))

    def test_unrelated_draft_and_human_are_not_candidates(self):
        for change in (
            {"isDraft": True},
            {"headRefName": "release-please--branches--main-other"},
            {"headRefName": "release-please--branches--master"},
            {"author": {"login": "release-app", "is_bot": False}},
            {"author": {"login": "other[bot]", "is_bot": True}},
        ):
            self.assertFalse(releases.candidate({**PR, **change}, "main", "release-app"))

    def test_checks_gate(self):
        self.assertIsNone(releases.not_ready(VIEW))
        for conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            view = {**VIEW, "statusCheckRollup": [{"status": "COMPLETED", "conclusion": conclusion}]}
            self.assertIsNone(releases.not_ready(view))
        for checks in (None, [], [{"status": "QUEUED", "conclusion": ""}],
                       [{"status": "IN_PROGRESS", "conclusion": "SUCCESS"}],
                       [{"status": "COMPLETED", "conclusion": "FAILURE"}],
                       [{"state": "PENDING"}], [{"state": "ERROR"}]):
            self.assertIsNotNone(releases.not_ready({**VIEW, "statusCheckRollup": checks}))
        self.assertIsNone(releases.not_ready({**VIEW, "statusCheckRollup": [{"state": "SUCCESS"}]}))
        for state in ("BEHIND", "DIRTY", "BLOCKED", "UNKNOWN"):
            self.assertIsNotNone(releases.not_ready({**VIEW, "mergeStateStatus": state}))

    def test_merge_matches_validated_sha(self):
        with patch.object(releases, "gh_json", side_effect=[[PR], VIEW]), patch.object(releases.subprocess, "run") as run:
            self.assertEqual(releases.merge("owner/app", "main", "release-app", True), "#42: merged")
            self.assertEqual(run.call_args.args[0], [
                "gh", "pr", "merge", "42", "--repo", "owner/app", "--squash", "--match-head-commit", "abc123"])

    def test_dry_run_never_merges(self):
        with patch.object(releases, "gh_json", side_effect=[[PR], VIEW]), patch.object(releases.subprocess, "run") as run:
            self.assertIn("would merge", releases.merge("owner/app", "main", "release-app", False))
            run.assert_not_called()

    def test_unknown_merge_state_retries_reads_only(self):
        unknown = {**VIEW, "mergeStateStatus": "UNKNOWN"}
        with patch.object(releases, "gh_json", side_effect=[[PR], unknown, unknown, VIEW]) as read, \
             patch.object(releases.subprocess, "run") as run, \
             patch.object(releases.time, "sleep") as sleep:
            self.assertIn("merged", releases.merge("owner/app", "main", "release-app", True))
            self.assertEqual(read.call_count, 4)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
            run.assert_called_once()
            self.assertIn("abc123", run.call_args.args[0])

    def test_persistent_unknown_state_leaves_open(self):
        unknown = {**VIEW, "mergeStateStatus": "UNKNOWN"}
        with patch.object(releases, "gh_json", side_effect=[[PR], unknown, unknown, unknown, unknown]), \
             patch.object(releases.subprocess, "run") as run, \
             patch.object(releases.time, "sleep"):
            self.assertIn("left open", releases.merge("owner/app", "main", "release-app", True))
            run.assert_not_called()

    def test_multiple_candidates_refused(self):
        with patch.object(releases, "gh_json", return_value=[PR, {**PR, "number": 43}]):
            with self.assertRaisesRegex(releases.ConfigError, "multiple"):
                releases.merge("owner/app", "main", "release-app", True)

    def test_no_candidates_and_unready_leave_open(self):
        with patch.object(releases, "gh_json", return_value=[]):
            self.assertIn("no pending", releases.merge("owner/app", "main", "release-app", True))
        with patch.object(releases, "gh_json", side_effect=[[PR], {**VIEW, "statusCheckRollup": []}]), patch.object(releases.subprocess, "run") as run:
            self.assertIn("left open", releases.merge("owner/app", "main", "release-app", True))
            run.assert_not_called()

    def test_cutover_blocks_old_workflows(self):
        for name, text in (
            ("weekly-release.yaml", "jobs: {}"),
            ("release.yml", "jobs:\n  release:\n    uses: Soli0222/shared-workflows/.github/workflows/release-pipeline.yaml@v1.4.0"),
            ("release.yaml", "jobs:\n  release:\n    steps:\n      - uses: googleapis/release-please-action@v5.0.4"),
            ("other.yaml", "jobs: {}\n# RENOVATE_PRIVATE_KEY"),
        ):
            with self.subTest(name=name, text=text):
                self.assertEqual(releases.cutover_blockers(Fake({name: text}), "/repos/owner/app", "main"), [name])

    def test_cutover_accepts_v2_and_release_only_action(self):
        workflows = {
            "release.yaml": "jobs:\n  release:\n    uses: Soli0222/shared-workflows/.github/workflows/release-pipeline.yaml@v2.0.0",
            "cli.yml": "jobs:\n  release:\n    steps:\n      - uses: googleapis/release-please-action@v5.0.4\n        with:\n          skip-github-pull-request: true",
            "ci.yaml": "jobs: {}",
            "README.md": "anything",
        }
        self.assertEqual(releases.cutover_blockers(Fake(workflows), "/repos/owner/app", "main"), [])

    def test_content_only_ignores_404(self):
        for code in (404, 403):
            with patch.object(Fake, "request", side_effect=urllib.error.HTTPError("url", code, "", {}, None)):
                if code == 404:
                    self.assertIsNone(releases.content(Fake({}), "/repos/o/r/contents/config", "feature/release"))
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        releases.content(Fake({}), "/repos/o/r/contents/config", "main")

    def test_select_repositories_scope_and_single_repository(self):
        repos = [{"name": "emoji-renderer"}, {"name": "summaly"}]
        self.assertEqual(releases.select_repositories(repos, None, None), [repos[0]])
        self.assertEqual(releases.select_repositories(repos, "pilot", None), [repos[0]])
        self.assertEqual(releases.select_repositories(repos, "all", None), repos)
        self.assertEqual(releases.select_repositories(repos, None, "summaly"), [repos[1]])

    def test_select_repositories_rejects_invalid_and_unmanaged_names(self):
        repos = [{"name": "emoji-renderer"}, {"name": "summaly"}]
        for repository in ("summaly/../x", "sp ace", "emoji renderer", "unknown", ""):
            with self.subTest(repository=repository), self.assertRaisesRegex(releases.ConfigError, "repository"):
                releases.select_repositories(repos, None, repository)
        with self.assertRaisesRegex(releases.ConfigError, "cannot be combined"):
            releases.select_repositories(repos, "all", "summaly")

    def test_prs_output_parses_the_last_json_line(self):
        output = releases.prs_output('noise\n{"repository":"o/r"}\n')
        self.assertEqual(output, {"repository": "o/r"})
        self.assertEqual(releases.prs_output(""), {})
        for stdout in ('not json\n', '{"repository": "o/r"}\ntail\n'):
            with self.assertRaises(releases.ConfigError):
                releases.prs_output(stdout)

    def test_prs_summary_reports_candidates_and_chart_bumps(self):
        charts = [{"branch": "release-please--branches--master", "path": "charts/summaly/Chart.yaml",
                   "from": "0.4.1", "to": "0.4.2"}]
        self.assertEqual(
            releases.prs_summary({"candidates": [{}, {}], "charts": charts}, False),
            "2 release PR candidate(s); chart version bump planned: charts/summaly/Chart.yaml 0.4.1 -> 0.4.2")
        self.assertEqual(releases.prs_summary({"candidates": []}, False), "no release PR candidates")
        self.assertEqual(
            releases.prs_summary({"pullRequests": [12, 13], "charts": charts}, True),
            "release PRs #12, #13; chart version bump: charts/summaly/Chart.yaml 0.4.1 -> 0.4.2")
        self.assertEqual(releases.prs_summary({"pullRequests": []}, True), "no release PR changes")

    def test_main_uses_live_default_branch_and_skips_missing_config(self):
        repo = {"name": "emoji-renderer", "owner": {"login": "Soli0222"},
                "topics": ["repo-baseline"], "default_branch": "master"}
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test"}), \
             patch.object(releases, "target_repositories", return_value=[repo]), \
             patch.object(releases.GitHub, "request", return_value=(repo, {})), \
             patch.object(releases, "content", return_value="{}"), \
             patch.object(releases.subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 0, stdout='{"repository":"Soli0222/emoji-renderer","candidates":[],"charts":[]}\n', stderr="")) as run, \
             patch.object(releases, "write_report") as report:
            self.assertEqual(releases.main(["prs"]), 0)
            self.assertEqual(run.call_args.args[0][-4:], ["Soli0222", "emoji-renderer", "master", "dry-run"])
            self.assertIn("no release PR candidates", "\n".join(report.call_args.args[0]))

    def test_main_targets_a_single_repository(self):
        repo = {"name": "summaly", "owner": {"login": "Soli0222"},
                "topics": ["repo-baseline"], "default_branch": "master"}
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test"}), \
             patch.object(releases, "target_repositories",
                          return_value=[{"name": "emoji-renderer", "owner": {"login": "Soli0222"},
                                         "topics": ["repo-baseline"], "default_branch": "main"}, repo]), \
             patch.object(releases.GitHub, "request", return_value=(repo, {})), \
             patch.object(releases, "content", return_value="{}"), \
             patch.object(releases.subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 0, stdout='{"repository":"Soli0222/summaly","candidates":[],"charts":[]}\n', stderr="")) as run, \
             patch.object(releases, "write_report") as report:
            self.assertEqual(releases.main(["prs", "--repository", "summaly"]), 0)
            self.assertEqual(run.call_args.args[0][-4:], ["Soli0222", "summaly", "master", "dry-run"])
            self.assertIn("summaly", "\n".join(report.call_args.args[0]))
            for argv in (["prs", "--repository", "unknown"], ["prs", "--repository", "bad name"],
                         ["prs", "--scope", "all", "--repository", "summaly"]):
                with self.subTest(argv=argv), self.assertRaisesRegex(releases.ConfigError, "repository"):
                    releases.main(argv)
            run.assert_called_once()

    def test_main_reports_node_failures_with_script_output(self):
        repo = {"name": "emoji-renderer", "owner": {"login": "Soli0222"},
                "topics": ["repo-baseline"], "default_branch": "main"}
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test"}), \
             patch.object(releases, "target_repositories", return_value=[repo]), \
             patch.object(releases.GitHub, "request", return_value=(repo, {})), \
             patch.object(releases, "content", return_value="{}"), \
             patch.object(releases.subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 1, stdout="", stderr="node boom\n")) as run, \
             patch.object(releases, "write_report"):
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(releases.main(["prs"]), 1)
                self.assertIn("node boom", errors.getvalue())
            run.assert_called_once()

    def test_main_apply_blocker_never_writes(self):
        repo = {"name": "emoji-renderer", "owner": {"login": "Soli0222"},
                "topics": ["repo-baseline"], "default_branch": "main"}
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test"}), \
             patch.object(releases, "target_repositories", return_value=[repo]), \
             patch.object(releases.GitHub, "request", return_value=(repo, {})), \
             patch.object(releases, "content", return_value="{}"), \
             patch.object(releases, "cutover_blockers", return_value=["weekly-release.yaml"]), \
             patch.object(releases.subprocess, "run") as run, \
             patch.object(releases, "write_report"):
            self.assertEqual(releases.main(["prs", "--apply"]), 1)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
