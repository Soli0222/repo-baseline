#!/usr/bin/env python3
"""Prepare chart-version PRs and merge only checked, version-only App PRs."""
import argparse
import base64
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

from reconcile import ConfigError, GitHub, is_target, load_config, next_link, target_repositories, write_report
from releases import content, gh_json, not_ready, select_repositories

VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
CALL = re.compile(
    r"Soli0222/shared-workflows/\.github/workflows/"
    r"(chart-release|release-pipeline|release-retry|publish-chart)\.yaml@[^ ]+"
)


def read_optional(github, path):
    try:
        return github.request("GET", path)[0]
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def chart_config(inputs, repository):
    for key in ("chart-name", "chart-dir", "oci-repository"):
        if not isinstance(inputs.get(key, ""), str) or "${{" in inputs.get(key, ""):
            raise ConfigError(f"{key} must be a literal string")
    normalize = inputs.get("chart-name-from-repository", False)
    if type(normalize) is not bool:
        raise ConfigError("chart-name-from-repository must be a literal boolean")
    owner, name = repository.split("/")
    chart = inputs.get("chart-name") or (
        re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:63].rstrip("-") if normalize else name)
    directory = inputs.get("chart-dir") or f"charts/{chart}"
    oci = inputs.get("oci-repository") or f"oci://ghcr.io/{owner.lower()}/charts"
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", chart):
        raise ConfigError("unsupported chart name")
    if (not re.fullmatch(r"charts/[a-zA-Z0-9_./-]+", directory)
            or any(p in ("", ".", "..") for p in directory.split("/"))):
        raise ConfigError("chart-dir must be a safe path below charts/")
    if oci != f"oci://ghcr.io/{owner.lower()}/charts":
        raise ConfigError("central chart PRs support only the owner's public GHCR charts")
    return {"name": chart, "directory": directory, "oci": oci}


def publication_on_push(workflow, branch, directory):
    events = workflow.get("on", workflow.get(True))
    if not isinstance(events, dict) or "push" not in events:
        return False
    push = events["push"] or {}
    return (
        isinstance(push, dict)
        and ("branches" not in push or branch in push["branches"])
        and "branches-ignore" not in push and "paths-ignore" not in push
        and ("paths" not in push or any(
            path in push["paths"] for path in ("charts/**", f"{directory}/**", f"{directory}/Chart.yaml")))
    )


def discover(github, repository, sha, branch):
    path = f"/repos/{repository}/contents/.github/workflows?ref={sha}"
    files = read_optional(github, path)
    if files is None:
        return None
    configs, publishers = [], []
    for file in files:
        if not file["name"].endswith((".yaml", ".yml")):
            continue
        workflow = yaml.safe_load(content(github, f"/repos/{repository}/contents/{file['path']}", sha)) or {}
        for job in workflow.get("jobs", {}).values():
            match = CALL.fullmatch(job.get("uses", ""))
            if not match:
                continue
            inputs = job.get("with", {})
            # Enrollment requires every publication entry point to stop committing back.
            if inputs.get("chart-bump-via-pr") is not True:
                return None
            config = chart_config(inputs, repository)
            configs.append(config)
            if match[1] == "chart-release":
                publishers.append(publication_on_push(workflow, branch, config["directory"]))
    if not configs:
        return None
    if any(config != configs[0] for config in configs):
        raise ConfigError("chart publication entry points disagree on the chart configuration")
    if not any(publishers):
        raise ConfigError("an opted-in chart-release workflow must publish Chart.yaml pushes on the default branch")
    return configs[0]


def bump(text):
    metadata = yaml.safe_load(text)
    version = str(metadata.get("version", ""))
    if not VERSION.fullmatch(version):
        raise ConfigError("chart version must be a plain x.y.z version")
    major, minor, patch = map(int, version.split("."))
    wanted = f"{major}.{minor}.{patch + 1}"
    pattern = rf"""(?m)^(version:[ \t]*)(["']?){re.escape(version)}\2([ \t]*(?:\#.*)?)$"""
    updated, count = re.subn(pattern, lambda m: f"{m[1]}{m[2]}{wanted}{m[2]}{m[3]}", text)
    if count != 1:
        raise ConfigError("Chart.yaml must have exactly one top-level version line")
    return updated


def archive_files(path, name):
    files = {}
    with tarfile.open(path, "r:gz") as archive:
        for entry in archive:
            if entry.isdir():
                continue
            parts = PurePosixPath(entry.name).parts
            if (not entry.isfile() or not parts or parts[0] != name
                    or any(part in (".", "..") for part in parts)):
                raise ConfigError("chart package contains an unsafe entry")
            if entry.name in files:
                raise ConfigError("chart package contains duplicate entries")
            files[entry.name] = archive.extractfile(entry).read()
    if f"{name}/Chart.yaml" not in files:
        raise ConfigError("chart package has no Chart.yaml")
    return files


def public_chart_exists(oci, name, version):
    registry_path = oci.removeprefix("oci://ghcr.io/") + "/" + name
    scope = urllib.parse.urlencode({"service": "ghcr.io", "scope": f"repository:{registry_path}:pull"})

    def request(url, token=None):
        headers = {"User-Agent": "repo-baseline", "Accept": "application/vnd.oci.image.manifest.v1+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
            return json.load(response), response.headers

    try:
        auth, _ = request(f"https://ghcr.io/token?{scope}")
    except urllib.error.HTTPError as error:
        if error.code in (401, 403, 404):
            return False
        raise
    token = auth["token"]
    url = f"https://ghcr.io/v2/{registry_path}/tags/list?n=1000"
    versions = []
    while url:
        try:
            data, headers = request(url, token)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 404):
                return False
            raise
        versions.extend(tuple(map(int, tag.split("."))) for tag in (data.get("tags") or [])
                        if VERSION.fullmatch(tag))
        link = next_link(headers.get("Link"))
        url = urllib.parse.urljoin(url, link) if link else None
        if url and (urllib.parse.urlsplit(url)._replace(query="").geturl()
                    != f"https://ghcr.io/v2/{registry_path}/tags/list"):
            raise ConfigError("unexpected registry pagination URL")
    if versions and max(versions) > tuple(map(int, version.split("."))):
        raise ConfigError("OCI has a chart version newer than Git; resolve the drift first")
    try:
        request(f"https://ghcr.io/v2/{registry_path}/manifests/{version}", token)
    except urllib.error.HTTPError as error:
        if error.code == 404 or (error.code in (401, 403) and not versions):
            return False
        raise
    return True


def plan(github, repository, sha, config):
    directory, name = config["directory"], config["name"]
    tree, _ = github.request("GET", f"/repos/{repository}/git/trees/{sha}?recursive=1")
    if tree.get("truncated"):
        raise ConfigError("repository tree was truncated")
    entries = [entry for entry in tree["tree"] if entry["path"].startswith(directory + "/")
               and entry["type"] != "tree"]
    if not entries:
        raise ConfigError("chart directory is missing")
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        chart = root / directory
        for entry in entries:
            if (entry["type"] != "blob" or entry["mode"] not in ("100644", "100755")
                    or any(part in (".", "..") for part in entry["path"].split("/"))):
                raise ConfigError("chart must contain only regular Git files")
            blob, _ = github.request("GET", f"/repos/{repository}/git/blobs/{entry['sha']}")
            if blob.get("encoding") != "base64":
                raise ConfigError("unsupported Git blob encoding")
            file = root / entry["path"]
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(base64.b64decode(blob["content"]))
            file.chmod(int(entry["mode"][-3:], 8))
        text = (chart / "Chart.yaml").read_text()
        metadata = yaml.safe_load(text)
        version = str(metadata.get("version", ""))
        if metadata.get("name") != name or not VERSION.fullmatch(version):
            raise ConfigError("chart name or version does not match the publication configuration")
        if not public_chart_exists(config["oci"], name, version):
            return None
        local, published = root / "local", root / "published"
        local.mkdir()
        published.mkdir()
        # Package both sides, rather than comparing the source with Helm-normalized metadata.
        subprocess.run(["helm", "package", str(chart), "--destination", str(local)],
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["helm", "pull", f"{config['oci']}/{name}", "--version", version,
                        "--destination", str(published)], check=True, stdout=subprocess.DEVNULL)
        package = f"{name}-{version}.tgz"
        current = archive_files(local / package, name)
        previous = archive_files(published / package, name)
        if current == previous:
            return None
        key = f"{name}/Chart.yaml"
        current_metadata = yaml.safe_load(current.pop(key))
        previous_metadata = yaml.safe_load(previous.pop(key))
        current_metadata.pop("appVersion", None)
        previous_metadata.pop("appVersion", None)
        if current != previous or current_metadata != previous_metadata:
            raise ConfigError("published chart differs beyond appVersion; bump the chart version in its source PR")
        mode = next(entry["mode"] for entry in entries if entry["path"] == directory + "/Chart.yaml")
        return {"file": directory + "/Chart.yaml", "text": bump(text), "mode": mode}


def owned(pr, repository, branch, head, app):
    return (
        pr["user"]["type"] == "Bot" and pr["user"]["login"] == f"{app}[bot]"
        and pr["head"]["ref"] == head and pr["head"]["repo"]["full_name"] == repository
        and pr["base"]["ref"] == branch and pr["base"]["repo"]["full_name"] == repository
        and not pr.get("draft")
    )


def version_only(github, repository, base, head, file):
    comparison, _ = github.request("GET", f"/repos/{repository}/compare/{base}...{head}")
    files = comparison.get("files") or []
    if len(files) != 1 or files[0]["filename"] != file or files[0]["status"] != "modified":
        raise ConfigError("reserved chart PR branch contains changes other than Chart.yaml")
    ancestor = comparison["merge_base_commit"]["sha"]
    before = content(github, f"/repos/{repository}/contents/{file}", ancestor)
    after = content(github, f"/repos/{repository}/contents/{file}", head)
    if before is None or after != bump(before):
        raise ConfigError("reserved chart PR branch is not a single patch-version change")
    return after


def process(github, repository, branch, sha, wanted, app, operation, apply):
    path = f"/repos/{repository}"
    head = f"chart-version--branches--{branch}"
    query = urllib.parse.urlencode({"state": "open", "base": branch, "head": f"{repository.split('/')[0]}:{head}"})
    prs = list(github.paginate(f"{path}/pulls?{query}"))
    if len(prs) > 1:
        raise ConfigError("multiple chart-version PRs found")
    pr = prs[0] if prs else None
    old_sha = None
    if pr:
        if not owned(pr, repository, branch, head, app):
            raise ConfigError("reserved chart PR is not owned by the release App")
        old_sha = pr["head"]["sha"]
        current = version_only(github, repository, pr["base"]["sha"], old_sha, wanted["file"])
    else:
        current = None
    if operation == "merge":
        if not pr:
            return "no pending chart-version PR"
        if current != wanted["text"]:
            return f"#{pr['number']}: left open (chart PR needs an update)"
        for delay in (0, 1, 2, 4):
            if delay:
                time.sleep(delay)
            view = gh_json("pr", "view", str(pr["number"]), "--repo", repository,
                           "--json", "headRefOid,statusCheckRollup,mergeStateStatus")
            if view.get("mergeStateStatus") != "UNKNOWN":
                break
        reason = not_ready(view)
        if view["headRefOid"] != old_sha:
            reason = "head changed during verification"
        if reason:
            return f"#{pr['number']}: left open ({reason})"
        ref, _ = github.request("GET", f"{path}/git/ref/heads/{urllib.parse.quote(branch, safe='')}")
        if ref["object"]["sha"] != sha:
            return f"#{pr['number']}: left open (default branch changed during verification)"
        if apply:
            subprocess.run(["gh", "pr", "merge", str(pr["number"]), "--repo", repository,
                            "--squash", "--match-head-commit", old_sha], check=True)
        return f"#{pr['number']}: {'merged' if apply else 'would merge'}"
    if pr and current == wanted["text"]:
        return f"#{pr['number']}: already current"
    ref = read_optional(github, f"{path}/git/ref/heads/{head}")
    if ref and not pr:
        closed = list(github.paginate(f"{path}/pulls?{urllib.parse.urlencode({'state': 'closed', 'head': repository.split('/')[0] + ':' + head})}"))
        if closed:
            raise ConfigError("reserved branch remains after a closed PR; remove it before creating another PR")
        old_sha = ref["object"]["sha"]
        commit, _ = github.request("GET", f"{path}/commits/{old_sha}")
        author = commit.get("author") or {}
        if author.get("type") != "Bot" or author.get("login") != f"{app}[bot]":
            raise ConfigError("orphaned chart branch is not owned by the release App")
        version_only(github, repository, sha, old_sha, wanted["file"])
    elif pr and (ref is None or ref["object"]["sha"] != old_sha):
        raise ConfigError("chart PR head changed during verification")
    if not apply:
        return "would update chart-version PR" if pr else "would create chart-version PR"
    base_ref, _ = github.request("GET", f"{path}/git/ref/heads/{urllib.parse.quote(branch, safe='')}")
    if base_ref["object"]["sha"] != sha:
        raise ConfigError("default branch changed; defer chart PR until the next run")
    commit, _ = github.request("GET", f"{path}/git/commits/{sha}")
    tree, _ = github.request("POST", f"{path}/git/trees", {
        "base_tree": commit["tree"]["sha"],
        "tree": [{"path": wanted["file"], "mode": wanted["mode"], "type": "blob", "content": wanted["text"]}],
    })
    parents = [sha]
    if old_sha and old_sha != sha:
        # Preserve the old head as a parent so ref updates never require a force push.
        parents.append(old_sha)
    version = yaml.safe_load(wanted["text"])["version"]
    title = f"chore(chart): bump chart version to {version}"
    commit, _ = github.request("POST", f"{path}/git/commits", {
        "message": title, "tree": tree["sha"], "parents": parents,
    })
    if ref:
        github.request("PATCH", f"{path}/git/refs/heads/{head}", {"sha": commit["sha"], "force": False})
    else:
        github.request("POST", f"{path}/git/refs", {"ref": f"refs/heads/{head}", "sha": commit["sha"]})
    if not pr:
        pr, _ = github.request("POST", f"{path}/pulls", {
            "title": title, "head": head, "base": branch,
            "body": "Patch-version update for an appVersion-only chart change. Created centrally by the release App. "
                    "Required checks must pass before squash merge; the chart-release push workflow publishes it.",
        })
    else:
        github.request("PATCH", f"{path}/pulls/{pr['number']}", {"title": title})
    return f"#{pr['number']}: {'updated' if prs else 'created'}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prs", "merge"))
    parser.add_argument("--scope", choices=("pilot", "all"),
                        help="target group; defaults to the pilot repository")
    parser.add_argument("--repository",
                        help="target this single managed repository instead of a scope group")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    token, app = os.environ.get("GITHUB_TOKEN"), os.environ.get("RELEASE_APP_SLUG")
    if not token or not app:
        raise ConfigError("GITHUB_TOKEN and RELEASE_APP_SLUG are required")
    os.environ["GH_TOKEN"] = token
    baseline, github = load_config(), GitHub(token)
    repositories = select_repositories(target_repositories(github, baseline), args.scope, args.repository)
    if not repositories:
        raise ConfigError("no managed repositories found for the selected scope")
    lines = [f"## chart {args.operation} ({'apply' if args.apply else 'dry-run'})"]
    errors = 0
    for summary in repositories:
        repository = f"{baseline['owner']}/{summary['name']}"
        path = f"/repos/{repository}"
        try:
            repo, _ = github.request("GET", path)
            if not is_target(repo, baseline) or repo.get("visibility") != "public":
                lines.append(f"- {repository}: not a managed public repository")
                continue
            branch = repo["default_branch"]
            ref, _ = github.request("GET", f"{path}/git/ref/heads/{urllib.parse.quote(branch, safe='')}")
            sha = ref["object"]["sha"]
            config = discover(github, repository, sha, branch)
            if config is None:
                result = "not enrolled in chart-version PRs"
            else:
                wanted = plan(github, repository, sha, config)
                result = process(github, repository, branch, sha, wanted, app, args.operation, args.apply) \
                    if wanted else "no chart-version bump needed"
            detail = (f" ({wanted['file']} -> version {yaml.safe_load(wanted['text'])['version']})"
                      if config is not None and wanted else "")
            lines.append(f"- {repository}: {result}{detail}")
        except urllib.error.HTTPError as error:
            errors += 1
            lines.append(f"- {repository}: HTTP {error.code}")
        except (ConfigError, subprocess.CalledProcessError, urllib.error.URLError, TimeoutError,
                OSError, ValueError, KeyError, TypeError, tarfile.TarError, yaml.YAMLError) as error:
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
