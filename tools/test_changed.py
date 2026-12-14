"""Run affected offline suites locally. CI always runs the full suite."""

import argparse
import subprocess
import sys
from pathlib import Path, PurePosixPath


def suites(paths: set[str]) -> list[str]:
    selected: set[str] = set()
    for name in paths:
        parts = PurePosixPath(name).parts
        if parts[:3] == ("src", "jurisync", "connectors") and len(parts) >= 5:
            suite = "tests/connectors/" + parts[3]
            if not Path(suite).is_dir():
                return ["tests"]
            selected.update((suite, "tests/core/test_response_contracts.py", "tests/hosted/test_contract_snapshots.py"))
        elif parts[:3] == ("src", "jurisync", "hosted"):
            selected.add("tests/hosted")
        elif parts[0] == "tests" and parts[-1].startswith("test_") and name.endswith(".py") and Path(name).is_file():
            selected.add(name)
        elif parts[0] == "contracts":
            selected.update(("tests/core/test_response_contracts.py", "tests/hosted/test_contract_snapshots.py"))
        elif parts[0] != "docs":
            # Shared code, fixtures and build changes can affect every suite.
            return ["tests"]
    return sorted(
        path for path in selected if not any(str(parent) in selected for parent in PurePosixPath(path).parents)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD", help="revision to compare the working tree against")
    parser.add_argument("--list", action="store_true", help="show selection only")
    args = parser.parse_args()
    paths: set[str] = set()
    for command in (
        ["diff", "--name-only", "--no-renames", "-z", args.base, "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        paths.update(filter(None, subprocess.check_output(["git", *command]).decode().split("\0")))
    selected = suites(paths)
    sys.stdout.write("Selected: " + (", ".join(selected) or "no affected suites") + "\n")
    if selected and not args.list:
        return subprocess.call([sys.executable, "-m", "pytest", "-q", "-n", "auto", *selected])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
