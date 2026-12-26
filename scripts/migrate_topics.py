#!/usr/bin/env python3
"""Replace the renovate topic with repo-baseline, preserving all other topics."""
import argparse
import os
import sys
import urllib.error

from reconcile import ConfigError, GitHub, load_config, owned_repositories, verify_update, write_report


def migrated(topics, target):
    return sorted((set(topics) - {"renovate"}) | {target})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    config = load_config()
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ConfigError("GITHUB_TOKEN is required")
    github = GitHub(token)
    repos = owned_repositories(github, config)
    lines = [f"## topic migration ({'apply' if args.apply else 'dry-run'})", "",
             "| repository | before | after | result |", "|---|---|---|---|"]
    count = errors = 0
    for repo in repos:
        if "renovate" not in (repo.get("topics") or []):
            continue
        name = repo["name"]
        path = f"/repos/{config['owner']}/{name}"
        try:
            current, _ = github.request("GET", path)
            if current.get("archived") or current["owner"]["login"].lower() != config["owner"].lower():
                continue
            data, _ = github.request("GET", path + "/topics")
            before = data["names"]
            if "renovate" not in before:
                continue
            after = migrated(before, config["topic"])
            count += 1
            result = "planned"
            if args.apply:
                github.request("PUT", path + "/topics", {"names": after})
                verified = verify_update(github, path + "/topics",
                                         lambda actual: set(actual["names"]) == set(after))
                result = "verified" if verified else "error: topics differ"
                errors += result != "verified"
            lines.append(f"| {name} | {', '.join(before)} | {', '.join(after)} | {result} |")
        except urllib.error.HTTPError as error:
            errors += 1
            lines.append(f"| {name} | - | - | error: HTTP {error.code} |")
        except (urllib.error.URLError, TimeoutError):
            errors += 1
            lines.append(f"| {name} | - | - | error: network failure |")
    lines += ["", f"targets: {count}, errors: {errors}"]
    write_report(lines)
    return 1 if errors else 0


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
