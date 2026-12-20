"""Check that every expected Kyverno failure really happens, and nothing else fails or errors.

`kyverno test` silently drops an expected result that the engine never produced, so a policy
whose autogen stopped covering Jobs, CronJobs or StatefulSets, or whose namespace scope
stopped matching, would still pass. This script runs `kyverno apply` on each test directory
and requires:

- the failures to equal the `fail` results in its kyverno-test.yaml, compared by policy,
  namespace, kind and name, and counted (a repeated failure is not collapsed);
- every fixture name to be unique per kind, because kyverno-test.yaml names resources without
  a namespace (a name reused in two namespaces would make the comparison ambiguous);
- a complete run: the summary line is present, no evaluation errors, every policy and every
  fixture was loaded, the summary's fail count matches the failure lines, exit code 0 or 1.

Usage: python deploy/policies/kyverno/tests/check_failures.py [KYVERNO_BINARY]
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

TESTS = Path(__file__).resolve().parent
FAILED = re.compile(r"^policy (\S+) -> resource (\S+)/(\S+)/(\S+) failed:$", re.MULTILINE)
APPLYING = re.compile(r"^Applying (\d+) policy rule\(s\) to (\d+) resource\(s\)", re.MULTILINE)
SUMMARY = re.compile(
    r"^pass: (\d+), fail: (\d+), warn: (\d+), error: (\d+), skip: (\d+)\s*$", re.MULTILINE
)
SUMMARY_KEYS = ("pass", "fail", "warn", "error", "skip")
Failure = tuple[str, str, str, str]  # policy, namespace, kind, name


@dataclass(frozen=True)
class Run:
    """What one `kyverno apply` reported."""

    returncode: int
    stderr: str
    rules: int | None = None
    resources: int | None = None
    summary: dict[str, int] | None = None
    failures: Counter[Failure] = field(default_factory=Counter)


def parse_apply_output(stdout: str, stderr: str, returncode: int) -> Run:
    applying = APPLYING.search(stdout)
    summary = SUMMARY.search(stdout)
    return Run(
        returncode=returncode,
        stderr=stderr,
        rules=int(applying.group(1)) if applying else None,
        resources=int(applying.group(2)) if applying else None,
        summary=(
            dict(zip(SUMMARY_KEYS, map(int, summary.groups()), strict=True)) if summary else None
        ),
        failures=Counter(FAILED.findall(stdout)),
    )


def _diagnostics(run: Run) -> str:
    tail = run.stderr.strip().splitlines()[-5:]
    return ("; stderr: " + " | ".join(tail)) if tail else ""


def compare(
    name: str, spec: dict[str, Any], fixtures: list[dict[str, Any]], policies: int, run: Run
) -> Iterator[str]:
    namespaces: dict[tuple[str, str], list[str]] = {}
    for doc in fixtures:
        meta = doc.get("metadata", {})
        namespaces.setdefault((doc["kind"], meta["name"]), []).append(
            meta.get("namespace", "default")
        )
    for (kind, res), found in sorted(namespaces.items()):
        if len(found) > 1:
            yield f"{name}: ambiguous fixture {kind}/{res} in {sorted(found)}: names must be unique"

    expected: Counter[Failure] = Counter()
    for result in spec["results"]:
        for res in result["resources"]:
            where = namespaces.get((result["kind"], res))
            if not where:
                yield f"{name}: no fixture named {res} of kind {result['kind']}"
            elif result["result"] == "fail":
                expected[(result["policy"], where[0], result["kind"], res)] += 1

    if run.summary is None:
        yield f"{name}: incomplete run: no summary line (exit code {run.returncode})" + (
            _diagnostics(run)
        )
        return
    if run.returncode not in (0, 1):
        yield f"{name}: kyverno apply exit code {run.returncode}" + _diagnostics(run)
    if run.summary["error"]:
        yield f"{name}: {run.summary['error']} evaluation error(s)" + _diagnostics(run)
    if run.rules != policies:
        yield f"{name}: applied {run.rules} policy rule(s), expected {policies}" + _diagnostics(run)
    if run.resources != len(fixtures):
        yield f"{name}: loaded {run.resources} resource(s), expected {len(fixtures)}" + (
            _diagnostics(run)
        )
    parsed = sum(run.failures.values())
    if run.summary["fail"] != parsed:
        yield (
            f"{name}: summary reports {run.summary['fail']} failure(s) but "
            f"{parsed} failure line(s) were parsed"
        )
    for failure in sorted((expected - run.failures).elements()):
        yield f"{name}: expected failure missing: {failure}"
    for failure in sorted((run.failures - expected).elements()):
        yield f"{name}: unexpected failure: {failure}"
    if not expected:
        yield f"{name}: no failures expected; the fixtures test nothing"


def _documents(paths: Iterable[Path]) -> list[dict[str, Any]]:
    return [doc for path in paths for doc in yaml.safe_load_all(path.read_text()) if doc]


def check(test_file: Path, kyverno: str) -> list[str]:
    spec = yaml.safe_load(test_file.read_text())
    base = test_file.parent
    policy_files = [base / p for p in spec["policies"]]
    resource_files = [base / r for r in spec["resources"]]
    command = [kyverno, "apply", *map(str, policy_files)]
    for resource in resource_files:
        command += ["--resource", str(resource)]
    command += ["--values-file", str(base / spec["variables"]), "--remove-color"]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    run = parse_apply_output(done.stdout, done.stderr, done.returncode)
    policies = sum(1 for d in _documents(policy_files) if d.get("kind") == "ValidatingPolicy")
    name = base.name
    problems = list(compare(name, spec, _documents(resource_files), policies, run))
    if not problems:
        kinds = ", ".join(sorted({kind for _p, _ns, kind, _n in run.failures}))
        print(
            f"{name}: all {sum(run.failures.values())} expected failures seen ({kinds}); "
            f"{policies} policies, {run.resources} resources, 0 errors"
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    kyverno = args[0] if args else "kyverno"
    suites = sorted(TESTS.glob("*/kyverno-test.yaml"))
    problems = [p for f in suites for p in check(f, kyverno)]
    if not suites:
        problems.append(f"no kyverno-test.yaml found under {TESTS}")
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
