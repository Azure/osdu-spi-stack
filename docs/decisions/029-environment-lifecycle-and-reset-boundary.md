# ADR-029: Environment Lifecycle Verbs and the Reset Boundary

## Context

A standing shared environment accumulates state the platform never sheds: acceptance runs leave Elasticsearch indices against the single-node shard budget (ADR-003), test records in Cosmos, and entitlements groups. That state spans two layers with different rebuild costs: in-cluster middleware that Flux recreates in minutes, and Azure PaaS data that disappears only when its resources are deleted.

`spi up` provisions both layers on one idempotent path in 50 to 75 minutes cold, and a rebuild must preserve the deploy identity (ADR-034). Lifecycle operations need fixed verbs with explicit semantics, costs, and triggers instead of ad-hoc procedures per incident.

## Decision

The environment exposes five lifecycle verbs composed from existing commands, with a strict boundary between them. `refresh` changes runtime state only. `upgrade` re-runs the provision path and may modify substrate and workloads in place (ARM deployments are incremental). `reset` deletes and recreates the substrate, and only that rebuild clears both cluster and PaaS state.

| Verb | Mechanism | Cost | Trigger |
|---|---|---|---|
| `status` | `spi status --json` (ADR-030) | seconds | on demand |
| `refresh` | `spi reconcile`, then `scripts/wait_for_flux_ready.sh`, then probes | 5 to 20 min healthy | weekday cron |
| `upgrade` | `spi up --env shared --tag vNEW --refresh-images` re-run | 20 to 60 min; hours when refreshed images rerun schema-load | `stackVersion` bump merge (ADR-028) |
| `reset` | `spi down`, require confirmed deletion completion (ADR-034), `spi up --tag <pin>` | 3 to 6 h | Saturday cron |
| `teardown` | `spi down --purge` | 15 to 45 min | protected manual dispatch |

Lifecycle operations serialize under one concurrency group; fork deploys do not (ADR-031).

### Upgrade, refresh, and reset mechanics

- **Upgrade re-runs the provision path.** Upgrades run with the target tag's release wheel (ADR-028). Each phase of `deploy_azure()` is idempotent (resource group create-when-absent, incremental ARM deployments, seed-secret reuse, and re-suspend per ADR-014), so re-running with a new tag performs an in-place upgrade without a second code path to maintain.
- **Revision-verified source rollover.** Because the environment's `GitRepository` stays suspended (ADR-014), a `Ready=True` wait can pass on the stale cached artifact after `repositoryRef` changes. Upgrades follow a fixed sequence: resume the source, request reconciliation, verify `status.artifact.revision` names the tag's commit, suspend the source again, and write the deploy record. Convergence applies the same check one level down: each Kustomization reports `Ready=True` for the prior revision until it reconciles, so convergence counts only once `status.lastAppliedRevision` names the recorded commit. Convergence and probes run while `maintenance` remains set.
- **No partial reset.** The weekly delete-and-rebuild at the pinned tag clears accreted state in both layers and exercises the `core`-profile rebuild path on the environment itself. Nightly smoke proves a fresh `core` build from `main`. Running on Saturday places the outage where the merge gate is idle.
- **Refresh is workflow composition, not a CLI verb.** The reconcile trigger, readiness wait, and probes each exist independently; the ops workflow (`docs/design/environment-lifecycle.md`) sequences them and runs the pin backstop (ADR-031).

### Maintenance flag and drain protocol

- **Lifecycle workflows own `maintenance`.** A workflow sets the `maintenance` flag (surfaced by ADR-030) before changing the environment and clears it only after readiness waits and probes pass. A failed run leaves it set for operator intervention. A freshly provisioned shared environment starts with `maintenance` set, and a missing deploy record reads as not deployable, so fork deploys fail closed instead of racing a half-built cluster. `spi up` preserves the recorded `maintenance` value when rewriting the deploy record, preventing an upgrade from reopening the environment before its probes pass.
- **In-flight deploys drain via ephemeral pins.** GitHub concurrency groups are repository-scoped, so Actions cannot serialize this repository's lifecycle runs against eight forks' deploy jobs. After setting `maintenance` to stop new deploys, the workflow waits until every ephemeral pin's owning run (recorded in the pin, ADR-031) finishes before mutating the environment.
- **Bounded drain window.** The drain window is the time remaining in the verb's budget after its fixed phases, sized to the portion of a fork lane after its pin rather than the full deploy-plus-test budget. A lane that pinned immediately before `maintenance` landed can outlast the window; the drain then fails closed rather than waiting it out.
- **Closing the flag-and-lock race.** Because `maintenance` and the image lock are separate objects, a pin can read a clear flag while the workflow sets it and sees an empty pin set. Two guards close that window:
  - After writing, the pin re-reads `maintenance` and rolls back its write if the flag appeared (ADR-031).
  - After the pin set empties, the workflow holds a quiescence interval longer than that write-and-recheck path before mutating.
  A drain that exhausts its window aborts with `maintenance` still set and never mutates. If a runner dies between writing and rechecking, the orphaned pin stays visible to the drain scan and remains owned by the sweep.

### Identity and source-policy continuity

- **Preserved deploy identity and metadata.** The deploy identity survives `spi down` in place (ADR-034), so a reset never rotates the client id held by forks. Key Vault returns through soft-delete recovery in `spi up`, and the suffix, source policy, and declaration locator survive on resource group tags.
- **Declaration-first reconciliation.** Lifecycle runs load the reviewed declaration before image resolution, overriding stale retained sources. The ensure path reconciles credentials and source policy before a standing-cluster refresh, or during `spi up` bootstrap before projecting them into the lock (ADR-032, ADR-033). The post-provision ensure step repairs test-caller entitlements; it does not decide which image sources the rebuild uses.

### Rejected alternatives

- **Rejected: workload-only mid-tier reset (delete and re-reconcile the Flux tree while keeping PaaS).** Faster than a full reset, but sheds only in-cluster state while Cosmos and Storage keep theirs, and adds a third lifecycle path to maintain.
- **Rejected: blue/green environment swap.** Eliminates the merge-gate outage, at the cost of a cutover primitive the stack lacks and a second standing environment's Azure spend.
- **Rejected: a `spi refresh` CLI verb.** Gives a human operator one command, but re-implements `scripts/wait_for_flux_ready.sh`'s watch loop in Python; `spi reconcile && spi status --watch` covers interactive use.
- **Rejected: clear `maintenance` on a workflow's failure path.** Restores availability without an operator, but reopens deploys against an environment whose upgrade or rebuild failed; unavailability with a named reason is the safer failure.
- **Rejected: a drain window sized to the full fork deploy-plus-test budget.** Outlasts any in-flight lane so a scheduled reset never aborts on a healthy deploy. However, a fork lane's verify step and suites can hold a pin for most of an hour, which the reset budget cannot absorb on top of cold provision and converge.
- **Rejected: a cluster-side `Lease` serializing pin admission against the maintenance transition.** Provides an atomic gate, but introduces a coordination object whose crashed holder blocks every deploy and lifecycle run; recheck-plus-quiescence converges without one, and the drain scan covers the single orphan case it leaves.

## Consequences

- The Saturday reset imposes a full outage window of up to 6 hours (deletion, cold provision, and a schema-load converge that alone budgets 230 minutes). A fork pipeline hitting it fails at deploy and must be re-run rather than queued.
- A reset starting while a fork lane is mid-test can exhaust its drain window and halt with `maintenance` set; dispatching again after that lane finishes completes the reset.
- A failed upgrade, reset, or refresh leaves the environment refusing deploys until an operator intervenes, trading availability against testing on a half-changed platform.
- State accretion is capped at one week, and the rebuild path is exercised weekly instead of run for the first time during an incident.
- Upgrades restart services in place, and incremental ARM deployments can modify substrate resources; fork test jobs observe rolling restarts during the window, absorbed by their dependency health gate (ADR-031).
- Reset waits until `spi down` removes everything except the identities and confirms deletion of the managed nodes group before re-provisioning. Its 45-minute deletion deadline is bounded; failure or expiry stops reset and reports the remaining inventory (ADR-034).
