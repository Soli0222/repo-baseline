import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import reconcile as r
from migrate_topics import migrated


def repository(name="example", **updates):
    repo = {
        "name": name, "owner": {"login": "Soli0222"}, "archived": False,
        "topics": ["repo-baseline"], "visibility": "public", "default_branch": "main",
        "allow_auto_merge": True, "allow_merge_commit": False,
        "allow_rebase_merge": False, "allow_squash_merge": True,
        "allow_update_branch": False, "delete_branch_on_merge": True,
        "squash_merge_commit_message": "COMMIT_MESSAGES",
        "squash_merge_commit_title": "COMMIT_OR_PR_TITLE",
        "security_and_analysis": {
            "secret_scanning": {"status": "enabled"},
            "secret_scanning_push_protection": {"status": "enabled"}},
    }
    repo.update(updates)
    return repo


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.config = r.load_config()

    def validate(self, config):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.yaml"
            path.write_text(yaml.safe_dump(config))
            return r.load_config(path)

    def test_exact_baseline(self):
        self.assertEqual(self.config["settings"], {
            "allow_auto_merge": True, "allow_merge_commit": False,
            "allow_rebase_merge": False, "allow_squash_merge": True,
            "allow_update_branch": False, "delete_branch_on_merge": True,
            "squash_merge_commit_message": "COMMIT_MESSAGES",
            "squash_merge_commit_title": "COMMIT_OR_PR_TITLE"})
        self.assertEqual(self.config["security_and_analysis"], {
            "secret_scanning": "enabled", "secret_scanning_push_protection": "enabled"})

    def test_actions_bypass_is_not_supported(self):
        self.assertNotIn("actions_bypass", self.config)
        raw = yaml.safe_load((ROOT / "baseline.yaml").read_text())
        for value in ([], ["sui"]):
            with self.subTest(value=value), self.assertRaises(r.ConfigError):
                self.validate({**raw, "actions_bypass": value})

    def test_correct_repo_has_no_diff(self):
        self.assertEqual(r.diff(self.config, repository()), [])

    def test_only_allowlisted_fields_in_patch(self):
        repo = repository(allow_merge_commit=True, description="user description",
                          homepage="https://example.com", has_issues=False, default_branch="develop")
        self.assertEqual(r.patch_body(r.diff(self.config, repo)), {"allow_merge_commit": False})

    def test_all_merge_settings_reconcile(self):
        repo = repository()
        for key in self.config["settings"]:
            repo.pop(key)
        body = r.patch_body(r.diff(self.config, repo))
        self.assertEqual(body, self.config["settings"])

    def test_public_security_patch(self):
        repo = repository(security_and_analysis={
            "secret_scanning": {"status": "disabled"},
            "secret_scanning_push_protection": {"status": "disabled"}})
        self.assertEqual(r.patch_body(r.diff(self.config, repo)), {
            "security_and_analysis": {
                "secret_scanning": {"status": "enabled"},
                "secret_scanning_push_protection": {"status": "enabled"}}})

    def test_private_security_is_untouched(self):
        for visibility in ("private", "internal", None):
            with self.subTest(visibility=visibility):
                repo = repository(visibility=visibility, security_and_analysis={})
                self.assertEqual(r.diff(self.config, repo), [])

    def test_security_exceptions(self):
        self.assertEqual(
            set(self.config["overrides"]), {"mk-stream", "spotify-nowplaying", "summaly", "pke"})
        self.assertEqual(r.desired(self.config, repository("summaly"))[1], self.config["security_and_analysis"])
        for name in ("mk-stream", "spotify-nowplaying"):
            with self.subTest(name=name):
                desired = r.desired(self.config, repository(name))[1]
                self.assertEqual(desired, {
                    "secret_scanning": "disabled", "secret_scanning_push_protection": "disabled"})

    def test_merge_methods_follow_effective_settings(self):
        self.assertEqual(r.merge_methods(r.desired(self.config, repository("summaly"))[0]), ["merge", "squash"])
        self.assertEqual(r.merge_methods(r.desired(self.config, repository("diary-cli"))[0]), ["squash"])
        self.assertEqual(r.patch_body(r.diff(self.config, repository("summaly"))), {"allow_merge_commit": True})
        with self.assertRaises(r.ConfigError):
            self.validate({**self.config, "overrides": {"summaly": {"allow_squash_merge": False}}})

    def test_auto_merge_enabled_with_pke_override(self):
        # 標準リポジトリは allow_auto_merge が基準値どおり true になり、pke だけ手動維持の false が残る。
        self.assertEqual(r.diff(self.config, repository()), [])
        self.assertIs(r.desired(self.config, repository("pke"))[0]["allow_auto_merge"], False)
        self.assertEqual(
            r.patch_body(r.diff(self.config, repository("pke", allow_auto_merge=True))),
            {"allow_auto_merge": False})
        self.assertEqual(r.diff(self.config, repository("pke", allow_auto_merge=False)), [])
        # Ruleset の allowed_merge_methods は allow_auto_merge を含まないため影響を受けない。
        self.assertEqual(r.merge_methods(r.desired(self.config, repository("pke"))[0]), ["squash"])
        self.assertEqual(r.merge_methods(r.desired(self.config, repository("summaly"))[0]), ["merge", "squash"])

    def test_unknown_security_is_reported(self):
        changes = r.diff(self.config, repository(security_and_analysis=None))
        self.assertEqual(len(changes), 2)
        self.assertTrue(all(change[1] is r.UNKNOWN for change in changes))
        self.assertEqual(r.show(r.UNKNOWN), "?")

    def test_invalid_configuration(self):
        cases = [
            {"visibility": "private"}, {"owner": "../other"}, {"topic": "bad topic"},
            {"settings": {"allow_squash_merge": "true"}},
            {"settings": {"description": "changed"}},
            {"settings": {"squash_merge_commit_title": []}},
            {"settings": {"security_and_analysis": {}}},
            {"security_and_analysis": {"secret_scanning": "yes"}},
            {"security_and_analysis": {"other_feature": "enabled"}},
            {"overrides": {"../other": {}}}, {"overrides": {"foo": None}},
            {"required_checks": None}, {"required_checks": []},
            {"required_checks": {"../other": ["test"]}},
            {"required_checks": {"example": "test"}}, {"required_checks": {"example": []}},
            {"required_checks": {"example": ["test", "test"]}},
            {"required_checks": {"example": ["\n"]}},
            {"required_checks": {"example": {"branch": "master"}}},
            {"required_checks": {"example": {"branch": "other", "checks": ["test"]}}},
            {"required_checks": {"example": {"branch": "master", "checks": []}}},
        ]
        for updates in cases:
            with self.subTest(updates=updates):
                with self.assertRaises(r.ConfigError):
                    self.validate({**self.config, **updates})

    def test_topic_migration_preserves_other_topics(self):
        self.assertEqual(migrated(["go", "renovate", "cli"], "repo-baseline"),
                         ["cli", "go", "repo-baseline"])
        self.assertEqual(migrated(["repo-baseline", "renovate"], "repo-baseline"),
                         ["repo-baseline"])

    def test_pagination_link(self):
        self.assertEqual(r.next_link('<https://api.github.com/p2>; rel="next", <p9>; rel="last"'),
                         "https://api.github.com/p2")
        self.assertIsNone(r.next_link(None))

    def test_user_token_fallback_and_filter(self):
        class Fake:
            def paginate(self, url, key=None):
                if key:
                    raise r.urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
                return iter([
                    repository("yes"), repository("archived", archived=True),
                    repository("unmanaged", topics=[]),
                    repository("other", owner={"login": "someone-else"}),
                    repository("fork", fork=True),
                ])
        self.assertEqual([x["name"] for x in r.target_repositories(Fake(), self.config)],
                         ["fork", "yes"])

    def test_server_errors_do_not_fall_back(self):
        class Fake:
            def paginate(self, url, key=None):
                raise r.urllib.error.HTTPError(url, 500, "Internal Error", {}, None)
        with self.assertRaises(r.urllib.error.HTTPError):
            r.target_repositories(Fake(), self.config)


class CLITests(unittest.TestCase):
    def setUp(self):
        self.repos = [repository()]
        self.calls = []
        self.fail_repo = None
        self.ignore_updates = False
        self.changed_target = None
        self.page_size = 100
        self.use_user_token = False
        self.stale_reads = 0
        self.stale_payload = None
        self.rulesets = {}
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.handle_request("GET")

            def do_PATCH(self):
                self.handle_request("PATCH")

            def do_PUT(self):
                self.handle_request("PUT")

            def do_POST(self):
                self.handle_request("POST")

            def handle_request(self, method):
                body = None
                if method != "GET":
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.calls.append((method, self.path, body))
                status, payload, headers = 200, {}, {}
                if self.path.startswith(("/installation/repositories?", "/user/repos?")):
                    if test.use_user_token and self.path.startswith("/installation/"):
                        status, payload = 403, {"message": "Forbidden"}
                    else:
                        page = 2 if "page=2" in self.path else 1
                        start = (page - 1) * test.page_size
                        repos = test.repos[start:start + test.page_size]
                        payload = repos if self.path.startswith("/user/") else {"repositories": repos}
                        if start + test.page_size < len(test.repos):
                            headers["Link"] = (
                                f'<http://127.0.0.1:{test.server.server_port}'
                                f'/installation/repositories?per_page=100&page=2>; rel="next"')
                else:
                    name = self.path.split("/")[3]
                    repo = next(x for x in test.repos if x["name"] == name)
                    if name == test.fail_repo:
                        status, payload = 403, {"message": "not printed"}
                    elif "/rulesets" in self.path:
                        rulesets = test.rulesets.setdefault(name, {})
                        suffix = self.path.split("/rulesets", 1)[1]
                        if method == "GET" and suffix.startswith("?"):
                            payload = [{key: rule[key] for key in ("id", "name", "target", "source_type")}
                                       for rule in rulesets.values()]
                        elif method == "POST":
                            rule_id = max(rulesets, default=0) + 1
                            payload = {**body, "id": rule_id, "source_type": "Repository"}
                            rulesets[rule_id] = payload
                            status = 201
                        else:
                            rule_id = int(suffix.removeprefix("/"))
                            if method == "PUT":
                                rulesets[rule_id] = {**rulesets[rule_id], **body}
                            payload = copy.deepcopy(rulesets[rule_id])
                            if method == "GET":
                                payload.get("bypass_actors", []).reverse()
                                payload["rules"].reverse()
                                for rule in payload["rules"]:
                                    if rule["type"] == "required_status_checks":
                                        rule["parameters"]["required_status_checks"].reverse()
                                    elif rule["type"] == "pull_request":
                                        rule["parameters"].get("allowed_merge_methods", []).reverse()
                                        rule["parameters"].setdefault("required_reviewers", [])
                                        rule["parameters"].setdefault(
                                            "require_extra_approval_for_unattributed_changes", True)
                    elif self.path.endswith("/topics"):
                        if method == "PUT" and not test.ignore_updates:
                            test.stale_payload = {"names": list(repo["topics"])}
                            repo["topics"] = body["names"]
                        payload = {"names": repo["topics"]}
                    else:
                        if method == "PATCH" and not test.ignore_updates:
                            test.stale_payload = copy.deepcopy(repo)
                            for key, value in body.items():
                                if isinstance(value, dict):
                                    repo.setdefault(key, {}).update(value)
                                else:
                                    repo[key] = value
                        payload = copy.deepcopy(repo)
                        if test.changed_target:
                            payload.update(test.changed_target)
                    if method == "GET" and test.stale_payload is not None and test.stale_reads:
                        payload = test.stale_payload
                        test.stale_reads -= 1
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def cli(self, *args, script="reconcile.py"):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary.md"
            env = {**os.environ, "GITHUB_TOKEN": "test-not-a-real-token",
                   "GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_port}",
                   "GITHUB_STEP_SUMMARY": str(summary)}
            result = subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args],
                                    env=env, text=True, capture_output=True, timeout=10)
            if summary.exists():
                self.assertEqual(summary.read_text(), result.stdout)
            return result

    def writes(self):
        return [(method, path, body) for method, path, body in self.calls if method != "GET"]

    def test_default_dry_run_never_writes(self):
        self.repos[0]["allow_merge_commit"] = True
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("targets: 1, with differences: 1, errors: 0", result.stdout)
        self.assertIn("planned", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_apply_and_repeat(self):
        self.repos[0]["allow_merge_commit"] = True
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified", result.stdout)
        self.assertEqual(self.writes(), [
            ("PATCH", "/repos/Soli0222/example", {"allow_merge_commit": False})])
        self.calls.clear()
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("with differences: 0", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_failed_update_is_not_success(self):
        self.repos[0]["allow_merge_commit"] = True
        self.ignore_updates = True
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("error: differences remain", result.stdout)
        self.assertEqual(len(self.writes()), 1)

    def test_ruleset_dry_run_create_and_repeat(self):
        self.repos = [repository("diary-cli"), repository("unconfigured", default_branch="master")]
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| diary-cli | ruleset.baseline-protect-main | missing |", result.stdout)
        self.assertIn("with differences: 1, errors: 0", result.stdout)
        self.assertEqual(self.writes(), [])
        self.assertFalse(any("/unconfigured/rulesets" in path for _, path, _ in self.calls))

        self.calls.clear()
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified", result.stdout)
        [(method, path, body)] = self.writes()
        self.assertEqual((method, path), ("POST", "/repos/Soli0222/diary-cli/rulesets"))
        self.assertEqual(body["name"], "baseline-protect-main")
        self.assertEqual(body["target"], "branch")
        self.assertEqual(body["enforcement"], "active")
        self.assertEqual(body["conditions"], {"ref_name": {"include": ["refs/heads/main"], "exclude": []}})
        self.assertEqual(body["bypass_actors"], [])
        rules = {rule["type"]: rule.get("parameters") for rule in body["rules"]}
        self.assertEqual(set(rules), {"deletion", "non_fast_forward", "pull_request", "required_status_checks"})
        reviews = rules["pull_request"]
        self.assertEqual(reviews["allowed_merge_methods"], ["squash"])
        self.assertEqual(reviews["required_approving_review_count"], 0)
        self.assertIs(reviews["require_code_owner_review"], False)
        statuses = rules["required_status_checks"]
        self.assertIs(statuses["strict_required_status_checks_policy"], False)
        self.assertCountEqual(statuses["required_status_checks"], [
            {"context": name, "integration_id": 15368} for name in ("lint", "test", "build")])
        self.calls.clear()
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("with differences: 0", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_ruleset_detects_non_default_review_parameter(self):
        self.repos = [repository("diary-cli")]
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        (ruleset,) = self.rulesets["diary-cli"].values()
        reviews = next(rule["parameters"] for rule in ruleset["rules"] if rule["type"] == "pull_request")
        reviews["require_extra_approval_for_unattributed_changes"] = False

        self.calls.clear()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| diary-cli | ruleset.baseline-protect-main | different | active on main | planned |",
                      result.stdout)
        self.assertIn("with differences: 1, errors: 0", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_ruleset_updates_only_the_managed_name(self):
        self.repos = [repository("shared-workflows")]
        baseline = {"id": 12, "name": "baseline-protect-main", "source_type": "Repository",
                    "target": "branch", "enforcement": "disabled", "rules": []}
        other = {**baseline, "id": 31, "name": "manual-ruleset"}
        self.rulesets["shared-workflows"] = {12: baseline, 31: other}
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| shared-workflows | ruleset.baseline-protect-main | different |", result.stdout)
        [(method, path, _)] = self.writes()
        self.assertEqual((method, path), ("PUT", "/repos/Soli0222/shared-workflows/rulesets/12"))
        self.assertEqual(self.rulesets["shared-workflows"][31], other)

    def test_ruleset_does_not_replace_same_named_tag_ruleset(self):
        self.repos = [repository("shared-workflows")]
        self.rulesets["shared-workflows"] = {
            12: {"id": 12, "name": "baseline-protect-main", "source_type": "Repository",
                 "target": "tag", "enforcement": "active", "rules": []}}
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("error: conflicting ruleset name", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_explicit_master_ruleset_create_and_repeat(self):
        self.repos = [repository("summaly", default_branch="master", allow_merge_commit=True)]
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| summaly | ruleset.baseline-protect-master | missing | active on master | verified |",
                      result.stdout)
        [(method, path, body)] = self.writes()
        self.assertEqual((method, path), ("POST", "/repos/Soli0222/summaly/rulesets"))
        self.assertEqual(body["conditions"]["ref_name"]["include"], ["refs/heads/master"])
        reviews = next(rule["parameters"] for rule in body["rules"] if rule["type"] == "pull_request")
        self.assertEqual(reviews["allowed_merge_methods"], ["merge", "squash"])
        statuses = next(rule["parameters"] for rule in body["rules"] if rule["type"] == "required_status_checks")
        self.assertCountEqual(statuses["required_status_checks"], [
            {"context": name, "integration_id": 15368}
            for name in ("test", "summaly-lint", "Container (linux/amd64)", "Container (linux/arm64)")])
        self.calls.clear()
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("with differences: 0", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_chart_rulesets_never_allow_bypass(self):
        self.repos = [repository("sui"), repository("summaly", default_branch="master", allow_merge_commit=True)]
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("with differences: 2, errors: 0", result.stdout)
        writes = self.writes()
        self.assertEqual([(m, p) for m, p, _ in writes], [
            ("POST", "/repos/Soli0222/sui/rulesets"), ("POST", "/repos/Soli0222/summaly/rulesets")])
        for _, _, body in writes:
            self.assertEqual(body["bypass_actors"], [])
        self.calls.clear()
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("with differences: 0, errors: 0", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_summaly_live_ruleset_allows_merge_commits_and_converges(self):
        # The ruleset as GitHub returned it before this change: squash only.
        live = json.loads((ROOT / "tests" / "fixtures" / "summaly-ruleset.json").read_text())
        self.repos = [repository("summaly", default_branch="master")]
        self.rulesets["summaly"] = {live["id"]: copy.deepcopy(live)}
        path = f"/repos/Soli0222/summaly/rulesets/{live['id']}"

        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| summaly | allow_merge_commit | false | true | planned |", result.stdout)
        self.assertIn("| summaly | ruleset.baseline-protect-master | different | active on master | planned |",
                      result.stdout)
        self.assertEqual(self.writes(), [])

        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        writes = self.writes()
        self.assertEqual([(m, p) for m, p, _ in writes], [("PATCH", "/repos/Soli0222/summaly"), ("PUT", path)])
        self.assertEqual(writes[0][2], {"allow_merge_commit": True})
        reviews = next(rule["parameters"] for rule in writes[1][2]["rules"] if rule["type"] == "pull_request")
        self.assertEqual(reviews["allowed_merge_methods"], ["merge", "squash"])
        stored = self.rulesets["summaly"][live["id"]]
        self.assertEqual(stored["bypass_actors"], [])
        self.assertEqual({rule["type"] for rule in stored["rules"]}, {rule["type"] for rule in live["rules"]})

        self.calls.clear()
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("with differences: 0, errors: 0", result.stdout)
        self.assertEqual(self.writes(), [])

        # Reverting the ruleset to squash only is reported again.
        reviews = next(rule["parameters"] for rule in stored["rules"] if rule["type"] == "pull_request")
        reviews["allowed_merge_methods"] = ["squash"]
        self.calls.clear()
        result = self.cli()
        self.assertIn("| summaly | ruleset.baseline-protect-master | different | active on master | planned |",
                      result.stdout)
        self.assertEqual(self.writes(), [])

    def test_bypass_drift_is_detected_and_removed(self):
        self.repos = [repository("sui"), repository("diary-cli")]
        self.assertEqual(self.cli("--apply").returncode, 0)
        (sui,) = self.rulesets["sui"].values()
        sui["bypass_actors"] = [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}]
        (diary,) = self.rulesets["diary-cli"].values()
        diary["bypass_actors"] = [{"actor_id": 15368, "actor_type": "Integration", "bypass_mode": "always"}]

        self.calls.clear()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| sui | ruleset.baseline-protect-main | different | active on main | planned |", result.stdout)
        self.assertIn("| diary-cli | ruleset.baseline-protect-main | different | active on main | planned |",
                      result.stdout)
        self.assertEqual(self.writes(), [])

        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(p for _, p, _ in self.writes()), [
            "/repos/Soli0222/diary-cli/rulesets/1", "/repos/Soli0222/sui/rulesets/1"])
        self.assertEqual(self.rulesets["sui"][1]["bypass_actors"], [])
        self.assertEqual(self.rulesets["diary-cli"][1]["bypass_actors"], [])
        self.calls.clear()
        result = self.cli()
        self.assertIn("with differences: 0, errors: 0", result.stdout)

    def test_ruleset_skips_private_and_non_main(self):
        self.repos = [repository("shared-workflows", visibility="private"),
                      repository("diary-cli", default_branch="master"),
                      repository("summaly", default_branch="main", allow_merge_commit=True)]
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped: non-public repository", result.stdout)
        self.assertIn("skipped: default branch is not main", result.stdout)
        self.assertIn("skipped: default branch is not master", result.stdout)
        self.assertFalse(any("/rulesets" in path for _, path, _ in self.calls))
        self.assertEqual(self.writes(), [])

    def test_apply_tolerates_stale_read_without_repeating_patch(self):
        self.repos[0]["allow_merge_commit"] = True
        self.stale_reads = 1
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified", result.stdout)
        self.assertEqual(len(self.writes()), 1)

    def test_private_and_override_apply(self):
        self.repos = [
            repository("private", visibility="private", security_and_analysis={}),
            repository("mk-stream"), repository("spotify-nowplaying")]
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("with differences: 2", result.stdout)
        writes = self.writes()
        self.assertEqual([(method, path) for method, path, _ in writes], [
            ("PATCH", "/repos/Soli0222/mk-stream"),
            ("POST", "/repos/Soli0222/mk-stream/rulesets"),
            ("PATCH", "/repos/Soli0222/spotify-nowplaying"),
            ("POST", "/repos/Soli0222/spotify-nowplaying/rulesets"),
        ])
        for method, _, body in writes:
            if method != "PATCH":
                continue
            self.assertEqual(body, {"security_and_analysis": {
                "secret_scanning": {"status": "disabled"},
                "secret_scanning_push_protection": {"status": "disabled"}}})

    def test_filter_and_pagination(self):
        self.page_size = 2
        self.repos = [repository("first"), repository("archived", archived=True),
                      repository("unmanaged", topics=[]), repository("fork", fork=True),
                      repository("foreign", owner={"login": "other"})]
        # Two pages are sufficient for this fixture.
        self.repos.pop()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("targets: 2", result.stdout)
        self.assertTrue(any("page=2" in path for _, path, _ in self.calls))
        self.assertEqual(self.writes(), [])

    def test_user_token_real_cli_fallback(self):
        self.use_user_token = True
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(path.startswith("/user/repos?") for _, path, _ in self.calls))

    def test_target_removed_since_listing(self):
        for updates in ({"archived": True}, {"topics": []},
                        {"owner": {"login": "other"}}):
            with self.subTest(updates=updates):
                self.changed_target = updates
                result = self.cli("--apply")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("skipped", result.stdout)
                self.assertEqual(self.writes(), [])

    def test_one_error_does_not_skip_other_repos(self):
        self.repos = [repository("bad"), repository("good", allow_merge_commit=True)]
        self.fail_repo = "bad"
        result = self.cli("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("HTTP 403", result.stdout)
        self.assertNotIn("not printed", result.stdout)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.writes()[0][1], "/repos/Soli0222/good")

    def test_topic_override_cannot_apply(self):
        result = self.cli("--topic", "renovate", "--apply")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.calls, [])

    def test_topic_migration_dry_run_apply_and_repeat(self):
        self.repos = [
            repository("one", topics=["renovate", "go"]),
            repository("both", topics=["renovate", "repo-baseline"]),
            repository("archived", topics=["renovate"], archived=True),
            repository("other", topics=["unrelated"])]
        result = self.cli(script="migrate_topics.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("targets: 2, errors: 0", result.stdout)
        self.assertEqual(self.writes(), [])
        result = self.cli("--apply", script="migrate_topics.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.writes()), 2)
        self.assertEqual(self.repos[0]["topics"], ["go", "repo-baseline"])
        self.assertEqual(self.repos[1]["topics"], ["repo-baseline"])
        self.calls.clear()
        result = self.cli("--apply", script="migrate_topics.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("targets: 0, errors: 0", result.stdout)
        self.assertEqual(self.writes(), [])

    def test_topic_migration_failed_verification(self):
        self.repos = [repository(topics=["renovate"])]
        self.ignore_updates = True
        result = self.cli("--apply", script="migrate_topics.py")
        self.assertEqual(result.returncode, 1)
        self.assertIn("error: topics differ", result.stdout)

    def test_topic_migration_tolerates_stale_read(self):
        self.repos = [repository(topics=["renovate"])]
        self.stale_reads = 1
        result = self.cli("--apply", script="migrate_topics.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified", result.stdout)
        self.assertEqual(len(self.writes()), 1)


if __name__ == "__main__":
    unittest.main()
