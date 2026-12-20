"""Exercise the migration guard and live checks without touching a cluster."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts/check-monitoring.sh"


def values(chart):
    return yaml.safe_load((ROOT / f"deploy/platform/{chart}.values.yaml").read_text())


def run_check(tmp_path, mode, mutation=None, **overrides):
    spec = values("kube-prometheus-stack")["prometheus"]["prometheusSpec"]
    storage = spec["storageSpec"]
    seconds = values("opencost")["opencost"]["exporter"]["prometheusDataSource"][
        "queryResolutionSeconds"
    ]
    data = {
        "crd": "prometheus",
        "prometheus": {
            "spec": {
                "storage": storage,
                "retention": spec["retention"],
                "retentionSize": spec["retentionSize"],
            }
        },
        "pod": {
            "spec": {
                "containers": [
                    {
                        "name": "prometheus",
                        "volumeMounts": [{"name": "data", "mountPath": "/prometheus"}],
                    }
                ],
                "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "tsdb"}}],
            }
        },
        "pvc": {"status": {"phase": "Bound"}, "spec": storage["volumeClaimTemplate"]["spec"]},
        "deployment": {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "env": [
                                    {
                                        "name": "PROMETHEUS_QUERY_RESOLUTION_SECONDS",
                                        "value": str(seconds),
                                    }
                                ]
                            }
                        ]
                    }
                }
            }
        },
        **overrides,
    }
    if mutation:
        path, value = mutation
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    binary = tmp_path / "kubectl"
    binary.write_text("""#!/usr/bin/env python3
import json,os,sys
args=sys.argv
assert args[1:3]==['--context','kind-mlcost']
if 'rollout' in args:
    assert 'status' in args
else:
    kind=args[args.index('get')+1]
    if kind=='pvc':
        assert args[args.index('get')+2]=='tsdb'
    result=json.loads(os.environ['RESULTS'])[kind]
    print(result if isinstance(result,str) else json.dumps(result))
""")
    binary.chmod(0o755)
    return subprocess.run(
        [CHECK, mode],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "RESULTS": json.dumps(data)},
    )


@pytest.mark.parametrize("state", [{"crd": ""}, {"prometheus": ""}, {}])
def test_preflight_accepts_fresh_or_matching_storage(tmp_path, state):
    assert run_check(tmp_path, "preflight", **state).returncode == 0


def test_preflight_blocks_ephemeral_upgrade(tmp_path):
    result = run_check(tmp_path, "preflight", prometheus={"spec": {}})
    assert result.returncode != 0 and "migration required" in result.stderr


def test_live_bound_mount_and_resolution(tmp_path):
    assert run_check(tmp_path, "live").returncode == 0


@pytest.mark.parametrize("component", ["prometheus", "pod", "pvc", "deployment"])
def test_live_incomplete_state_fails(tmp_path, component):
    assert run_check(tmp_path, "live", **{component: {}}).returncode != 0


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        (["prometheus", "spec", "retention"], "14d", "retention 7d"),
        (["prometheus", "spec", "retentionSize"], "10737418240B", "6442450944B"),
        (["pvc", "status", "phase"], "Pending", "Bound"),
        (["pvc", "spec", "storageClassName"], "fast", "standard"),
        (["pvc", "spec", "resources", "requests", "storage"], "10Gi", "8Gi"),
        (["pvc", "spec", "accessModes"], ["ReadWriteMany"], "ReadWriteOnce"),
        (["pod", "spec", "volumes", 0], {"name": "data", "emptyDir": {}}, "/prometheus"),
        (
            ["deployment", "spec", "template", "spec", "containers", 0, "env", 0, "value"],
            "300",
            "60",
        ),
    ],
)
def test_live_diagnostics(tmp_path, path, value, reason):
    result = run_check(tmp_path, "live", (path, value))
    assert result.returncode == 1 and reason in result.stderr
