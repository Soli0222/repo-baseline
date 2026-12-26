#!/usr/bin/env python3
"""Create release PRs or merge checked release PRs for managed repositories."""
import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse

import yaml

from reconcile import ConfigError, GitHub, ROOT, is_target, load_config, target_repositories, write_report

PILOT = "emoji-renderer"
LEGACY_APP = "pke-renovate"


def content(github, path, branch):
    try:
        data, _ = github.request("GET", f"{path}?ref={urllib.parse.quote(branch, safe='')}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    return base64.b64decode(data["content"]).decode()


def cutover_blockers(github, path, branch):
    files, _ = github.request("GET", f"{path}/contents/.github/workflows?ref={urllib.parse.quote(branch, safe='')}")
    blockers = []
    for file in files:
        if not file["name"].endswith((".yaml", ".yml")):
            continue
        text = content(github, f"{path}/contents/{file['path']}", branch)
        workflow = yaml.safe_load(text)
        jobs = (workflow or {}).get("jobs", {})
        if "RENOVATE_" in text or file["name"] in ("weekly-release.yaml", "weekly-release.yml"):
            blockers.append(file["name"])
            continue
        for job in jobs.values():
            uses = job.get("uses", "")
            if "/weekly-merge.yaml@" in uses or (
                "/release-pipeline.yaml@" in uses and not uses.split("@", 1)[1].startswith("v2.")
            ):
                blockers.append(file["name"])
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("googleapis/release-please-action@"):
                    if str(step.get("with", {}).get("skip-github-pull-request", "")).lower() != "true":
                        blockers.append(file["name"])
    return sorted(set(blockers))


def candidate(pr, branch, app):
    prefix = f"release-please--branches--{branch}"
    author = pr.get("author") or {}
    login = author.get("login", "").removeprefix("app/").removesuffix("[bot]")
    head = pr["headRefName"]
    return (
        not pr["isDraft"]
        and author.get("is_bot") is True
        and login in (app, LEGACY_APP)
        and (head == prefix or head.startswith(prefix + "--components--"))
    )


def not_ready(view):
    checks = view.get("statusCheckRollup") or []
    if not checks:
        return "no checks have been reported"
    for check in checks:
        if "status" in check:
            if check["status"] != "COMPLETED" or check.get("conclusion") not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                return "checks not successful"
        elif check.get("state") not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            return "checks not successful"
    if view.get("mergeStateStatus") != "CLEAN":
        return f"merge state is {view.get('mergeStateStatus')}"
    return None


def gh_json(*args):
    return json.loads(subprocess.check_output(["gh", *args], text=True))


def merge(repository, branch, app, apply):
    prs = gh_json("pr", "list", "--repo", repository, "--base", branch,
                  "--label", "autorelease: pending", "--state", "open",
                  "--json", "number,headRefName,isDraft,author")
    candidates = [pr for pr in prs if candidate(pr, branch, app)]
    if len(candidates) > 1:
        raise ConfigError(f"{repository}: multiple release PRs found")
    if not candidates:
        return "no pending release PR"
    number = str(candidates[0]["number"])
    # GitHub starts mergeability calculation on the first query after a base update.
    for delay in (0, 1, 2, 4):
        if delay:
            time.sleep(delay)
        view = gh_json("pr", "view", number, "--repo", repository,
                       "--json", "headRefOid,statusCheckRollup,mergeStateStatus")
        if view.get("mergeStateStatus") != "UNKNOWN":
            break
    reason = not_ready(view)
    if reason:
        return f"#{number}: left open ({reason})"
    if apply:
        subprocess.run(["gh", "pr", "merge", number, "--repo", repository,
                        "--squash", "--match-head-commit", view["headRefOid"]], check=True)
    return f"#{number}: {'merged' if apply else 'would merge'}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prs", "merge"))
    parser.add_argument("--scope", choices=("pilot", "all"), default="pilot")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ConfigError("GITHUB_TOKEN is required")
    app = os.environ.get("RELEASE_APP_SLUG")
    if args.operation == "merge" and not app:
        raise ConfigError("RELEASE_APP_SLUG is required")
    os.environ["GH_TOKEN"] = token
    config = load_config()
    github = GitHub(token)
    repos = target_repositories(github, config)
    if args.scope == "pilot":
        repos = [repo for repo in repos if repo["name"] == PILOT]
    if not repos:
        raise ConfigError("no managed repositories found for the selected scope")
    lines = [f"## release {args.operation} ({'apply' if args.apply else 'dry-run'})"]
    errors = 0
    for summary in repos:
        repository = f"{config['owner']}/{summary['name']}"
        path = f"/repos/{repository}"
        try:
            repo, _ = github.request("GET", path)
            if not is_target(repo, config):
                lines.append(f"- {repository}: no longer managed")
                continue
            branch = repo["default_branch"]
            if content(github, f"{path}/contents/release-please-config.json", branch) is None:
                lines.append(f"- {repository}: no release config")
                continue
            if args.apply:
                blockers = cutover_blockers(github, path, branch)
                if blockers:
                    raise ConfigError(f"legacy workflows block writes: {', '.join(blockers)}")
            if args.operation == "prs":
                subprocess.run(["node", str(ROOT / "scripts/release/prs.mjs"),
                                config["owner"], repo["name"], branch,
                                "apply" if args.apply else "dry-run"], check=True, cwd=ROOT)
                result = "release PR processing finished"
            else:
                result = merge(repository, branch, app, args.apply)
            lines.append(f"- {repository}: {result}")
        except urllib.error.HTTPError as error:
            errors += 1
            lines.append(f"- {repository}: HTTP {error.code}")
        except (ConfigError, subprocess.CalledProcessError, urllib.error.URLError, TimeoutError) as error:
            errors += 1
            lines.append(f"- {repository}: {error if isinstance(error, ConfigError) else type(error).__name__}")
    lines.append(f"\nerrors: {errors}")
    write_report(lines)
    return int(errors > 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
