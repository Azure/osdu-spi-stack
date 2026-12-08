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

"""Deployment status dashboard."""

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from typing import Any, Callable, List, Optional, Sequence

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .console import console
from .deploy_record import (
    DeployRecord,
    DeployRecordError,
    describe_environment,
    describe_last_up,
    environment_facts,
    read_deploy_record,
)
from .pins import (
    PinError,
    ServicePin,
    decode_canonical_sources,
    decode_pins,
    pin_origin,
    refresh_due_message,
    refresh_due_services,
)
from .shell import gather_reads, kubectl_json, retry_transient_kubectl, run_process
from .stack_version import (
    STACK_VERSION_CONFIGMAP,
    STACK_VERSION_NAMESPACE,
    RunningVersion,
    is_gating,
    running_version,
    skew_message,
)
from .templates import ENTITLEMENTS_MEMBERS_COMPONENT as MEMBERS_COMPONENT
from .templates import entitlements_members_job_name, parse_init_values

STATUS_API_VERSION = "spi.osdu.dev/v1"

# The namespaces the stack owns, in layer order, with their dashboard titles.
_STACK_POD_SECTIONS = [
    ("foundation", "Foundation Pods (operators)"),
    ("platform", "Platform Pods (middleware)"),
    ("osdu", "OSDU Pods (services)"),
]
_STACK_NAMESPACES = [namespace for namespace, _title in _STACK_POD_SECTIONS]


class StatusError(RuntimeError):
    """Raised when required status inputs cannot be collected."""


@dataclass(frozen=True)
class StatusReason:
    code: str
    message: str
    resource: str | None

    def to_dict(self) -> dict[str, str | None]:
        return {
            "code": self.code,
            "message": self.message,
            "resource": self.resource,
        }


@dataclass(frozen=True)
class KustomizationState:
    name: str
    ready: bool
    reason: str
    message: str
    # Kustomizations labeled spi-stack.gating: "false" stay visible with their
    # reason but are excluded from the Ready verdict.
    gating: bool = True

    def to_dict(self) -> dict[str, str | bool]:
        return {
            "name": self.name,
            "ready": self.ready,
            "reason": self.reason,
            "message": self.message,
            "gating": self.gating,
        }


@dataclass(frozen=True)
class KustomizationReadiness:
    """Flux convergence, computed once so nothing can disagree with it.

    `spi status` and the pin guard both derive their Ready
    answer from this, rather than each re-reading Kustomizations.

    ``ready`` is full convergence. ``blocker`` is narrower: the first gating
    Kustomization that failed, or waits on one that failed, so a lock write
    still converging through Flux never reads as a broken environment.
    """

    items: tuple[dict, ...]
    states: tuple[KustomizationState, ...]
    ready: bool
    reason: StatusReason | None
    blocker: StatusReason | None


@dataclass(frozen=True)
class ImageState:
    branch: str
    resolved_at: str
    count: int
    pins: tuple[tuple[str, ServicePin], ...] = ()
    # A warning for the operator; the JSON contract does not carry it.
    refresh_due: tuple[str, ...] = ()

    @property
    def pinned_services(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.pins)

    def to_dict(self) -> dict:
        return {
            "branch": self.branch,
            "resolvedAt": self.resolved_at,
            "count": self.count,
            "pinnedServices": list(self.pinned_services),
            "pins": {name: _pin_to_dict(pin) for name, pin in self.pins},
        }


def _pin_to_dict(pin: ServicePin) -> dict[str, str | bool]:
    return {
        "repository": pin.repository,
        "digest": pin.digest,
        "ephemeral": pin.ephemeral,
        "runId": pin.run_id,
        "sourceRepo": pin.source_repo,
        "sourceSha": pin.source_sha,
        "sourceRunUrl": pin.source_run_url,
        "appliedAt": pin.applied_at,
        "canonicalDigest": pin.canonical_digest,
    }


@dataclass(frozen=True)
class StatusSnapshot:
    ready: bool
    deployable: bool
    reason: StatusReason | None
    suspended: bool
    maintenance: bool
    kustomizations: tuple[KustomizationState, ...]
    images: ImageState
    base_url: str
    kustomization_items: tuple[dict, ...]
    record: DeployRecord | None = None
    running: RunningVersion = RunningVersion()

    def to_dict(self) -> dict:
        not_ready = [item.to_dict() for item in self.kustomizations if not item.ready]
        return {
            "apiVersion": STATUS_API_VERSION,
            "ready": self.ready,
            "deployable": self.deployable,
            "reason": self.reason.to_dict() if self.reason else None,
            "suspended": self.suspended,
            "maintenance": self.maintenance,
            "kustomizations": {
                "total": len(self.kustomizations),
                "ready": sum(1 for item in self.kustomizations if item.ready),
                "notReady": not_ready,
            },
            "environment": environment_facts(self.record, self.running),
            "images": self.images.to_dict(),
            "baseUrl": self.base_url,
        }


def _required_kubectl_json(args: list[str], description: str) -> dict:
    result = retry_transient_kubectl(
        lambda: run_process(
            ["kubectl", *args, "-o", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or "kubectl failed"
        raise StatusError(f"Could not {description}: {detail}")
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise StatusError(f"Could not parse {description}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise StatusError(f"Could not parse {description}: expected a JSON object")
    return parsed


def _optional_configmap(name: str, namespace: str) -> dict | None:
    result = retry_transient_kubectl(
        lambda: run_process(
            [
                "kubectl",
                "get",
                "configmap",
                name,
                "-n",
                namespace,
                "--ignore-not-found",
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or "kubectl failed"
        raise StatusError(f"Could not read ConfigMap {name}: {detail}")
    if not result.stdout.strip():
        return None
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise StatusError(f"Could not parse ConfigMap {name}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise StatusError(f"Could not parse ConfigMap {name}: expected a JSON object")
    return parsed


# helm-controller's reason for a stall a reset clears; every other stall reason
# is terminal and needs the release changed instead.
RETRIES_EXCEEDED = "RetriesExceeded"

_ABSENT_RESOURCE_MARKERS = (
    "not found",
    "no matches for kind",
    "doesn't have a resource type",
)


def _is_absent_resource(exc: StatusError) -> bool:
    """Whether a failed read means the resource type is absent from this cluster.

    A profile that never declares a resource reads as empty; authorization
    errors, API timeouts, and context failures stay fatal rather than being
    reported as "nothing there".
    """
    detail = str(exc).lower()
    return any(marker in detail for marker in _ABSENT_RESOURCE_MARKERS)


def _ready_condition(item: dict) -> dict:
    conditions = item.get("status", {}).get("conditions", [])
    return next((condition for condition in conditions if condition.get("type") == "Ready"), {})


def _dependency_graph(items: Sequence[dict]) -> dict[str, list[str]]:
    """Each Kustomization's dependsOn names; qualified names never match a listed state."""
    return {
        item.get("metadata", {}).get("name", ""): [
            f"{dep.get('namespace', 'osdu-flux')}/{dep.get('name', '')}".removeprefix("osdu-flux/")
            for dep in item.get("spec", {}).get("dependsOn") or []
        ]
        for item in items
    }


def _converging_names(
    states: Sequence[KustomizationState], depends: dict[str, list[str]]
) -> set[str]:
    """Kustomizations that are Ready, reconciling, or waiting only on ones that are.

    ProgressingWithRetry follows a failed attempt, so only plain Progressing
    counts. A dependency outside the listed set, or a cycle, does not converge.
    """

    by_name = {state.name: state for state in states}
    memo: dict[str, bool] = {}

    def converges(name: str, trail: frozenset[str]) -> bool:
        if name in memo:
            return memo[name]
        state = by_name.get(name)
        if state is None or name in trail:
            result = False
        elif state.ready or state.reason == "Progressing":
            result = True
        elif state.reason == "DependencyNotReady":
            result = all(converges(dep, trail | {name}) for dep in depends.get(name, []))
        else:
            result = False
        memo[name] = result
        return result

    return {state.name for state in states if converges(state.name, frozenset())}


def _failure_behind(
    stuck: KustomizationState,
    states: Sequence[KustomizationState],
    depends: dict[str, list[str]],
    converging: set[str],
) -> KustomizationState:
    """The failed Kustomization ``stuck`` waits on through dependsOn, else ``stuck`` itself.

    A missing dependency has no state to name, so the dependent's own message stands.
    """

    by_name = {state.name: state for state in states}
    seen: set[str] = set()
    pending = [stuck.name]
    while pending:
        name = pending.pop(0)
        state = by_name.get(name)
        if state is None or name in seen or name in converging:
            continue
        seen.add(name)
        if state.reason != "DependencyNotReady":
            return state
        pending.extend(depends.get(name, []))
    return stuck


def collect_kustomization_readiness() -> KustomizationReadiness:
    """Read Flux Kustomizations and derive Ready convergence and its blocker.

    The single predicate for Flux readiness: `collect_status` and the pin
    guard in `pins.py` both call this rather than each
    re-deriving `ready` from `kubectl get kustomizations`.
    """

    try:
        kustomization_data = _required_kubectl_json(
            ["get", "kustomizations", "-n", "osdu-flux"],
            "read Flux Kustomizations",
        )
    except StatusError as exc:
        if not _is_absent_resource(exc):
            raise
        kustomization_data = {"items": []}
    raw_items = kustomization_data.get("items")
    if not isinstance(raw_items, list):
        raise StatusError("Flux Kustomization response has no items list")

    items = tuple(
        sorted(
            (item for item in raw_items if isinstance(item, dict)),
            key=lambda item: (
                item.get("metadata", {}).get("labels", {}).get("spi-stack.layer", "9"),
                item.get("metadata", {}).get("name", ""),
            ),
        )
    )
    states = []
    for item in items:
        condition = _ready_condition(item)
        labels = item.get("metadata", {}).get("labels", {})
        states.append(
            KustomizationState(
                name=item.get("metadata", {}).get("name", ""),
                ready=condition.get("status") == "True",
                reason=condition.get("reason", ""),
                message=condition.get("message", ""),
                gating=labels.get("spi-stack.gating", "true") != "false",
            )
        )
    states = tuple(states)
    gating = tuple(state for state in states if state.gating)
    ready = bool(gating) and all(state.ready for state in gating)

    def describe(state: KustomizationState, code: str) -> StatusReason:
        detail = state.message or state.reason or "not Ready"
        return StatusReason(
            code=code,
            message=f"{state.name}: {detail}",
            resource=f"kustomization/osdu-flux/{state.name}",
        )

    reason: StatusReason | None = None
    blocker: StatusReason | None = None
    if not gating:
        reason = blocker = StatusReason(
            code="no_kustomizations",
            message="No gating Flux Kustomizations are visible.",
            resource="kustomizations/osdu-flux",
        )
    else:
        first_not_ready = next((state for state in gating if not state.ready), None)
        if first_not_ready is not None:
            depends = _dependency_graph(items)
            converging = _converging_names(states, depends)
            stuck = next((state for state in gating if state.name not in converging), None)
            if stuck is not None:
                root = _failure_behind(stuck, states, depends, converging)
                reason = blocker = describe(root, "kustomization_not_ready")
            else:
                reason = describe(first_not_ready, "kustomization_converging")

    return KustomizationReadiness(
        items=items, states=states, ready=ready, reason=reason, blocker=blocker
    )


def _read_members_jobs() -> list[dict]:
    """The entitlements-members Jobs in osdu; a read failure is fatal (fail closed)."""
    data = _required_kubectl_json(
        ["get", "jobs", "-n", "osdu", "-l", f"app.kubernetes.io/component={MEMBERS_COMPONENT}"],
        "read the entitlements-members Jobs",
    )
    items = data.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _read_expected_members_jobs() -> list[str]:
    """The members Job names the live spi-init-values implies, one per partition.

    Empty when the values carry no members, which is every environment
    bootstrapped before the CLI wrote them, so those are never gated.
    """
    data = _optional_configmap("spi-init-values", "osdu-flux")
    values = parse_init_values(((data or {}).get("data") or {}).get("values.yaml", ""))
    members = [m for m in values.get("entitlementsMembers") or [] if isinstance(m, str)]
    if not members:
        return []
    users = [m for m in values.get("entitlementsMemberUsers") or [] if isinstance(m, str)]
    seeds = [m for m in values.get("entitlementsRoleSeeds") or [] if isinstance(m, str)]
    return [
        entitlements_members_job_name(p, members, users, i == 0, seeds)
        for i, p in enumerate(values.get("partitions") or [])
    ]


def _read_job_termination_message(job_name: str) -> str:
    """The termination message of the Job's newest pod, or "" when unreadable.

    The verdict comes from the Job; this only sharpens the reason text, so a
    pod read failure is not fatal.
    """
    try:
        data = _required_kubectl_json(
            ["get", "pods", "-n", "osdu", "-l", f"job-name={job_name}"],
            f"read the pods of {job_name}",
        )
    except StatusError:
        return ""
    items = data.get("items") if isinstance(data, dict) else None
    pods = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    pods.sort(key=lambda pod: pod.get("metadata", {}).get("creationTimestamp", ""))
    for pod in reversed(pods):
        for container in (pod.get("status") or {}).get("containerStatuses") or []:
            for state in (container.get("state"), container.get("lastState")):
                message = ((state or {}).get("terminated") or {}).get("message")
                if message:
                    return " ".join(message.split())
    return ""


def bootstrap_blocker(
    jobs: list[dict],
    expected: list[str] = [],
    termination_message: Callable[[str], str] = lambda name: "",
) -> StatusReason | None:
    """A failed members Job, else an expected one not yet Complete, as a blocker.

    A fork cannot run a positive test until its deploy identity holds the
    root groups, so unlike legal seeding this refuses deploys: a failure
    as ``bootstrap_failed``, and a current Job still running or not yet
    rendered as ``bootstrap_pending``. The script's own outcome line, when
    the pod still holds it, replaces the generic Job condition.
    """
    for job in sorted(jobs, key=lambda j: j.get("metadata", {}).get("name", "")):
        status = job.get("status") or {}
        # status.failed counts retried pods; only the Failed condition means
        # the backoff limit or deadline is exhausted.
        failed = next(
            (
                c
                for c in status.get("conditions") or []
                if c.get("type") == "Failed" and c.get("status") == "True"
            ),
            None,
        )
        if failed is None or status.get("succeeded"):
            continue
        name = job.get("metadata", {}).get("name", "")
        detail = (
            termination_message(name)
            or failed.get("message")
            or failed.get("reason")
            or "Job failed"
        )
        return StatusReason(
            code="bootstrap_failed",
            message=f"{name}: {detail}",
            resource=f"job/osdu/{name}",
        )
    by_name = {job.get("metadata", {}).get("name", ""): job for job in jobs}
    for name in expected:
        job = by_name.get(name)
        if job is not None and (job.get("status") or {}).get("succeeded"):
            continue
        detail = "not yet rendered" if job is None else "still running"
        return StatusReason(
            code="bootstrap_pending",
            message=f"{name}: {detail}",
            resource=f"job/osdu/{name}",
        )
    return None


def collect_bootstrap_blocker() -> StatusReason | None:
    """Read the members Jobs and report a blocker; shared with the pin guard."""
    return bootstrap_blocker(
        _read_members_jobs(), _read_expected_members_jobs(), _read_job_termination_message
    )


def _read_deploy_record() -> DeployRecord | None:
    """Read the deploy record, reporting its failure the way the others do.

    Raising here rather than returning the error is what keeps precedence in
    call order: ``gather_reads`` stops at the first result that raises, so a
    later read failing cannot mask this one.
    """
    try:
        return read_deploy_record(required=False)
    except DeployRecordError as exc:
        raise StatusError(str(exc)) from exc


def _read_readiness_then_stamp() -> tuple[KustomizationReadiness, dict | None, StatusError | None]:
    """Kustomizations, then the stack-version stamp; a stamp failure is returned, not raised."""
    readiness = collect_kustomization_readiness()
    # After the Kustomizations, so a converged snapshot cannot carry the previous release.
    try:
        stamp = _optional_configmap(STACK_VERSION_CONFIGMAP, STACK_VERSION_NAMESPACE)
    except StatusError as exc:
        return readiness, None, exc
    return readiness, stamp, None


def _snapshot_reads() -> list[Callable[[], Any]]:
    """The snapshot's independent reads, in the order their failures take precedence.

    A Kustomization error outranks a GitRepository one, and so on down the list.
    """
    from .info import collect_base_url

    return [
        _read_readiness_then_stamp,
        lambda: _required_kubectl_json(
            ["get", "gitrepository", "osdu-spi-stack-system", "-n", "osdu-flux"],
            "read the Flux GitRepository",
        ),
        _read_deploy_record,
        _read_members_jobs,
        _read_expected_members_jobs,
        lambda: _optional_configmap("osdu-image-lock", "osdu-flux"),
        collect_base_url,
    ]


def collect_status() -> StatusSnapshot:
    return _build_snapshot(gather_reads(_snapshot_reads()))


def _build_snapshot(results: Sequence[Any]) -> StatusSnapshot:
    (
        (kustomization_readiness, stack_version, stack_version_error),
        git_repository,
        record,
        members_jobs,
        expected_jobs,
        image_lock,
        base_url,
    ) = results
    # Raised only once every other read has succeeded, so it keeps its last-place rank.
    if stack_version_error is not None:
        raise stack_version_error

    items = kustomization_readiness.items
    states = kustomization_readiness.states
    ready = kustomization_readiness.ready
    blocker = kustomization_readiness.blocker

    suspended = bool(git_repository.get("spec", {}).get("suspend", False))

    lock_data = (image_lock or {}).get("data") or {}
    if not isinstance(lock_data, dict):
        raise StatusError("ConfigMap osdu-image-lock has invalid data")
    raw_count = lock_data.get("IMAGE_COUNT", "0")
    if not isinstance(raw_count, str) or not raw_count.isdigit():
        raise StatusError("ConfigMap osdu-image-lock has an invalid IMAGE_COUNT")
    try:
        pins = decode_pins(image_lock) if image_lock is not None else {}
    except PinError as exc:
        raise StatusError(str(exc)) from exc
    # The age warning never fails a status read: an unreadable policy reads as none.
    try:
        sources = decode_canonical_sources(image_lock) if image_lock is not None else {}
    except PinError:
        sources = {}

    maintenance = record.maintenance if record else False
    bootstrap = bootstrap_blocker(members_jobs, expected_jobs, _read_job_termination_message)
    # Converging is not a blocker: borrowers' lock writes keep some Kustomization
    # reconciling, and each borrower verifies its own rollout after the pin.
    deployable = blocker is None and record is not None and not maintenance and bootstrap is None

    # A failed Kustomization outranks maintenance, a missing record, and a
    # failed bootstrap Job; a converging one is reported only when nothing blocks.
    reason: StatusReason | None
    if blocker is not None:
        reason = blocker
    elif maintenance:
        reason = StatusReason(
            code="maintenance",
            message="The environment is in maintenance.",
            resource="configmap/osdu-flux/spi-deploy-record",
        )
    elif record is None:
        reason = StatusReason(
            code="missing_deploy_record",
            message="The environment has no deploy record; rerun spi up.",
            resource="configmap/osdu-flux/spi-deploy-record",
        )
    elif bootstrap is not None:
        reason = bootstrap
    else:
        reason = kustomization_readiness.reason

    return StatusSnapshot(
        ready=ready,
        deployable=deployable,
        reason=reason,
        suspended=suspended,
        maintenance=maintenance,
        kustomizations=states,
        images=ImageState(
            branch=str(lock_data.get("IMAGE_BRANCH", "")),
            resolved_at=str(lock_data.get("IMAGE_RESOLVED_AT", "")),
            count=int(raw_count),
            pins=tuple(sorted(pins.items())),
            refresh_due=refresh_due_services(lock_data, sources, pins, datetime.now(timezone.utc)),
        ),
        base_url=base_url,
        kustomization_items=items,
        record=record,
        running=running_version(
            git_repository, [item for item in items if is_gating(item)], stack_version
        ),
    )


def status_exit_code(snapshot: StatusSnapshot) -> int:
    return 0 if snapshot.deployable else 2


def status_icon(ready: bool, message: str = "") -> Text:
    if ready:
        return Text("Ready", style="ready")
    if "progress" in message.lower() or "reconcil" in message.lower():
        return Text("Progressing", style="notready")
    if message:
        return Text(message[:40], style="failed")
    return Text("Not Ready", style="notready")


def age_str(timestamp: str) -> str:
    if not timestamp:
        return ""
    seconds = age_seconds(timestamp)
    if seconds is None:
        return ""
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d{(seconds % 86400) // 3600}h"


def age_seconds(timestamp: str) -> Optional[int]:
    if not timestamp:
        return None
    try:
        ts = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        return int((datetime.now(timezone.utc) - ts).total_seconds())
    except Exception:
        return None


STUCK_PHASES = {"Pending", "ContainerCreating", "PodInitializing"}
STUCK_THRESHOLD_SECONDS = 300


def _duration(start: str, end: str) -> str:
    try:
        s = datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = datetime.fromisoformat(end.replace("Z", "+00:00"))
        return _fmt_seconds(int((e - s).total_seconds()))
    except Exception:
        return ""


def _fmt_seconds(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60}m"


def short_image(image: str) -> str:
    """Extract short image name:tag from a full image reference."""
    return image.rsplit("/", 1)[-1]


def get_kustomization_table(items: tuple[dict, ...] | None = None) -> Table:
    table = Table(title="Flux Kustomizations", border_style="cyan", expand=True)
    table.add_column("Name", style="bold")
    table.add_column("Layer", justify="center")
    table.add_column("Status")
    table.add_column("Message")
    table.add_column("Age", justify="right")

    if items is None:
        data = kubectl_json(["get", "kustomizations", "-n", "osdu-flux"])
        if not data or "items" not in data:
            table.add_row("[dim]No kustomizations found[/dim]", "", "", "", "")
            return table
        items = tuple(
            sorted(
                data["items"],
                key=lambda x: (
                    x.get("metadata", {}).get("labels", {}).get("spi-stack.layer", "9"),
                    x.get("metadata", {}).get("name", ""),
                ),
            )
        )

    if not items:
        table.add_row("[dim]No kustomizations found[/dim]", "", "", "", "")
        return table

    for item in items:
        name = item.get("metadata", {}).get("name", "")
        labels = item.get("metadata", {}).get("labels", {})
        layer = labels.get("spi-stack.layer", "-")

        conditions = item.get("status", {}).get("conditions", [])
        ready_cond = next((c for c in conditions if c.get("type") == "Ready"), {})
        is_ready = ready_cond.get("status") == "True"
        message = ready_cond.get("message", "")
        reason = ready_cond.get("reason", "")

        if len(message) > 60:
            message = message[:57] + "..."

        table.add_row(
            name,
            f"L{layer}" if layer != "-" else "-",
            status_icon(is_ready, reason),
            Text(message),
            age_str(ready_cond.get("lastTransitionTime", "")),
        )
    return table


def _stalled_condition(item: dict) -> dict:
    """The Stalled=True condition of a HelmRelease, or {} when it is not stalled."""
    conditions = item.get("status", {}).get("conditions", [])
    stalled = next((c for c in conditions if c.get("type") == "Stalled"), {})
    return stalled if stalled.get("status") == "True" else {}


def resettable_helmreleases() -> list[tuple[str, str]]:
    """(namespace, name) of every HelmRelease a reset can actually clear.

    Only a RetriesExceeded stall is resettable. helm-controller also stalls on
    terminal errors, where the release needs a change and forcing another
    attempt repeats the same failure.

    Raises StatusError when the read fails for any reason other than the
    HelmRelease type being absent, so a failed read is never mistaken for
    "nothing stalled".
    """
    try:
        data = _required_kubectl_json(["get", "helmreleases", "-A"], "read Flux HelmReleases")
    except StatusError as exc:
        if not _is_absent_resource(exc):
            raise
        return []
    return [
        (item["metadata"]["namespace"], item["metadata"]["name"])
        for item in data.get("items", [])
        if isinstance(item, dict) and _stalled_condition(item).get("reason") == RETRIES_EXCEEDED
    ]


def get_pins_table(images: ImageState) -> Optional[Table]:
    """Services pinned away from their canonical image, from the lock annotation."""
    if not images.pins:
        return None

    table = Table(title="Pinned Services", border_style="yellow", expand=True)
    table.add_column("Service", style="bold")
    table.add_column("Image", overflow="fold")
    table.add_column("Origin")
    table.add_column("Canonical", style="dim", overflow="fold")
    table.add_column("Age", justify="right", no_wrap=True)

    for name, pin in images.pins:
        image = (
            f"{pin.repository}\n@{pin.digest[:19]}"
            if pin.digest
            else f"{pin.repository}\n:{pin.tag[:12]}"
        )
        table.add_row(
            name,
            image,
            pin_origin(pin),
            pin.canonical_digest[:19],
            age_str(pin.applied_at),
        )
    return table


def get_helmrelease_table() -> Table:
    table = Table(title="Helm Releases", border_style="cyan", expand=True)
    table.add_column("Name", style="bold")
    table.add_column("Chart")
    table.add_column("Version")
    table.add_column("Status")
    table.add_column("Message")

    data = kubectl_json(["get", "helmreleases", "-A"])
    if not data or "items" not in data:
        table.add_row("[dim]No HelmReleases found[/dim]", "", "", "", "")
        return table

    retries_exceeded = 0
    terminal_stalls = 0
    for item in sorted(data["items"], key=lambda x: x["metadata"]["name"]):
        name = item["metadata"]["name"]
        history = item.get("status", {}).get("history") or []
        last = history[0] if history else {}
        spec_chart = item.get("spec", {}).get("chart", {}).get("spec", {})
        # History is empty before the first install completes.
        chart = last.get("chartName") or spec_chart.get("chart", "")
        version = last.get("chartVersion") or spec_chart.get("version", "")

        conditions = item.get("status", {}).get("conditions", [])
        ready_cond = next((c for c in conditions if c.get("type") == "Ready"), {})
        stalled = _stalled_condition(item)
        if stalled:
            if stalled.get("reason") == RETRIES_EXCEEDED:
                retries_exceeded += 1
            else:
                terminal_stalls += 1
            state = Text("Stalled", style="failed")
            message = stalled.get("message", "")
        else:
            is_ready = ready_cond.get("status") == "True"
            state = status_icon(is_ready, ready_cond.get("reason", ""))
            message = ready_cond.get("message", "")
        if len(message) > 50:
            message = message[:47] + "..."

        table.add_row(name, chart, version, state, Text(message))

    captions = []
    if retries_exceeded:
        captions.append(
            f"{retries_exceeded} stalled after exhausting retries; 'spi reconcile' resets them."
        )
    if terminal_stalls:
        captions.append(
            f"{terminal_stalls} stalled on a terminal error; a reset repeats the same failure."
        )
    if captions:
        table.caption = " ".join(captions)
        table.caption_style = "warning"
    return table


def get_custom_resources(cnpg: dict | None, es: dict | None, platform_ns: str) -> Table:
    table = Table(title="Key Resources", border_style="cyan", expand=True)
    table.add_column("Resource", style="bold")
    table.add_column("Namespace")
    table.add_column("Status")
    table.add_column("Details")

    if cnpg and cnpg.get("items"):
        for item in cnpg["items"]:
            name = item["metadata"]["name"]
            phase = item.get("status", {}).get("phase", "Unknown")
            instances = item.get("status", {}).get("readyInstances", 0)
            target = item.get("spec", {}).get("instances", 1)
            is_ready = phase == "Cluster in healthy state" or (
                instances == target and instances > 0
            )
            table.add_row(
                f"pg/{name}",
                platform_ns,
                status_icon(is_ready, phase),
                f"{instances}/{target} instances" if target else phase,
            )

    if es and es.get("items"):
        for item in es["items"]:
            name = item["metadata"]["name"]
            phase = item.get("status", {}).get("health", "unknown")
            avail = item.get("status", {}).get("availableNodes", 0)
            desired = item.get("status", {}).get(
                "expectedNodes",
                sum(ns.get("count", 0) for ns in item.get("spec", {}).get("nodeSets", [])),
            )
            is_ready = phase == "green" and avail == desired
            table.add_row(
                f"es/{name}",
                platform_ns,
                status_icon(is_ready, phase),
                f"{avail}/{desired} nodes, health={phase}",
            )

    if not table.rows:
        table.add_row("[dim]No custom resources found yet[/dim]", "", "", "")
    return table


_PARTITION_INIT_COMPONENTS = {"partition-init", "entitlements-init", MEMBERS_COMPONENT}


def _job_status_cell(status_obj: dict) -> Text:
    succeeded = status_obj.get("succeeded", 0)
    failed = status_obj.get("failed", 0)
    active = status_obj.get("active", 0)
    if succeeded > 0:
        return Text("Complete", style="ready")
    if active > 0:
        return Text("Running", style="notready")
    if failed > 0:
        return Text(f"Failed ({failed})", style="failed")
    return Text("Pending", style="notready")


def _job_duration(status_obj: dict) -> str:
    start = status_obj.get("startTime", "")
    completion = status_obj.get("completionTime", "")
    if start and completion:
        return _duration(start, completion)
    if start:
        try:
            ts = datetime.fromisoformat(start.replace("Z", "+00:00"))
            elapsed = int((datetime.now(timezone.utc) - ts).total_seconds())
            return _fmt_seconds(elapsed) + "..."
        except Exception:
            return ""
    return ""


def get_partition_init_table(jobs: List[dict]) -> Optional[Table]:
    """Show partition + entitlements bootstrap Jobs grouped by partition.

    Filters by ``app.kubernetes.io/component in (partition-init,
    entitlements-init)`` and groups by the ``osdu.spi/partition`` label
    emitted by software/charts/osdu-spi-init.
    """
    rows = []
    for job in jobs:
        labels = job.get("metadata", {}).get("labels", {}) or {}
        component = labels.get("app.kubernetes.io/component", "")
        partition = labels.get("osdu.spi/partition", "")
        if component not in _PARTITION_INIT_COMPONENTS or not partition:
            continue
        rows.append((partition, component, job))

    if not rows:
        return None

    table = Table(title="Partition Bootstrap", border_style="cyan", expand=True)
    table.add_column("Partition", style="bold")
    table.add_column("Component")
    table.add_column("Status")
    table.add_column("Duration", justify="right")
    table.add_column("Age", justify="right")

    for partition, component, job in sorted(rows, key=lambda r: (r[0], r[1])):
        status_obj = job.get("status", {})
        created = job.get("metadata", {}).get("creationTimestamp", "")
        table.add_row(
            partition,
            component,
            _job_status_cell(status_obj),
            _job_duration(status_obj),
            age_str(created),
        )
    return table


def _fetch_jobs(namespaces: List[str]) -> List[dict]:
    data = kubectl_json(["get", "jobs", "-A"])
    if not data or not data.get("items"):
        return []
    target = set(namespaces)
    return [j for j in data["items"] if j["metadata"].get("namespace") in target]


def get_jobs_table(jobs: List[dict]) -> Optional[Table]:
    """Show non-partition bootstrap Jobs across the stack's namespaces.

    Partition + entitlements init Jobs are pulled out into
    ``get_partition_init_table`` so multi-partition deploys present a
    per-partition view; remaining one-shot Jobs (schema-load, etc.)
    appear here. Takes the same fetched list that table renders from.
    """
    generic = [
        j
        for j in jobs
        if (j.get("metadata", {}).get("labels") or {}).get("app.kubernetes.io/component")
        not in _PARTITION_INIT_COMPONENTS
    ]
    if not generic:
        return None

    table = Table(title="Bootstrap Jobs", border_style="cyan", expand=True)
    table.add_column("Job", style="bold")
    table.add_column("Namespace", style="dim")
    table.add_column("Status")
    table.add_column("Duration", justify="right")
    table.add_column("Age", justify="right")

    for job in sorted(generic, key=lambda j: j["metadata"]["name"]):
        name = job["metadata"]["name"]
        ns = job["metadata"]["namespace"]
        status_obj = job.get("status", {})
        created = job["metadata"].get("creationTimestamp", "")
        table.add_row(
            name,
            ns,
            _job_status_cell(status_obj),
            _job_duration(status_obj),
            age_str(created),
        )
    return table if table.rows else None


def get_pod_table(namespace: str, title: str) -> Table:
    table = Table(title=title, border_style="cyan", expand=True)
    table.add_column("Pod", style="bold")
    table.add_column("Image", style="dim")
    table.add_column("Ready", justify="center")
    table.add_column("Status")
    table.add_column("Restarts", justify="right")
    table.add_column("Age", justify="right")

    data = kubectl_json(["get", "pods", "-n", namespace])
    if not data or not data.get("items"):
        table.add_row(f"[dim]No pods in {namespace}[/dim]", "", "", "", "", "")
        return table

    for pod in sorted(data["items"], key=lambda p: p["metadata"]["name"]):
        meta = pod["metadata"]
        spec = pod.get("spec", {})
        status = pod.get("status", {})
        name = meta["name"]

        containers = spec.get("containers", [])
        image = short_image(containers[0]["image"]) if containers else ""

        container_statuses = status.get("containerStatuses", [])
        ready_count = sum(1 for cs in container_statuses if cs.get("ready"))
        total_count = len(container_statuses)
        ready_str = f"{ready_count}/{total_count}" if total_count else "0/0"

        phase = status.get("phase", "Unknown")
        if phase == "Succeeded":
            pod_status = "Completed"
        else:
            pod_status = phase
        for cs in container_statuses:
            waiting = cs.get("state", {}).get("waiting", {})
            if waiting:
                pod_status = waiting.get("reason", pod_status)
                break

        created = meta.get("creationTimestamp", "")
        is_terminating = meta.get("deletionTimestamp") is not None

        if pod_status in ("Completed", "Succeeded"):
            style = "ready"
        elif pod_status == "Running" and ready_count == total_count and total_count > 0:
            style = "ready"
        elif pod_status in STUCK_PHASES or pod_status.startswith("Init:"):
            age = age_seconds(created) or 0
            if not is_terminating and age > STUCK_THRESHOLD_SECONDS:
                style = "failed"
            else:
                style = "notready"
        elif pod_status == "Running":
            style = "notready"
        else:
            style = "failed"

        restarts = sum(cs.get("restartCount", 0) for cs in container_statuses)

        table.add_row(
            name, image, ready_str, Text(pod_status, style=style), str(restarts), age_str(created)
        )
    return table


# Flux reasons that mean the Kustomization is still working toward Ready.
_PROGRESSING_REASONS = {"", "Progressing", "ProgressingWithRetry", "DependencyNotReady"}


def get_summary(snapshot: StatusSnapshot) -> Panel:
    ready_count = sum(1 for item in snapshot.kustomizations if item.ready)
    failed_count = sum(
        1
        for item in snapshot.kustomizations
        if not item.ready and item.reason not in _PROGRESSING_REASONS
    )
    progressing_count = len(snapshot.kustomizations) - ready_count - failed_count
    total = len(snapshot.kustomizations)

    if total == 0:
        counts = "[dim]No Flux resources found[/dim]"
    else:
        parts = []
        if ready_count:
            parts.append(f"[ready]{ready_count} ready[/ready]")
        if progressing_count:
            parts.append(f"[notready]{progressing_count} progressing[/notready]")
        if failed_count:
            parts.append(f"[failed]{failed_count} failed[/failed]")
        counts = f"Kustomizations: {' / '.join(parts)}  ({ready_count}/{total} complete)"

    if snapshot.suspended:
        counts += "  [bold yellow]| SUSPENDED[/bold yellow]"
    if snapshot.maintenance:
        counts += "  [bold red]| MAINTENANCE[/bold red]"
    pinned = snapshot.images.pinned_services
    if pinned:
        counts += f"  [bold yellow]| PINNED: {len(pinned)}[/bold yellow]"

    facts = environment_facts(snapshot.record, snapshot.running)
    body = Text("Environment: ", style="ready")
    body.append(describe_environment(facts))
    body.append("\n")
    last_up = describe_last_up(facts)
    if last_up:
        body.append(f"Last spi up: {last_up}\n", style="dim")
    skew = skew_message(__version__, snapshot.running.release)
    if skew:
        body.append(f"{skew}\n", style="warning")
    body.append_text(Text.from_markup(counts))
    body.append("\n")
    if pinned:
        body.append("Pinned: ", style="warning")
        body.append(", ".join(pinned))
        body.append("\n")
    due = refresh_due_message(snapshot.images.refresh_due)
    if due:
        body.append(f"{due}\n", style="warning")

    # The verdict the JSON envelope reports, in the same words, so an operator
    # reading the dashboard and a fork job reading --json cannot disagree.
    if snapshot.deployable:
        body.append("Deployable", style="ready")
        if snapshot.reason is not None:
            body.append(", converging: ", style="notready")
            body.append(snapshot.reason.message)
    else:
        body.append("Not deployable: ", style="failed")
        # Appended, not interpolated: a Flux condition message carries paths
        # like [/tmp/kustomize-9f2] that Rich would read as a closing tag.
        body.append(snapshot.reason.message if snapshot.reason else "no reason reported")

    return Panel(body, title="Summary", border_style="cyan")


def render_status():
    # The table reads join the snapshot's reads in one bounded wave; nesting
    # gather_reads would multiply the concurrency cap.
    snapshot_reads = _snapshot_reads()
    results = gather_reads(
        [
            *snapshot_reads,
            get_helmrelease_table,
            lambda: kubectl_json(["get", "clusters.postgresql.cnpg.io", "-n", "platform"]),
            lambda: kubectl_json(
                ["get", "elasticsearches.elasticsearch.k8s.elastic.co", "-n", "platform"]
            ),
            lambda: _fetch_jobs(_STACK_NAMESPACES),
            *[partial(get_pod_table, ns, title) for ns, title in _STACK_POD_SECTIONS],
        ]
    )
    snapshot = _build_snapshot(results[: len(snapshot_reads)])
    helmreleases, cnpg, es, jobs, *pod_tables = results[len(snapshot_reads) :]
    custom_resources = get_custom_resources(cnpg, es, platform_ns="platform")
    console.print(Panel("[bold]SPI Stack Status[/bold]", border_style="cyan"))

    if snapshot.maintenance:
        console.print(
            Panel(
                "[bold red]Environment is in MAINTENANCE[/bold red] -- "
                "deploys and service pins are refused.\n"
                "[dim]A lifecycle run sets this and clears it once its probes pass; a failed "
                "run leaves it set.\n"
                "Run 'spi maintenance clear' to reopen the environment.[/dim]",
                border_style="red",
            )
        )

    if snapshot.suspended:
        console.print(
            Panel(
                "[bold yellow]GitRepository is SUSPENDED[/bold yellow] -- "
                "Flux will not auto-reconcile new commits.\n"
                "[dim]Run 'spi reconcile --resume' to unfreeze.[/dim]",
                border_style="yellow",
            )
        )

    sections = [
        get_kustomization_table(snapshot.kustomization_items),
        helmreleases,
    ]
    pins_table = get_pins_table(snapshot.images)
    if pins_table:
        sections.append(pins_table)
    sections.append(custom_resources)

    partition_table = get_partition_init_table(jobs)
    if partition_table:
        sections.append(partition_table)
    jobs_table = get_jobs_table(jobs)
    if jobs_table:
        sections.append(jobs_table)

    sections.extend(pod_tables)
    # Last, so the verdict is what remains on screen after 200 lines of
    # tables scroll past; a red verdict then has its detail directly above.
    sections.append(get_summary(snapshot))

    for section in sections:
        console.print(section)
        console.print()


def watch_status(interval: int = 30):
    console.print(f"[dim]Refreshing every {interval}s. Press Ctrl+C to stop.[/dim]\n")
    try:
        while True:
            console.clear()
            try:
                render_status()
            except StatusError as exc:
                console.print(
                    Panel(
                        f"[warning]Status temporarily unavailable:[/warning] {exc}",
                        border_style="yellow",
                    )
                )
            console.print(f"[dim]Next refresh in {interval}s... (Ctrl+C to stop)[/dim]")
            time.sleep(interval)
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped.[/dim]")
