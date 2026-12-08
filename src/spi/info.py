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

"""Cluster access information and endpoint display.

Reads the `spi-ingress-config` ConfigMap written by the CLI at bootstrap
and renders the right base URL / middleware UI table per ingress mode:

  - ip:    http://<gateway-ip>/api/...                   (no middleware UIs)
  - azure: https://<auto-fqdn>/api/...  +  /kibana/  /airflow/
  - dns:   https://<host-osdu>/api/...  +  <host-kibana>  <host-airflow>
"""

import base64
import json
from collections.abc import Sequence
from datetime import datetime, timezone
from functools import partial

from rich.panel import Panel
from rich.table import Table

from . import __version__
from .azure_infra import _cosmos_sql_name, _sb_name, _storage_name
from .bootstrap import read_cluster_config, read_workload_identity_client_id
from .config import BASE_NAME
from .console import console
from .deploy_record import (
    describe_environment,
    describe_last_up,
    environment_facts,
    read_deploy_record,
)
from .environment import AZURE_SOURCE
from .images import (
    SCHEMA_LOAD_SERVICE_NAME,
    azure_source,
    image_lock_key,
    image_lock_names,
    runs_fork_package,
)
from .ingress import get_ingress_ip
from .loads import collect_facts as collect_load_facts
from .loads import loads_table
from .pins import (
    PinError,
    decode_canonical_sources,
    decode_pins,
    pin_origin,
    read_lock,
    refresh_due_message,
    refresh_due_services,
)
from .shell import gather_reads, kubectl_json
from .stack_version import collect_running_version, skew_message
from .status import STATUS_API_VERSION
from .templates import LEGAL_TAG_BASE, entitlements_members_job_name, parse_init_values
from .test_roles import ROLE_CLIENT_IDS_KEY, decode_client_ids, published_roles

MANAGEMENT_AUDIENCE = "https://management.azure.com"

# The in-cluster targets a trusted repository may port-forward to; the
# spi-fork-forwarder Role in software/components/fork-rbac grants exactly these.
FORWARDS = {
    "elasticsearch": {"namespace": "platform", "pod": "elasticsearch-es-default-0", "port": 9200},
}

# Display order.
_OSDU_API_PATHS = [
    ("partition", "/api/partition/v1/"),
    ("entitlements", "/api/entitlements/v2/"),
    ("legal", "/api/legal/v1/"),
    ("schema", "/api/schema-service/v1/"),
    ("storage", "/api/storage/v2/"),
    ("search", "/api/search/v2/"),
    ("indexer", "/api/indexer/v2/"),
    ("indexer-queue", "/api/indexer-queue/v1/"),
    ("file", "/api/file/v2/"),
    ("dataset", "/api/dataset/v1/"),
    ("secret", "/api/secret/v2/"),
    ("register", "/api/register/v1/"),
    ("notification", "/api/notification/v1/"),
    ("workflow", "/api/workflow/v1/"),
    ("unit", "/api/unit/v3/"),
    ("crs-catalog", "/api/crs/catalog/v2/"),
    ("crs-conversion", "/api/crs/converter/v2/"),
]


def _secret_value(namespace: str, name: str, key: str) -> str:
    """Read a base64-decoded value from a k8s Secret. Empty string on error."""
    data = kubectl_json(["get", "secret", name, "-n", namespace])
    if not data:
        return ""
    raw = data.get("data", {}).get(key, "")
    if not raw:
        return ""
    try:
        return base64.b64decode(raw).decode()
    except (ValueError, UnicodeDecodeError):
        return ""


def _read_ingress_config() -> dict:
    """Read the CLI-written spi-ingress-config ConfigMap. Empty dict if missing."""
    data = kubectl_json(["get", "configmap", "spi-ingress-config", "-n", "osdu-flux"])
    if not data:
        return {}
    return data.get("data", {}) or {}


def _read_osdu_config() -> dict:
    """Read the osdu-config ConfigMap from the osdu namespace. Empty if missing."""
    data = kubectl_json(["get", "configmap", "osdu-config", "-n", "osdu"])
    if not data:
        return {}
    return data.get("data", {}) or {}


def read_entitlements_domain() -> str:
    """Read the entitlements service domain from its Deployment. Empty if missing."""
    data = kubectl_json(["get", "deployment", "osdu-entitlements", "-n", "osdu"])
    pod_spec = (((data or {}).get("spec") or {}).get("template") or {}).get("spec") or {}
    containers = pod_spec.get("containers") or []
    if not containers:
        return ""
    for entry in containers[0].get("env") or []:
        if entry.get("name") == "SERVICE_DOMAIN_NAME":
            return entry.get("value") or ""
    return ""


def token_audience(aad_client_id: str, identity_client_id: str) -> str:
    """The resource acceptance callers mint a bearer for.

    A managed identity cannot be a token audience (AADSTS100040), so when
    AAD_CLIENT_ID is the platform UAMI, callers mint for the management
    audience, which the v1 issuer jwtRule accepts on every environment. An
    operator override to an app registration is mintable and is published
    as-is. When the UAMI id cannot be read the comparison is impossible, and
    the management audience is the value every environment accepts.
    """
    if aad_client_id and identity_client_id and aad_client_id != identity_client_id:
        return aad_client_id
    return MANAGEMENT_AUDIENCE


def _read_cluster_config() -> dict:
    """The spi-cluster-config data, or empty when absent.

    A read failure raises, as for the deploy record: the deploy identity
    values are a contract for trusted repositories, and publishing them
    empty over a transient failure would hand a workflow a false fact.
    """
    return read_cluster_config()


def _read_flux_extension_values() -> dict:
    """Read Azure metadata injected by the AKS Flux extension."""
    data = kubectl_json(["get", "configmap", "flux-extension-values", "-n", "flux-system"])
    if not data:
        return {}
    return data.get("data", {}) or {}


def _read_image_lock() -> dict | None:
    """The lock, or None when absent; any other read failure raises PinError."""
    return read_lock(required=False)


def _osdu_versions(lock: dict | None) -> dict:
    """Per-service image facts from the lock, marking the pinned ones.

    A corrupt pin annotation reads as no pins here; `spi status` is the
    surface that fails on it.
    """
    data = (lock or {}).get("data") or {}
    try:
        pins = decode_pins(lock) if lock else {}
    except PinError:
        pins = {}
    try:
        sources = decode_canonical_sources(lock) if lock else {}
    except PinError:
        sources = {}
    # The lock is the source of truth: a newer stack can carry services this CLI predates.
    known = {image_lock_key(name): name for name in image_lock_names()}
    # `<SERVICE>_IMAGE` is the substitution key every lock carries; older locks lack the rest.
    keys = {key.removesuffix("_IMAGE") for key in data if key.endswith("_IMAGE")}
    ordered = [key for key in known if key in keys] + sorted(keys - known.keys())
    due = refresh_due_services(data, sources, pins, datetime.now(timezone.utc))
    services = {}
    for key in ordered:
        name = known.get(key) or key.lower().replace("_", "-")
        pin = pins.get(name)
        repository, _, tag = data[f"{key}_IMAGE"].rpartition(":")
        if "/" in tag or "@" in repository:
            repository, tag = "", ""
        services[name] = {
            "repository": data.get(f"{key}_IMAGE_REPOSITORY", repository),
            "tag": data.get(f"{key}_IMAGE_TAG", tag),
            "digest": data.get(f"{key}_IMAGE_DIGEST", ""),
            "created_at": data.get(f"{key}_IMAGE_CREATED_AT", ""),
            "pinned": pin is not None,
            "origin": pin_origin(pin) if pin else "canonical",
            # The policy the next refresh resolves; the repository shows what runs now.
            "source": sources.get(_policy_service(name), AZURE_SOURCE),
            "refresh_due": name in due,
        }
    return {
        "branch": data.get("IMAGE_BRANCH", ""),
        "resolved_at": data.get("IMAGE_RESOLVED_AT", ""),
        "services": services,
    }


def _read_init_values_yaml() -> str:
    """Read the values.yaml blob from the spi-init-values ConfigMap.

    The CLI writes this ConfigMap from the --partition flags during bootstrap
    (see deploy._create_spi_init_values) and the osdu-spi-init chart renders
    its per-partition Jobs from the same source, so it is authoritative for
    both the partition list and the legal-tag base. One read feeds both
    parsers. Empty string when the ConfigMap is missing, which leaves a
    pre-bootstrap cluster rendering sanely rather than failing.
    """
    data = kubectl_json(["get", "configmap", "spi-init-values", "-n", "osdu-flux"])
    return ((data or {}).get("data") or {}).get("values.yaml", "")


def _legal_tag_base_from_values_yaml(text: str) -> str:
    """Return the legal-tag base name the init Jobs rendered from.

    A ConfigMap written before the key existed falls back to the constant the
    chart's values default carries, which is what those Jobs used. This is the
    desired name only; ``_legal_tag_seeded`` decides whether it exists.
    """
    value = parse_init_values(text).get("legalTag")
    return value if isinstance(value, str) and value else LEGAL_TAG_BASE


def _legal_tag_seeded(partition: str) -> bool:
    """Whether legal-init is observed to have created this partition's tag.

    Legal seeding is deliberately non-gating, so an environment can
    be ready and deployable with the tag pending, failed, or never attempted;
    only the Job's own success proves it exists. The Job name hashes its spec,
    so the Job is found by its component and partition labels.
    """
    selector = f"app.kubernetes.io/component=legal-init,osdu.spi/partition={partition}"
    data = kubectl_json(["get", "jobs", "-n", "osdu", "-l", selector])
    items = (data or {}).get("items") or []
    return any((item.get("status") or {}).get("succeeded") for item in items)


def _entitlements_seeded(
    partition: str,
    members: list[str],
    member_users: Sequence[str] = (),
    primary: bool = False,
    role_seeds: Sequence[str] = (),
) -> bool:
    """Whether entitlements-members has added the configured members for this partition.

    The Job name carries a hash of the member list, so a Job that seeded a
    previous deploy identity never reads as current; an empty list has no
    Job and is never seeded.
    """
    if not members:
        return False
    name = entitlements_members_job_name(partition, members, member_users, primary, role_seeds)
    data = kubectl_json(["get", "job", name, "-n", "osdu"])
    return bool(((data or {}).get("status") or {}).get("succeeded"))


def _parse_partitions_from_values_yaml(text: str) -> list:
    """The partition list the init Jobs rendered from; empty before bootstrap."""
    return list(parse_init_values(text).get("partitions") or [])


def _parse_members_from_values_yaml(text: str) -> list[str]:
    """The principals entitlements-members seeds; empty before the CLI wrote any."""
    return list(parse_init_values(text).get("entitlementsMembers") or [])


def _parse_member_users_from_values_yaml(text: str) -> list[str]:
    """The principals seeded into users, the service user groups, and service.storage.admin."""
    return list(parse_init_values(text).get("entitlementsMemberUsers") or [])


def _env_from_resource_group(rg: str) -> str:
    """Extract the --env flag value from the resource group name.

    Naming follows ``{BASE_NAME}-{env}`` (config.from_env). When the user
    deployed without --env the RG is just ``BASE_NAME`` and env is empty.
    """
    if not rg:
        return ""
    prefix = f"{BASE_NAME}-"
    return rg[len(prefix) :] if rg.startswith(prefix) else ""


def _build_partitions_rows(partitions: list, env: str) -> list:
    """(Partition, Cosmos Account, Service Bus Namespace, Storage Account) rows.

    Resource names are derived locally via the same helpers azure_infra.py
    uses to build the Bicep parameters. No Azure round-trip required —
    naming is the contract.
    """
    rows = []
    for i, p in enumerate(partitions):
        label = f"{p} (primary)" if i == 0 else p
        rows.append(
            (
                label,
                _cosmos_sql_name(p, env),
                _sb_name(p, env),
                _storage_name("osdu" + env + p, ""),
            )
        )
    return rows


def _compute_endpoints(cfg: dict) -> tuple:
    """Return (mode, base_url, endpoints_dict, middleware_dict).

    mode: "ip" | "azure" | "dns"
    base_url: full URL for the primary host, or "" if not yet known.
    endpoints_dict: {"partition": "http(s)://...", ...} for all 13 services.
    middleware_dict: {"Kibana": url, "Airflow": url} — empty in ip mode.
    """
    mode = (cfg.get("INGRESS_MODE") or "").lower()

    if mode == "azure":
        fqdn = cfg.get("INGRESS_FQDN", "")
        base = f"https://{fqdn}" if fqdn else ""
        endpoints = {svc: f"{base}{path}" for svc, path in _OSDU_API_PATHS} if base else {}
        middleware = {"Kibana": f"{base}/kibana/", "Airflow": f"{base}/airflow/"} if base else {}
        return mode, base, endpoints, middleware

    if mode == "dns":
        osdu_host = cfg.get("INGRESS_HOST_OSDU", "")
        kibana_host = cfg.get("INGRESS_HOST_KIBANA", "")
        airflow_host = cfg.get("INGRESS_HOST_AIRFLOW", "")
        base = f"https://{osdu_host}" if osdu_host else ""
        endpoints = {svc: f"{base}{path}" for svc, path in _OSDU_API_PATHS} if base else {}
        middleware = {}
        if kibana_host:
            middleware["Kibana"] = f"https://{kibana_host}/"
        if airflow_host:
            # The UI router's basename comes from base_url, so /airflow stays
            # even on a dedicated host.
            middleware["Airflow"] = f"https://{airflow_host}/airflow/"
        return mode, base, endpoints, middleware

    # ip mode, or no ConfigMap yet.
    ip = cfg.get("GATEWAY_IP", "") or get_ingress_ip()
    base = f"http://{ip}" if ip else ""
    endpoints = {svc: f"{base}{path}" for svc, path in _OSDU_API_PATHS} if base else {}
    return "ip", base, endpoints, {}


def _get_live_credentials() -> list:
    """Return [(service, username, password, secret_ref), ...] for the stack's
    in-cluster middleware, where secret_ref names the Kubernetes Secret and key
    holding the password. Entries with both user and password empty are dropped
    so the table only shows credentials that actually exist on this cluster."""
    pg_user = _secret_value("platform", "postgresql-airflow-credentials", "username")
    pg_pw = _secret_value("platform", "postgresql-airflow-credentials", "password")
    pg_su_user = _secret_value("platform", "postgresql-superuser-credentials", "username")
    pg_su_pw = _secret_value("platform", "postgresql-superuser-credentials", "password")
    elastic_pw = _secret_value("platform", "elasticsearch-es-elastic-user", "elastic")
    redis_pw = _secret_value("platform", "redis-credentials", "password")
    airflow_pw = _secret_value("platform", "airflow-api-credentials", "password")

    rows = [
        (
            "PostgreSQL (Airflow)",
            pg_user,
            pg_pw,
            "platform/postgresql-airflow-credentials#password",
        ),
        (
            "PostgreSQL (superuser)",
            pg_su_user,
            pg_su_pw,
            "platform/postgresql-superuser-credentials#password",
        ),
        (
            "Elasticsearch",
            "elastic" if elastic_pw else "",
            elastic_pw,
            "platform/elasticsearch-es-elastic-user#elastic",
        ),
        ("Redis", "", redis_pw, "platform/redis-credentials#password"),
        (
            "Airflow",
            "admin" if airflow_pw else "",
            airflow_pw,
            "platform/airflow-api-credentials#password",
        ),
    ]
    return [(svc, u, p, ref) for svc, u, p, ref in rows if u or p]


def _build_endpoints_table(mode: str, base: str, middleware: dict) -> list:
    """Shape (Service, URL, Note) rows for the unified Endpoints table."""
    rows = []
    if not base:
        return rows

    if mode == "ip":
        rows.append(("Gateway (HTTP)", base, "HTTP only; no TLS"))
    else:
        rows.append(("Gateway (HTTPS)", base, "Let's Encrypt"))

    for name, url in middleware.items():
        rows.append((name, url, ""))
    return rows


def _build_internal_services() -> list:
    """(Service, Cluster Address, Port-Forward Command) rows.

    Port-forward commands target the same cluster addresses via kubectl
    port-forward so callers can run them verbatim.
    """
    return [
        (
            "Elasticsearch",
            "elasticsearch-es-http.platform.svc:9200",
            "kubectl port-forward -n platform svc/elasticsearch-es-http 9200:9200",
        ),
        (
            "Redis",
            "redis-master.platform.svc:6380 (TLS)",
            "kubectl port-forward -n platform svc/redis-master 6380:6379",
        ),
        (
            "PostgreSQL",
            "postgresql-rw.platform.svc:5432 (Airflow only)",
            "kubectl cnpg psql postgresql -n platform",
        ),
    ]


def _read_deploy_record():
    """The deploy record, or None when absent.

    An unreadable or malformed record raises, as it does for `status`: an
    all-empty identity block means no record (ADR-030), and publishing it
    over a read failure would hand consumers a false fact.
    """
    return read_deploy_record(required=False)


def _collect_info() -> dict:
    from .guard import get_suspend_status

    (
        cfg,
        osdu,
        azure_ext,
        cluster_cfg,
        init_values,
        entitlements_domain,
        suspended,
        record,
        wi_client_id,
        running,
        image_lock,
    ) = gather_reads(
        [
            _read_ingress_config,
            _read_osdu_config,
            _read_flux_extension_values,
            _read_cluster_config,
            _read_init_values_yaml,
            read_entitlements_domain,
            get_suspend_status,
            _read_deploy_record,
            read_workload_identity_client_id,
            collect_running_version,
            _read_image_lock,
        ]
    )
    mode, base, endpoints, middleware = _compute_endpoints(cfg)

    # The fork deploy identity cannot read flux-system; the CLI's own cluster
    # config carries the same resource group.
    rg = azure_ext.get("AZURE_RESOURCE_GROUP", "") or cluster_cfg.get("AZURE_RESOURCE_GROUP", "")
    env = _env_from_resource_group(rg)
    partitions = _parse_partitions_from_values_yaml(init_values)
    partition_rows = _build_partitions_rows(partitions, env)
    legal_tag_base = _legal_tag_base_from_values_yaml(init_values)
    # cluster-config is the failure-aware source for the repository contract;
    # osdu-config covers environments provisioned before it carried the tenant.
    tenant_id = cluster_cfg.get("AZURE_TENANT_ID", "") or osdu.get("AZURE_TENANT_ID", "")
    seeded = gather_reads([partial(_legal_tag_seeded, name) for name in partitions])
    members = _parse_members_from_values_yaml(init_values)
    member_users = _parse_member_users_from_values_yaml(init_values)
    seeds = list(parse_init_values(init_values).get("entitlementsRoleSeeds") or [])
    members_seeded = gather_reads(
        [
            partial(_entitlements_seeded, name, members, member_users, i == 0, seeds)
            for i, name in enumerate(partitions)
        ]
    )
    versions = _osdu_versions(image_lock)

    info = {
        "apiVersion": STATUS_API_VERSION,
        "environment": environment_facts(record, running),
        "ingress_mode": mode,
        "base_url": base,
        "endpoints": endpoints,
        "middleware_uis": middleware,
        "internal_services": {svc: addr for svc, addr, _hint in _build_internal_services()},
        "forwards": FORWARDS,
        "azure": {
            "resource_group": rg,
            "region": azure_ext.get("AZURE_REGION", ""),
            "gateway_ip": cfg.get("GATEWAY_IP", "") or get_ingress_ip(),
            "fqdn": cfg.get("INGRESS_FQDN", ""),
            "keyvault": osdu.get("KEYVAULT_NAME", ""),
            "cosmos_endpoint": osdu.get("PRIMARY_COSMOSDB_ENDPOINT", ""),
            "storage_account": osdu.get("PRIMARY_STORAGE_ACCOUNT_NAME", ""),
            "servicebus": osdu.get("PRIMARY_SERVICEBUS_NAMESPACE", ""),
            "tenant_id": tenant_id,
            "data_plane_application_id": osdu.get("AAD_CLIENT_ID", ""),
            "token_audience": token_audience(osdu.get("AAD_CLIENT_ID", ""), wi_client_id),
            # Empty until the cluster reports its tenant.
            "openid_issuer": (
                f"https://login.microsoftonline.com/{tenant_id}/v2.0" if tenant_id else ""
            ),
        },
        # The five values a trusted repository holds, plus the member and
        # no-access client ids it reads at run time for non-admin and 401
        # tests; all three identities are inert until spi onboard adds a
        # federated credential.
        "deploy_identity": {
            "client_id": cluster_cfg.get("DEPLOY_IDENTITY_CLIENT_ID", ""),
            "member_client_id": cluster_cfg.get("MEMBER_IDENTITY_CLIENT_ID", ""),
            "no_access_client_id": cluster_cfg.get("NO_ACCESS_IDENTITY_CLIENT_ID", ""),
            "tenant_id": tenant_id,
            "subscription_id": cluster_cfg.get("AZURE_SUBSCRIPTION_ID", ""),
            "resource_group": rg,
            "cluster": cluster_cfg.get("AKS_CLUSTER_NAME", ""),
        },
        # Who plays each service's test roles and the groups each must and must
        # not hold; a role identity's client_id is empty until spi up creates it.
        "test_roles": published_roles(
            cluster_cfg.get("AKS_CLUSTER_NAME", ""),
            cluster_cfg.get("DEPLOY_IDENTITY_CLIENT_ID", ""),
            decode_client_ids(cluster_cfg.get(ROLE_CLIENT_IDS_KEY, "")),
        ),
        "partitions": [
            {
                "name": partitions[i],
                "primary": i == 0,
                "cosmos_account": cosmos,
                "servicebus_namespace": sb,
                "storage_account": storage,
                # Observed, not derived: empty until legal-init has created the
                # tag. legal_tag_desired always carries the name.
                "legal_tag": (f"{partitions[i]}-{legal_tag_base}" if seeded[i] else ""),
                "legal_tag_desired": f"{partitions[i]}-{legal_tag_base}",
            }
            for i, (_label, cosmos, sb, storage) in enumerate(partition_rows)
        ],
        # Observed from the members Job: true only once the deploy
        # identity holds the required groups for that partition.
        "entitlements_seeded": {name: bool(members_seeded[i]) for i, name in enumerate(partitions)},
        # Observed from the running Deployment; empty until entitlements is deployed.
        "entitlements_domain": entitlements_domain,
        "suspended": suspended,
        "osdu_versions": versions,
        # Every load the environment's registry names, read from its Jobs
        # (ADR-040); empty when the stack version delivers no registry.
        "loads": collect_load_facts(partitions, versions["services"]),
    }

    return info


def collect_info() -> dict:
    """Collect the stable non-secret information contract."""

    return _collect_info()


def collect_base_url() -> str:
    """Return the stack's public base URL and nothing else.

    ``collect_status`` needs this one field; routing it through
    ``collect_info`` would pull the Azure, partition and legal-tag reads the
    status contract has no use for.
    """

    _mode, base, _endpoints, _middleware = _compute_endpoints(_read_ingress_config())
    return base


def collect_endpoint(service: str) -> str:
    """The public address of one service's API, or an empty string before the stack has one."""

    _mode, _base, endpoints, _middleware = _compute_endpoints(_read_ingress_config())
    return endpoints.get(service, "")


def _service_versions_table(versions: dict) -> Table | None:
    services = versions.get("services") or {}
    if not services:
        return None
    caption = " ".join(
        part
        for part in (
            f"{versions['branch']} images" if versions.get("branch") else "",
            f"resolved {versions['resolved_at'][:19]}Z" if versions.get("resolved_at") else "",
        )
        if part
    )
    table = Table(
        title="OSDU Service Versions",
        caption=caption or None,
        border_style="cyan",
        expand=True,
    )
    table.add_column("Service", style="bold")
    table.add_column("Image")
    table.add_column("Built", no_wrap=True)
    table.add_column("Source")
    for name, image in services.items():
        if image["pinned"]:
            table.add_row(
                f"[warning]◆[/warning] {name}",
                image["tag"][:12] or f"@{image['digest'][:19]}",
                image["created_at"][:10],
                f"[warning]{image['origin']}[/warning]",
            )
        else:
            built = image["created_at"][:10]
            table.add_row(
                name,
                image["tag"][:12] or f"@{image['digest'][:19]}",
                f"[warning]{built}[/warning]" if image.get("refresh_due") else built,
                _canonical_source(name, image),
            )
    return table


def _policy_service(name: str) -> str:
    """The service whose source policy governs ``name``; the loader follows schema."""

    return "schema" if name == SCHEMA_LOAD_SERVICE_NAME else name


def _canonical_source(name: str, image: dict) -> str:
    """The source policy, marked when the running image still predates it."""

    source = image.get("source") or AZURE_SOURCE
    repository = image.get("repository", "")
    repo = azure_source(name) if source == AZURE_SOURCE else source
    shown = f"[dim]{AZURE_SOURCE}[/dim]" if source == AZURE_SOURCE else source
    if runs_fork_package(name, repository, repo):
        return shown
    return f"{shown} [dim](next refresh)[/dim]"


def render_info(show_secrets: bool = False, show_apis: bool = False, output_json: bool = False):
    info = collect_info()
    mode = info["ingress_mode"]
    base = info["base_url"]
    endpoints = info["endpoints"]
    middleware = info["middleware_uis"]
    partition_rows = [
        (
            f"{item['name']} (primary)" if item["primary"] else item["name"],
            item["cosmos_account"],
            item["servicebus_namespace"],
            item["storage_account"],
            item["legal_tag"] or f"[dim]{item['legal_tag_desired']} (not seeded)[/dim]",
            (
                "seeded"
                if info["entitlements_seeded"].get(item["name"])
                else "[dim]not seeded[/dim]"
            ),
        )
        for item in info["partitions"]
    ]

    if output_json:
        print(json.dumps(info, indent=2))
        return

    creds_list = _get_live_credentials() if show_secrets else []

    console.print(Panel("[bold]SPI Stack Access Info[/bold]", border_style="cyan"))

    if info["suspended"]:
        console.print(
            Panel(
                "[bold yellow]GitRepository is SUSPENDED[/bold yellow] -- "
                "Flux will not auto-reconcile new commits.\n"
                "[dim]Run 'spi reconcile --resume' to unfreeze.[/dim]",
                border_style="yellow",
            )
        )

    identity = info["environment"]
    described = describe_environment(identity)
    if described.startswith("unknown"):
        console.print(f"\n  [warning]Environment:   {described}[/warning]")
    else:
        console.print(f"\n  [ready]Environment:  [/ready] {described}")
    last_up = describe_last_up(identity)
    if last_up:
        console.print(f"  [ready]Last spi up: [/ready] [dim]{last_up}[/dim]")
    skew = skew_message(__version__, identity["running"]["release"])
    if skew:
        console.print(f"  [warning]{skew}[/warning]")
    console.print(f"  [ready]Ingress mode:[/ready] {mode or 'unknown'}")
    if base:
        console.print(f"  [ready]Base URL:    [/ready] {base}")
    else:
        console.print(
            "  [warning]Base URL not yet available -- ingress is still "
            "provisioning. Re-run 'spi info' in a minute.[/warning]"
        )
    if endpoints and not show_apis:
        console.print(
            f"  [ready]OSDU APIs:   [/ready] "
            f"[dim]{len(endpoints)} services at /api/* "
            "(--show-apis to list)[/dim]"
        )
    console.print()

    versions = _service_versions_table(info["osdu_versions"])
    if versions is not None:
        console.print(versions)
        due = refresh_due_message(
            [
                name
                for name, image in info["osdu_versions"]["services"].items()
                if image.get("refresh_due")
            ]
        )
        if due:
            console.print(f"  [warning]{due}[/warning]")
        console.print()

    endpoint_rows = _build_endpoints_table(mode, base, middleware)
    if endpoint_rows:
        table = Table(title="Endpoints", border_style="cyan", expand=True)
        table.add_column("Service", style="bold")
        table.add_column("URL", style="cyan")
        table.add_column("Note", style="dim")
        for name, url, note in endpoint_rows:
            table.add_row(name, url, note)
        console.print(table)
        console.print()

    if endpoints and show_apis:
        table = Table(title="OSDU API Endpoints", border_style="cyan", expand=True)
        table.add_column("Service", style="bold")
        table.add_column("URL", style="cyan")
        for svc, url in endpoints.items():
            table.add_row(svc, url)
        console.print(table)
        console.print()

    az = info["azure"]
    if az["resource_group"] or az["gateway_ip"] or az["keyvault"]:
        lines = []
        if az["resource_group"]:
            region = f" ({az['region']})" if az["region"] else ""
            lines.append(f"[bold]Resource Group:[/bold] {az['resource_group']}{region}")
        if az["gateway_ip"]:
            lines.append(f"[bold]Gateway IP:[/bold] {az['gateway_ip']}")
        if az["fqdn"]:
            lines.append(f"[bold]Gateway FQDN:[/bold] {az['fqdn']}")
        if az["keyvault"]:
            lines.append(f"[bold]Key Vault:[/bold] {az['keyvault']}")
        if az["cosmos_endpoint"]:
            lines.append(f"[bold]Primary Cosmos DB:[/bold] {az['cosmos_endpoint']}")
        if az["storage_account"]:
            lines.append(f"[bold]Common Storage:[/bold] {az['storage_account']}")
        if az["servicebus"]:
            lines.append(f"[bold]Primary Service Bus:[/bold] {az['servicebus']}")
        console.print(Panel("\n".join(lines), title="Azure", border_style="cyan"))
        console.print()

    if partition_rows:
        domain = info["entitlements_domain"] or "not deployed"
        ptable = Table(
            title="Partitions",
            caption=f"Entitlements domain: {domain}",
            border_style="cyan",
            expand=True,
        )
        ptable.add_column("Partition", style="bold")
        ptable.add_column("Cosmos Account", style="cyan")
        ptable.add_column("Service Bus Namespace", style="cyan")
        ptable.add_column("Storage Account", style="cyan")
        ptable.add_column("Legal Tag", style="cyan")
        ptable.add_column("Groups", style="cyan")
        for label, cosmos, sb, storage, legal_tag, entitlements in partition_rows:
            ptable.add_row(label, cosmos, sb, storage, legal_tag, entitlements)
        console.print(ptable)
        console.print()

    ltable = loads_table(info["loads"])
    if ltable is not None:
        console.print(ltable)
        console.print()

    table = Table(title="Internal Services (use port-forward)", border_style="cyan", expand=True)
    table.add_column("Service", style="bold")
    table.add_column("Cluster Address", style="cyan")
    table.add_column("Port-Forward Command", style="yellow")
    for name, addr, hint in _build_internal_services():
        table.add_row(name, addr, hint)
    console.print(table)
    console.print()

    if show_secrets:
        console.print(
            Panel(
                "[bold yellow]Dev/Test Notice[/bold yellow]\n"
                "These are live cluster credentials intended for local and non-production use.",
                border_style="yellow",
            )
        )
        console.print()
        if creds_list:
            table = Table(title="Credentials", border_style="cyan", expand=True)
            table.add_column("Service", style="bold")
            table.add_column("Username")
            table.add_column("Password", style="yellow")
            for svc, user, pw, _ref in creds_list:
                table.add_row(svc, user, pw)
            console.print(table)
            console.print()
        else:
            console.print("[dim]No credentials found -- secrets may not be deployed yet.[/dim]\n")
    else:
        console.print(
            "[dim]Credentials hidden by default. Re-run with '--show-secrets' "
            "for dev/test access details.[/dim]\n"
        )
