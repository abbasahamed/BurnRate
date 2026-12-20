"""Task 1.3 maintenance: deploy/policies/kyverno/tests/check_failures.py must not be fooled.

These run without the Kyverno binary: they feed the checker synthetic `kyverno apply` output.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "check_failures", ROOT / "deploy" / "policies" / "kyverno" / "tests" / "check_failures.py"
)
assert _spec and _spec.loader
checker = importlib.util.module_from_spec(_spec)
sys.modules["check_failures"] = checker
_spec.loader.exec_module(checker)

SPEC: dict[str, Any] = {
    "results": [
        {"policy": "require-ml-team", "kind": "Pod", "resources": [name], "result": result}
        for name, result in (("missing-team", "fail"), ("valid", "pass"))
    ]
}


def pod(name: str, namespace: str) -> dict[str, Any]:
    return {"kind": "Pod", "metadata": {"name": name, "namespace": namespace}}


FIXTURES = [pod("missing-team", "ml-train"), pod("valid", "ml-train")]
FAIL_LINE = "policy require-ml-team -> resource ml-train/Pod/missing-team failed:"


def output(*failures: str, rules: int = 1, resources: int = 2, errors: int = 0) -> str:
    fails = len(failures)
    lines = [f"Applying {rules} policy rule(s) to {resources} resource(s)...", ""]
    for failure in failures:
        lines += [failure, "1. require-ml-team: add label ml-team", ""]
    passes = rules * resources - fails - errors
    lines.append(f"pass: {passes}, fail: {fails}, warn: 0, error: {errors}, skip: 0 ")
    return "\n".join(lines)


def compare(stdout: str, fixtures: list[dict[str, Any]] = FIXTURES, **kw: Any) -> list[str]:
    run = checker.parse_apply_output(stdout, kw.pop("stderr", ""), kw.pop("returncode", 1))
    return list(checker.compare("suite", SPEC, fixtures, policies=1, run=run))


def test_matching_run_passes() -> None:
    assert compare(output(FAIL_LINE)) == []


def test_same_name_in_two_namespaces_is_rejected_as_ambiguous() -> None:
    # Codex review: the checker discarded the namespace, so a second missing-team Pod in
    # ml-serve made Kyverno report 36 failures while the checker still saw 35.
    fixtures = [*FIXTURES, pod("missing-team", "ml-serve")]
    second = "policy require-ml-team -> resource ml-serve/Pod/missing-team failed:"
    problems = compare(output(FAIL_LINE, second, resources=3), fixtures)
    assert any("ambiguous fixture" in p and "missing-team" in p for p in problems)


def test_a_repeated_failure_is_counted_not_collapsed() -> None:
    problems = compare(output(FAIL_LINE, FAIL_LINE))
    assert any("unexpected failure" in p and "ml-train" in p for p in problems)


def test_namespace_is_part_of_the_identity() -> None:
    wrong_ns = "policy require-ml-team -> resource ml-serve/Pod/missing-team failed:"
    problems = compare(output(wrong_ns))
    assert any("expected failure missing" in p and "ml-train" in p for p in problems)
    assert any("unexpected failure" in p and "ml-serve" in p for p in problems)


def test_truncated_output_without_summary_is_an_incomplete_run() -> None:
    truncated = output(FAIL_LINE).rsplit("\n", 1)[0]
    assert any("incomplete run" in p for p in compare(truncated))


def test_evaluation_errors_fail_the_check_and_show_stderr() -> None:
    # The template-metadata defect produced Error results that the old checker never saw.
    problems = compare(output(FAIL_LINE, errors=1), stderr="no such key: metadata")
    assert any("1 evaluation error" in p for p in problems)
    assert any("no such key: metadata" in p for p in problems)


def test_a_policy_that_did_not_load_is_caught() -> None:
    # An invalid policy is skipped with a non-fatal parse error and "Applying 0 policy rule(s)".
    problems = compare(output(rules=0), stderr="Non-fatal parsing error")
    assert any("applied 0 policy rule(s), expected 1" in p for p in problems)


def test_a_resource_that_did_not_load_is_caught() -> None:
    assert any("1 resource(s), expected 2" in p for p in compare(output(FAIL_LINE, resources=1)))


def test_summary_fail_count_must_match_the_failure_lines() -> None:
    inconsistent = output(FAIL_LINE).replace("fail: 1,", "fail: 2,")
    assert any("summary reports 2 failure(s)" in p for p in compare(inconsistent))


def test_unexpected_exit_code_is_reported() -> None:
    assert any("exit code 2" in p for p in compare(output(FAIL_LINE), returncode=2))


def test_expected_resource_missing_from_fixtures_is_reported() -> None:
    problems = compare(output(FAIL_LINE), [pod("missing-team", "ml-train")], resources=1)
    assert any("no fixture named valid" in p for p in problems)


def test_no_suites_found_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checker, "TESTS", tmp_path)
    assert checker.main(["kyverno"]) == 1
