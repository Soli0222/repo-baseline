import base64
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import chart_prs

REPOSITORY = "Soli0222/emoji-renderer"
FILE = "charts/emoji-renderer/Chart.yaml"
TEXT = 'apiVersion: v2\nname: emoji-renderer\nversion: 0.1.0\nappVersion: "1.0.0"\n'
POD = 'apiVersion: v1\nkind: Pod\nmetadata:\n  name: sample\nspec:\n  containers:\n    - name: app\n      image: "example/app:{{ .Chart.AppVersion }}"\n'
CONFIG = {"name": "emoji-renderer", "directory": "charts/emoji-renderer", "oci": "oci://ghcr.io/soli0222/charts"}
VIEW = {"headRefOid": "generated1", "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}


def encoded(text):
    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}


def missing():
    raise urllib.error.HTTPError("http://fixture", 404, "not found", {}, None)


def workflow(branch="main", enabled=True, kind="chart-release"):
    return f"""on:
  push:
    branches: [{branch}]
    paths: ['charts/**']
jobs:
  publish:
    uses: Soli0222/shared-workflows/.github/workflows/{kind}.yaml@v2.1.0
    with:
      chart-bump-via-pr: {str(enabled).lower()}
"""


class Fake:
    """An API fixture with immutable snapshots and non-force ref updates."""
    def __init__(self, branch="main"):
        self.branch = branch
        self.snapshots = {"base": {FILE: TEXT, "README.md": "unchanged"}}
        self.parents = {"base": []}
        self.refs = {branch: "base"}
        self.prs = []
        self.workflows = {"chart-release.yaml": workflow(branch)}
        self.writes = []
        self.fail_pr_once = False

    def ancestors(self, sha):
        result = {sha}
        for parent in self.parents[sha]:
            result.update(self.ancestors(parent))
        return result

    def paginate(self, url):
        return iter(self.request("GET", url)[0])

    def request(self, method, url, body=None):
        prefix = f"/repos/{REPOSITORY}"
        parsed = urllib.parse.urlsplit(url)
        path = parsed.path.removeprefix(prefix)
        query = urllib.parse.parse_qs(parsed.query)
        if method != "GET":
            self.writes.append((method, path, deepcopy(body)))
        if path == "/pulls":
            if method == "GET":
                state = query["state"][0]
                return [pr for pr in self.prs if pr["state"] == state], {}
            if self.fail_pr_once:
                self.fail_pr_once = False
                raise urllib.error.URLError("fixture: interrupted after branch creation")
            pr = {
                "number": 42, "state": "open", "draft": False,
                "user": {"type": "Bot", "login": "release-app[bot]"},
                "base": {"ref": body["base"], "sha": self.refs[self.branch], "repo": {"full_name": REPOSITORY}},
                "head": {"ref": body["head"], "sha": self.refs[body["head"]], "repo": {"full_name": REPOSITORY}},
            }
            self.prs.append(pr)
            return pr, {}
        if path.startswith("/pulls/") and method == "PATCH":
            return self.prs[0], {}
        if path == "/contents/.github/workflows":
            return [{"name": name, "path": f".github/workflows/{name}"} for name in self.workflows], {}
        if path.startswith("/contents/.github/workflows/"):
            return encoded(self.workflows[path.rsplit("/", 1)[1]]), {}
        if path.startswith("/contents/"):
            file = path.removeprefix("/contents/")
            sha = query["ref"][0]
            if file not in self.snapshots[sha]:
                missing()
            return encoded(self.snapshots[sha][file]), {}
        if path.startswith("/git/ref/heads/"):
            branch = urllib.parse.unquote(path.removeprefix("/git/ref/heads/"))
            if branch not in self.refs:
                missing()
            return {"object": {"sha": self.refs[branch]}}, {}
        if path.startswith("/git/trees/") and method == "GET":
            sha = path.removeprefix("/git/trees/")
            return {"tree": [{"path": file, "mode": "100644", "type": "blob", "sha": sha + "|" + file}
                             for file in self.snapshots[sha]], "truncated": False}, {}
        if path.startswith("/git/blobs/"):
            sha, file = path.removeprefix("/git/blobs/").split("|", 1)
            return encoded(self.snapshots[sha][file]), {}
        if path.startswith("/compare/"):
            base, head = path.removeprefix("/compare/").split("...")
            common = self.ancestors(base) & self.ancestors(head)
            ancestor = next(sha for sha in common if not any(
                sha != other and sha in self.ancestors(other) for other in common))
            before, after = self.snapshots[ancestor], self.snapshots[head]
            return {"merge_base_commit": {"sha": ancestor}, "files": [
                {"filename": file, "status": "modified" if file in before and file in after else "added"}
                for file in before.keys() | after.keys() if before.get(file) != after.get(file)]}, {}
        if path.startswith("/git/commits/") and method == "GET":
            return {"tree": {"sha": path.removeprefix("/git/commits/")}}, {}
        if path.startswith("/commits/"):
            return {"author": {"type": "Bot", "login": "release-app[bot]"}}, {}
        if path == "/git/trees" and method == "POST":
            snapshot = deepcopy(self.snapshots[body["base_tree"]])
            for item in body["tree"]:
                snapshot[item["path"]] = item["content"]
            self.pending_tree = snapshot
            return {"sha": "newtree"}, {}
        if path == "/git/commits" and method == "POST":
            sha = f"generated{len([key for key in self.snapshots if key.startswith('generated')]) + 1}"
            self.snapshots[sha] = deepcopy(self.pending_tree)
            self.parents[sha] = body["parents"]
            return {"sha": sha}, {}
        if path == "/git/refs":
            branch = body["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                raise AssertionError("attempt to overwrite existing ref")
            self.refs[branch] = body["sha"]
            return {}, {}
        if path.startswith("/git/refs/heads/"):
            branch = path.removeprefix("/git/refs/heads/")
            assert body["force"] is False
            assert self.refs[branch] in self.ancestors(body["sha"])
            self.refs[branch] = body["sha"]
            for pr in self.prs:
                if pr["head"]["ref"] == branch:
                    pr["head"]["sha"] = body["sha"]
                    pr["base"]["sha"] = self.refs[self.branch]
            return {}, {}
        raise AssertionError((method, url, body))


class ConfigurationTest(unittest.TestCase):
    def test_literal_configs_and_custom_chart_paths(self):
        self.assertEqual(chart_prs.chart_config({}, REPOSITORY), CONFIG)
        config = chart_prs.chart_config({"chart-name": "sample", "chart-dir": "charts/deploy/sample"}, REPOSITORY)
        self.assertEqual(config["name"], "sample")
        self.assertEqual(config["directory"], "charts/deploy/sample")
        self.assertEqual(chart_prs.chart_config({"chart-name-from-repository": True}, "Soli0222/Emoji_Renderer")["name"],
                         "emoji-renderer")
        for inputs in (
            {"chart-dir": "charts/../../elsewhere"}, {"chart-dir": "/tmp/chart"},
            {"chart-name": "${{ github.repository }}"}, {"chart-name": "Uppercase"},
            {"chart-name-from-repository": "true"}, {"oci-repository": "oci://other.example/charts"},
        ):
            with self.subTest(inputs=inputs), self.assertRaises(chart_prs.ConfigError):
                chart_prs.chart_config(inputs, REPOSITORY)

    def test_version_update_preserves_quotes_comments_and_other_bytes(self):
        for line in ("version: 0.1.0", 'version: "0.1.0" # keep', "version: '0.1.0'"):
            text = TEXT.replace("version: 0.1.0", line)
            self.assertEqual(chart_prs.bump(text), text.replace("0.1.0", "0.1.1"))
        for version in ("v1.0.0", "1.0.0-rc.1", "01.0.0"):
            with self.assertRaises(chart_prs.ConfigError):
                chart_prs.bump(TEXT.replace("0.1.0", version))
        with self.assertRaises(chart_prs.ConfigError):
            chart_prs.bump(TEXT + "version: 0.1.0\n")

    def test_discover_requires_all_entry_points_opted_in_and_a_push_publisher(self):
        for branch in ("main", "master"):
            github = Fake(branch)
            self.assertEqual(chart_prs.discover(github, REPOSITORY, "base", branch), CONFIG)
            github.workflows["release.yaml"] = workflow(branch, False, "release-pipeline")
            self.assertIsNone(chart_prs.discover(github, REPOSITORY, "base", branch))
            github.workflows["release.yaml"] = workflow(branch, True, "release-pipeline")
            self.assertEqual(chart_prs.discover(github, REPOSITORY, "base", branch), CONFIG)
            github.workflows["chart-release.yaml"] = workflow(branch).replace("charts/**", "docs/**")
            with self.assertRaisesRegex(chart_prs.ConfigError, "pushes"):
                chart_prs.discover(github, REPOSITORY, "base", branch)

    def test_discover_refuses_inconsistent_chart_options(self):
        github = Fake()
        github.workflows["retry.yaml"] = workflow(kind="release-retry") + "      chart-name: different\n"
        with self.assertRaisesRegex(chart_prs.ConfigError, "disagree"):
            chart_prs.discover(github, REPOSITORY, "base", "main")


@unittest.skipUnless(shutil.which("helm"), "Helm is required for package comparison")
class PackagingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        chart = self.root / "emoji-renderer"
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text(TEXT)
        (chart / "templates/pod.yaml").write_text(POD)
        subprocess.run(["helm", "package", str(chart), "--destination", str(self.root)],
                       check=True, stdout=subprocess.DEVNULL)
        self.fixture = self.root / "emoji-renderer-0.1.0.tgz"
        self.github = Fake()
        self.github.snapshots["base"][FILE] = TEXT.replace("1.0.0", "1.0.1")
        self.github.snapshots["base"]["charts/emoji-renderer/templates/pod.yaml"] = POD
        self.run = subprocess.run

    def tearDown(self):
        self.temp.cleanup()

    def transport(self, command, **kwargs):
        if command[:2] == ["helm", "pull"]:
            shutil.copy(self.fixture, Path(command[-1]) / self.fixture.name)
            return subprocess.CompletedProcess(command, 0)
        return self.run(command, **kwargs)

    def plan(self):
        with patch.object(chart_prs, "public_chart_exists", return_value=True), \
             patch.object(chart_prs.subprocess, "run", side_effect=self.transport):
            return chart_prs.plan(self.github, REPOSITORY, "base", CONFIG)

    def test_real_helm_packages_allow_only_appversion_changes(self):
        wanted = self.plan()
        self.assertEqual(wanted, {"file": FILE, "text": TEXT.replace("1.0.0", "1.0.1").replace("0.1.0", "0.1.1"),
                                  "mode": "100644"})
        self.assertEqual(self.github.writes, [])

    def test_identical_and_helmignored_changes_need_no_bump(self):
        self.github.snapshots["base"][FILE] = TEXT
        self.assertIsNone(self.plan())
        self.github.snapshots["base"]["charts/emoji-renderer/.helmignore"] = "ignored.txt\n.helmignore\n"
        self.github.snapshots["base"]["charts/emoji-renderer/ignored.txt"] = "not packaged"
        self.assertIsNone(self.plan())

    def test_substantive_metadata_and_template_changes_fail(self):
        self.github.snapshots["base"][FILE] += "description: changed\n"
        with self.assertRaisesRegex(chart_prs.ConfigError, "beyond appVersion"):
            self.plan()
        self.github.snapshots["base"][FILE] = TEXT
        self.github.snapshots["base"]["charts/emoji-renderer/templates/pod.yaml"] += "# changed\n"
        with self.assertRaisesRegex(chart_prs.ConfigError, "beyond appVersion"):
            self.plan()

    def test_unpublished_version_needs_no_pr_and_no_helm_calls(self):
        with patch.object(chart_prs, "public_chart_exists", return_value=False), \
             patch.object(chart_prs.subprocess, "run") as run:
            self.assertIsNone(chart_prs.plan(self.github, REPOSITORY, "base", CONFIG))
            run.assert_not_called()

    def test_truncated_trees_and_symlinks_fail(self):
        original = self.github.request

        def truncated(method, path, body=None):
            result, headers = original(method, path, body)
            if "/git/trees/" in path:
                result["truncated"] = True
            return result, headers

        with patch.object(self.github, "request", side_effect=truncated), self.assertRaisesRegex(chart_prs.ConfigError, "truncated"):
            chart_prs.plan(self.github, REPOSITORY, "base", CONFIG)


class ProcessTest(unittest.TestCase):
    def setUp(self):
        self.github = Fake()
        self.wanted = {"file": FILE, "text": chart_prs.bump(TEXT), "mode": "100644"}

    def process(self, operation="prs", apply=True, sha="base", branch="main"):
        return chart_prs.process(self.github, REPOSITORY, branch, sha, self.wanted,
                                 "release-app", operation, apply)

    def test_dry_run_does_not_write(self):
        self.assertIn("would create", self.process(apply=False))
        self.assertEqual(self.github.writes, [])
        self.process()
        self.github.writes.clear()
        self.assertIn("already current", self.process(apply=False))
        self.assertEqual(self.github.writes, [])

    def test_create_and_repeat_are_idempotent_on_main_and_master(self):
        for branch in ("main", "master"):
            self.github = Fake(branch)
            self.assertEqual(self.process(branch=branch), "#42: created")
            snapshot = self.github.snapshots["generated1"]
            self.assertEqual(snapshot, {FILE: self.wanted["text"], "README.md": "unchanged"})
            self.github.writes.clear()
            self.assertEqual(self.process(branch=branch), "#42: already current")
            self.assertEqual(self.github.writes, [])

    def test_update_preserves_new_base_and_uses_non_force_descendant_commit(self):
        self.process()
        self.github.snapshots["newbase"] = {FILE: TEXT.replace("1.0.0", "1.0.2"), "README.md": "new readme"}
        self.github.parents["newbase"] = ["base"]
        self.github.refs["main"] = "newbase"
        self.wanted["text"] = chart_prs.bump(self.github.snapshots["newbase"][FILE])
        self.assertIn("updated", self.process(sha="newbase"))
        self.assertEqual(self.github.parents["generated2"], ["newbase", "generated1"])
        self.assertEqual(self.github.snapshots["generated2"], {FILE: self.wanted["text"], "README.md": "new readme"})
        self.assertIn(("PATCH", "/git/refs/heads/chart-version--branches--main",
                       {"sha": "generated2", "force": False}), self.github.writes)
        self.assertEqual(chart_prs.version_only(self.github, REPOSITORY, "newbase", "generated2", FILE), self.wanted["text"])

    def test_merge_requires_checks_and_matches_the_verified_head(self):
        self.process()
        for apply in (False, True):
            with patch.object(chart_prs, "gh_json", return_value=VIEW), \
                 patch.object(chart_prs.subprocess, "run") as run:
                self.assertIn("merged" if apply else "would merge", self.process("merge", apply))
                if apply:
                    self.assertEqual(run.call_args.args[0], [
                        "gh", "pr", "merge", "42", "--repo", REPOSITORY, "--squash",
                        "--match-head-commit", "generated1"])
                else:
                    run.assert_not_called()
        for changes in (
            {"statusCheckRollup": []},
            {"statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}]},
            {"statusCheckRollup": [{"status": "IN_PROGRESS"}]},
            {"headRefOid": "different"},
            {"mergeStateStatus": "BLOCKED"},
        ):
            with patch.object(chart_prs, "gh_json", return_value={**VIEW, **changes}), \
                 patch.object(chart_prs.subprocess, "run") as run:
                self.assertIn("left open", self.process("merge"))
                run.assert_not_called()

    def test_unknown_merge_state_retries_reads_only(self):
        self.process()
        with patch.object(chart_prs, "gh_json", side_effect=[{**VIEW, "mergeStateStatus": "UNKNOWN"}, VIEW]), \
             patch.object(chart_prs.time, "sleep") as sleep, patch.object(chart_prs.subprocess, "run") as run:
            self.assertIn("merged", self.process("merge"))
            sleep.assert_called_once_with(1)
            run.assert_called_once()

    def test_stale_pr_and_moving_base_are_not_merged(self):
        self.process()
        self.wanted["text"] = self.wanted["text"].replace("1.0.0", "1.0.3")
        with patch.object(chart_prs, "gh_json") as view:
            self.assertIn("needs an update", self.process("merge"))
            view.assert_not_called()
        self.wanted["text"] = chart_prs.bump(TEXT)
        self.github.refs["main"] = "other"
        with patch.object(chart_prs, "gh_json", return_value=VIEW), patch.object(chart_prs.subprocess, "run") as run:
            self.assertIn("default branch changed", self.process("merge"))
            run.assert_not_called()

    def test_foreign_author_fork_and_draft_are_not_touched(self):
        self.process()
        original = deepcopy(self.github.prs[0])
        for change in ("author", "fork", "draft"):
            self.github.prs[0] = deepcopy(original)
            if change == "author":
                self.github.prs[0]["user"] = {"type": "User", "login": "release-app[bot]"}
            elif change == "fork":
                self.github.prs[0]["head"]["repo"]["full_name"] = "other/repo"
            else:
                self.github.prs[0]["draft"] = True
            self.github.writes.clear()
            with self.assertRaisesRegex(chart_prs.ConfigError, "not owned"):
                self.process()
            self.assertEqual(self.github.writes, [])

    def test_extra_changes_on_reserved_branch_are_not_overwritten_or_merged(self):
        self.process()
        for file, text in (("README.md", "malicious extra change"), (FILE, self.wanted["text"] + "description: extra\n")):
            original = deepcopy(self.github.snapshots["generated1"])
            self.github.snapshots["generated1"][file] = text
            self.github.writes.clear()
            for operation in ("prs", "merge"):
                with self.assertRaises(chart_prs.ConfigError):
                    self.process(operation)
            self.assertEqual(self.github.writes, [])
            self.github.snapshots["generated1"] = original

    def test_interrupted_pr_creation_can_resume_without_force_push(self):
        self.github.fail_pr_once = True
        with self.assertRaises(urllib.error.URLError):
            self.process()
        self.assertIn("created", self.process())
        self.assertEqual(len(self.github.prs), 1)
        self.assertEqual(len(self.github.refs), 2)
        self.assertEqual(self.github.parents["generated2"], ["base", "generated1"])

    def test_closed_pr_branch_is_left_for_operator(self):
        self.process()
        self.github.prs[0]["state"] = "closed"
        self.github.writes.clear()
        with self.assertRaisesRegex(chart_prs.ConfigError, "closed PR"):
            self.process()
        self.assertEqual(self.github.writes, [])


class RegistryTest(unittest.TestCase):
    def response(self, payload, headers=None):
        result = io.BytesIO(json.dumps(payload).encode())
        result.headers = headers or {}
        return result

    def test_pagination_and_manifest_check_include_unlisted_current_version(self):
        with patch.object(chart_prs.urllib.request, "urlopen", side_effect=[
            self.response({"token": "fixture"}),
            self.response({"tags": ["not-semver", "0.0.9"]}, {"Link": '</v2/soli0222/charts/emoji-renderer/tags/list?n=1&last=0.0.9>; rel="next"'}),
            self.response({"tags": ["0.1.0"]}),
            self.response({"schemaVersion": 2}),
        ]) as request:
            self.assertTrue(chart_prs.public_chart_exists(CONFIG["oci"], CONFIG["name"], "0.1.0"))
            self.assertIn("/manifests/0.1.0", request.call_args.args[0].full_url)
        with patch.object(chart_prs.urllib.request, "urlopen", side_effect=[
            self.response({"token": "fixture"}), self.response({"tags": []}), self.response({}),
        ]):
            self.assertTrue(chart_prs.public_chart_exists(CONFIG["oci"], CONFIG["name"], "0.1.0"))

    def test_registry_errors_never_become_bump_requests(self):
        error = lambda code: urllib.error.HTTPError("https://ghcr.io/fixture", code, "", {}, None)
        for code in (401, 403, 404):
            with patch.object(chart_prs.urllib.request, "urlopen", side_effect=error(code)):
                self.assertFalse(chart_prs.public_chart_exists(CONFIG["oci"], CONFIG["name"], "0.1.0"))
        for code in (403, 500):
            with patch.object(chart_prs.urllib.request, "urlopen", side_effect=[
                self.response({"token": "fixture"}), self.response({"tags": ["0.1.0"]}), error(code),
            ]), self.assertRaises(urllib.error.HTTPError):
                chart_prs.public_chart_exists(CONFIG["oci"], CONFIG["name"], "0.1.0")
        with patch.object(chart_prs.urllib.request, "urlopen", side_effect=[
            self.response({"token": "fixture"}), self.response({"tags": ["0.1.1"]}),
        ]), self.assertRaisesRegex(chart_prs.ConfigError, "newer than Git"):
            chart_prs.public_chart_exists(CONFIG["oci"], CONFIG["name"], "0.1.0")


class CliTest(unittest.TestCase):
    def test_actual_cli_default_is_read_only_and_uses_live_master(self):
        github = Fake("master")
        github.workflows = {"chart-release.yaml": workflow("master", False)}
        repo = {"name": "emoji-renderer", "owner": {"login": "Soli0222"}, "topics": ["repo-baseline"],
                "visibility": "public", "default_branch": "master", "archived": False}
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(("GET", self.path))
                if self.path == "/installation/repositories?per_page=100":
                    payload = {"repositories": [repo]}
                elif self.path == f"/repos/{REPOSITORY}":
                    payload = repo
                else:
                    payload, _ = github.request("GET", self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {**os.environ, "GITHUB_TOKEN": "fixture", "RELEASE_APP_SLUG": "release-app",
                   "GITHUB_API_URL": f"http://127.0.0.1:{server.server_port}", "GITHUB_STEP_SUMMARY": ""}
            result = subprocess.run([sys.executable, str(ROOT / "scripts/chart_prs.py"), "prs"],
                                    env=env, text=True, capture_output=True)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("dry-run", result.stdout)
        self.assertIn("not enrolled", result.stdout)
        self.assertIn("errors: 0", result.stdout)
        self.assertTrue(any(path.endswith("/git/ref/heads/master") for _, path in requests))
        self.assertEqual(github.writes, [])

    def test_main_targets_a_single_repository_and_rejects_unknown_names(self):
        repo = {"name": "summaly", "owner": {"login": "Soli0222"}, "topics": ["repo-baseline"],
                "visibility": "public", "default_branch": "master"}
        with patch.dict(os.environ, {"GITHUB_TOKEN": "fixture", "RELEASE_APP_SLUG": "release-app"}), \
             patch.object(chart_prs, "target_repositories", return_value=[
                 {"name": "emoji-renderer", "owner": {"login": "Soli0222"}, "topics": ["repo-baseline"],
                  "visibility": "public", "default_branch": "main"}, repo]), \
             patch.object(chart_prs.GitHub, "request", side_effect=[
                 (repo, {}), ({"object": {"sha": "base"}}, {})]), \
             patch.object(chart_prs, "discover", return_value=None) as discover, \
             patch.object(chart_prs, "write_report") as report:
            self.assertEqual(chart_prs.main(["prs", "--repository", "summaly"]), 0)
            discover.assert_called_once()
            self.assertIn("Soli0222/summaly", "\n".join(report.call_args.args[0]))
            for repository in ("unknown", "bad name", "summaly/../x"):
                with self.subTest(repository=repository), \
                     self.assertRaisesRegex(chart_prs.ConfigError, "repository"):
                    chart_prs.main(["prs", "--repository", repository])
            with self.assertRaisesRegex(chart_prs.ConfigError, "cannot be combined"):
                chart_prs.main(["prs", "--scope", "all", "--repository", "summaly"])
            self.assertEqual(discover.call_count, 1)

    def test_main_refreshes_archive_state_and_processes_opted_in_master(self):
        repo = {"name": "emoji-renderer", "owner": {"login": "Soli0222"}, "topics": ["repo-baseline"],
                "visibility": "public", "default_branch": "master"}
        for archived in (False, True):
            with patch.dict(os.environ, {"GITHUB_TOKEN": "fixture", "RELEASE_APP_SLUG": "release-app"}), \
                 patch.object(chart_prs, "target_repositories", return_value=[repo]), \
                 patch.object(chart_prs.GitHub, "request", side_effect=[
                     ({**repo, "archived": archived}, {}), ({"object": {"sha": "base"}}, {})]), \
                 patch.object(chart_prs, "discover", return_value=CONFIG) as discover, \
                 patch.object(chart_prs, "plan", return_value={"file": FILE, "text": chart_prs.bump(TEXT), "mode": "100644"}), \
                 patch.object(chart_prs, "process", return_value="would create chart-version PR") as process, \
                 patch.object(chart_prs, "write_report"):
                self.assertEqual(chart_prs.main(["prs"]), 0)
                if archived:
                    discover.assert_not_called()
                    process.assert_not_called()
                else:
                    self.assertEqual(discover.call_args.args[2:], ("base", "master"))
                    self.assertEqual(process.call_args.args[2:4], ("master", "base"))
                    self.assertIs(process.call_args.args[-1], False)


if __name__ == "__main__":
    unittest.main()
