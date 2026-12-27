#!/usr/bin/env python3
"""Create release PRs or merge checked release PRs for managed repositories."""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse

import yaml

from reconcile import ConfigError, GitHub, ROOT, is_target, load_config, target_repositories, write_report

PILOT = "emoji-renderer"
LEGACY_APP = "pke-renovate"
REPOSITORY = re.compile(r"[a-zA-Z0-9_.-]+")


def select_repositories(repositories, scope, repository):
    """--repository targets exactly one managed repository; --scope targets a group."""
    if repository is not None:
        if scope is not None:
            raise ConfigError("--repository and --scope cannot be combined")
        if not REPOSITORY.fullmatch(repository):
            raise ConfigError(f"invalid repository name: {repository!r}")
        selected = [repo for repo in repositories if repo["name"] == repository]
        if len(selected) != 1:
            raise ConfigError(f"{repository} is not a managed repository")
        return selected
    if scope == "all":
        return list(repositories)
    # No explicit selection defaults to the pilot repository, as before.
    return [repo for repo in repositories if repo["name"] == PILOT]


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


def prs_output(stdout):
    lines = [line for line in stdout.splitlines() if line.strip()]
    try:
        return json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError as error:
        raise ConfigError(f"prs.mjs returned invalid output: {error}") from error


def prs_summary(output, apply):
    """One report line for the prs.mjs JSON result: PRs and chart version bumps."""
    charts = output.get("charts") or []
    bump = ", ".join(f"{chart['path']} {chart['from']} -> {chart['to']}" for chart in charts)
    if apply:
        numbers = ", ".join(f"#{number}" for number in output.get("pullRequests") or [])
        summary = f"release PRs {numbers}" if numbers else "no release PR changes"
        if bump:
            summary += f"; chart version bump: {bump}"
    else:
        count = len(output.get("candidates") or [])
        summary = f"{count} release PR candidate(s)" if count else "no release PR candidates"
        if bump:
            summary += f"; chart version bump planned: {bump}"
    return summary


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
    parser.add_argument("--scope", choices=("pilot", "all"),
                        help="target group; defaults to the pilot repository")
    parser.add_argument("--repository",
                        help="target this single managed repository instead of a scope group")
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
    repos = select_repositories(target_repositories(github, config), args.scope, args.repository)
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
                completed = subprocess.run(["node", str(ROOT / "scripts/release/prs.mjs"),
                                            config["owner"], repo["name"], branch,
                                            "apply" if args.apply else "dry-run"],
                                           cwd=ROOT, text=True, capture_output=True)
                if completed.returncode != 0:
                    # Surface the script's own logs before reporting the failure.
                    sys.stdout.write(completed.stdout)
                    sys.stderr.write(completed.stderr)
                    raise subprocess.CalledProcessError(completed.returncode, completed.args)
                result = prs_summary(prs_output(completed.stdout), args.apply)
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
