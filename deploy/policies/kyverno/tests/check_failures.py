"""Check that every expected Kyverno failure really happens, and nothing else fails.

`kyverno test` silently drops an expected result that the engine never produced, so a policy
whose autogen stopped covering Jobs, CronJobs or StatefulSets, or whose namespace scope
stopped matching, would still pass. This script runs `kyverno apply` on each test directory
and requires the set of failures to equal the `fail` results in its kyverno-test.yaml.

Usage: python deploy/policies/kyverno/tests/check_failures.py [KYVERNO_BINARY]
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import yaml

TESTS = Path(__file__).resolve().parent
FAILED = re.compile(r"^policy (\S+) -> resource (\S+)/(\S+)/(\S+) failed:$", re.MULTILINE)


def check(test_file: Path, kyverno: str) -> list[str]:
    spec = yaml.safe_load(test_file.read_text())
    expected = {
        (r["policy"], r["kind"], name)
        for r in spec["results"]
        if r["result"] == "fail"
        for name in r["resources"]
    }
    base = test_file.parent
    command = [kyverno, "apply", *(str(base / p) for p in spec["policies"])]
    for resource in spec["resources"]:
        command += ["--resource", str(base / resource)]
    command += ["--values-file", str(base / spec["variables"]), "--remove-color"]
    output = subprocess.run(command, capture_output=True, text=True, check=False).stdout
    actual = {(policy, kind, name) for policy, _ns, kind, name in FAILED.findall(output)}
    name = test_file.parent.name
    problems = [f"{name}: expected failure missing: {x}" for x in sorted(expected - actual)]
    problems += [f"{name}: unexpected failure: {x}" for x in sorted(actual - expected)]
    if not expected:
        problems.append(f"{name}: no failures expected; the fixtures test nothing")
    elif not problems:
        kinds = ", ".join(sorted({kind for _policy, kind, _name in expected}))
        print(f"{name}: all {len(expected)} expected failures seen ({kinds})")
    return problems


def main() -> int:
    kyverno = sys.argv[1] if len(sys.argv) > 1 else "kyverno"
    problems = [p for f in sorted(TESTS.glob("*/kyverno-test.yaml")) for p in check(f, kyverno)]
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
