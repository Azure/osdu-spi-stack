# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Contract tests for the osdu-spi-init bootstrap chart.

Renders the chart with Helm and asserts the per-partition Job fan-out and the
legal-init contract, then executes the rendered init_legal.py against a
routed fake of urlopen so every typed outcome is covered. Skipped when Helm
is not installed.
"""

import ast
import email.message
import hashlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, cast

import pytest
import yaml
from _quantities import _millicores

from spi.shell import run_process
from spi.templates import ENTITLEMENTS_MEMBERS_GENERATION, entitlements_members_job_name

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "software" / "charts" / "osdu-spi-init"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="Helm not installed")


def _render(partitions: list[str], extra_sets: dict[str, str] | None = None) -> list[dict]:
    set_args = []
    for i, partition in enumerate(partitions):
        set_args += ["--set", f"partitions[{i}]={partition}"]
    for key, value in (extra_sets or {}).items():
        set_args += ["--set", f"{key}={value}"]
    result = run_process(
        ["helm", "template", "osdu-spi-init", str(CHART_DIR), *set_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _jobs(docs: list[dict], component: str) -> list[dict]:
    return [
        doc
        for doc in docs
        if doc.get("kind") == "Job"
        and doc["metadata"]["labels"].get("app.kubernetes.io/component") == component
    ]


@pytest.fixture(scope="module")
def init_scripts() -> dict[str, str]:
    """The osdu-spi-init-scripts ConfigMap data, rendered once for the module."""
    docs = _render(["opendes"])
    configmap = next(
        doc
        for doc in docs
        if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "osdu-spi-init-scripts"
    )
    return configmap["data"]


def test_legal_init_renders_one_job_per_partition():
    docs = _render(["opendes", "second"])
    jobs = _jobs(docs, "legal-init")
    assert [job["metadata"]["labels"]["osdu.spi/partition"] for job in jobs] == [
        "opendes",
        "second",
    ]
    assert jobs[0]["metadata"]["name"].startswith("legal-init-opendes-")
    assert jobs[1]["metadata"]["name"].startswith("legal-init-second-")


def partition_init_job_name(docs: list[dict]) -> str:
    return _jobs(docs, "partition-init")[0]["metadata"]["name"]


def _partition_records(docs: list[dict]) -> dict[str, dict]:
    configmap = next(
        doc
        for doc in docs
        if doc.get("kind") == "ConfigMap"
        and doc["metadata"]["name"] == "osdu-spi-init-partition-records"
    )
    return {name: json.loads(body) for name, body in configmap["data"].items()}


def test_partition_record_carries_the_tenant_service_account():
    """core-lib-azure fills TenantInfo.serviceAccount from app-dev-sp-username
    and the community suites read the same account as serviceAccount, so both
    keys carry the OSDU identity's client id; neither renders while it is
    unset, so an older CLI's values still produce the record they did."""
    records = _partition_records(
        _render(["opendes", "second"], {"tenantServiceAccount": "osdu-client-id"})
    )
    for partition in ("opendes", "second"):
        props = records[f"{partition}.json"]["properties"]
        assert props["app-dev-sp-username"] == {"sensitive": False, "value": "osdu-client-id"}
        assert props["serviceAccount"] == {"sensitive": False, "value": "osdu-client-id"}

    props = _partition_records(_render(["opendes"]))["opendes.json"]["properties"]
    assert "app-dev-sp-username" not in props
    assert "serviceAccount" not in props


def test_partition_record_names_the_ingest_account():
    """Workflow's getSignedUrl reads ingest-storage-account-name from the
    record and fails 500 without it; it signs with a user delegation key, so
    the partition's own account serves and no ingest key entry is needed."""
    props = _partition_records(_render(["opendes"]))["opendes.json"]["properties"]
    assert props["ingest-storage-account-name"] == props["storage-account-name"]
    assert "ingest-storage-account-key" not in props


def test_partition_init_job_name_follows_the_record():
    """The Job is immutable once created and only ever POSTs or PATCHes the
    record it mounts, so a changed record has to rename the Job for Helm to
    run it again on an environment that already has a partition."""
    plain = partition_init_job_name(_render(["opendes"]))
    with_account = partition_init_job_name(
        _render(["opendes"], {"tenantServiceAccount": "osdu-client-id"})
    )
    assert plain.startswith("partition-init-opendes-")
    assert with_account != plain
    assert with_account == partition_init_job_name(
        _render(["opendes"], {"tenantServiceAccount": "osdu-client-id"})
    )


_MEMBERS = {"entitlementsMembers[0]": "deployer-client-id"}


def test_component_split_matches_the_three_releases():
    """The gating osdu-spi-init release must never render a legal or members
    Job, and the non-gating osdu-spi-legal and osdu-spi-members releases must
    render nothing but their own Jobs: helm-controller waits for every Job in
    a release, so this split is what keeps a seeding failure from blocking
    schema-load."""
    gating = _render(["opendes"], {"legalEnabled": "false", "membersEnabled": "false", **_MEMBERS})
    gating_names = sorted(doc["metadata"]["name"] for doc in gating)
    assert gating_names == [
        _jobs(gating, "entitlements-init")[0]["metadata"]["name"],
        "osdu-spi-init-partition-records",
        "osdu-spi-init-scripts",
        partition_init_job_name(gating),
    ]

    legal = _render(["opendes"], {"coreEnabled": "false", "membersEnabled": "false", **_MEMBERS})
    assert [doc["metadata"]["name"] for doc in legal] == [
        _jobs(legal, "legal-init")[0]["metadata"]["name"]
    ]

    members = _render(["opendes"], {"coreEnabled": "false", "legalEnabled": "false", **_MEMBERS})
    assert [doc["metadata"]["name"] for doc in members] == [
        entitlements_members_job_name("opendes", ["deployer-client-id"], primary=True)
    ]


def test_members_job_renders_one_per_partition_under_the_cli_computed_name():
    """The CLI reads the Job back by a name it computes from the same member
    list, so the chart's hash expression and templates.py must agree."""
    members = ["b-client-id", "a-client-id"]
    docs = _render(
        ["opendes", "second"],
        {
            "coreEnabled": "false",
            "legalEnabled": "false",
            "entitlementsMembers[0]": members[0],
            "entitlementsMembers[1]": members[1],
        },
    )
    jobs = _jobs(docs, "entitlements-members")

    assert [job["metadata"]["name"] for job in jobs] == [
        entitlements_members_job_name("opendes", members, primary=True),
        entitlements_members_job_name("second", members),
    ]
    for job in jobs:
        env = {
            e["name"]: e.get("value")
            for e in job["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        assert env["MEMBERS"] == "a-client-id,b-client-id"
        assert job["metadata"]["labels"]["osdu.spi/partition"] == env["PARTITION"]
        assert [v["name"] for v in job["spec"]["template"]["spec"]["volumes"]] == ["scripts"]


def test_members_job_name_covers_member_users():
    """A member identity added to an environment renders a new Job under the
    name the CLI computes for both lists."""
    members = ["deployer-client-id"]
    docs = _render(
        ["opendes"],
        {
            "coreEnabled": "false",
            "legalEnabled": "false",
            "entitlementsMembers[0]": members[0],
            "entitlementsMemberUsers[0]": "member-client-id",
        },
    )
    job = _jobs(docs, "entitlements-members")[0]

    assert job["metadata"]["name"] == entitlements_members_job_name(
        "opendes", members, ["member-client-id"], primary=True
    )
    assert job["metadata"]["name"] != entitlements_members_job_name(
        "opendes", members, primary=True
    )
    env = {
        e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["MEMBER_USERS"] == "member-client-id"


def test_members_job_name_covers_role_seeds():
    """Role seeds render as ROLE_SEEDS and enter the Job name the CLI computes."""
    members = ["deployer-client-id"]
    seeds = ["role-id=service.secret.admin", "deployer-client-id=service.secret.editor"]
    docs = _render(
        ["opendes"],
        {
            "coreEnabled": "false",
            "legalEnabled": "false",
            "entitlementsMembers[0]": members[0],
            "entitlementsRoleSeeds[0]": seeds[0],
            "entitlementsRoleSeeds[1]": seeds[1],
        },
    )
    job = _jobs(docs, "entitlements-members")[0]

    assert job["metadata"]["name"] == entitlements_members_job_name(
        "opendes", members, primary=True, role_seeds=seeds
    )
    assert job["metadata"]["name"] != entitlements_members_job_name(
        "opendes", members, primary=True
    )
    assert _env(job)["ROLE_SEEDS"] == ",".join(sorted(seeds))


def test_members_job_name_keeps_the_legacy_seed_without_member_users():
    """Before member users existed the seed was "<admins>#<generation>"; an
    environment with none must still render under that name, or a chart
    upgrade reruns the Job and an older chart never renders what a newer
    CLI looks for."""
    members = ["deployer-client-id"]
    docs = _render(
        ["opendes"],
        {
            "coreEnabled": "false",
            "legalEnabled": "false",
            "entitlementsMembers[0]": members[0],
        },
    )
    job = _jobs(docs, "entitlements-members")[0]

    seed = f"deployer-client-id#{ENTITLEMENTS_MEMBERS_GENERATION}@primary"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    expected = f"entitlements-members-opendes-{digest}"

    assert job["metadata"]["name"] == expected
    assert entitlements_members_job_name("opendes", members, primary=True) == expected


_SYSTEM_GROUPS = ("service.system-schema-service.editors", "service.workflow.system-admin")


def _env(job: dict) -> dict:
    return {
        e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]
    }


def test_system_groups_are_created_only_in_the_primary_partition():
    """The system database lives in the first partition, so only its
    entitlements-init creates the system groups; that Job renders under a new
    name so a standing environment reruns it, and the others keep theirs."""
    partitions = ["opendes", "second"]
    init = _jobs(_render(partitions, _MEMBERS), "entitlements-init")
    old_init = _jobs(_render(partitions, {**_MEMBERS, "systemGroups": "null"}), "entitlements-init")

    assert tuple(_env(init[0])["SYSTEM_GROUPS"].split(",")) == _SYSTEM_GROUPS
    assert "SYSTEM_GROUPS" not in _env(init[1])
    assert init[0]["metadata"]["name"] != old_init[0]["metadata"]["name"]
    assert init[1]["metadata"]["name"] == old_init[1]["metadata"]["name"]


@pytest.mark.parametrize("service", ["schema", "workflow"])
def test_system_group_checks_read_the_partition_that_holds_the_groups(service):
    """entitlements-init creates the system groups in the primary partition, so
    each service that checks one must be pointed at that partition."""
    release = REPO_ROOT / "software" / "stacks" / "osdu" / "services" / f"{service}.yaml"
    env = yaml.safe_load(release.read_text(encoding="utf-8"))["spec"]["values"]["env"]
    refs = {entry["name"]: entry.get("valueFrom") for entry in env}

    assert refs["AZURE_SYSTEM_AUTHORIZATIONPARTITION"] == {
        "configMapKeyRef": {"name": "osdu-config", "key": "PRIMARY_PARTITION"}
    }


def test_members_jobs_rerun_when_a_partition_gains_or_loses_the_primary_role():
    """A completed Job never reruns and its pod template is immutable, so the
    primary role is part of the name: a reorder renames the Jobs of the
    partitions whose role changed, under the names the CLI computes, and only
    the new primary seeds the system groups."""
    members = ["deployer-client-id"]

    def jobs(partitions: list[str]) -> dict[str, dict]:
        rendered = _jobs(_render(partitions, _MEMBERS), "entitlements-members")
        return {job["metadata"]["labels"]["osdu.spi/partition"]: job for job in rendered}

    before = jobs(["opendes", "second", "third"])
    after = jobs(["second", "opendes", "third"])

    for partition, job in after.items():
        primary = partition == "second"
        assert job["metadata"]["name"] == entitlements_members_job_name(
            partition, members, primary=primary
        )
        assert ("SYSTEM_GROUPS" in _env(job)) is primary
    renamed = {p for p in after if after[p]["metadata"]["name"] != before[p]["metadata"]["name"]}
    assert renamed == {"opendes", "second"}


def test_members_generation_agrees_between_chart_and_cli():
    """The chart's default generation and the CLI constant feed the same
    hash; a bump on one side alone would make spi info miss every seeded Job."""
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    assert values["membersGeneration"] == ENTITLEMENTS_MEMBERS_GENERATION


def test_impersonation_seed_reruns_the_job_on_a_v0_30_upgrade():
    previous = _jobs(
        _render(["opendes"], {**_MEMBERS, "membersGeneration": "4"}), "entitlements-members"
    )[0]
    current = _jobs(_render(["opendes"], _MEMBERS), "entitlements-members")[0]
    assert current["metadata"]["name"] != previous["metadata"]["name"]
    assert current["metadata"]["name"] == entitlements_members_job_name(
        "opendes", ["deployer-client-id"], primary=True
    )
    pod = current["spec"]["template"]
    assert pod["spec"]["serviceAccountName"] == "workload-identity-sa"
    assert pod["metadata"]["labels"]["azure.workload.identity/use"] == "true"
    assert pod["spec"]["containers"][0]["resources"]["requests"]["cpu"] == "100m"
    assert "ttlSecondsAfterFinished" not in current["spec"]


def test_members_job_never_renders_without_members():
    """A values ConfigMap written before the CLI carried a deploy identity
    must render nothing, not a Job that seeds nobody."""
    docs = _render(["opendes"])
    assert _jobs(docs, "entitlements-members") == []


def test_no_access_identity_never_reaches_the_chart():
    """The no-access identity exists so 401 tests have a caller entitlements
    has never met; the chart takes only the member and member-user lists."""
    rendered = json.dumps(_render(["opendes"], _MEMBERS))
    assert "noaccess" not in rendered.lower()
    assert "no_access" not in rendered.lower()


def _script_constants(source: str) -> dict:
    """Module-level literal constants, read without importing: init_legal.py
    pulls auth and wait off /scripts, which only exists inside the Job."""
    constants: dict = {}
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign):
            continue
        try:
            value = ast.literal_eval(node.value)
        except ValueError:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                constants[target.id] = value
    return constants


def test_legal_release_declares_no_volume_it_does_not_own():
    """The legal release renders no ConfigMaps of its own. It mounts the core
    release's scripts, which dependsOn guarantees, but must not declare the
    partition-records volume it never mounts: kubelet fails a pod on any
    declared volume whose ConfigMap is missing, with no outcome line."""
    legal = _jobs(_render(["opendes"], {"coreEnabled": "false"}), "legal-init")[0]
    pod = legal["spec"]["template"]["spec"]
    assert [volume["name"] for volume in pod["volumes"]] == ["scripts"]

    core = _jobs(_render(["opendes"], {"legalEnabled": "false"}), "partition-init")[0]
    core_pod = core["spec"]["template"]["spec"]
    assert [volume["name"] for volume in core_pod["volumes"]] == [
        "scripts",
        "partition-records",
    ]


def test_jobs_request_the_cpu_admission_will_grant_them():
    """Deployment Safeguards raises a Job's CPU request to 100m at admission,
    and a Job's pod template is immutable. A lower request leaves the live Job
    differing from the release manifest in a field Helm can only close by
    patching, which the API server rejects, so every later upgrade of the
    release fails and so does its rollback."""
    docs = _render(["opendes"], {"entitlementsMembers[0]": "deployer-client-id"})
    jobs = [doc for doc in docs if doc.get("kind") == "Job"]
    assert {job["metadata"]["labels"]["app.kubernetes.io/component"] for job in jobs} == {
        "partition-init",
        "entitlements-init",
        "legal-init",
        "entitlements-members",
    }
    for job in jobs:
        pod = job["spec"]["template"]["spec"]
        for container in pod["containers"] + pod.get("initContainers", []):
            requested = container["resources"]["requests"]["cpu"]
            assert _millicores(requested) >= 100, job["metadata"]["name"]


def test_jobs_ignore_the_istio_cni_startup_exit_code():
    """istio-validation exits 126 while a new node's CNI starts, before the
    Job's script runs. Istio injects it at admission, so the rule must not
    name a container: the API server rejects a containerName absent from the
    pod template. The policy requires restartPolicy Never."""
    docs = _render(["opendes"], _MEMBERS)
    jobs = [doc for doc in docs if doc.get("kind") == "Job"]
    assert len(jobs) == 4
    for job in jobs:
        name = job["metadata"]["name"]
        assert job["spec"]["podFailurePolicy"] == {
            "rules": [{"action": "Ignore", "onExitCodes": {"operator": "In", "values": [126]}}]
        }, name
        assert job["spec"]["template"]["spec"]["restartPolicy"] == "Never", name


def test_init_scripts_never_exit_126(init_scripts):
    """Every init Job ignores exit code 126 from any container, so a script
    that used it for its own failure would retry until the deadline."""
    for name, source in init_scripts.items():
        assert "126" not in source, name


def test_job_names_follow_their_spec():
    """A live Job's spec is immutable, so Helm can only upgrade a changed Job
    by rendering it under a new name. The core and legal Jobs hash their spec;
    the members Job keeps the name the CLI computes, so a change to its spec
    needs a membersGeneration bump instead."""
    base = _render(["opendes"], _MEMBERS)
    changed = _render(
        ["opendes"],
        {
            **_MEMBERS,
            "activeDeadlineSeconds": "601",
            "entitlementsInitActiveDeadlineSeconds": "841",
        },
    )
    legal = _render(["opendes"], {**_MEMBERS, "legalActiveDeadlineSeconds": "3601"})

    def name(docs: list[dict], component: str) -> str:
        return _jobs(docs, component)[0]["metadata"]["name"]

    assert name(changed, "partition-init") != name(base, "partition-init")
    assert name(changed, "entitlements-init") != name(base, "entitlements-init")
    assert name(legal, "legal-init") != name(base, "legal-init")
    assert [job["metadata"]["name"] for job in _jobs(base, "entitlements-members")] == [
        entitlements_members_job_name("opendes", ["deployer-client-id"], primary=True)
    ]
    again = _render(["opendes"], _MEMBERS)
    assert sorted(doc["metadata"]["name"] for doc in again) == sorted(
        doc["metadata"]["name"] for doc in base
    )


def test_legal_init_deadline_covers_its_wait_budget(init_scripts):
    """The legal Job must outlive init_legal.py's worst case, recomputed from
    the script's constants: every gate's attempts at a delay plus a socket
    timeout, then the authenticated calls. A shorter deadline kills the pod
    before a typed outcome is printed."""
    const = _script_constants(init_scripts["init_legal.py"])
    attempts = (
        const["LEGAL_INFO_ATTEMPTS"]
        + const["LEGAL_AUTHZ_ATTEMPTS"]
        + 1  # the record wait's overrun
    )
    budget = (
        attempts * (const["WAIT_DELAY"] + const["WAIT_SOCKET_TIMEOUT"])
        + const["PARTITION_RECORD_WAIT"]
        + const["REQUEST_BUDGET"]
    )

    docs = _render(["opendes"])
    legal = _jobs(docs, "legal-init")[0]
    core = _jobs(docs, "partition-init")[0]
    assert legal["spec"]["activeDeadlineSeconds"] >= budget
    assert core["spec"]["activeDeadlineSeconds"] == 600


def test_entitlements_init_deadline_covers_the_record_wait_and_the_retries(init_scripts):
    """A full record wait must leave the same pod room to outlast a replica's
    cached miss, for a request in flight when the retries end, and for one
    request per system group after it."""
    const = _script_constants(init_scripts["init_entitlements.py"])
    pod_start = 20
    overrun = 2.0 + 5.0  # wait_for_partition's default delay and timeout
    job = _jobs(_render(["opendes"]), "entitlements-init")[0]
    requests = 1 + len(_env(job)["SYSTEM_GROUPS"].split(","))
    budget = (
        pod_start
        + const["PARTITION_RECORD_BY"]
        + _TOKEN_TIMEOUT
        + overrun
        + const["STALE_REPLICA_WAIT"]
        + const["RETRY_DELAY"]
        + requests * const["REQUEST_TIMEOUT"]
    )
    assert job["spec"]["activeDeadlineSeconds"] >= budget
    assert const["STALE_REPLICA_WAIT"] > 300


@pytest.mark.parametrize("request_seconds", [0.1, 5.0])
@pytest.mark.parametrize("readiness", [10.0, 79.0])
def test_entitlements_init_spends_one_clock_across_its_waits(
    init_scripts, monkeypatch, capsys, readiness, request_seconds
):
    """Readiness and the token come out of the record wait, and the group POST
    out of the tenant POST's retries."""
    monkeypatch.setenv("PARTITION", "opendes")
    monkeypatch.setenv("SYSTEM_GROUPS", "service.system-schema-service.editors")
    const = _script_constants(init_scripts["init_entitlements.py"])
    clock = [0.0]
    gate: dict[str, float] = {}

    def spend(seconds: float, result=None):
        clock[0] += seconds
        return result

    def wait_for_partition(partition, token, seconds):
        gate["seconds"] = seconds
        spend(seconds)
        gate["passed"] = clock[0]
        return True

    auth = types.ModuleType("auth")
    setattr(auth, "get_token", lambda: spend(59.0, "test-token"))
    wait = types.ModuleType("wait")
    setattr(wait, "wait_for_status", lambda *args, **kwargs: spend(readiness, True))
    setattr(wait, "wait_for_partition", wait_for_partition)
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)
    namespace: dict[str, object] = {"__name__": "init_entitlements_test"}
    exec(init_scripts["init_entitlements.py"], namespace)
    namespace["time"] = types.SimpleNamespace(
        sleep=lambda seconds: spend(seconds), monotonic=lambda: clock[0]
    )

    def urlopen(req, timeout):
        spend(request_seconds)
        if req.full_url.endswith("/tenant-provisioning") and clock[0] > gate["passed"] + 150:
            return _FakeResponse(200, b"{}")
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            "error",
            email.message.Message(),
            io.BytesIO(b'{"message":"Invalid data partition id"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert cast(Callable[[], int], namespace["main"])() == 1
    assert gate["seconds"] == max(0.0, const["PARTITION_RECORD_BY"] - readiness - 59.0)
    retried = clock[0] - gate["passed"]
    assert const["STALE_REPLICA_WAIT"] <= retried
    assert retried <= const["STALE_REPLICA_WAIT"] + const["RETRY_DELAY"] + request_seconds
    assert "/groups -> 403" in capsys.readouterr().out


# auth.get_token's urlopen call in scripts.yaml uses timeout=60.
_TOKEN_TIMEOUT = 60


def test_members_deadline_covers_its_wait_budget(init_scripts):
    """The members Job renders with its own deadline; the script's wait plus
    REQUEST_BUDGET must fit inside it, and REQUEST_BUDGET itself must cover
    the token exchange and the calls the script actually makes, or the pod
    dies before printing a typed outcome."""
    const = _script_constants(init_scripts["init_members.py"])
    budget = (
        const["INFO_ATTEMPTS"] * (const["WAIT_DELAY"] + const["WAIT_SOCKET_TIMEOUT"])
        + const["REQUEST_BUDGET"]
    )
    calls = (
        1
        + len(const["CREATED_GROUPS"])
        + 2 * len(const["ROOT_GROUPS"])
        + 1
        + 2 * const["MAX_USER_GROUPS"]
        + 2 * len(const["MEMBER_USER_GROUPS"])
        + 2 * const["MAX_ROLE_SEEDS"]
    )
    docs = _render(["opendes"], _MEMBERS)
    job = _jobs(docs, "entitlements-members")[0]
    calls += 2 * len(_env(job)["SYSTEM_GROUPS"].split(","))
    assert const["REQUEST_BUDGET"] >= _TOKEN_TIMEOUT + calls * const["REQUEST_TIMEOUT"]
    budget += const["PARTITION_WAIT"] + const["PARTITION_RETRY_DELAY"] + const["REQUEST_TIMEOUT"]
    budget += const["WAIT_DELAY"] + const["WAIT_SOCKET_TIMEOUT"]

    assert job["spec"]["activeDeadlineSeconds"] >= budget


def test_legal_init_job_contract():
    docs = _render(["opendes"])
    job = _jobs(docs, "legal-init")[0]
    pod = job["spec"]["template"]

    assert pod["metadata"]["labels"]["azure.workload.identity/use"] == "true"
    container = pod["spec"]["containers"][0]
    env = {entry["name"]: entry for entry in container["env"]}
    assert env["PARTITION"]["value"] == "opendes"
    # The default tag is partition-prefixed from the chart's legalTag value.
    assert env["LEGAL_TAG"]["value"] == "opendes-demo-legaltag"
    kv_ref = env["KEYVAULT_NAME"]["valueFrom"]["configMapKeyRef"]
    assert (kv_ref["name"], kv_ref["key"]) == ("osdu-config", "KEYVAULT_NAME")
    assert container["command"] == ["python", "/scripts/init_legal.py"]


def test_init_scripts_compile(init_scripts):
    """The scripts ConfigMap embeds Python sources as YAML block scalars; a
    stray indent or quote breaks them only at Job runtime. Compile each one."""
    assert "init_legal.py" in init_scripts
    assert "init_members.py" in init_scripts
    assert "load_records.py" in init_scripts
    for name, source in init_scripts.items():
        compile(source, name, "exec")


# --- init_legal.py execution harness -----------------------------------------

_BASE_ENV = {
    "PARTITION": "opendes",
    "LEGAL_TAG": "opendes-demo-legaltag",
    "KEYVAULT_NAME": "kv-test",
    "LEGAL_HOST": None,
    "PARTITION_HOST": None,
}

_BLOB_ENDPOINT = "https://acct.blob.core.windows.net/"

# Must match the legal service's AZURE_STORAGE_CONTAINER_NAME (services/legal.yaml).
_CONFIG_CONTAINER = "legal-service-azure-configuration"


class _Unrouted(BaseException):
    """Not an Exception, so a routing gap surfaces instead of being swallowed
    by the script's own `except Exception` boundary as unexpected_error."""


@dataclass
class _Call:
    route: str
    url: str
    method: str
    headers: dict[str, str]
    body: bytes | None


@dataclass
class _Result:
    exit_code: int
    stdout: str
    calls: list[_Call]
    termination_message: str = ""
    sleeps: list[float] = field(default_factory=list)

    def routed(self, route: str) -> list[_Call]:
        return [call for call in self.calls if call.route == route]


class _FakeResponse:
    def __init__(self, code: int, body: bytes):
        self._code = code
        self._body = body

    def getcode(self) -> int:
        return self._code

    def read(self) -> bytes:
        return self._body


def _responds(code: int, body: bytes = b"{}"):
    def handler(url: str) -> _FakeResponse:
        return _FakeResponse(code, body)

    return handler


def _http_error(code: int, body: bytes = b"denied"):
    def handler(url: str):
        raise urllib.error.HTTPError(url, code, "error", email.message.Message(), io.BytesIO(body))

    return handler


def _transport_error(reason: str = "connection refused"):
    def handler(url: str):
        raise urllib.error.URLError(reason)

    return handler


def test_entitlements_init_retries_until_partition_is_visible(init_scripts, monkeypatch, capsys):
    monkeypatch.setenv("PARTITION", "opendes")
    auth = types.ModuleType("auth")
    setattr(auth, "get_token", lambda: "test-token")
    wait = types.ModuleType("wait")
    setattr(wait, "wait_for_status", lambda *args, **kwargs: True)
    setattr(wait, "wait_for_partition", lambda *args, **kwargs: True)
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)

    namespace: dict[str, object] = {"__name__": "init_entitlements_test"}
    exec(init_scripts["init_entitlements.py"], namespace)
    time_module = namespace["time"]
    assert isinstance(time_module, types.ModuleType)
    monkeypatch.setattr(time_module, "sleep", lambda _: None)

    responses = iter([403, 403, 200])
    requests = []

    def urlopen(req, timeout):
        requests.append(req)
        code = next(responses)
        if code == 403:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "error",
                email.message.Message(),
                io.BytesIO(b'{"message":"Invalid data partition id"}'),
            )
        return _FakeResponse(code, b"")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    main = cast(Callable[[], int], namespace["main"])
    assert main() == 0
    assert len(requests) == 3
    assert all(req.headers["Data-partition-id"] == "opendes" for req in requests)
    assert capsys.readouterr().out.count("Partition is not visible to entitlements yet") == 2


def test_entitlements_init_fails_fast_on_unrelated_forbidden(init_scripts, monkeypatch, capsys):
    monkeypatch.setenv("PARTITION", "opendes")
    auth = types.ModuleType("auth")
    setattr(auth, "get_token", lambda: "test-token")
    wait = types.ModuleType("wait")
    setattr(wait, "wait_for_status", lambda *args, **kwargs: True)
    setattr(wait, "wait_for_partition", lambda *args, **kwargs: True)
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)

    namespace: dict[str, object] = {"__name__": "init_entitlements_test"}
    exec(init_scripts["init_entitlements.py"], namespace)
    time_module = namespace["time"]
    assert isinstance(time_module, types.ModuleType)
    sleeps: list[float] = []
    monkeypatch.setattr(time_module, "sleep", lambda seconds: sleeps.append(seconds))

    requests = []

    def urlopen(req, timeout):
        requests.append(req)
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            "error",
            email.message.Message(),
            io.BytesIO(b'{"message":"Access denied"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    main = cast(Callable[[], int], namespace["main"])
    assert main() == 1
    assert len(requests) == 1
    assert "Partition is not visible to entitlements yet" not in capsys.readouterr().out
    assert sleeps == []


@pytest.mark.parametrize(
    ("group_code", "exit_code"), [(201, 0), (409, 0), (403, 1)], ids=["created", "exists", "denied"]
)
def test_entitlements_init_creates_the_system_groups_after_provisioning(
    init_scripts, monkeypatch, group_code, exit_code
):
    monkeypatch.setenv("PARTITION", "opendes")
    monkeypatch.setenv("SYSTEM_GROUPS", ",".join(_SYSTEM_GROUPS))
    auth = types.ModuleType("auth")
    setattr(auth, "get_token", lambda: "test-token")
    wait = types.ModuleType("wait")
    setattr(wait, "wait_for_status", lambda *args, **kwargs: True)
    setattr(wait, "wait_for_partition", lambda *args, **kwargs: True)
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)

    namespace: dict[str, object] = {"__name__": "init_entitlements_test"}
    exec(init_scripts["init_entitlements.py"], namespace)
    requests = []

    def urlopen(req, timeout):
        requests.append(req)
        code = 409 if req.full_url.endswith("/tenant-provisioning") else group_code
        if code >= 400:
            raise urllib.error.HTTPError(
                req.full_url, code, "error", email.message.Message(), io.BytesIO(b"{}")
            )
        return _FakeResponse(code, b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    main = cast(Callable[[], int], namespace["main"])
    assert main() == exit_code
    provision, *creates = requests
    assert provision.full_url.endswith("/tenant-provisioning")
    assert all(req.full_url.endswith("/groups") for req in creates)
    # A refused create stops the Job at the first group.
    expected = _SYSTEM_GROUPS if exit_code == 0 else _SYSTEM_GROUPS[:1]
    assert tuple(json.loads(req.data)["name"] for req in creates) == expected
    assert all(req.headers["Data-partition-id"] == "opendes" for req in creates)


# --- init_members.py execution harness ---------------------------------------

_GROUPS = {
    "users": "users@opendes.dataservices.energy",
    "users.datalake.ops": "users.datalake.ops@opendes.dataservices.energy",
    "users.datalake.admins": "users.datalake.admins@opendes.dataservices.energy",
    "users.data.root": "users.data.root@opendes.dataservices.energy",
    "users.datalake.delegation": "users.datalake.delegation@opendes.dataservices.energy",
    "users.datalake.impersonation": "users.datalake.impersonation@opendes.dataservices.energy",
}
# Created by the OSDU identity when absent; the deploy identity joins both.
_CREATED_GROUPS = {
    "users.datalake.delegation": _GROUPS["users.datalake.delegation"],
    "users.datalake.impersonation": "users.datalake.impersonation@opendes.dataservices.energy",
}
_BOOTSTRAP_GROUPS = tuple(n for n in _GROUPS if n not in _CREATED_GROUPS)


# Groups only member users join: users, every service.<name>.user, and storage admin.
_USER_GROUPS = {
    "users": _GROUPS["users"],
    "service.entitlements.user": "service.entitlements.user@opendes.dataservices.energy",
    "service.legal.user": "service.legal.user@opendes.dataservices.energy",
    "service.storage.admin": "service.storage.admin@opendes.dataservices.energy",
}
_SYSTEM_GROUP = _SYSTEM_GROUPS[-1]
_ALL_GROUPS = {
    **_GROUPS,
    **_CREATED_GROUPS,
    **_USER_GROUPS,
    **{name: f"{name}@opendes.dataservices.energy" for name in _SYSTEM_GROUPS},
}


def _groups_listing(names=tuple(_ALL_GROUPS)) -> bytes:
    return json.dumps(
        {"groups": [{"name": n, "email": _ALL_GROUPS[n], "description": ""} for n in names]}
    ).encode()


def _run_members(
    init_scripts, monkeypatch, capsys, *, members="deployer-client-id", member_users="", **routes
):
    """Execute init_members.py against a routed fake of urlopen.

    Routes: ``groups`` (GET /groups), ``create`` (POST /groups), ``post``
    (POST members), ``get`` (GET members); each a handler(url) returning a
    _FakeResponse or raising.
    """
    monkeypatch.setenv("PARTITION", "opendes")
    monkeypatch.setenv("MEMBERS", members)
    monkeypatch.setenv("MEMBER_USERS", member_users)
    termination_log = Path(tempfile.mkdtemp()) / "termination-log"
    monkeypatch.setenv("TERMINATION_MESSAGE_PATH", str(termination_log))
    auth = types.ModuleType("auth")
    setattr(auth, "get_token", lambda: "test-token")
    wait = types.ModuleType("wait")
    setattr(wait, "wait_for_status", lambda *args, **kwargs: routes.get("info", True))
    clock = [0.0]
    sleeps: list[float] = []

    def wait_for_partition(*args, **kwargs) -> bool:
        clock[0] += routes.get("record_wait", 0.0)
        return routes.get("partition", True)

    setattr(wait, "wait_for_partition", wait_for_partition)
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)

    namespace: dict[str, object] = {"__name__": "init_members_test"}
    exec(init_scripts["init_members.py"], namespace)

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    namespace["time"] = types.SimpleNamespace(sleep=sleep, monotonic=lambda: clock[0])
    calls: list[_Call] = []
    member_lists = {email: set() for email in _ALL_GROUPS.values()}

    def urlopen(req, timeout):
        url, method = req.full_url, req.get_method()
        if url.endswith("/groups") and method == "GET":
            route = "groups"
            default = _responds(200, _groups_listing())
        elif url.endswith("/groups"):
            route = "create"
            name = json.loads(req.data)["name"]
            created = {"name": name, "email": _CREATED_GROUPS[name], "description": ""}

            def default(url, created=created):
                return _FakeResponse(201, json.dumps(created).encode())
        elif method == "POST":
            route = "post"
            email = url.rsplit("/groups/", 1)[1].removesuffix("/members")
            member_lists[email].add(json.loads(req.data)["email"].upper())

            def default(url):
                return _FakeResponse(200, b"{}")
        else:
            route = "get"
            email = url.rsplit("/groups/", 1)[1].removesuffix("/members")
            listing = {"members": [{"email": m, "role": "MEMBER"} for m in member_lists[email]]}

            def default(url, listing=listing):
                return _FakeResponse(200, json.dumps(listing).encode())

        calls.append(_Call(route, url, method, dict(req.headers), req.data))
        return routes.get(route, default)(url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    main = cast(Callable[[], int], namespace["main"])
    rc = main()
    message = termination_log.read_text() if termination_log.exists() else ""
    return _Result(rc, capsys.readouterr().out, calls, message, sleeps)


def test_members_seeds_every_root_group_and_verifies(init_scripts, monkeypatch, capsys):
    result = _run_members(init_scripts, monkeypatch, capsys, members="b-id,a-id")

    assert result.exit_code == 0
    assert "entitlements-members outcome: seeded" in result.stdout
    assert result.routed("create") == []
    posts = result.routed("post")
    assert len(posts) == 12
    assert {json.loads(p.body)["email"] for p in posts} == {"a-id", "b-id"}
    assert {json.loads(p.body)["role"] for p in posts} == {"MEMBER"}
    assert {p.url.rsplit("/groups/", 1)[1].removesuffix("/members") for p in posts} == set(
        _GROUPS.values()
    )
    assert all(p.headers["Data-partition-id"] == "opendes" for p in posts)
    assert len(result.routed("get")) == 6


def test_members_seeds_member_users_into_the_user_groups_and_storage_admin_only(
    init_scripts, monkeypatch, capsys
):
    result = _run_members(init_scripts, monkeypatch, capsys, member_users="member-client-id")

    assert result.exit_code == 0
    posts = [
        (json.loads(p.body)["email"], p.url.rsplit("/groups/", 1)[1].removesuffix("/members"))
        for p in result.routed("post")
    ]
    member_posts = {g for m, g in posts if m == "member-client-id"}
    assert member_posts == set(_USER_GROUPS.values())
    admin_posts = {g for m, g in posts if m == "deployer-client-id"}
    assert admin_posts == set(_GROUPS.values())


def test_members_seeds_members_alone_into_the_system_groups(init_scripts, monkeypatch, capsys):
    monkeypatch.setenv("SYSTEM_GROUPS", ",".join(_SYSTEM_GROUPS))
    result = _run_members(init_scripts, monkeypatch, capsys, member_users="member-client-id")

    assert result.exit_code == 0
    for name in _SYSTEM_GROUPS:
        posts = [p for p in result.routed("post") if f"/groups/{_ALL_GROUPS[name]}/" in p.url]
        assert [json.loads(p.body)["email"] for p in posts] == ["deployer-client-id"], name


def test_members_waits_for_a_system_group_the_init_job_has_yet_to_create(
    init_scripts, monkeypatch, capsys
):
    monkeypatch.setenv("SYSTEM_GROUPS", ",".join(_SYSTEM_GROUPS))
    before = _groups_listing(tuple(n for n in _ALL_GROUPS if n != _SYSTEM_GROUP))
    listings = iter([before, before, _groups_listing()])

    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        groups=lambda url: _FakeResponse(200, next(listings)),
    )

    assert result.exit_code == 0, result.stdout
    assert len(result.sleeps) == 2


def test_members_fails_before_any_write_when_a_system_group_is_missing(
    init_scripts, monkeypatch, capsys
):
    monkeypatch.setenv("SYSTEM_GROUPS", ",".join(_SYSTEM_GROUPS))
    names = tuple(n for n in _ALL_GROUPS if n != _SYSTEM_GROUP)
    result = _run_members(
        init_scripts, monkeypatch, capsys, groups=_responds(200, _groups_listing(names))
    )

    assert result.exit_code == 1
    assert result.termination_message == (
        "entitlements-members outcome: group_missing: system groups not visible to the "
        f"owner: {_SYSTEM_GROUP}; deployer-client-id not seeded"
    )
    assert result.routed("post") == []
    const = _script_constants(init_scripts["init_members.py"])
    assert sum(result.sleeps) == const["PARTITION_WAIT"]


def test_members_adds_each_role_seed_to_its_one_group(init_scripts, monkeypatch, capsys):
    monkeypatch.setenv("ROLE_SEEDS", "role-id=service.legal.user,role-id=service.entitlements.user")
    result = _run_members(init_scripts, monkeypatch, capsys)

    assert result.exit_code == 0
    role_posts = {
        p.url.rsplit("/groups/", 1)[1].removesuffix("/members")
        for p in result.routed("post")
        if json.loads(p.body)["email"] == "role-id"
    }
    assert role_posts == {
        _ALL_GROUPS["service.legal.user"],
        _ALL_GROUPS["service.entitlements.user"],
    }


@pytest.mark.parametrize(
    ("seeds", "expected"),
    [
        (
            "role-id=service.secret.admin",
            "group_missing: role seed groups not visible to the owner: service.secret.admin",
        ),
        ("role-id", "config_missing: ROLE_SEEDS entry 'role-id' is not <principal>=<group>"),
        (None, "too_many_role_seeds"),
    ],
)
def test_members_refuses_role_seeds_before_any_write(
    init_scripts, monkeypatch, capsys, seeds, expected
):
    if seeds is None:
        count = _script_constants(init_scripts["init_members.py"])["MAX_ROLE_SEEDS"] + 1
        seeds = ",".join(f"role-{i}=service.legal.user" for i in range(count))
    monkeypatch.setenv("ROLE_SEEDS", seeds)
    result = _run_members(init_scripts, monkeypatch, capsys)

    assert result.exit_code == 1
    assert result.termination_message.startswith(f"entitlements-members outcome: {expected}")
    assert result.routed("post") == []


def test_members_refuses_a_missing_role_group_before_creating_any_group(
    init_scripts, monkeypatch, capsys
):
    groups = {n: e for n, e in _ALL_GROUPS.items() if n not in _CREATED_GROUPS}
    listing = json.dumps(
        {"groups": [{"name": n, "email": e, "description": ""} for n, e in groups.items()]}
    ).encode()
    monkeypatch.setenv("ROLE_SEEDS", "role-id=service.secret.admin")

    result = _run_members(init_scripts, monkeypatch, capsys, groups=_responds(200, listing))

    assert "entitlements-members outcome: group_missing" in result.stdout
    assert result.routed("create") == []
    assert result.routed("post") == []


def test_members_fails_closed_when_the_listing_exceeds_max_user_groups(
    init_scripts, monkeypatch, capsys
):
    """The deadline is only a true upper bound if the number of
    service.<name>.user groups seeded per member user is itself bounded, so
    a listing carrying more than MAX_USER_GROUPS must refuse before any write,
    including the impersonation groups it would otherwise create."""
    const = _script_constants(init_scripts["init_members.py"])
    max_groups = const["MAX_USER_GROUPS"]
    extra = {
        f"service.svc{i}.user": f"service.svc{i}.user@opendes.dataservices.energy"
        for i in range(max_groups + 1)
    }
    groups = {**{n: _GROUPS[n] for n in _BOOTSTRAP_GROUPS}, **extra}
    listing = json.dumps(
        {"groups": [{"name": n, "email": e, "description": ""} for n, e in groups.items()]}
    ).encode()

    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        member_users="member-client-id",
        groups=_responds(200, listing),
    )

    assert result.exit_code == 1
    assert "entitlements-members outcome: too_many_user_groups" in result.stdout
    assert result.routed("create") == []
    assert result.routed("post") == []


def test_members_creates_the_impersonation_groups_the_bootstrap_lacks(
    init_scripts, monkeypatch, capsys
):
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        groups=_responds(200, _groups_listing(_BOOTSTRAP_GROUPS)),
    )

    assert result.exit_code == 0
    assert "entitlements-members outcome: seeded" in result.stdout
    creates = result.routed("create")
    assert [json.loads(c.body)["name"] for c in creates] == [
        "users.datalake.delegation",
        "users.datalake.impersonation",
    ]
    assert all(json.loads(c.body)["description"] for c in creates)
    posted_to = {
        p.url.rsplit("/groups/", 1)[1].removesuffix("/members") for p in result.routed("post")
    }
    assert _CREATED_GROUPS["users.datalake.delegation"] in posted_to
    assert _CREATED_GROUPS["users.datalake.impersonation"] in posted_to


def test_members_derives_the_created_group_email_when_the_service_omits_it(
    init_scripts, monkeypatch, capsys
):
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        groups=_responds(200, _groups_listing(_BOOTSTRAP_GROUPS)),
        create=_http_error(409, b"exists"),
    )

    assert result.exit_code == 0
    posted_to = {
        p.url.rsplit("/groups/", 1)[1].removesuffix("/members") for p in result.routed("post")
    }
    assert _CREATED_GROUPS["users.datalake.delegation"] in posted_to


def test_members_fails_when_the_service_rejects_a_group(init_scripts, monkeypatch, capsys):
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        groups=_responds(200, _groups_listing(_BOOTSTRAP_GROUPS)),
        create=_http_error(403, b"forbidden"),
    )

    assert result.exit_code == 1
    assert "entitlements-members outcome: group_rejected" in result.stdout
    assert "users.datalake.delegation was not created (403)" in result.stdout
    assert result.routed("post") == []


def test_members_treats_conflict_as_already_a_member(init_scripts, monkeypatch, capsys):
    listing = json.dumps({"members": [{"email": "deployer-client-id", "role": "MEMBER"}]}).encode()
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        post=_http_error(409, b"exists"),
        get=_responds(200, listing),
    )

    assert result.exit_code == 0
    assert "entitlements-members outcome: already_member" in result.stdout


def test_members_fails_when_a_root_group_is_missing(init_scripts, monkeypatch, capsys):
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        groups=_responds(200, _groups_listing(("users", "users.datalake.ops"))),
    )

    assert result.exit_code == 1
    assert "entitlements-members outcome: group_missing" in result.stdout
    assert "users.datalake.admins, users.data.root" in result.stdout
    assert result.routed("post") == []
    assert result.termination_message == (
        "entitlements-members outcome: group_missing: "
        "root groups not visible to the owner: users.datalake.admins, users.data.root; "
        "deployer-client-id not seeded"
    )


def test_members_fails_before_any_write_when_a_member_user_group_is_missing(
    init_scripts, monkeypatch, capsys
):
    names = tuple(n for n in _ALL_GROUPS if n != "service.storage.admin")
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        member_users="member-client-id",
        groups=_responds(200, _groups_listing(names)),
    )

    assert result.exit_code == 1
    assert result.routed("create") == []
    assert result.routed("post") == []
    assert result.termination_message == (
        "entitlements-members outcome: group_missing: "
        "member user groups not visible to the owner: service.storage.admin; "
        "member-client-id not seeded"
    )


def test_members_fails_when_the_service_rejects_a_member(init_scripts, monkeypatch, capsys):
    result = _run_members(init_scripts, monkeypatch, capsys, post=_http_error(403, b"forbidden"))

    assert result.exit_code == 1
    assert "entitlements-members outcome: member_rejected" in result.stdout
    assert "deployer-client-id was not added to users@opendes.dataservices.energy" in result.stdout
    assert len(result.routed("post")) == 1


def test_members_fails_when_verification_does_not_list_the_member(
    init_scripts, monkeypatch, capsys
):
    result = _run_members(init_scripts, monkeypatch, capsys, get=_responds(200, b'{"members": []}'))

    assert result.exit_code == 1
    assert "entitlements-members outcome: verify_failed" in result.stdout
    assert "is not a member of users@opendes.dataservices.energy" in result.stdout


def test_members_times_out_waiting_for_entitlements(init_scripts, monkeypatch, capsys):
    result = _run_members(init_scripts, monkeypatch, capsys, info=False)

    assert result.exit_code == 1
    assert "entitlements-members outcome: service_timeout" in result.stdout
    assert result.calls == []


def test_members_times_out_waiting_for_the_partition_record(init_scripts, monkeypatch, capsys):
    result = _run_members(init_scripts, monkeypatch, capsys, partition=False)

    assert result.exit_code == 1
    assert "entitlements-members outcome: partition_record_timeout" in result.stdout
    assert result.calls == []


_STALE_PARTITION = b'{"code":403,"message":"Invalid data partition id"}'


def _stale_then(count: int, then):
    remaining = [count]

    def handler(url):
        if remaining[0]:
            remaining[0] -= 1
            return _http_error(403, _STALE_PARTITION)(url)
        return then(url)

    return handler


def test_members_retries_a_replica_that_does_not_know_the_partition_yet(
    init_scripts, monkeypatch, capsys
):
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        groups=_stale_then(2, _responds(200, _groups_listing())),
        post=_stale_then(1, _responds(200)),
    )

    assert result.exit_code == 0, result.stdout
    assert "entitlements-members outcome: seeded" in result.stdout
    assert len(result.routed("groups")) == 3
    assert len(result.sleeps) == 3


def test_members_stops_retrying_the_partition_after_the_wait(init_scripts, monkeypatch, capsys):
    const = _script_constants(init_scripts["init_members.py"])
    result = _run_members(
        init_scripts, monkeypatch, capsys, groups=_http_error(403, _STALE_PARTITION)
    )

    assert result.exit_code == 1
    assert result.termination_message == (
        "entitlements-members outcome: group_missing: GET /groups returned 403 for the owner"
    )
    assert sum(result.sleeps) == const["PARTITION_WAIT"]


def test_members_record_wait_spends_the_partition_budget(init_scripts, monkeypatch, capsys):
    const = _script_constants(init_scripts["init_members.py"])
    result = _run_members(
        init_scripts,
        monkeypatch,
        capsys,
        record_wait=400.0,
        groups=_http_error(403, _STALE_PARTITION),
    )

    assert result.exit_code == 1
    assert sum(result.sleeps) == const["PARTITION_WAIT"] - 400.0


def test_members_fails_on_transport_error(init_scripts, monkeypatch, capsys):
    with pytest.raises(urllib.error.URLError):
        _run_members(init_scripts, monkeypatch, capsys, groups=_transport_error())


_RECORD = json.dumps(
    {
        "properties": {
            "compliance-ruleset": {"sensitive": False, "value": "shared"},
            "app-dev-sp-username": {"sensitive": False, "value": "osdu-client-id"},
            "serviceAccount": {"sensitive": False, "value": "osdu-client-id"},
        }
    }
)


def _run_partition_init(init_scripts, tmp_path, monkeypatch, capsys, *, post, patch=None):
    """Execute init_partition.py against a routed fake of urlopen: ``post``
    answers the create, ``patch`` the update a 409 falls back to."""
    records = tmp_path / "partition-records"
    records.mkdir()
    (records / "opendes.json").write_text(_RECORD, encoding="utf-8")
    monkeypatch.setenv("PARTITION", "opendes")
    auth = types.ModuleType("auth")
    setattr(auth, "get_token", lambda: "test-token")
    wait = types.ModuleType("wait")
    setattr(wait, "wait_for_status", lambda *args, **kwargs: True)
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)
    calls: list[_Call] = []

    def urlopen(req, timeout):
        route = req.get_method().lower()
        calls.append(_Call(route, req.full_url, req.get_method(), dict(req.headers), req.data))
        handler = {"post": post, "patch": patch}[route]
        assert handler is not None, f"unexpected {route}"
        return handler(req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    source = init_scripts["init_partition.py"].replace(
        'RECORD_PATH = f"/partition-records/{PARTITION}.json"',
        f'RECORD_PATH = f"{records}/{{PARTITION}}.json"',
    )
    capsys.readouterr()
    try:
        exec(source, {"__name__": "__main__"})
        exit_code = 0
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
    return _Result(exit_code, capsys.readouterr().out, calls)


def test_partition_init_creates_the_record(init_scripts, tmp_path, monkeypatch, capsys):
    result = _run_partition_init(init_scripts, tmp_path, monkeypatch, capsys, post=_responds(201))

    assert result.exit_code == 0
    assert [c.route for c in result.calls] == ["post"]
    assert json.loads(result.calls[0].body) == json.loads(_RECORD)


def test_partition_init_updates_an_existing_record(init_scripts, tmp_path, monkeypatch, capsys):
    """A record created by an older template is brought up to date: the
    properties are PATCHed without the id the service added at create time,
    which it refuses in an update."""
    result = _run_partition_init(
        init_scripts,
        tmp_path,
        monkeypatch,
        capsys,
        post=_http_error(409, b"exists"),
        patch=_responds(204, b""),
    )

    assert result.exit_code == 0
    assert [c.route for c in result.calls] == ["post", "patch"]
    patched = json.loads(result.calls[1].body)["properties"]
    assert "id" not in patched
    assert patched["serviceAccount"] == {"sensitive": False, "value": "osdu-client-id"}
    assert "updating its properties" in result.stdout


def test_partition_init_fails_when_the_update_is_rejected(
    init_scripts, tmp_path, monkeypatch, capsys
):
    result = _run_partition_init(
        init_scripts,
        tmp_path,
        monkeypatch,
        capsys,
        post=_http_error(409, b"exists"),
        patch=_http_error(403, b"forbidden"),
    )

    assert result.exit_code == 1


# The properties init_legal.py POSTs. Pinned to the script itself by
# test_legal_init_accepts_an_existing_tag_that_matches, so a change to
# tag_body() cannot leave the verification fixtures agreeing with nothing.
_TAG_PROPERTIES = {
    "countryOfOrigin": ["US"],
    "contractId": "No Contract Related",
    "expirationDate": "2099-01-01",
    "dataType": "Public Domain Data",
    "originator": "OSDU",
    "securityClassification": "Public",
    "exportClassification": "EAR99",
    "personalData": "No Personal Data",
}


def _existing_tag(**overrides) -> bytes:
    return json.dumps(
        {"name": "opendes-demo-legaltag", "properties": {**_TAG_PROPERTIES, **overrides}}
    ).encode()


_DEFAULT_ROUTES = {
    "legal_info": _responds(200),
    "partition_record": _responds(200),
    "keyvault": _responds(200, json.dumps({"value": _BLOB_ENDPOINT}).encode()),
    "blob_upload": _responds(201),
    "legaltags_get": _responds(200, b"[]"),
    "legaltags_post": _responds(201, b'{"name": "opendes-demo-legaltag"}'),
    "legaltags_by_name": _responds(200, _existing_tag()),
    "legaltags_validate": _responds(200, b'{"invalidLegalTags": []}'),
}


def _fake_get_token(resource: str = "https://management.azure.com/") -> str:
    return "fake-token"


def _route_of(url: str, method: str) -> str:
    if url.endswith("/api/legal/v1/info"):
        return "legal_info"
    if "/api/partition/v1/partitions/" in url:
        return "partition_record"
    if ".vault.azure.net/secrets/" in url:
        return "keyvault"
    if url.endswith("/Legal_COO.json"):
        return "blob_upload"
    if url.endswith("/legaltags"):
        return "legaltags_get" if method == "GET" else "legaltags_post"
    if url.endswith("/legaltags:validate"):
        return "legaltags_validate"
    if "/api/legal/v1/legaltags/" in url:
        return "legaltags_by_name"
    raise _Unrouted(f"{method} {url}")


@pytest.fixture
def legal_init(init_scripts, tmp_path, monkeypatch, capsys):
    """Return a `run()` that executes the rendered init_legal.py in-process.

    The real wait.py is imported so the retry gates are genuinely exercised;
    auth.py is replaced by a stub so no token is ever minted.
    """
    wait_path = tmp_path / "wait.py"
    wait_path.write_text(init_scripts["wait.py"], encoding="utf-8")
    script_path = tmp_path / "init_legal.py"
    script_path.write_text(init_scripts["init_legal.py"], encoding="utf-8")

    def run(routes: dict | None = None, env: dict | None = None, token=None) -> _Result:
        for name, value in {**_BASE_ENV, **(env or {})}.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)

        table = {**_DEFAULT_ROUTES, **(routes or {})}
        calls: list[_Call] = []

        def urlopen(req, timeout=None):
            route = _route_of(req.full_url, req.get_method())
            headers = {key.lower(): value for key, value in req.headers.items()}
            calls.append(_Call(route, req.full_url, req.get_method(), headers, req.data))
            return table[route](req.full_url)

        auth = types.ModuleType("auth")
        auth.__dict__["get_token"] = token or _fake_get_token
        monkeypatch.setitem(sys.modules, "auth", auth)

        spec = importlib.util.spec_from_file_location("wait", wait_path)
        assert spec is not None and spec.loader is not None
        wait = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, "wait", wait)
        spec.loader.exec_module(wait)
        clock = [0.0]

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        monkeypatch.setattr(
            wait, "time", types.SimpleNamespace(sleep=sleep, monotonic=lambda: clock[0])
        )

        # The script prepends /scripts to sys.path; hand it a copy to mutate.
        monkeypatch.setattr(sys, "path", list(sys.path))
        monkeypatch.setattr(time, "sleep", lambda seconds: None)
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)

        source = compile(script_path.read_text(encoding="utf-8"), str(script_path), "exec")
        capsys.readouterr()
        try:
            exec(source, {"__name__": "__main__", "__file__": str(script_path)})
            exit_code = 0
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else 1
        return _Result(exit_code, capsys.readouterr().out, calls)

    return run


def test_legal_init_creates_tag(legal_init):
    result = legal_init()
    assert result.exit_code == 0
    assert "legal-init outcome: created" in result.stdout

    put = result.routed("blob_upload")[0]
    assert put.method == "PUT"
    assert put.url == f"{_BLOB_ENDPOINT.rstrip('/')}/{_CONFIG_CONTAINER}/Legal_COO.json"
    # Storage rejects a bearer-authorized request that carries no request date.
    assert put.headers["x-ms-date"].endswith("GMT")
    assert put.headers["x-ms-blob-type"] == "BlockBlob"

    # The staged catalog overrides legal's defaults, so keeping the tag's
    # country inside it means the tag validates regardless of what those
    # defaults carry for it.
    catalog_countries = {entry["alpha2"] for entry in json.loads(put.body)}
    post = result.routed("legaltags_post")[0]
    tag_countries = set(json.loads(post.body)["properties"]["countryOfOrigin"])
    assert tag_countries <= catalog_countries, (
        f"default tag declares {sorted(tag_countries - catalog_countries)} "
        "absent from the staged COO catalog"
    )


_CONFLICT = {"legaltags_post": _http_error(409, b"already exists")}


def test_legal_init_accepts_an_existing_tag_that_matches(legal_init):
    """A 409 is success only after the stored tag is checked, so the check has
    to actually run: both verification calls are asserted here, and the fixture
    they answer with is pinned to the body the script POSTs."""
    result = legal_init(_CONFLICT)
    assert result.exit_code == 0
    assert "legal-init outcome: already_exists" in result.stdout
    assert len(result.routed("legaltags_by_name")) == 1
    assert len(result.routed("legaltags_validate")) == 1

    post = result.routed("legaltags_post")[0]
    assert json.loads(post.body)["properties"] == _TAG_PROPERTIES


def test_legal_init_rejects_an_existing_tag_configured_differently(legal_init):
    """A taken name is not proof of convergence: a same-name tag carrying
    another country would let the acceptance suite reference a tag the stack
    never agreed to create."""
    result = legal_init(
        {**_CONFLICT, "legaltags_by_name": _responds(200, _existing_tag(countryOfOrigin=["MY"]))}
    )
    assert result.exit_code == 1
    assert "legal-init outcome: legal_tag_conflict" in result.stdout
    assert "countryOfOrigin" in result.stdout
    assert result.routed("legaltags_validate") == []


def test_legal_init_rejects_an_existing_tag_legal_calls_invalid(legal_init):
    """Matching properties are not enough; legal owns the validity verdict, so
    an expired tag with the right shape still fails."""
    invalid = json.dumps(
        {"invalidLegalTags": [{"name": "opendes-demo-legaltag", "reason": "Expired"}]}
    ).encode()
    result = legal_init({**_CONFLICT, "legaltags_validate": _responds(200, invalid)})
    assert result.exit_code == 1
    assert "legal-init outcome: legal_tag_conflict" in result.stdout
    assert "Expired" in result.stdout


def test_legal_init_reports_a_conflict_when_verification_cannot_run(legal_init):
    """An unverifiable tag is not a verified one. The run must not fall through
    to the generic boundary and report already_exists or unexpected_error."""
    result = legal_init({**_CONFLICT, "legaltags_by_name": _http_error(404, b"not found")})
    assert result.exit_code == 1
    assert "legal-init outcome: legal_tag_conflict" in result.stdout


def test_legal_init_fails_on_rejected_tag(legal_init):
    result = legal_init({"legaltags_post": _http_error(400, b"invalid properties")})
    assert result.exit_code == 1
    assert "legal-init outcome: legal_tag_rejected" in result.stdout


def test_legal_init_fails_when_token_acquisition_fails(legal_init):
    """An unusable token is not a staging failure. The tag POST needs one too,
    so the run ends on auth_failed rather than continuing to a POST that cannot
    succeed and reporting the catalog as the problem."""

    def get_token(resource: str = "https://management.azure.com/") -> str:
        raise SystemExit("Token acquisition failed: 401 unauthorized_client")

    result = legal_init(token=get_token)
    assert result.exit_code == 1
    assert "legal-init outcome: auth_failed" in result.stdout
    assert result.routed("legaltags_post") == []


def test_legal_init_creates_the_tag_even_when_keyvault_denies(legal_init):
    """Catalog staging must not be able to cost the tag. The tag is what the
    Job exists to produce; the catalog only widens which countries validate,
    and the run still exits non-zero so the gap is visible."""
    result = legal_init({"keyvault": _http_error(403, b"Forbidden")})
    assert result.exit_code == 1
    assert "legal-init outcome: catalog_not_staged" in result.stdout
    assert result.routed("blob_upload") == []
    assert len(result.routed("legaltags_post")) == 1


def test_legal_init_creates_the_tag_even_when_blob_upload_denies(legal_init):
    result = legal_init({"blob_upload": _http_error(403, b"AuthorizationFailure")})
    assert result.exit_code == 1
    assert "legal-init outcome: catalog_not_staged" in result.stdout
    assert len(result.routed("legaltags_post")) == 1


def test_legal_init_creates_the_tag_when_keyvault_body_is_malformed(legal_init):
    """The invariant is staging-local, not exception-type-specific: a 2xx from
    Key Vault carrying an unusable body must cost the catalog, not the tag."""
    result = legal_init({"keyvault": _responds(200, b"<html>not json</html>")})
    assert result.exit_code == 1
    assert "legal-init outcome: catalog_not_staged" in result.stdout
    assert result.routed("blob_upload") == []
    assert len(result.routed("legaltags_post")) == 1


def test_legal_init_catalog_carries_the_country_the_suite_tests(legal_init):
    """The legal acceptance suite creates MY tags expecting 201, and its own
    uploader skips a blob that already exists, so our staged catalog is what
    those tests read. Malaysia has to be present at Client consent required:
    legal's default entry for MY is "Default", which is rejected."""
    put = legal_init().routed("blob_upload")[0]
    catalog = {entry["alpha2"]: entry for entry in json.loads(put.body)}
    assert catalog["MY"]["residencyRisk"] == "Client consent required"


def test_legal_init_fails_when_legal_never_authorizes(legal_init):
    """If entitlements never grants the bootstrap identity access, the authz
    gate must time out with its own code rather than POST an unauthorized tag."""
    result = legal_init({"legaltags_get": _http_error(403, b"not authorized")})
    assert result.exit_code == 1
    assert "legal-init outcome: legal_authz_timeout" in result.stdout
    assert result.routed("legaltags_post") == []

    gate = result.routed("legaltags_get")[0]
    assert gate.headers["authorization"] == "Bearer fake-token"
    assert gate.headers["data-partition-id"] == "opendes"


def test_legal_init_fails_on_transport_error(legal_init):
    result = legal_init({"legaltags_post": _transport_error()})
    assert result.exit_code == 1
    assert "legal-init outcome: unexpected_error" in result.stdout


def test_legal_init_fails_on_missing_config(legal_init):
    result = legal_init(env={"LEGAL_TAG": None})
    assert result.exit_code == 1
    assert "legal-init outcome: config_missing" in result.stdout
    assert result.calls == []


def test_legal_init_times_out_waiting_for_legal(legal_init):
    result = legal_init({"legal_info": _responds(503)})
    assert result.exit_code == 1
    assert "legal-init outcome: service_timeout" in result.stdout
    assert result.routed("keyvault") == []


@pytest.mark.parametrize("code", [404, 401, 403, 500])
def test_legal_init_times_out_waiting_for_partition_record(legal_init, code):
    result = legal_init({"partition_record": _http_error(code)})
    assert result.exit_code == 1
    assert "legal-init outcome: partition_record_timeout" in result.stdout
    assert result.routed("keyvault") == []
    assert result.routed("legaltags_get") == []

    gate = result.routed("partition_record")[0]
    assert gate.headers["authorization"] == "Bearer fake-token"
    assert gate.headers["data-partition-id"] == "opendes"


# --- partition record gate ---------------------------------------------------

_GATED = ("init_entitlements.py", "init_members.py", "init_legal.py")


def _run_gated(init_scripts, tmp_path, monkeypatch, script, record_codes):
    """Execute a gated script with the real wait.py and a fake clock that charges
    a record read its full timeout. Returns the exit code, each request's (route,
    partition header), and the elapsed time; the partition record answers from
    ``record_codes``, whose last entry repeats."""
    env = {**_BASE_ENV, "MEMBERS": "deployer-client-id"}
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("TERMINATION_MESSAGE_PATH", str(tmp_path / "termination-log"))

    auth = types.ModuleType("auth")
    auth.__dict__["get_token"] = _fake_get_token
    wait = types.ModuleType("wait")
    exec(init_scripts["wait.py"], wait.__dict__)
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)
    monkeypatch.setattr(sys, "path", list(sys.path))

    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    fake_time = types.SimpleNamespace(sleep=sleep, monotonic=lambda: clock[0])
    wait.__dict__["time"] = fake_time
    codes = list(record_codes)
    calls: list[tuple[str, str | None]] = []

    def urlopen(req, timeout=None):
        url = req.full_url
        headers = {key.lower(): value for key, value in req.headers.items()}
        if "/api/partition/v1/partitions/" in url:
            assert headers["authorization"] == "Bearer fake-token"
            assert timeout is not None and timeout == 5.0
            clock[0] += timeout
            code = codes.pop(0) if len(codes) > 1 else codes[0]
            calls.append((f"record {code}", headers.get("data-partition-id")))
            if code != 200:
                return _http_error(code)(url)
            return _responds(200)(url)
        if url.endswith("/info"):
            return _responds(200)(url)
        calls.append((url, headers.get("data-partition-id")))
        return _http_error(418)(url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    namespace: dict[str, object] = {"__name__": "gated"}
    exec(init_scripts[script], namespace)
    if "time" in namespace:
        namespace["time"] = fake_time
    main = cast(Callable[[], int], namespace["main"])
    return main(), calls, clock[0]


@pytest.mark.parametrize("script", _GATED)
def test_no_service_is_given_the_partition_before_its_record_exists(
    init_scripts, tmp_path, monkeypatch, capsys, script
):
    """A replica asked about a partition early caches the miss for five minutes."""
    _, calls, _ = _run_gated(init_scripts, tmp_path, monkeypatch, script, [404, 403, 0, 200])

    routes = [route for route, _ in calls]
    assert routes[:4] == ["record 404", "record 403", "record 0", "record 200"]
    assert len(routes) > 4, "the script stopped at the gate"
    assert any(partition == "opendes" for _, partition in calls[4:])


@pytest.mark.parametrize("script", _GATED)
def test_a_record_that_never_appears_fails_the_job_without_calling_a_service(
    init_scripts, tmp_path, monkeypatch, capsys, script
):
    exit_code, calls, elapsed = _run_gated(init_scripts, tmp_path, monkeypatch, script, [404])

    assert exit_code == 1
    assert {route for route, _ in calls} == {"record 404"}

    const = _script_constants(init_scripts[script])
    limit = next(
        const[name]
        for name in ("PARTITION_RECORD_BY", "PARTITION_RECORD_WAIT", "PARTITION_WAIT")
        if name in const
    )
    overrun = 2.0 + 5.0
    assert limit <= elapsed <= limit + overrun, "the deadline tests budget this wait"


# --- load_records.py execution harness ---------------------------------------

_LOAD_COMMIT = "99f8fc88d8ad838b5738ac5ad92ac643538b5766"
_LOAD_PATH = "ReferenceValues/Manifests/reference-data"
_LOAD_ROOT = f"data-definitions-{_LOAD_COMMIT}-ReferenceValues-Manifests-reference-data"
_BRACES = ("{" * 2, "}" * 2)


def _token(name: str) -> str:
    return f"{_BRACES[0]}{name}{_BRACES[1]}"


def _reference_record(name: str, kind: str = "ActivityType:1.0.0") -> dict:
    entity = kind.split(":", 1)[0]
    return {
        "id": f"{_token('NAMESPACE')}:reference-data--{entity}:{name}",
        "kind": f"osdu:wks:reference-data--{kind}",
        "acl": {"owners": [_token("DATA_OWNERS_GROUP")], "viewers": ["someone@else"]},
        "legal": {
            "legaltags": [_token("LEGAL_TAG")],
            "otherRelevantDataCountries": [_token("ISO_3166_ALPHA_2_CODE")],
        },
        "data": {"Name": name},
    }


def _manifest(*records: dict) -> bytes:
    return json.dumps({"kind": "osdu:wks:Manifest:1.0.0", "ReferenceData": list(records)}).encode()


def _archive(files: dict[str, bytes], sequence: list[str] | None, comment: str = _LOAD_COMMIT):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in files.items():
            archive.writestr(f"{_LOAD_ROOT}/{_LOAD_PATH}/{name}", body)
        if sequence is not None:
            listing = [{"FileName": f"{_LOAD_PATH}/{name}"} for name in sequence]
            archive.writestr(
                f"{_LOAD_ROOT}/{_LOAD_PATH}/IngestionSequence.json", json.dumps(listing)
            )
        archive.comment = comment.encode()
    return buffer.getvalue()


_LOAD_FILES = {
    "OPEN/B.json": _manifest(
        _reference_record("b1"), _reference_record("b2", "UnitOfMeasure:1.0.0")
    ),
    "FIXED/A.json": _manifest(_reference_record("a1"), _reference_record("b1")),
}


def _run_load(init_scripts, monkeypatch, capsys, *, files=None, sequence=None, **routes):
    """Execute load_records.py against a routed fake of urlopen.

    Routes: ``archive`` (the GitLab download), ``schema`` (GET one kind),
    ``put`` (PUT records); each a handler(url) returning a _FakeResponse or
    raising. ``info=False`` fails the /info wait; ``token`` replaces get_token.
    """
    files = _LOAD_FILES if files is None else files
    sequence = ["FIXED/A.json", "OPEN/B.json"] if sequence is None else sequence
    env = {
        "PARTITION": "opendes",
        "LEGAL_TAG": "opendes-demo-legaltag",
        "ENTITLEMENTS_DOMAIN": "dataservices.energy",
        "SOURCE_PROJECT": "osdu/data/data-definitions",
        "SOURCE_COMMIT": _LOAD_COMMIT,
        "SOURCE_PATH": _LOAD_PATH,
        **routes.pop("env", {}),
    }
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    termination_log = Path(tempfile.mkdtemp()) / "termination-log"
    monkeypatch.setenv("TERMINATION_MESSAGE_PATH", str(termination_log))
    auth = types.ModuleType("auth")
    setattr(auth, "get_token", routes.get("token", lambda: "test-token"))
    wait = types.ModuleType("wait")
    setattr(wait, "wait_for_status", lambda *args, **kwargs: routes.get("info", True))
    monkeypatch.setitem(sys.modules, "auth", auth)
    monkeypatch.setitem(sys.modules, "wait", wait)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    namespace: dict[str, object] = {"__name__": "load_records_test"}
    exec(init_scripts["load_records.py"], namespace)
    for name, value in routes.get("constants", {}).items():
        namespace[name] = value
    calls: list[_Call] = []
    defaults = {
        "archive": _responds(200, _archive(files, sequence)),
        "schema": _responds(200),
        "put": _responds(201, b'{"recordCount": 1, "skippedRecordIds": []}'),
    }

    def urlopen(req, timeout):
        url, method = req.full_url, req.get_method()
        if "/-/archive/" in url:
            route = "archive"
        elif "/api/schema-service/v1/schema/" in url and method == "GET":
            route = "schema"
        elif url.endswith("/api/storage/v2/records?skipdupes=true") and method == "PUT":
            route = "put"
        else:
            raise _Unrouted(f"{method} {url}")
        calls.append(_Call(route, url, method, dict(req.headers), req.data))
        return routes.get(route, defaults[route])(url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    main = cast(Callable[[], int], namespace["main"])
    rc = main()
    message = termination_log.read_text() if termination_log.exists() else ""
    return _Result(rc, capsys.readouterr().out, calls, message)


def _put_records(result: _Result) -> list[dict]:
    return [record for call in result.routed("put") for record in json.loads(call.body or b"[]")]


def test_load_records_loads_every_record_once_in_sequence_order(init_scripts, monkeypatch, capsys):
    result = _run_load(init_scripts, monkeypatch, capsys)

    assert result.exit_code == 0
    assert [record["data"]["Name"] for record in _put_records(result)] == ["a1", "b1", "b2"]
    assert result.termination_message == (
        "load-records outcome: loaded: source=osdu/data/data-definitions@99f8fc88d8ad "
        "total=3 loaded=3 skipped=0 failed=0"
    )
    assert f"/-/archive/{_LOAD_COMMIT}/data-definitions-{_LOAD_COMMIT}.zip" in (
        result.routed("archive")[0].url
    )


def test_load_records_substitutes_tokens_and_replaces_acl_and_legal(
    init_scripts, monkeypatch, capsys
):
    result = _run_load(init_scripts, monkeypatch, capsys)

    record = _put_records(result)[0]
    assert record["id"] == "opendes:reference-data--ActivityType:a1"
    assert record["acl"] == {
        "owners": ["data.default.owners@opendes.dataservices.energy"],
        "viewers": ["data.default.viewers@opendes.dataservices.energy"],
    }
    assert record["legal"] == {
        "legaltags": ["opendes-demo-legaltag"],
        "otherRelevantDataCountries": ["US"],
    }
    assert _BRACES[0] not in json.dumps(_put_records(result))
    headers = {key.lower(): value for key, value in result.routed("put")[0].headers.items()}
    assert headers["data-partition-id"] == "opendes"
    assert headers["authorization"] == "Bearer test-token"


def test_load_records_appends_manifests_the_sequence_omits(init_scripts, monkeypatch, capsys):
    result = _run_load(init_scripts, monkeypatch, capsys, sequence=["OPEN/B.json"])

    assert [record["data"]["Name"] for record in _put_records(result)] == ["b1", "b2", "a1"]


def test_load_records_checks_every_kind_before_any_write(init_scripts, monkeypatch, capsys):
    def schema(url: str):
        if "UnitOfMeasure" in url:
            return _http_error(404)(url)
        return _FakeResponse(200, b"{}")

    result = _run_load(init_scripts, monkeypatch, capsys, schema=schema)

    assert result.exit_code == 1
    assert len(result.routed("schema")) == 2
    assert result.routed("put") == []
    assert "load-records outcome: schema_behind" in result.termination_message
    assert "1 of 2 kinds are not registered" in result.termination_message
    assert "osdu:wks:reference-data--UnitOfMeasure:1.0.0" in result.termination_message


def test_load_records_names_at_most_twenty_missing_kinds(init_scripts, monkeypatch, capsys):
    records = [_reference_record(f"r{i}", f"Kind{i:02d}:1.0.0") for i in range(25)]
    result = _run_load(
        init_scripts,
        monkeypatch,
        capsys,
        files={"OPEN/Many.json": _manifest(*records)},
        sequence=[],
        schema=_http_error(404),
    )

    assert "25 of 25 kinds are not registered" in result.termination_message
    assert result.termination_message.count("reference-data--Kind") == 20
    assert result.termination_message.endswith("and 5 more")


def test_load_records_does_not_read_a_schema_outage_as_a_missing_kind(
    init_scripts, monkeypatch, capsys
):
    result = _run_load(init_scripts, monkeypatch, capsys, schema=_http_error(503))

    assert result.exit_code == 1
    assert result.routed("put") == []
    assert "load-records outcome: schema_unavailable" in result.termination_message


def test_load_records_splits_batches_at_the_storage_limit(init_scripts, monkeypatch, capsys):
    records = [_reference_record(f"r{i}") for i in range(5)]
    result = _run_load(
        init_scripts,
        monkeypatch,
        capsys,
        files={"OPEN/Five.json": _manifest(*records)},
        sequence=[],
        constants={"BATCH_SIZE": 2},
    )

    assert sorted(len(json.loads(call.body or b"[]")) for call in result.routed("put")) == [1, 2, 2]
    assert "total=5 loaded=5" in result.termination_message


def test_load_records_counts_a_conflict_and_skipped_duplicates_as_loaded(
    init_scripts, monkeypatch, capsys
):
    conflict = _run_load(init_scripts, monkeypatch, capsys, put=_http_error(409))
    assert conflict.exit_code == 0
    assert "total=3 loaded=3 skipped=0 failed=0" in conflict.termination_message

    body = json.dumps({"recordCount": 3, "skippedRecordIds": ["x", "y", "z"]}).encode()
    skipped = _run_load(init_scripts, monkeypatch, capsys, put=_responds(201, body))
    assert skipped.exit_code == 0
    assert "total=3 loaded=3 skipped=3 failed=0" in skipped.termination_message


def test_load_records_retries_a_server_error_then_succeeds(init_scripts, monkeypatch, capsys):
    answers = iter([_http_error(503), _transport_error(), _responds(201)])

    result = _run_load(init_scripts, monkeypatch, capsys, put=lambda url: next(answers)(url))

    assert result.exit_code == 0
    assert len(result.routed("put")) == 3


def test_load_records_fails_a_rejected_batch_without_retrying(init_scripts, monkeypatch, capsys):
    result = _run_load(
        init_scripts, monkeypatch, capsys, put=_http_error(400, b"Invalid legal tags")
    )

    assert result.exit_code == 1
    assert len(result.routed("put")) == 1
    assert "load-records outcome: threshold_exceeded" in result.termination_message
    assert "total=3 loaded=0 skipped=0 failed=3" in result.termination_message
    assert "first failure: 400 Invalid legal tags" in result.termination_message


def test_load_records_tolerates_failures_under_the_threshold(init_scripts, monkeypatch, capsys):
    records = [_reference_record(f"r{i}") for i in range(4)]
    answers = iter([_http_error(400), _responds(201), _responds(201), _responds(201)])
    result = _run_load(
        init_scripts,
        monkeypatch,
        capsys,
        files={"OPEN/Four.json": _manifest(*records)},
        sequence=[],
        constants={"BATCH_SIZE": 1, "WORKERS": 1, "FAILURE_THRESHOLD": 0.25},
        put=lambda url: next(answers)(url),
    )

    assert result.exit_code == 0
    assert "load-records outcome: loaded" in result.termination_message
    assert "total=4 loaded=3 skipped=0 failed=1" in result.termination_message


def test_load_records_fails_before_any_request_when_a_manifest_does_not_parse(
    init_scripts, monkeypatch, capsys
):
    files = {**_LOAD_FILES, "OPEN/Broken.json": b'{"ReferenceData": ['}
    result = _run_load(init_scripts, monkeypatch, capsys, files=files)

    assert result.exit_code == 1
    assert [call.route for call in result.calls] == ["archive"]
    assert "load-records outcome: manifest_invalid" in result.termination_message
    assert "1 of 3 manifests did not parse: Broken.json" in result.termination_message


def test_load_records_fails_when_the_sequence_lists_a_file_the_archive_lacks(
    init_scripts, monkeypatch, capsys
):
    result = _run_load(init_scripts, monkeypatch, capsys, sequence=["OPEN/Gone.json"])

    assert result.exit_code == 1
    assert "load-records outcome: manifest_invalid" in result.termination_message
    assert "OPEN/Gone.json" in result.termination_message


def test_load_records_refuses_an_archive_cut_from_another_commit(init_scripts, monkeypatch, capsys):
    other = _archive(_LOAD_FILES, [], comment="0" * 40)
    result = _run_load(init_scripts, monkeypatch, capsys, archive=_responds(200, other))

    assert result.exit_code == 1
    assert [call.route for call in result.calls] == ["archive"]
    assert "load-records outcome: source_unavailable" in result.termination_message


def test_load_records_reports_an_unreachable_source(init_scripts, monkeypatch, capsys):
    missing = _run_load(init_scripts, monkeypatch, capsys, archive=_http_error(404))
    assert missing.exit_code == 1
    assert len(missing.routed("archive")) == 1
    assert "load-records outcome: source_unavailable" in missing.termination_message

    down = _run_load(init_scripts, monkeypatch, capsys, archive=_transport_error())
    assert down.exit_code == 1
    assert len(down.routed("archive")) == 3
    assert "load-records outcome: source_unavailable" in down.termination_message


def test_load_records_times_out_waiting_for_the_services(init_scripts, monkeypatch, capsys):
    result = _run_load(init_scripts, monkeypatch, capsys, info=False)

    assert result.exit_code == 1
    assert [call.route for call in result.calls] == ["archive"]
    assert "load-records outcome: service_timeout" in result.termination_message


def test_load_records_fails_on_missing_config(init_scripts, monkeypatch, capsys):
    result = _run_load(init_scripts, monkeypatch, capsys, env={"LEGAL_TAG": None})

    assert result.exit_code == 1
    assert result.calls == []
    assert result.termination_message == (
        "load-records outcome: config_missing: missing environment: LEGAL_TAG"
    )


def test_load_records_refreshes_the_token_during_a_long_load(init_scripts, monkeypatch, capsys):
    minted = iter(f"token-{i}" for i in range(100))
    records = [_reference_record(f"r{i}") for i in range(3)]
    result = _run_load(
        init_scripts,
        monkeypatch,
        capsys,
        files={"OPEN/Three.json": _manifest(*records)},
        sequence=[],
        constants={"BATCH_SIZE": 1, "WORKERS": 1, "TOKEN_MAX_AGE": -1},
        token=lambda: next(minted),
    )

    assert result.exit_code == 0
    bearers = {
        {key.lower(): value for key, value in call.headers.items()}["authorization"]
        for call in result.routed("put")
    }
    assert len(bearers) > 1


def test_load_records_carries_no_helm_action():
    """Helm parses a doubled brace anywhere in scripts.yaml, so the script
    assembles the manifest tokens instead of spelling them."""
    template = (CHART_DIR / "templates" / "scripts.yaml").read_text(encoding="utf-8")
    start = template.index("  load_records.py: |")
    assert _BRACES[0] not in template[start : template.rindex(_BRACES[0])]
