# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0.

"""Contract tests for the scheduled Azure smoke workflow.

The unattended path deploys the core profile so a green run proves a fresh
environment converges. Bare stays a manual choice and skips the ingress probes
for the substrate it does not deploy.
"""

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

import yaml

from spi.shell import run_process

REPO_ROOT = Path(__file__).resolve().parent.parent
SMOKE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "smoke.yml"
SWEEPER_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "sweeper.yml"
CI_SETUP = REPO_ROOT / "docs" / "CI_SETUP.md"
PROBE_GATEWAY_SCRIPT = REPO_ROOT / "scripts" / "probe_gateway.sh"


def _workflow(path: Path = SMOKE_WORKFLOW) -> dict[str, Any]:
    # BaseLoader keeps the YAML 1.1 word "on" as a string key.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _steps(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {step["name"]: step for step in job["steps"] if "name" in step}


def test_core_is_the_default_and_bare_a_manual_choice():
    workflow = _workflow()
    profile = workflow["on"]["workflow_dispatch"]["inputs"]["profile"]

    assert profile["default"] == "core"
    assert profile["options"] == ["bare", "core", "minimal"]
    assert workflow["jobs"]["provision"]["env"]["PROFILE"] == "${{ inputs.profile || 'core' }}"


def test_selected_profile_is_exported_to_verify():
    provision = _workflow()["jobs"]["provision"]

    assert provision["outputs"]["profile"] == "${{ steps.env.outputs.profile }}"
    resolve = _steps(provision)["Resolve env name"]["run"]
    assert 'echo "profile=$PROFILE" >> "$GITHUB_OUTPUT"' in resolve


def _resolve_env_name(tmp_path: Path, env_suffix: str) -> dict[str, str]:
    script = _steps(_workflow()["jobs"]["provision"])["Resolve env name"]["run"]
    output = tmp_path / "github_output"
    env = {**os.environ, "ENV_SUFFIX": env_suffix, "PROFILE": "core", "GITHUB_OUTPUT": str(output)}
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True)
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


def test_env_suffix_keeps_its_last_six_alphanumerics(tmp_path: Path):
    assert _resolve_env_name(tmp_path, "run-44362158168")["suffix"] == "158168"


def test_short_env_suffix_is_kept_whole(tmp_path: Path):
    outputs = _resolve_env_name(tmp_path, "core2")

    assert outputs["suffix"] == "core2"
    assert outputs["rg"] == "spi-stack-ci-core2"


def test_bare_still_waits_for_flux_but_skips_ingress_probes():
    verify_steps = _steps(_workflow()["jobs"]["verify"])

    assert "if" not in verify_steps["Wait for Flux Kustomizations to be Ready"]
    for name in ("Acceptance probe (gateway reachable)", "Acceptance probe (HTTPS terminates)"):
        assert verify_steps[name]["if"] == "${{ needs.provision.outputs.profile != 'bare' }}"


def test_probe_gateway_requires_the_named_service_to_have_ready_endpoints():
    """kubectl exits 0 even when a Service query or a field-selector pod list
    comes back empty, so probing the whole platform namespace can pass with
    no gateway Service and no ready backend. The check must target the named
    generated Service and fail when it has zero ready endpoints.
    """
    script = PROBE_GATEWAY_SCRIPT.read_text(encoding="utf-8")
    func_match = re.search(r"probe_gateway\(\) \{(.*?)\n\}", script, re.DOTALL)
    assert func_match, "could not find probe_gateway() function body"
    body = func_match.group(1)

    assert "GATEWAY_SERVICE" in body, (
        "probe_gateway must query the named generated Service, not the whole namespace"
    )
    assert "kubectl get endpoints" in body, (
        "probe_gateway must check for ready endpoints, not just that kubectl exits 0"
    )
    assert re.search(r'\[\[\s*-z\s*"\$\w+"\s*\]\]', body), (
        "probe_gateway must fail when the Service has zero ready endpoint addresses"
    )


_KUBECTL_STUB = """#!/usr/bin/env bash
set -euo pipefail
if [[ "$1 $2" == "get endpoints" ]]; then
    case "$STUB_ENDPOINTS_MODE" in
        warn-empty)
            echo "Warning: v1 Endpoints is deprecated in v1.33+; use discovery.k8s.io/v1 EndpointSlice" >&2
            exit 0
            ;;
        warn-with-address)
            echo "Warning: v1 Endpoints is deprecated in v1.33+; use discovery.k8s.io/v1 EndpointSlice" >&2
            echo -n "10.0.0.5"
            exit 0
            ;;
        not-found)
            echo 'Error from server (NotFound): endpoints "spi-gateway-istio" not found' >&2
            exit 1
            ;;
        *)
            echo "unhandled STUB_ENDPOINTS_MODE: $STUB_ENDPOINTS_MODE" >&2
            exit 99
            ;;
    esac
fi
exit 0
"""


def _run_probe_gateway(tmp_path: Path, endpoints_mode: str) -> subprocess.CompletedProcess[str]:
    """Run `probe_gateway.sh gateway` against a stub kubectl on PATH.

    The stub answers `kubectl get endpoints ...` per `endpoints_mode` and
    answers every other call (the svc/pods diagnostics dump) with a no-op
    success, matching what the real script calls.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "kubectl"
    stub.write_text(_KUBECTL_STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    env["STUB_ENDPOINTS_MODE"] = endpoints_mode

    return run_process(
        ["bash", str(PROBE_GATEWAY_SCRIPT), "gateway"],
        env=env,
        capture_output=True,
        text=True,
    )


def test_probe_gateway_stderr_warning_cannot_satisfy_the_gate(tmp_path: Path):
    """On Kubernetes 1.33+, `kubectl get endpoints` warns on stderr even when
    it succeeds. Merged into the address capture, that warning would read as
    a non-empty address list and pass with zero real endpoints.
    """
    result = _run_probe_gateway(tmp_path, "warn-empty")

    assert result.returncode == 1
    combined = result.stdout + result.stderr
    assert "no ready endpoint addresses" in combined
    assert "kubectl stderr" in combined


def test_probe_gateway_passes_on_real_addresses_despite_stderr_warning(tmp_path: Path):
    result = _run_probe_gateway(tmp_path, "warn-with-address")

    assert result.returncode == 0
    assert "10.0.0.5" in result.stdout


def test_probe_gateway_distinguishes_missing_service_from_empty_endpoints(tmp_path: Path):
    """Both faults must fail, but with different operator-facing messages:
    a missing Service (the get itself fails) is a different problem than an
    existing Service with no ready backends, and a real RBAC/connectivity
    error must be visible rather than reading as "no endpoints".
    """
    missing = _run_probe_gateway(tmp_path, "not-found")
    empty = _run_probe_gateway(tmp_path, "warn-empty")

    assert missing.returncode == 1
    assert empty.returncode == 1
    assert "Failed to read endpoints" in missing.stderr
    assert "NotFound" in missing.stderr
    assert "no ready endpoint addresses" in empty.stderr
    assert "Failed to read endpoints" not in empty.stderr


def test_every_smoke_job_and_the_sweeper_use_the_same_environment():
    jobs = _workflow()["jobs"]
    sweeper = _workflow(SWEEPER_WORKFLOW)["jobs"]["sweep"]

    assert {jobs[name]["environment"] for name in ("provision", "verify", "teardown")} == {
        "azure-smoke"
    }
    assert sweeper["environment"] == "azure-smoke"


def test_verify_gate_outlives_the_schema_load_and_reference_timeouts():
    """The core profile's spi-osdu-schema-load Kustomization can legitimately
    run for its full timeout on a cold cluster, and spi-osdu-reference only
    starts once schema-load is Ready. Both the wait_for_flux_ready poll and
    the verify job's own timeout-minutes must outlast that combined window,
    or a healthy `--profile core` smoke run gets killed and torn down while
    still reconciling.
    """
    core_stack = list(
        yaml.safe_load_all(
            (
                REPO_ROOT / "software" / "stacks" / "osdu" / "profiles" / "core" / "stack.yaml"
            ).read_text(encoding="utf-8")
        )
    )

    def _timeout_minutes(name: str) -> int:
        for doc in core_stack:
            if (
                doc
                and doc.get("kind") == "Kustomization"
                and doc.get("metadata", {}).get("name") == name
            ):
                match = re.fullmatch(r"(\d+)m", doc["spec"]["timeout"])
                assert match, f"{name} timeout is not in minutes"
                return int(match.group(1))
        raise AssertionError(f"Kustomization {name} not found in core stack.yaml")

    combined_minutes = _timeout_minutes("spi-osdu-schema-load") + _timeout_minutes(
        "spi-osdu-reference"
    )

    verify = _workflow()["jobs"]["verify"]
    wait_step = _steps(verify)["Wait for Flux Kustomizations to be Ready"]
    match = re.search(r"--timeout\s+(\d+)", wait_step["run"])
    assert match, "wait_for_flux_ready.sh must be called with an explicit --timeout"
    # wait_for_flux_ready.sh's --timeout is in seconds (scripts/wait_for_flux_ready.sh).
    wait_timeout_minutes = int(match.group(1)) / 60

    assert wait_timeout_minutes > combined_minutes, (
        "wait_for_flux_ready.sh --timeout must outlast spi-osdu-schema-load plus "
        "spi-osdu-reference so a cold core deployment is not killed mid-reconcile"
    )
    assert int(verify["timeout-minutes"]) > wait_timeout_minutes, (
        "verify job timeout-minutes must exceed the wait_for_flux_ready.sh --timeout"
    )

    # Setup steps run before the wait and the HTTPS probe retries after it,
    # so the margin over --timeout must cover the probe's worst-case retry
    # budget (scripts/probe_gateway.sh), the bootstrap log steps, and a setup
    # allowance.
    https_step = _steps(verify)["Acceptance probe (HTTPS terminates)"]["run"]
    assert "probe_gateway.sh https" in https_step, (
        "the HTTPS acceptance probe step must call scripts/probe_gateway.sh"
    )
    probe_step = PROBE_GATEWAY_SCRIPT.read_text(encoding="utf-8")
    attempts_match = re.search(r"seq 1 (\d+)", probe_step)
    max_time_match = re.search(r"--max-time (\d+)", probe_step)
    sleep_match = re.search(r"sleep (\d+)", probe_step)
    assert attempts_match and max_time_match and sleep_match, (
        "could not parse the HTTPS acceptance probe's retry parameters"
    )
    probe_minutes = (
        int(attempts_match.group(1)) * (int(max_time_match.group(1)) + int(sleep_match.group(1)))
    ) / 60

    setup_buffer_minutes = 15  # checkout, tool installs, az login, get-credentials
    bootstrap_log_minutes = sum(
        int(_steps(verify)[name]["timeout-minutes"])
        for name in ("Capture bootstrap logs", "Upload bootstrap logs artifact")
    )
    required_margin_minutes = probe_minutes + bootstrap_log_minutes + setup_buffer_minutes

    margin_minutes = int(verify["timeout-minutes"]) - wait_timeout_minutes
    assert margin_minutes >= required_margin_minutes, (
        "verify job timeout-minutes must reserve enough margin over the "
        "wait_for_flux_ready.sh --timeout to cover the HTTPS probe's own retry "
        "budget, the bootstrap log steps, and setup headroom, so a healthy core "
        "run isn't cancelled while they are still running"
    )


def test_smoke_environment_is_reviewer_free_and_protected_branch_only():
    setup = CI_SETUP.read_text(encoding="utf-8")
    environment_setup = setup.split("# 6.", maxsplit=1)[1].split("```", maxsplit=1)[0]

    assert '"reviewers": []' in environment_setup
    assert '"protected_branches": true' in environment_setup
    assert '"custom_branch_policies": false' in environment_setup
    assert '"deployment_branch_policy": null' not in environment_setup


SPI_UP_REGIONS_SCRIPT = REPO_ROOT / "scripts" / "spi_up_regions.sh"

# Rich wraps its error panel at the terminal width, which here splits the code.
_CAPACITY_PANEL = r"""╭──────────────────────────────── Error Output ────────────────────────────────╮
│ k-ci-504653","message":"{\r\n  \"code\": \"AKSCapacity                         │
│ HeavyUsage\",\r\n  \"details\": null,\r\n  \"message\": \"API Server VNet     │
│ Integration is currently unavailable in region REGION due to high demand.    │
╰──────────────────────────────────────────────────────────────────────────────╯
Deployment failed:"""

_UV_STUB = f"""#!/usr/bin/env bash
region="${{@: -1}}"
echo "spi up $region" >> "$STUB_CALLS"
outcome=$(printf '%s\\n' $STUB_OUTCOMES | sed -n "s/^$region=//p")
case "$outcome" in
    ok) echo "spi up complete"; exit 0 ;;
    capacity) cat <<'EOF'
{_CAPACITY_PANEL}
EOF
        exit 1 ;;
    other) echo "QuotaExceeded: cores"; exit 1 ;;
esac
exit 99
"""

_AZ_STUB = """#!/usr/bin/env bash
echo "az $*" >> "$STUB_CALLS"
case "$1 $2" in
    "group show") printf '%s\\n' "${STUB_TAGS-}" ;;
    "account show") printf 'client-id\\ntenant-id\\nsub-id\\n' ;;
esac
exit 0
"""

_CURL_STUB = """#!/usr/bin/env bash
echo '{"value": "fresh-assertion"}'
"""

_SMOKE_TAGS = '{"spi-ci-sweep-eligible": "true", "spi-created-utc": "2026-11-16T08:28:34Z"}'


def _run_spi_up_regions(
    tmp_path: Path,
    outcomes: dict[str, str],
    regions: list[str],
    *,
    tags: str = _SMOKE_TAGS,
    on_actions: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    for name, body in (("uv", _UV_STUB), ("az", _AZ_STUB), ("curl", _CURL_STUB)):
        stub = stub_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    calls = tmp_path / "calls"
    calls.touch()

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    env["STUB_CALLS"] = str(calls)
    env["STUB_OUTCOMES"] = " ".join(f"{r}={o}" for r, o in outcomes.items())
    env["STUB_TAGS"] = tags
    for var in ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        env.pop(var, None)
    if on_actions:
        env["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://token.invalid/?api-version=2.0"
        env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "request-token"

    result = run_process(
        ["bash", str(SPI_UP_REGIONS_SCRIPT), "spi-stack-ci-abc123", "ci-abc123", "bare", *regions],
        env=env,
        capture_output=True,
        text=True,
    )
    return result, calls.read_text(encoding="utf-8").splitlines()


def test_capacity_rejection_retries_in_a_fresh_group_in_the_next_region(tmp_path: Path):
    """aks.bicep creates the VNet and cluster identity before AKS rejects the
    cluster, and their locations are immutable, so the retry needs the group
    deleted and recreated in the next region with its sweeper tags intact.
    """
    result, calls = _run_spi_up_regions(
        tmp_path, {"westus2": "capacity", "eastus": "ok"}, ["westus2", "eastus"]
    )

    assert result.returncode == 0
    assert "::warning::AKS has no capacity for AKS Automatic in westus2" in result.stdout
    assert calls == [
        "spi up westus2",
        "az group show --name spi-stack-ci-abc123 --query tags -o json",
        "az group delete --name spi-stack-ci-abc123 --yes",
        "az group create --name spi-stack-ci-abc123 --location eastus --tags "
        "spi-ci-sweep-eligible=true spi-created-utc=2026-11-16T08:28:34Z -o none",
        "spi up eastus",
    ]


def test_any_other_failure_stops_without_touching_the_group(tmp_path: Path):
    result, calls = _run_spi_up_regions(
        tmp_path, {"westus2": "other", "eastus": "ok"}, ["westus2", "eastus"]
    )

    assert result.returncode == 1
    assert calls == ["spi up westus2"]


def test_no_region_with_capacity_fails_the_provision(tmp_path: Path):
    result, calls = _run_spi_up_regions(
        tmp_path, {"westus2": "capacity", "eastus": "capacity"}, ["westus2", "eastus"]
    )

    assert result.returncode == 1
    assert [c for c in calls if c.startswith("spi up")] == ["spi up westus2", "spi up eastus"]
    assert "::error::No region had AKS Automatic capacity: westus2 eastus" in result.stdout


def test_unreadable_tags_leave_the_group_alone(tmp_path: Path):
    """Deleting before the tags are in hand would recreate the group without
    the sweeper's eligibility or spi's naming suffix.
    """
    result, calls = _run_spi_up_regions(
        tmp_path, {"westus2": "capacity", "eastus": "ok"}, ["westus2", "eastus"], tags="not json"
    )

    assert result.returncode == 1
    assert "::error::Could not move spi-stack-ci-abc123 to eastus." in result.stdout
    assert not any(c.startswith("az group delete") for c in calls)
    assert "spi up eastus" not in calls


def test_fallback_on_actions_logs_in_again_before_the_retry(tmp_path: Path):
    """The first login rests on a 5-minute assertion and tokens warmed at job
    start, so the retry gets a fresh login and freshly warmed tokens.
    """
    result, calls = _run_spi_up_regions(
        tmp_path, {"westus2": "capacity", "eastus": "ok"}, ["westus2", "eastus"], on_actions=True
    )

    assert result.returncode == 0, result.stderr
    after_recreate = calls[calls.index("spi up westus2") + 4 :]
    assert after_recreate == [
        "az account show --query [user.name, tenantId, id] -o tsv",
        "az login --service-principal --username client-id --tenant tenant-id "
        "--federated-token fresh-assertion -o none",
        "az account set --subscription sub-id",
        "az account get-access-token --resource https://management.azure.com -o none",
        "az account get-access-token --resource https://graph.microsoft.com -o none",
        "az account get-access-token --resource 6dae42f8-4368-4678-94ff-3960e28e3630 -o none",
        "az account get-access-token --resource https://vault.azure.net -o none",
        "spi up eastus",
    ]


def test_provision_runs_spi_up_through_the_region_fallback():
    provision = _workflow()["jobs"]["provision"]
    regions = _workflow()["env"]["AZURE_LOCATIONS"].split()
    steps = _steps(provision)

    assert len(regions) >= 2
    assert '--location "${AZURE_LOCATIONS%% *}"' in steps["Pre-create RG with sweeper tags"]["run"]
    spi_up = steps["spi up"]["run"]
    assert 'bash scripts/spi_up_regions.sh "${{ steps.env.outputs.rg }}"' in spi_up
    assert "$AZURE_LOCATIONS" in spi_up
    assert "uv run spi up" not in spi_up
    assert (
        "bash scripts/warm_azure_tokens.sh"
        in steps["Pre-cache Azure tokens and resolve deployer OID"]["run"]
    )
