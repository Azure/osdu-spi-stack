# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0.

"""Runs scripts/capture_bootstrap_logs.sh against a kubectl stub."""

import os
import re
import shutil
from pathlib import Path

import pytest
import yaml

from spi.shell import run_process

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "capture_bootstrap_logs.sh"
CHART_DIR = REPO_ROOT / "software" / "charts" / "osdu-spi-service"
SMOKE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "smoke.yml"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not installed")

JWT = "eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl"
GUID = "11111111-2222-3333-4444-555555555555"
BODY = f'{{"oid": "{GUID}", "email": "someone@example.com", "vault": "kv-secret"}}'

STUB = f"""#!/bin/sh
case "$*" in
  "get pods"*"component=entitlements-init"*) echo pod/entitlements-init-opendes-abc12 ;;
  "get pods"*"name=osdu-entitlements "*) echo pod/osdu-entitlements-1; echo pod/osdu-entitlements-2 ;;
  "logs"*"entitlements-init-opendes"*)
    echo '2026-01-01T00:00:00Z   POST http://entitlements/tenant-provisioning -> 403'
    echo '2026-01-01T00:00:01Z   http://partition/partitions/opendes -> 200 (after 3 attempt(s))'
    echo '2026-01-01T00:00:02Z {BODY}'
    echo '2026-01-01T00:00:03Z   Catalog staging -> 403: {BODY}'
    echo '2026-01-01T00:00:04Z ERROR: {GUID} was not added: {BODY}'
    echo '2026-01-01T00:00:05Z   GET http://entitlements/groups/users@opendes.example.com -> 200'
    echo '2026-01-01T00:00:06Z ERROR: http://partition did not return 200 within 240s (last: 404)'
    echo '2026-01-01T00:00:07Z Token acquisition failed: 401 {BODY}'
    echo '2026-01-01T00:00:08Z urllib.error.URLError: <{BODY}>' ;;
  "logs"*"osdu-entitlements-1 -c osdu-entitlements "*)
    echo '2026-01-01T00:00:00Z user-id=someone app-id={GUID} oid={GUID} Error getting tenant: opendes via partition service. {JWT}'
    echo '2026-01-01T00:00:01Z unrelated request' ;;
esac
"""


def _capture(tmp_path: Path, with_kubectl: bool = True) -> tuple[int, Path]:
    path = os.environ["PATH"]
    if with_kubectl:
        stub = tmp_path / "bin" / "kubectl"
        stub.parent.mkdir()
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)
        path = f"{stub.parent}{os.pathsep}{path}"
    else:
        tools = tmp_path / "bin"
        tools.mkdir()
        for tool in ("mkdir", "date", "ls"):
            found = shutil.which(tool)
            assert found is not None
            (tools / tool).symlink_to(found)
        path = str(tools)
    assert BASH is not None
    result = run_process(
        [BASH, str(SCRIPT), "run"],
        env={"PATH": path},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode, tmp_path / "bootstrap-logs" / "run"


def test_job_status_lines_are_kept_and_response_bodies_dropped(tmp_path):
    code, out = _capture(tmp_path)

    assert code == 0
    log = (out / "entitlements-init-opendes-abc12.log").read_text(encoding="utf-8")
    for kept in (
        "tenant-provisioning -> 403",
        "/partitions/opendes -> 200 (after 3 attempt",
        "did not return 200 within 240s (last: 404)",
        "Token acquisition failed: 401",
        "urllib.error.URLError",
        "GET http://entitlements/groups/<redacted-email> -> 200",
    ):
        assert kept in log
    for dropped in (GUID, "someone", "@", "kv-secret"):
        assert dropped not in log


@pytest.mark.skipif(shutil.which("helm") is None, reason="Helm not installed")
def test_service_names_match_what_the_chart_deploys():
    match = re.search(r'^SERVICES="([^"]+)"$', SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None

    for name in match.group(1).split():
        service = name.removeprefix("osdu-")
        manifest = REPO_ROOT / "software" / "stacks" / "osdu" / "services" / f"{service}.yaml"
        release = next(
            doc
            for doc in yaml.safe_load_all(manifest.read_text(encoding="utf-8"))
            if doc["kind"] == "HelmRelease"
        )
        default_name = f"{release['spec']['targetNamespace']}-{release['metadata']['name']}"
        release_name = release["spec"].get("releaseName", default_name)
        rendered = run_process(
            ["helm", "template", release_name, str(CHART_DIR)]
            + ["--set", "image.repository=x", "--set", "image.tag=y"],
            capture_output=True,
            text=True,
        )
        assert rendered.returncode == 0, rendered.stderr
        template = next(
            doc["spec"]["template"]
            for doc in yaml.safe_load_all(rendered.stdout)
            if doc and doc["kind"] == "Deployment"
        )
        assert template["metadata"]["labels"]["app.kubernetes.io/name"] == name
        assert name in [c["name"] for c in template["spec"]["containers"]]


def test_a_component_without_pods_is_recorded(tmp_path):
    _, out = _capture(tmp_path)

    assert (out / "legal-init-no-pods.txt").exists()
    assert not (out / "entitlements-init-no-pods.txt").exists()


def test_every_replica_keeps_its_partition_lookups_and_loses_tokens(tmp_path):
    code, out = _capture(tmp_path)

    assert code == 0
    log = (out / "osdu-entitlements-1.log").read_text(encoding="utf-8")
    assert "Error getting tenant: opendes" in log
    for dropped in (JWT, GUID, "someone", "unrelated"):
        assert dropped not in log
    assert (out / "osdu-entitlements-2.log").read_text(encoding="utf-8") == ""


def test_a_missing_kubectl_never_fails_the_job(tmp_path):
    code, out = _capture(tmp_path, with_kubectl=False)

    assert code == 0
    assert (out / "no-kubectl").exists()


def test_smoke_captures_bootstrap_logs_on_passing_core_runs_too():
    workflow = yaml.load(SMOKE_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = {s["name"]: s for s in workflow["jobs"]["verify"]["steps"] if "name" in s}
    condition = "${{ !cancelled() && needs.provision.outputs.profile == 'core' }}"

    for name in ("Capture bootstrap logs", "Upload bootstrap logs artifact"):
        assert steps[name]["if"] == condition
        assert steps[name]["continue-on-error"] == "true"
    assert "capture_bootstrap_logs.sh" in steps["Capture bootstrap logs"]["run"]
