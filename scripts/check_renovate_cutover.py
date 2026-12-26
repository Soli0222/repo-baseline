#!/usr/bin/env python3
"""Refuse central Renovate writes while a target still has its legacy workflow."""
import argparse
import os
import sys
import urllib.error

from reconcile import ConfigError, GitHub, load_config, target_repositories


def legacy_workflows(github, owner, repos):
    found = []
    for repo in repos:
        for filename in ("renovate.yaml", "renovate.yml"):
            path = f"/repos/{owner}/{repo['name']}/contents/.github/workflows/{filename}"
            try:
                github.request("GET", path)
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    continue
                raise
            found.append(f"{owner}/{repo['name']}/.github/workflows/{filename}")
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("pilot", "all"), default="pilot")
    args = parser.parse_args(argv)
    config = load_config()
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ConfigError("GITHUB_TOKEN is required")
    github = GitHub(token)
    repos = target_repositories(github, config)
    if args.scope == "pilot":
        repos = [repo for repo in repos if repo["name"] == "shared-workflows"]
    if not repos:
        raise ConfigError("no managed repositories found for the selected scope")
    found = legacy_workflows(github, config["owner"], repos)
    if found:
        print("Central writes blocked. Merge the legacy workflow removals first:")
        print("\n".join(found))
        return 1
    print(f"Cutover check passed for {len(repos)} repositories")
    return 0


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
