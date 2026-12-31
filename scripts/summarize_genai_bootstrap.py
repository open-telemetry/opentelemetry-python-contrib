# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import argparse
import json
from pathlib import Path


def read_releases(path: Path) -> dict[str, tuple[str, dict[str, str | list[str]], str]]:
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    releases = {}
    for entry in snapshot["instrumentations"]:
        requirement = entry["instrumentation"]
        name, version = requirement.split("==", 1)
        releases[name] = (version, entry, snapshot["source_commits"][requirement])
    return releases


def main() -> None:
    parser = argparse.ArgumentParser(description="Summarize changes between two GenAI bootstrap snapshots.")
    parser.add_argument("previous", type=Path)
    parser.add_argument("current", type=Path)
    args = parser.parse_args()

    previous = read_releases(args.previous)
    current = read_releases(args.current)
    rows = []
    same_version_changes = False
    for name in sorted(previous.keys() | current.keys()):
        before = previous.get(name)
        after = current.get(name)
        if before == after:
            continue
        old_version = before[0] if before else "—"
        new_version = after[0] if after else "—"
        same_version_changes = same_version_changes or old_version == new_version
        rows.append(f"| `{name}` | {old_version} | {new_version} |")

    print("Refresh the bootstrap snapshot and generated table from published GenAI instrumentation releases.")
    if rows:
        print("\n| Instrumentation | Previous | New |\n| --- | --- | --- |")
        print("\n".join(rows))
        if same_version_changes:
            print("\nMatching versions indicate a change to the package metadata or source commit.")
    else:
        print("\nThe GenAI release entries are unchanged.")


if __name__ == "__main__":
    main()
