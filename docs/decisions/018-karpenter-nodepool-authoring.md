# ADR-018: Karpenter NodePool Authoring as Workload Manifests

## Context

AKS Automatic ships Karpenter (Node Auto-Provisioning) and disables the classic AKS agent-pool model. Compute capacity is declared via `karpenter.sh/v1.NodePool` and `karpenter.azure.com/v1beta1.AKSNodeClass` Custom Resources. Authoring those CRs is a placement decision: put them in Bicep beside the cluster (`infra/aks.bicep`), apply them imperatively at bootstrap, or manage them under `software/` through Flux.

Placement matters because these CRs evolve with workload shape, not cluster shape. SPI Stack runs platform middleware (ECK, CNPG, Redis, Airflow) on one taint domain and OSDU services on another, so NodePools change whenever the workload mix changes.

## Decision

Author Karpenter `NodePool` and `AKSNodeClass` resources as Flux-managed workload manifests in `software/components/nodepools/`, reconciled by the `spi-nodepools` Kustomization at Layer 0b of the core profile (after `spi-namespaces` and before any layer that schedules workloads).

### Pool shapes and consolidation

Two NodePools match the two workload classes. Both pin `AKSNodeClass.imageFamily: AzureLinux` with a 128 GiB OS disk.

| Pool | Taint | VM requirements | Capacity | Disruption | Workloads |
|---|---|---|---|---|---|
| `platform` | `workload=platform:NoSchedule` | `D` family, 8 vCPU, >30 GiB RAM, premium-capable | On-demand | `WhenEmpty`, 5-minute delay, budget of 1 node at a time | Stateful middleware |
| `osdu` | `workload=osdu:NoSchedule` | `D` family, 4, 8, or 16 vCPU | Spot or on-demand | `WhenEmptyOrUnderutilized`, 5-minute delay | Stateless OSDU services |

The pools differ because they host opposite workloads:

- **Fixed-shape `platform` with `WhenEmpty`.** Platform pods bind to zonal PersistentVolumes and sit behind PodDisruptionBudgets. Relocating one requires a permitted eviction, a same-zone replacement node, and a disk reattachment. `WhenEmpty` avoids that churn when bin-packing gains on a few-host pool are small. A fixed 8 vCPU size keeps per-node kubelet and DaemonSet reservations amortized across the few hosts the pool needs.
- **Flexible `osdu` with spot fallback.** OSDU services are stateless HTTP workloads behind Istio with no PersistentVolumes (reference services mount only `emptyDir` scratch space). A range of sizes lets Karpenter bin-pack pods and replace an underutilized node with a smaller one, and spot capacity with on-demand fallback lowers compute cost.

### Placement label, anti-affinity, and zone exclusion

- **Stack-owned `spi-pool` label.** Placement rides `spi-pool` across NodePool templates, workload `nodeSelector`s, and affinity rules. AKS reserves `agentpool` as a system label and rejects NodePool manifests that set it at admission (`label "agentpool" is restricted`); reserved labels can also gain restrictions in any hardening wave. A stack-owned label cannot collide with platform reservations. The AKS-managed `kubernetes.azure.com/agentpool` is set by the platform rather than Karpenter templates, and taint-only placement loses the ability to require (rather than tolerate) a pool.
- **Required hostname anti-affinity.** Elasticsearch, PostgreSQL, and Redis each declare required hostname anti-affinity across their own members (`software/components/{elasticsearch,postgres,redis}/`). Setting any `affinity` block on an ECK pod template replaces the operator's default preferred spread, and Karpenter relaxes preferred rules it cannot satisfy. Only a required rule keeps a quorum off one host. The rule scopes to hostname rather than zone because a zone requirement would strand pods whose volumes were provisioned in one zone.
- **Non-zonal (`0`) exclusion.** Both pools exclude the non-zonal offering, which Karpenter exposes as zone `0`. A pod landing on a zone-`0` node receives a non-zonal PersistentVolume that Azure cannot attach to a zonal VM, restricting that pod to non-zonal nodes permanently. Excluding `0` keeps the manifest region-independent, whereas listing usable zones would not.

### Rejected alternatives

- **Rejected: declare NodePools in Bicep alongside the AKS cluster.** Keeps compute config in `infra/`, but embeds CRs as a `Microsoft.Resources/deployments` JSON blob (losing CR-level review) or uses a `kubernetesClusterExtension`-style escape hatch. NodePool changes then wait on Bicep deploys instead of workload evolution.
- **Rejected: apply NodePools imperatively from the CLI at bootstrap.** Avoids Flux ordering dependencies, but re-opens the problem ADR-009 closed: cluster state stops being reconstructable from Git, and every NodePool tweak requires running the CLI.
- **Rejected: one shared NodePool.** Simpler to manage, but removes workload isolation: platform middleware bursts (PostgreSQL replica rebuilds, ES JVM heap pressure) would compete with OSDU service scaling on the same nodes without taint separation.
- **Rejected: identical shapes for both pools.** Leaves one review surface, but pins the stateless pool to an 8 vCPU on-demand floor chosen for JVM-heavy middleware and disables Karpenter bin-packing.
- **Rejected: spot capacity on `platform`.** Matches the cost saving on `osdu`, but spot evictions ignore PodDisruptionBudgets and a zonal volume cannot follow its pod to whichever zone holds spot capacity.
- **Rejected: preferred anti-affinity for stateful sets.** Schedules even when hosts are scarce, but both the scheduler and Karpenter treat it as a score; a co-located quorum makes its host permanently undrainable.

## Consequences

- NodePool changes follow the same GitOps loop as every other workload manifest (PR, review, Flux reconcile) with no CLI or Bicep redeploy.
- Workload isolation is enforced at the scheduler. Platform pods declare `tolerations` and `nodeSelector: spi-pool=platform` in their charts, and OSDU services declare the matching `osdu` pair. Mis-tolerated pods stay `Pending` rather than landing on the wrong pool.
- Layer 0b placement ensures NodePools exist before Layer 1 operators reconcile, so the first ECK or CNPG pod schedules on the right pool without a Karpenter cold-start delay against unlabeled nodes.
- Adding a new workload domain (such as a future ingest pool) requires a new NodePool and AKSNodeClass pair under `software/components/nodepools/` and a chart-level toleration, with no infra-side change.
- Operators inspecting nodes must know `spi-pool` is the placement label (`kubectl get nodes -L spi-pool`).
- Required anti-affinity sets a floor of three `platform` hosts, one per Elasticsearch member. It provides host-level redundancy only: volumes remain in the zone where they were first bound, so members sharing a zone stay in that zone until their claims are recreated.
- `WhenEmpty` never moves a running pod, so a pool that sprawled before anti-affinity landed keeps its extra hosts until an operator drains them once.
- **Legacy non-zonal volumes require manual migration.** An environment holding a PersistentVolume with no zone (a PV with an empty `nodeAffinity` zone value, provisioned while a zone-`0` node existed) cannot roll that pod until the volume is recreated zonally:
  - Cordoning the zone-`0` node first prevents the replacement from scheduling onto it again.
  - Deleting the claims before the pod avoids re-binding: operators restart a deleted pod within seconds, and a pod starting first re-binds the old claims. Migration removes two claims for a CloudNativePG replica (rebuilt from the primary) or one claim for an Elasticsearch or Redis member (resynced from the remaining members).
  - Once the node empties, Karpenter drift-replaces it.
- **Spot eviction exposure on `osdu` services.** A spot eviction leaves a single-replica service unavailable until its replacement passes the chart's startup delay. Entitlements, partition, legal, storage, schema, indexer, and search run two replicas behind a PodDisruptionBudget because other services and test suites depend on them, so a Karpenter repack takes at most one replica at a time.
- **Host anti-affinity limits on two-replica services.** Only the first three (`entitlements`, `partition`, `legal`) require host anti-affinity. The chart's `ScheduleAnyway` spread can place the other four's replicas on one host, where a spot reclaim (which ignores the budget) takes both. A production overlay that cannot accept that exposure pins `osdu` to on-demand.
- **Jobs avoid spot nodes.** Spot nodes carry the `kubernetes.azure.com/scalesetpriority=spot:NoSchedule` taint. Service releases tolerate it, while Jobs (`schema-load` and the `osdu-spi-init` chart) omit it: an eviction counts as a failed attempt against `backoffLimit`, and Karpenter provisions on-demand for a pod lacking the toleration. Because a Job template cannot change on a running stack without recreating the Job, omitting the toleration is the enforcement mechanism.
- The 5-minute consolidation delays are tuned for dev/test churn. Production tuning is unvalidated; the expected direction is longer windows.
