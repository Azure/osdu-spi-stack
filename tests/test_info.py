# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0.

"""Machine-readable environment information contract."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from spi import cli, info
from spi.deploy_record import DeployRecord
from spi.templates import (
    LEGAL_TAG_BASE,
    entitlements_members_job_name,
    parse_init_values,
    spi_init_values_configmap,
)

_RECORD = DeployRecord(
    ref="v0.9.1",
    resolved_commit="b11c6748ca05",
    deployed_at="2026-09-04T14:36:46Z",
    cli_version="0.9.1",
    profile="core",
    maintenance=False,
    env="shared",
)

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling so assertions survive Rich colorizing under CI."""
    return _ANSI.sub("", text)


# Captured before `_wire` stubs it, for the test that needs the real read.
_REAL_READ_IMAGE_LOCK = info._read_image_lock


def _wire(
    monkeypatch,
    osdu_config=None,
    partitions=None,
    legal_tag_base=None,
    seeded=True,
    record=_RECORD,
    members=("deployer-client-id",),
    members_seeded=True,
    entitlements_domain="dataservices.energy",
    image_lock=None,
    loads=None,
):
    monkeypatch.setattr(info, "collect_load_facts", lambda partitions, services: loads or {})
    monkeypatch.setattr(
        info,
        "_read_ingress_config",
        lambda: {"INGRESS_MODE": "azure", "INGRESS_FQDN": "shared.example.test"},
    )
    monkeypatch.setattr(
        info,
        "_read_osdu_config",
        lambda: (
            osdu_config
            if osdu_config is not None
            else {
                "AZURE_TENANT_ID": "tenant-id",
                "AAD_CLIENT_ID": "application-id",
                "KEYVAULT_NAME": "shared-vault",
            }
        ),
    )
    monkeypatch.setattr(
        info,
        "_read_flux_extension_values",
        lambda: {
            "AZURE_RESOURCE_GROUP": "spi-stack-shared",
            "AZURE_REGION": "westus3",
        },
    )
    monkeypatch.setattr(
        info,
        "_read_cluster_config",
        lambda: {
            "ISTIO_REVISION": "asm-1-30",
            "DEPLOY_IDENTITY_CLIENT_ID": "deployer-client-id",
            "DEPLOY_IDENTITY_PRINCIPAL_ID": "deployer-principal-id",
            "MEMBER_IDENTITY_CLIENT_ID": "member-client-id",
            "NO_ACCESS_IDENTITY_CLIENT_ID": "noaccess-client-id",
            "TEST_ROLE_CLIENT_IDS": '{"spi-stack-shared-secret-admin":"admin-client-id"}',
            "AZURE_TENANT_ID": "tenant-id",
            "AZURE_SUBSCRIPTION_ID": "subscription-id",
            "AZURE_RESOURCE_GROUP": "spi-stack-shared",
            "AKS_CLUSTER_NAME": "spi-stack-shared",
        },
    )
    names = partitions or ["opendes"]
    values_yaml = "partitions:\n" + "".join(f"  - {name}\n" for name in names)
    values_yaml += f"legalTag: {legal_tag_base or LEGAL_TAG_BASE}\n"
    if members:
        values_yaml += "entitlementsMembers:\n" + "".join(f"  - {m}\n" for m in members)
    monkeypatch.setattr(info, "_read_init_values_yaml", lambda: values_yaml)
    monkeypatch.setattr(info, "_legal_tag_seeded", lambda partition: seeded)
    monkeypatch.setattr(
        info,
        "_entitlements_seeded",
        lambda partition, members, *rest: bool(members) and members_seeded,
    )
    monkeypatch.setattr(info, "read_entitlements_domain", lambda: entitlements_domain)
    monkeypatch.setattr(info, "_read_deploy_record", lambda: record)
    monkeypatch.setattr(info, "read_workload_identity_client_id", lambda: "application-id")
    monkeypatch.setattr("spi.guard.get_suspend_status", lambda: True)
    monkeypatch.setattr(info, "_read_image_lock", lambda: image_lock)
    monkeypatch.setattr(info, "get_ingress_ip", lambda: "")


def _lock(pins: dict | None = None) -> dict:
    data = {"IMAGE_BRANCH": "master", "IMAGE_RESOLVED_AT": "2026-09-22T21:50:59.576632+00:00"}
    for name, tag in (("partition", "a48954c890b4" + "0" * 28), ("storage", "")):
        key = name.upper()
        data[f"{key}_IMAGE"] = f"registry/{name}:{tag}"
        data[f"{key}_IMAGE_REPOSITORY"] = f"registry/{name}"
        data[f"{key}_IMAGE_TAG"] = tag
        data[f"{key}_IMAGE_DIGEST"] = "sha256:" + "d" * 64
        data[f"{key}_IMAGE_CREATED_AT"] = "2026-09-16T14:00:00Z"
        data[f"{key}_IMAGE_REF"] = f"registry/{name}@sha256:" + "d" * 64
    annotations = {"spi-stack.osdu.dev/pins": json.dumps(pins)} if pins else {}
    return {"metadata": {"annotations": annotations}, "data": data}


def test_collect_info_includes_versioned_identity_fields(monkeypatch):
    _wire(monkeypatch)

    result = info.collect_info()

    assert result["apiVersion"] == "spi.osdu.dev/v1"
    assert result["base_url"] == "https://shared.example.test"
    assert result["azure"]["tenant_id"] == "tenant-id"
    assert result["azure"]["data_plane_application_id"] == "application-id"
    assert result["suspended"] is True


def test_render_info_json_never_reads_or_emits_live_credentials(monkeypatch, capsys):
    _wire(monkeypatch)
    sentinel = "sentinel-secret-value"
    calls = []

    def fake_get_live_credentials():
        calls.append(True)
        return [("PostgreSQL", sentinel, sentinel, "platform/secret#password")]

    monkeypatch.setattr(info, "_get_live_credentials", fake_get_live_credentials)

    info.render_info(show_secrets=True, output_json=True)

    output = capsys.readouterr().out
    assert calls == []
    assert sentinel not in output
    assert "credentials" not in json.loads(output)


def test_info_rejects_show_secrets_with_json():
    result = CliRunner().invoke(cli.app, ["info", "--show-secrets", "--json"])

    assert result.exit_code == 2
    assert "--show-secrets cannot be combined with --json" in _plain(result.output)


def test_openid_issuer_is_published_explicitly(monkeypatch):
    _wire(monkeypatch)

    result = info.collect_info()

    assert result["azure"]["openid_issuer"] == ("https://login.microsoftonline.com/tenant-id/v2.0")


def test_token_audience_is_management_when_aad_client_id_is_the_uami(monkeypatch):
    _wire(monkeypatch)

    result = info.collect_info()

    assert result["azure"]["token_audience"] == "https://management.azure.com"


def test_token_audience_is_the_app_registration_when_overridden(monkeypatch):
    _wire(
        monkeypatch,
        osdu_config={"AZURE_TENANT_ID": "tenant-id", "AAD_CLIENT_ID": "app-registration-id"},
    )

    result = info.collect_info()

    assert result["azure"]["token_audience"] == "app-registration-id"
    assert result["azure"]["data_plane_application_id"] == "app-registration-id"


def test_token_audience_is_management_when_the_uami_is_unknown():
    assert info.token_audience("", "") == "https://management.azure.com"
    assert info.token_audience("application-id", "") == "https://management.azure.com"


def test_openid_issuer_empty_until_tenant_known(monkeypatch):
    _wire(monkeypatch, osdu_config={})
    monkeypatch.setattr(info, "_read_cluster_config", lambda: {})

    result = info.collect_info()

    assert result["azure"]["openid_issuer"] == ""


def test_partitions_report_their_seeded_legal_tag(monkeypatch):
    _wire(monkeypatch, partitions=["opendes", "second"])

    result = info.collect_info()

    assert [p["legal_tag"] for p in result["partitions"]] == [
        f"opendes-{LEGAL_TAG_BASE}",
        f"second-{LEGAL_TAG_BASE}",
    ]
    assert result["partitions"][0]["primary"] is True


def test_legal_tag_empty_until_seeding_is_observed(monkeypatch):
    """Legal seeding is non-gating, so the environment can be ready and
    deployable with no tag. Publishing the derived name anyway would tell an
    acceptance suite to reference a tag that was never created, including on
    environments deployed before legal-init existed."""
    _wire(monkeypatch, partitions=["opendes"], seeded=False)

    partition = info.collect_info()["partitions"][0]

    assert partition["legal_tag"] == ""
    assert partition["legal_tag_desired"] == f"opendes-{LEGAL_TAG_BASE}"


def test_legal_tag_seeded_reads_the_job_outcome(monkeypatch):
    """Only the Job's own success proves the tag exists; a Job that is absent,
    still running, or failed must not read as seeded. The Job name hashes its
    spec, so the read selects it by component and partition labels."""
    seen = []

    def fake_kubectl_json(args):
        seen.append(args)
        if args[1] == "jobs":
            return {"items": [{"status": {"failed": 1}}, {"status": {"succeeded": 1}}]}
        return {"status": {"succeeded": 1}}

    monkeypatch.setattr(info, "kubectl_json", fake_kubectl_json)
    assert info._legal_tag_seeded("opendes") is True
    assert seen[0] == [
        "get",
        "jobs",
        "-n",
        "osdu",
        "-l",
        "app.kubernetes.io/component=legal-init,osdu.spi/partition=opendes",
    ]

    seen.clear()
    assert info._entitlements_seeded("opendes", ["new-id"], ["member-id"]) is True
    assert seen[0][2] == entitlements_members_job_name("opendes", ["new-id"], ["member-id"])

    monkeypatch.setattr(info, "kubectl_json", lambda args: {"items": [{"status": {"failed": 2}}]})
    assert info._legal_tag_seeded("opendes") is False

    monkeypatch.setattr(info, "kubectl_json", lambda args: {"items": []})
    assert info._legal_tag_seeded("opendes") is False

    monkeypatch.setattr(info, "kubectl_json", lambda args: None)
    assert info._legal_tag_seeded("opendes") is False


def test_region_comes_from_the_flux_extension_values_in_flux_system(monkeypatch):
    """The AKS Flux extension writes flux-extension-values to flux-system, not
    to the osdu-flux namespace the stack's own ConfigMaps live in."""
    seen = []

    def fake_kubectl_json(args):
        seen.append(args)
        return {"data": {"AZURE_REGION": "westus3"}}

    monkeypatch.setattr(info, "kubectl_json", fake_kubectl_json)

    assert info._read_flux_extension_values() == {"AZURE_REGION": "westus3"}
    assert seen == [["get", "configmap", "flux-extension-values", "-n", "flux-system"]]


def test_entitlements_seeded_asks_for_the_job_the_member_list_names(monkeypatch):
    """A Job that seeded a previous deploy identity keeps its old hashed name,
    so the read targets the name the current list renders and nothing else."""
    seen = []

    def fake_kubectl_json(args):
        seen.append(args)
        return {"status": {"succeeded": 1}}

    monkeypatch.setattr(info, "kubectl_json", fake_kubectl_json)
    assert info._entitlements_seeded("opendes", ["new-id"]) is True
    assert seen[0] == [
        "get",
        "job",
        entitlements_members_job_name("opendes", ["new-id"]),
        "-n",
        "osdu",
    ]

    monkeypatch.setattr(info, "kubectl_json", lambda args: {"status": {"failed": 2}})
    assert info._entitlements_seeded("opendes", ["new-id"]) is False

    seen.clear()
    monkeypatch.setattr(info, "kubectl_json", lambda args: seen.append(args))
    assert info._entitlements_seeded("opendes", []) is False
    assert seen == []


def test_info_json_reports_entitlements_seeded_per_partition(monkeypatch):
    _wire(monkeypatch, partitions=["opendes", "second"])
    assert info.collect_info()["entitlements_seeded"] == {"opendes": True, "second": True}

    _wire(monkeypatch, members_seeded=False)
    assert info.collect_info()["entitlements_seeded"] == {"opendes": False}

    _wire(monkeypatch, members=())
    assert info.collect_info()["entitlements_seeded"] == {"opendes": False}


def test_info_reads_the_primary_members_job_only_for_the_first_partition(monkeypatch):
    """The primary partition's members Job name differs, so seeding is read
    against the name the chart renders for each partition's role."""
    _wire(monkeypatch, partitions=["opendes", "second"])
    seen = []

    def seeded(partition, members, member_users=(), primary=False, role_seeds=()):
        seen.append((partition, primary))
        return True

    monkeypatch.setattr(info, "_entitlements_seeded", seeded)
    info.collect_info()
    assert sorted(seen) == [("opendes", True), ("second", False)]


def test_info_json_reports_entitlements_domain_from_deployment(monkeypatch):
    read_entitlements_domain = info.read_entitlements_domain
    _wire(monkeypatch)
    seen = []

    def fake_kubectl_json(args):
        seen.append(args)
        return {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "env": [
                                    {"name": "OTHER", "value": "ignored"},
                                    {
                                        "name": "SERVICE_DOMAIN_NAME",
                                        "value": "dataservices.energy",
                                    },
                                ]
                            }
                        ]
                    }
                }
            }
        }

    monkeypatch.setattr(info, "kubectl_json", fake_kubectl_json)
    monkeypatch.setattr(info, "read_entitlements_domain", read_entitlements_domain)

    assert info.collect_info()["entitlements_domain"] == "dataservices.energy"
    assert seen == [["get", "deployment", "osdu-entitlements", "-n", "osdu"]]


def test_info_json_reports_empty_entitlements_domain_without_deployment(monkeypatch):
    read_entitlements_domain = info.read_entitlements_domain
    _wire(monkeypatch)
    seen = []

    def fake_kubectl_json(args):
        seen.append(args)
        return None

    monkeypatch.setattr(info, "kubectl_json", fake_kubectl_json)
    monkeypatch.setattr(info, "read_entitlements_domain", read_entitlements_domain)

    assert info.collect_info()["entitlements_domain"] == ""
    assert seen == [["get", "deployment", "osdu-entitlements", "-n", "osdu"]]


def test_info_table_shows_entitlements_seeding(monkeypatch):
    _wire(monkeypatch, members_seeded=False)
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    output = _plain(CliRunner().invoke(cli.app, ["info"]).output)

    assert "Groups" in output
    assert "not seeded" in output
    assert "dataservices.energy" in output


def test_init_values_carry_the_tenant_service_account():
    rendered = spi_init_values_configmap(["opendes"], tenant_service_account="osdu-client-id")
    values_yaml = rendered.split("values.yaml: |\n", 1)[1]
    values_yaml = "\n".join(line[4:] for line in values_yaml.splitlines())

    assert parse_init_values(values_yaml)["tenantServiceAccount"] == "osdu-client-id"
    assert "tenantServiceAccount" not in spi_init_values_configmap(["opendes"])


def test_init_values_parser_reads_every_list_block():
    rendered = spi_init_values_configmap(["opendes", "second"], ["b-id", "a-id"])
    values_yaml = rendered.split("values.yaml: |\n", 1)[1]
    values_yaml = "\n".join(line[4:] for line in values_yaml.splitlines())

    assert info._parse_partitions_from_values_yaml(values_yaml) == ["opendes", "second"]
    assert info._parse_members_from_values_yaml(values_yaml) == ["a-id", "b-id"]
    assert info._parse_members_from_values_yaml("partitions:\n  - opendes\n") == []
    assert "entitlementsMembers" not in spi_init_values_configmap(["opendes"])


def test_legal_tag_base_read_from_init_values(monkeypatch):
    """The reported tag comes from the same ConfigMap the init chart consumed,
    not from a CLI-side constant, so a pinned override is reported truthfully."""
    rendered = spi_init_values_configmap(["opendes"])
    values_yaml = rendered.split("values.yaml: |\n", 1)[1]
    values_yaml = "\n".join(line[4:] for line in values_yaml.splitlines())

    def fake_kubectl_json(args):
        assert args[:2] == ["get", "configmap"]
        return {"data": {"values.yaml": values_yaml}}

    monkeypatch.setattr(info, "kubectl_json", fake_kubectl_json)
    assert info._legal_tag_base_from_values_yaml(info._read_init_values_yaml()) == LEGAL_TAG_BASE

    assert (
        info._legal_tag_base_from_values_yaml("partitions:\n  - opendes\nlegalTag: custom-tag\n")
        == "custom-tag"
    )


def test_legal_tag_base_falls_back_for_older_configmaps(monkeypatch):
    """A spi-init-values written before the legalTag key existed means the
    Jobs used the chart default; the fallback constant must match it."""
    assert info._legal_tag_base_from_values_yaml("partitions:\n  - opendes\n") == LEGAL_TAG_BASE

    monkeypatch.setattr(info, "kubectl_json", lambda args: None)
    assert info._read_init_values_yaml() == ""
    assert info._legal_tag_base_from_values_yaml(info._read_init_values_yaml()) == LEGAL_TAG_BASE


def test_cli_constant_matches_chart_values_default():
    """templates.LEGAL_TAG_BASE and the chart's `legalTag` default must agree:
    the fallback path reports what a default-rendered chart actually created."""
    values = (
        Path(__file__).resolve().parent.parent
        / "software"
        / "charts"
        / "osdu-spi-init"
        / "values.yaml"
    ).read_text()
    chart_default = next(
        line.split(":", 1)[1].strip()
        for line in values.splitlines()
        if line.startswith("legalTag:")
    )
    assert chart_default == LEGAL_TAG_BASE


def test_info_json_publishes_the_same_environment_block_as_status(monkeypatch):
    """One builder feeds both commands (ADR-030): a fork job binding facts
    from info and gating on status must be reading the same environment."""
    from spi import status

    _wire(monkeypatch)

    facts = info.collect_info()["environment"]

    assert facts == status.environment_facts(_RECORD)
    assert facts["name"] == "shared"
    assert facts["stackVersion"] == "v0.9.1"
    assert facts["profile"] == "core"


def test_info_fails_when_the_record_is_unreadable(monkeypatch):
    """An empty identity block means no record. A read failure is not that,
    so info exits 1 like status rather than publishing a false fact."""
    from spi.deploy_record import DeployRecordError

    real_read = info._read_deploy_record
    _wire(monkeypatch)
    monkeypatch.setattr(info, "_read_deploy_record", real_read)
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    def unreadable(required=False):
        raise DeployRecordError("forbidden")

    monkeypatch.setattr(info, "read_deploy_record", unreadable)

    result = CliRunner().invoke(cli.app, ["info", "--json"])

    assert result.exit_code == 1
    assert "forbidden" in result.output
    assert "{" not in result.output


def test_info_human_header_names_environment_and_profile(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    result = CliRunner().invoke(cli.app, ["info"])
    output = _plain(result.output)

    assert "Environment:   shared v0.9.1  profile core" in output
    assert output.index("Environment:") < output.index("Ingress mode:")


def test_info_human_header_marks_a_missing_record(monkeypatch):
    _wire(monkeypatch, record=None)
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    result = CliRunner().invoke(cli.app, ["info"])

    assert "Environment:   unknown (no deploy record)" in _plain(result.output)


def test_info_json_publishes_the_deploy_identity_values(monkeypatch):
    """The five values a fork holds plus the member and no-access client ids
    it reads at run time; the principal id stays out because nothing outside the cluster
    needs it."""
    _wire(monkeypatch)

    block = info.collect_info()["deploy_identity"]

    assert block == {
        "client_id": "deployer-client-id",
        "member_client_id": "member-client-id",
        "no_access_client_id": "noaccess-client-id",
        "tenant_id": "tenant-id",
        "subscription_id": "subscription-id",
        "resource_group": "spi-stack-shared",
        "cluster": "spi-stack-shared",
    }
    assert "deployer-principal-id" not in str(block)


def test_info_json_publishes_who_plays_each_test_role(monkeypatch):
    """A role identity's client id is empty until it exists; deploy plays its role by id."""
    _wire(monkeypatch)

    secret = info.collect_info()["test_roles"]["secret"]

    assert secret["ADMIN"] == {
        "caller": "role",
        "identity": "spi-stack-shared-secret-admin",
        "client_id": "admin-client-id",
        "groups": ["users", "service.entitlements.user", "service.secret.admin"],
        "forbidden": [],
        "distinct_from": [],
    }
    assert secret["OWNER_USER"]["client_id"] == ""
    assert secret["OWNER_USER"]["distinct_from"] == ["PRIVILEGED_USER"]
    assert secret["PRIVILEGED_USER"] == {
        "caller": "deploy",
        "client_id": "deployer-client-id",
        "groups": ["service.secret.editor"],
        "forbidden": ["service.secret.admin"],
        "distinct_from": [],
    }


def test_info_json_publishes_the_elasticsearch_forward_target(monkeypatch):
    _wire(monkeypatch)

    forwards = info.collect_info()["forwards"]

    assert forwards == {
        "elasticsearch": {
            "namespace": "platform",
            "pod": "elasticsearch-es-default-0",
            "port": 9200,
        }
    }


def test_deploy_identity_block_is_empty_strings_before_bootstrap(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(info, "_read_cluster_config", lambda: {})

    block = info.collect_info()["deploy_identity"]

    assert block["client_id"] == ""
    assert block["no_access_client_id"] == ""
    assert block["cluster"] == ""
    assert block["resource_group"] == "spi-stack-shared"


def test_resource_group_falls_back_to_cluster_config_without_flux_extension(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(info, "_read_flux_extension_values", lambda: {})

    result = info.collect_info()

    assert result["azure"]["resource_group"] == "spi-stack-shared"
    assert result["deploy_identity"]["resource_group"] == "spi-stack-shared"


def test_info_fails_when_the_cluster_config_is_unreadable(monkeypatch):
    """Empty deploy-identity values mean an unprovisioned identity; a read
    failure is not that, so info exits 1 rather than publishing false values."""
    from spi.bootstrap import ClusterConfigError

    _wire(monkeypatch)
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    def unreadable():
        raise ClusterConfigError("Could not read spi-cluster-config: forbidden")

    monkeypatch.setattr(info, "read_cluster_config", unreadable)
    monkeypatch.setattr(info, "_read_cluster_config", lambda: info.read_cluster_config())

    result = CliRunner().invoke(cli.app, ["info", "--json"])

    assert result.exit_code == 1
    assert "forbidden" in result.output
    assert "{" not in result.output


def test_tenant_comes_from_cluster_config_when_osdu_config_is_unreadable(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(info, "_read_osdu_config", lambda: {})

    result = info.collect_info()

    assert result["deploy_identity"]["tenant_id"] == "tenant-id"
    assert result["azure"]["tenant_id"] == "tenant-id"


def test_info_human_header_shows_what_flux_applied_and_the_last_up(monkeypatch):
    from spi.stack_version import RunningVersion

    _wire(monkeypatch)
    monkeypatch.setattr(
        info,
        "collect_running_version",
        lambda: RunningVersion(
            version="v0.9.2", release="0.9.2", ref="v0.9.2", commit="c" * 40, converged=True
        ),
    )
    monkeypatch.setattr(info, "__version__", "0.9.1")
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    output = _plain(CliRunner().invoke(cli.app, ["info"]).output)

    assert "Environment:   shared v0.9.2  profile core" in output
    assert "Last spi up:" in output
    assert "spi 0.9.1 is older than the stack (0.9.2); run 'spi update'." in output
    assert info.collect_info()["environment"]["running"]["version"] == "v0.9.2"


def test_info_json_lists_each_service_image_from_the_lock(monkeypatch):
    _wire(monkeypatch, image_lock=_lock())

    versions = info.collect_info()["osdu_versions"]

    assert versions["branch"] == "master"
    assert versions["resolved_at"].startswith("2026-09-22T21:50:59")
    assert set(versions["services"]) == {"partition", "storage"}
    assert versions["services"]["partition"] == {
        "repository": "registry/partition",
        "tag": "a48954c890b4" + "0" * 28,
        "digest": "sha256:" + "d" * 64,
        "created_at": "2026-09-16T14:00:00Z",
        "pinned": False,
        "origin": "canonical",
        "source": "azure",
        "refresh_due": False,
    }


def test_info_marks_a_pinned_service_with_its_origin(monkeypatch):
    pin = {
        "mr": "",
        "branch": "",
        "repository": "ghcr.io/fork/storage",
        "tag": "",
        "canonical_repository": "registry/storage",
        "canonical_tag": "abc",
        "canonical_created_at": "",
        "canonical_digest": "sha256:" + "c" * 64,
        "applied_at": "2026-09-24T10:00:00Z",
        "digest": "sha256:" + "d" * 64,
        "ephemeral": True,
        "run_id": "42",
    }
    _wire(monkeypatch, image_lock=_lock({"storage": pin}))
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    storage = info.collect_info()["osdu_versions"]["services"]["storage"]
    output = _plain(CliRunner().invoke(cli.app, ["info"]).output)

    assert storage["pinned"] is True
    assert storage["origin"] == "run 42 (ephemeral)"
    assert "OSDU Service Versions" in output
    assert "◆ storage" in output
    assert "run 42 (ephemeral)" in output
    assert "master images resolved 2026-09-22T21:50:59Z" in output


def test_info_without_a_lock_publishes_empty_versions_and_no_table(monkeypatch):
    _wire(monkeypatch)
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    assert info.collect_info()["osdu_versions"] == {
        "branch": "",
        "resolved_at": "",
        "services": {},
    }
    assert "OSDU Service Versions" not in _plain(CliRunner().invoke(cli.app, ["info"]).output)


def test_info_fails_when_the_lock_is_unreadable(monkeypatch):
    """An empty osdu_versions means no lock; a read failure must not look like that."""
    import subprocess

    from spi import pins

    _wire(monkeypatch)
    monkeypatch.setattr(info, "_read_image_lock", _REAL_READ_IMAGE_LOCK)
    monkeypatch.setattr(
        pins,
        "run_process",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", "forbidden"),
    )
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    result = CliRunner().invoke(cli.app, ["info", "--json"])

    assert result.exit_code == 1
    assert "forbidden" in result.output


def test_info_shows_an_mr_pin_by_its_image_commit(monkeypatch):
    lock = _lock()
    lock["data"]["STORAGE_IMAGE_TAG"] = "0123456789abcdef" + "0" * 24
    pin = {
        "mr": "812",
        "branch": "fix-x",
        "repository": "registry/storage",
        "tag": "0123456789abcdef" + "0" * 24,
        "canonical_repository": "registry/storage",
        "canonical_tag": "abc",
        "canonical_created_at": "",
        "canonical_digest": "sha256:" + "c" * 64,
        "applied_at": "2026-09-24T10:00:00Z",
        "digest": "sha256:" + "d" * 64,
    }
    lock["metadata"]["annotations"] = {"spi-stack.osdu.dev/pins": json.dumps({"storage": pin})}
    _wire(monkeypatch, image_lock=lock)
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    output = _plain(CliRunner().invoke(cli.app, ["info"]).output)

    assert "0123456789ab" in output
    assert "MR !812 (fix-x)" in output


def test_info_reads_a_corrupt_pin_annotation_as_no_pins(monkeypatch):
    """`spi status` fails on a corrupt annotation; `info` still reports the images."""
    lock = _lock()
    lock["metadata"]["annotations"] = {"spi-stack.osdu.dev/pins": "{not json"}
    _wire(monkeypatch, image_lock=lock)

    services = info.collect_info()["osdu_versions"]["services"]

    assert set(services) == {"partition", "storage"}
    assert all(not image["pinned"] for image in services.values())
    assert all(image["origin"] == "canonical" for image in services.values())
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")
    # storage has no tag in the fixture, so its row must fall back to the digest.
    assert "@sha256:dddddddddddd" in _plain(CliRunner().invoke(cli.app, ["info"]).output)


def test_info_lists_lock_services_this_cli_does_not_know(monkeypatch):
    """An older CLI reading a newer stack, or a lock written before the detail
    keys existed, still reports every locked image from `<SERVICE>_IMAGE`."""
    lock = _lock()
    lock["data"]["SEISMIC_STORE_IMAGE"] = "registry:5000/seismic:feedface"
    _wire(monkeypatch, image_lock=lock)

    services = info.collect_info()["osdu_versions"]["services"]

    assert list(services) == ["partition", "storage", "seismic-store"]
    assert services["seismic-store"]["repository"] == "registry:5000/seismic"
    assert services["seismic-store"]["tag"] == "feedface"


@pytest.mark.parametrize(
    "name, repository, source, shown",
    [
        ("partition", "ghcr.io/azure/osdu-spi-partition", "azure", "azure"),
        (
            "partition",
            "community.opengroup.org:5555/osdu/partition-master",
            "azure",
            "azure (next refresh)",
        ),
        ("partition", "ghcr.io/acme/partition", "Acme/partition", "Acme/partition"),
        (
            "partition",
            "community.opengroup.org:5555/osdu/partition-master",
            "Acme/partition",
            "Acme/partition (next refresh)",
        ),
        ("partition", "ghcr.io/acme/partition", "azure", "azure (next refresh)"),
        ("partition", "ghcr.io/other/partition", "Acme/partition", "Acme/partition (next refresh)"),
        (
            "partition",
            "evil.test/ghcr.io/acme/partition",
            "Acme/partition",
            "Acme/partition (next refresh)",
        ),
        ("schema-load", "ghcr.io/acme/schema-load", "Acme/schema", "Acme/schema"),
        ("schema-load", "ghcr.io/azure/osdu-spi-schema-load", "azure", "azure"),
    ],
)
def test_the_versions_table_marks_a_source_the_running_image_predates(
    name, repository, source, shown
):
    from rich.text import Text

    cell = info._canonical_source(name, {"repository": repository, "source": source})

    assert Text.from_markup(cell).plain == shown


def _fork_lock(age_days: int, pins: dict | None = None) -> dict:
    """``_lock`` with partition following a fork, on an image built ``age_days`` ago."""
    lock = _lock(pins)
    built = datetime.now(timezone.utc) - timedelta(days=age_days)
    lock["data"]["PARTITION_IMAGE_REPOSITORY"] = "ghcr.io/acme/partition"
    lock["data"]["PARTITION_IMAGE_CREATED_AT"] = built.strftime("%Y-%m-%dT%H:%M:%SZ")
    # storage runs a registry image no canonical repository publishes, so it is never due.
    lock["data"]["STORAGE_IMAGE_CREATED_AT"] = "2025-01-01T00:00:00Z"
    lock["metadata"]["annotations"]["spi-stack.osdu.dev/canonical-sources"] = json.dumps(
        {"partition": "Acme/partition"}
    )
    return lock


@pytest.mark.parametrize("pinned", [False, True])
def test_info_marks_an_unpinned_fork_canonical_past_the_refresh_age(monkeypatch, pinned):
    pin = {
        "mr": "",
        "branch": "",
        "repository": "ghcr.io/acme/partition",
        "tag": "",
        "canonical_repository": "ghcr.io/acme/partition",
        "canonical_tag": "sha-8e056d4a6142",
        "canonical_created_at": "",
        "canonical_digest": "sha256:" + "c" * 64,
        "applied_at": "2026-09-24T10:00:00Z",
        "digest": "sha256:" + "d" * 64,
        "ephemeral": True,
        "run_id": "42",
    }
    _wire(monkeypatch, image_lock=_fork_lock(22, {"partition": pin} if pinned else None))
    monkeypatch.setattr(cli, "verify_spi_cluster", lambda: "spi-stack-shared")

    services = info.collect_info()["osdu_versions"]["services"]
    output = " ".join(_plain(CliRunner().invoke(cli.app, ["info"]).output).split())

    assert services["partition"]["refresh_due"] is not pinned
    assert services["storage"]["refresh_due"] is False
    assert ("Run 'spi service refresh partition'." in output) is not pinned


def test_the_schema_loader_reports_the_schema_source_policy(monkeypatch):
    lock = _lock()
    lock["data"]["SCHEMA_LOAD_IMAGE"] = "ghcr.io/acme/schema-load:sha-8e056d4a6142"
    annotations = lock["metadata"]["annotations"]
    annotations["spi-stack.osdu.dev/canonical-sources"] = json.dumps({"schema": "Acme/schema"})
    _wire(monkeypatch, image_lock=lock)

    services = info.collect_info()["osdu_versions"]["services"]

    assert services["schema-load"]["source"] == "Acme/schema"


_LOADS = {
    "reference-data": {
        "state": "complete",
        "source": "osdu/data/data-definitions@99f8fc88d8ad",
        "version": "v0.30.0",
        "partitions": {
            "opendes": {
                "state": "complete",
                "completedAt": "2026-10-02T15:04:11Z",
                "records": {"total": 80103, "loaded": 80103, "failed": 0},
            }
        },
    }
}


def test_collect_info_publishes_the_loads_block(monkeypatch):
    _wire(monkeypatch, loads=_LOADS)

    assert info.collect_info()["loads"] == _LOADS


def test_collect_info_reads_loads_for_the_environment_partitions_and_lock(monkeypatch):
    _wire(monkeypatch, partitions=["opendes", "second"], image_lock=_lock())
    seen = {}

    def collect(partitions, services):
        seen.update(partitions=partitions, services=sorted(services))
        return {}

    monkeypatch.setattr(info, "collect_load_facts", collect)

    assert info.collect_info()["loads"] == {}
    assert seen == {"partitions": ["opendes", "second"], "services": ["partition", "storage"]}


def test_render_info_shows_the_loads_table(monkeypatch, capsys):
    _wire(monkeypatch, loads=_LOADS)

    info.render_info()

    out = capsys.readouterr().out
    assert "Loads" in out
    assert "reference-data" in out
    assert "80103" in out


def test_gateway_ip_falls_back_to_the_live_address(monkeypatch):
    """The ConfigMap records no address on a fresh deploy: Flux creates the
    gateway Service after bootstrap wrote spi-ingress-config."""
    _wire(monkeypatch)
    monkeypatch.setattr(info, "get_ingress_ip", lambda: "203.0.113.9")

    assert info.collect_info()["azure"]["gateway_ip"] == "203.0.113.9"
