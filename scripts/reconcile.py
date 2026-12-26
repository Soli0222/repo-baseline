#!/usr/bin/env python3
"""Reconcile repository settings for repositories tagged with the baseline topic.

Only the settings listed in baseline.yaml are compared and updated. Repository
creation, deletion, rename, archive, visibility and topics are out of scope.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "baseline.yaml"
API = os.environ.get("GITHUB_API_URL", "https://api.github.com")

SETTINGS = {
    "allow_auto_merge": bool,
    "allow_merge_commit": bool,
    "allow_rebase_merge": bool,
    "allow_squash_merge": bool,
    "allow_update_branch": bool,
    "delete_branch_on_merge": bool,
    "squash_merge_commit_message": {"PR_BODY", "COMMIT_MESSAGES", "BLANK"},
    "squash_merge_commit_title": {"PR_TITLE", "COMMIT_OR_PR_TITLE"},
}
SECURITY = {"secret_scanning", "secret_scanning_push_protection"}
UNKNOWN = object()
GITHUB_ACTIONS_APP = 15368


class ConfigError(ValueError):
    pass


def validate_settings(value, where):
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: mapping required")
    for key, item in value.items():
        if key == "security_and_analysis":
            if not isinstance(item, dict) or set(item) - SECURITY:
                raise ConfigError(f"{where}.security_and_analysis: unknown keys")
            if any(v not in ("enabled", "disabled") for v in item.values()):
                raise ConfigError(f"{where}.security_and_analysis: enabled or disabled required")
            continue
        rule = SETTINGS.get(key)
        if rule is None:
            raise ConfigError(f"{where}.{key}: unsupported setting")
        if rule is bool and type(item) is not bool:
            raise ConfigError(f"{where}.{key}: boolean required")
        if isinstance(rule, set) and (not isinstance(item, str) or item not in rule):
            raise ConfigError(f"{where}.{key}: unsupported value")


def load_config(path=CONFIG):
    config = yaml.safe_load(Path(path).read_text())
    keys = {"owner", "topic", "settings", "security_and_analysis", "required_checks", "actions_bypass", "overrides"}
    if not isinstance(config, dict) or set(config) - keys:
        raise ConfigError("baseline.yaml: unknown or missing top-level keys")
    for key in ("owner", "topic"):
        if not isinstance(config.get(key), str) or not config[key]:
            raise ConfigError(f"baseline.yaml: {key} required")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}", config["owner"]):
        raise ConfigError("baseline.yaml: invalid owner")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", config["topic"]):
        raise ConfigError("baseline.yaml: invalid topic")
    validate_settings(config.get("settings", {}), "settings")
    if "security_and_analysis" in config.get("settings", {}):
        raise ConfigError("security_and_analysis must be a top-level key")
    validate_settings({"security_and_analysis": config.get("security_and_analysis", {})}, "baseline")
    required_checks = config.get("required_checks", {})
    if not isinstance(required_checks, dict):
        raise ConfigError("required_checks: mapping required")
    for name, entry in required_checks.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
            raise ConfigError("required_checks: invalid repository name")
        if isinstance(entry, list):
            entry = {"branch": "main", "checks": entry}
        if (not isinstance(entry, dict) or set(entry) != {"branch", "checks"}
                or entry["branch"] not in ("main", "master")):
            raise ConfigError(f"required_checks.{name}: expected a check list or branch (main/master) and checks")
        contexts = entry["checks"]
        if (not isinstance(contexts, list) or not contexts
                or any(not isinstance(c, str) or not c.isprintable() or not c.strip() for c in contexts)
                or len(set(contexts)) != len(contexts)):
            raise ConfigError(f"required_checks.{name}: non-empty list of unique check names required")
        required_checks[name] = entry
    config["required_checks"] = required_checks
    actions_bypass = config.get("actions_bypass") or []
    if (not isinstance(actions_bypass, list) or any(not isinstance(n, str) for n in actions_bypass)
            or len(set(actions_bypass)) != len(actions_bypass)):
        raise ConfigError("actions_bypass: list of unique repository names required")
    unknown = sorted(set(actions_bypass) - set(required_checks))
    if unknown:
        raise ConfigError(f"actions_bypass: not in required_checks: {', '.join(unknown)}")
    config["actions_bypass"] = actions_bypass
    overrides = config.get("overrides") or {}
    if not isinstance(overrides, dict):
        raise ConfigError("overrides: mapping required")
    for name, value in overrides.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
            raise ConfigError("overrides: invalid repository name")
        validate_settings(value, f"overrides.{name}")
    config["overrides"] = overrides
    return config


def desired(config, repo):
    """Return (settings, security) expected for a repository."""
    override = config["overrides"].get(repo["name"], {})
    settings = {**config.get("settings", {}), **{k: v for k, v in override.items() if k != "security_and_analysis"}}
    security = {}
    # Secret scanning is only available without GitHub Advanced Security on public repositories.
    if repo.get("visibility") == "public":
        security = {**config.get("security_and_analysis", {}), **override.get("security_and_analysis", {})}
    return settings, security


def current_security(repo, key):
    analysis = repo.get("security_and_analysis")
    if not isinstance(analysis, dict):
        return UNKNOWN
    return (analysis.get(key) or {}).get("status", UNKNOWN)


def diff(config, repo):
    """Return a list of (field, current, wanted); current may be UNKNOWN."""
    settings, security = desired(config, repo)
    changes = []
    for key, wanted in sorted(settings.items()):
        current = repo.get(key, UNKNOWN)
        if current != wanted:
            changes.append((key, current, wanted))
    for key, wanted in sorted(security.items()):
        current = current_security(repo, key)
        if current != wanted:
            changes.append((f"security_and_analysis.{key}", current, wanted))
    return changes


def patch_body(changes):
    body = {}
    for field, _, wanted in changes:
        if field.startswith("security_and_analysis."):
            body.setdefault("security_and_analysis", {})[field.split(".", 1)[1]] = {"status": wanted}
        else:
            body[field] = wanted
    return body


def next_link(header):
    for part in (header or "").split(","):
        match = re.match(r'\s*<([^>]+)>;\s*rel="next"', part)
        if match:
            return match.group(1)
    return None


class GitHub:
    def __init__(self, token):
        self.token = token

    def request(self, method, url, body=None):
        if not url.startswith("http"):
            url = API + url
        request = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json",
                     "User-Agent": "repo-baseline"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read()
            return (json.loads(payload) if payload else None), response.headers

    def paginate(self, url, key=None):
        while url:
            data, headers = self.request("GET", url)
            yield from (data[key] if key else data)
            url = next_link(headers.get("Link"))


def owned_repositories(github, config):
    try:
        repos = list(github.paginate("/installation/repositories?per_page=100", "repositories"))
    except urllib.error.HTTPError as error:
        if error.code not in (401, 403, 404):
            raise
        # Not an installation token (e.g. a local user token): list owned repositories instead.
        repos = list(github.paginate("/user/repos?affiliation=owner&per_page=100"))
    return sorted((r for r in repos
                   if r["owner"]["login"].lower() == config["owner"].lower()
                   and not r.get("archived")),
                  key=lambda r: r["name"].lower())


def is_target(repo, config):
    return (repo["owner"]["login"].lower() == config["owner"].lower()
            and not repo.get("archived")
            and config["topic"] in (repo.get("topics") or []))


def target_repositories(github, config):
    return [r for r in owned_repositories(github, config) if is_target(r, config)]


def write_report(lines):
    report = "\n".join(lines)
    print(report)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as handle:
            handle.write(report + "\n")


def verify_update(github, path, matches):
    # A GET can briefly return pre-update data. Retry reads, never writes.
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
        actual, _ = github.request("GET", path)
        if matches(actual):
            return True
    return False


def branch_ruleset(branch, contexts, actions_bypass=False):
    # GITHUB_TOKEN acts as the GitHub Actions app, so this lets workflows commit back to the branch.
    bypass = [{"actor_id": GITHUB_ACTIONS_APP, "actor_type": "Integration", "bypass_mode": "always"}]
    return {
        "name": f"baseline-protect-{branch}",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": bypass if actions_bypass else [],
        "conditions": {"ref_name": {"include": [f"refs/heads/{branch}"], "exclude": []}},
        "rules": [
            {"type": "deletion"},
            {"type": "non_fast_forward"},
            {"type": "pull_request", "parameters": {
                "allowed_merge_methods": ["squash"],
                "required_approving_review_count": 0,
                "require_code_owner_review": False,
                "dismiss_stale_reviews_on_push": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
            }},
            {"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": False,
                "required_status_checks": [
                    {"context": context, "integration_id": GITHUB_ACTIONS_APP} for context in contexts
                ],
            }},
        ],
    }


def ruleset_state(ruleset):
    # The API can reorder rules and checks and omit optional default values.
    rules = []
    for rule in ruleset["rules"]:
        kind = rule["type"]
        parameters = dict(rule.get("parameters") or {})
        if kind == "pull_request":
            parameters.setdefault("required_reviewers", [])
            parameters.setdefault("require_extra_approval_for_unattributed_changes", True)
        elif kind == "required_status_checks":
            parameters.setdefault("do_not_enforce_on_create", False)
            parameters["required_status_checks"] = sorted(
                parameters["required_status_checks"], key=lambda check: check["context"])
        rules.append((kind, parameters))
    return (
        ruleset["name"], ruleset["target"], ruleset["enforcement"],
        sorted(({k: actor.get(k) for k in ("actor_id", "actor_type", "bypass_mode")}
                for actor in ruleset.get("bypass_actors", [])),
               key=lambda actor: (str(actor["actor_type"]), str(actor["actor_id"]))),
        ruleset.get("conditions"),
        sorted(rules, key=lambda rule: rule[0]),
    )


def reconcile_ruleset(github, repo_path, wanted, apply):
    collection = f"{repo_path}/rulesets"
    name = wanted["name"]
    existing = [rule for rule in github.paginate(f"{collection}?includes_parents=false&per_page=100")
                if rule["name"] == name]
    if existing and (len(existing) != 1 or existing[0]["target"] != "branch"
                     or existing[0]["source_type"] != "Repository"):
        return "conflict", "error: conflicting ruleset name"
    wanted_state = ruleset_state(wanted)
    current = "missing"
    if existing:
        path = f"{collection}/{existing[0]['id']}"
        actual, _ = github.request("GET", path)
        if actual["name"] != name or actual["target"] != "branch":
            return "conflict", "error: conflicting ruleset name"
        if ruleset_state(actual) == wanted_state:
            return None
        current = "different"
    if not apply:
        return current, "planned"
    if existing:
        github.request("PUT", path, wanted)
    else:
        created, _ = github.request("POST", collection, wanted)
        path = f"{collection}/{created['id']}"
    verified = verify_update(github, path, lambda actual: ruleset_state(actual) == wanted_state)
    return current, "verified" if verified else "error: differences remain"


def show(value):
    return "?" if value is UNKNOWN else json.dumps(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="update repositories (default: dry-run)")
    parser.add_argument("--topic", help="override the topic from baseline.yaml")
    parser.add_argument("--validate", action="store_true", help="only validate baseline.yaml")
    args = parser.parse_args(argv)

    config = load_config()
    if args.topic:
        if args.apply:
            raise ConfigError("--topic is only allowed in dry-run mode")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", args.topic):
            raise ConfigError("invalid --topic")
        config["topic"] = args.topic
    if args.validate:
        print("baseline.yaml is valid")
        return 0
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ConfigError("GITHUB_TOKEN is required")
    github = GitHub(token)

    mode = "apply" if args.apply else "dry-run"
    lines = [f"## reconcile ({mode}, topic: `{config['topic']}`)", "",
             "| repository | field | current | wanted | result |", "|---|---|---|---|---|"]
    repos = target_repositories(github, config)
    failures = 0
    drifted = 0
    for summary in repos:
        name = summary["name"]
        path = f"/repos/{config['owner']}/{name}"
        try:
            repo, _ = github.request("GET", path)
            if not is_target(repo, config):
                lines.append(f"| {name} | - | - | - | skipped: no longer a target |")
                continue
            changes = diff(config, repo)
            if changes:
                drifted += 1
                result = "planned"
                if args.apply:
                    github.request("PATCH", path, patch_body(changes))
                    verified = verify_update(github, path, lambda actual: not diff(config, actual))
                    result = "verified" if verified else "error: differences remain"
                    failures += not verified
                for field, current, wanted in changes:
                    lines.append(f"| {name} | {field} | {show(current)} | {show(wanted)} | {result} |")

            entry = config["required_checks"].get(name)
            if entry:
                branch = entry["branch"]
                wanted = branch_ruleset(branch, entry["checks"], name in config["actions_bypass"])
                field = f"ruleset.{wanted['name']}"
                if repo.get("visibility") != "public":
                    lines.append(f"| {name} | {field} | - | - | skipped: non-public repository |")
                elif repo.get("default_branch") != branch:
                    lines.append(f"| {name} | {field} | - | - | skipped: default branch is not {branch} |")
                else:
                    change = reconcile_ruleset(github, path, wanted, args.apply)
                    if change:
                        current, result = change
                        drifted += not changes
                        failures += result.startswith("error:")
                        lines.append(f"| {name} | {field} | {current} | active on {branch} | {result} |")
        except urllib.error.HTTPError as error:
            failures += 1
            # Response bodies are not echoed; they are not needed to locate the failure.
            lines.append(f"| {name} | - | - | - | error: HTTP {error.code} |")
        except (urllib.error.URLError, TimeoutError):
            failures += 1
            lines.append(f"| {name} | - | - | - | error: network failure |")
    lines += ["", f"targets: {len(repos)}, with differences: {drifted}, errors: {failures}"]
    write_report(lines)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
    except urllib.error.HTTPError as error:
        print(f"error: GitHub HTTP {error.code}", file=sys.stderr)
        sys.exit(1)
    except (urllib.error.URLError, TimeoutError):
        print("error: network failure", file=sys.stderr)
        sys.exit(1)
