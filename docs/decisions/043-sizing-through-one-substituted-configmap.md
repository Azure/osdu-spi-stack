# ADR-043: Sizing Through One Substituted ConfigMap

## Context

Every CPU and memory request and limit, replica count, and volume size in the stack is a literal in a manifest sized for the shared environment. Elasticsearch runs 3 nodes with 128Gi each, Postgres runs 3 instances, and partition, entitlements, and legal run 2 replicas.

An environment that needs smaller values (such as a CI run or developer cluster) or larger ones could get them only by editing the stack and cutting a release that changed every environment. The image lock (ADR-017) already injects per-environment values into these manifests through Flux `postBuild` substitution.

## Decision

Sizing reaches manifests the same way image pins do: Flux substitutes keys from one ConfigMap, and each manifest carries its own default.

### Placeholders, ConfigMap, and PDB guard

- **Defaulted placeholders.** Each sized value is a placeholder carrying the core default, such as `${STORAGE_MEMORY_LIMIT:=1536Mi}`. Flux re-serializes each object before substituting, so each value renders as the type it parses to: counts as integers, and a quantity such as `2` as a number Kubernetes reads the same as `"2"`.
- **Optional `spi-sizing` ConfigMap.** `spi-sizing` in `osdu-flux` holds overrides, read via `postBuild.substituteFrom` with `optional: true` by `spi-elasticsearch`, `spi-redis`, `spi-postgresql`, `spi-airflow`, `spi-osdu-services`, and `spi-osdu-reference`. Any unset key, or an environment without `spi-sizing`, renders the manifest default.
- **Required trigger variable.** Flux skips substitution entirely (defaults included) when it has no variables. Each of these Kustomizations therefore always receives at least one variable: the four middleware Kustomizations set an inline `SPI_SIZING_DEFAULTS`, and the two service Kustomizations read the required image lock.
- **Single-replica PDB guard.** The service chart renders its `PodDisruptionBudget` only at two or more replicas, so a one-replica override with `minAvailable: 1` cannot block a node drain.

### Vocabulary and profile scope

`src/spi/sizing.py` is the vocabulary. It defines every sizing key and its core default:

- Replicas plus CPU and memory requests and limits for each of the 13 services on the shared chart.
- Count, resources, and storage for Elasticsearch.
- Instances, resources, storage, and WAL storage for Postgres.
- Replicas, resources, and storage for Redis.
- Resources for the Airflow API server, scheduler, DAG processor, and triggerer.

Core's Airflow overlay carries larger scheduler and DAG processor defaults (ADR-044); `minimal` keeps the middleware component's values. Sizing inputs are core-only, so fit checks need no profile branch.

`tests/test_sizing.py` fails when core's placeholders or defaults differ from the vocabulary, or when a Kustomization applying a sized manifest does not read `spi-sizing` as optional or lacks a variable when the ConfigMap is absent.

### Input paths, validation, and lifecycle

- **Declaration and stack-file inputs.** `spi up` writes `spi-sizing` from a `resources:` section in the environment declaration or in a stack file passed with `-f`. Both apply to `core` only. A declaration containing `resources:` sets `profile: core` and lists `forks:` (because `env-upgrade` hands a declaration to the environment only then). A stack file takes no profile and is refused with `--profile bare` or `minimal`, or on a declared environment.
- **Pre-Azure validation.** Before reading from Azure, the CLI checks the section for:
  - Known components and fields only.
  - Whole-number counts, and memory and storage values with a binary unit.
  - CPU requests of at least `100m`, and each request at or below its limit.
  - At least two Postgres instances and at least `4Gi` of WAL storage.
  - Each pod's requests fitting within one node of its pool, one node per Elasticsearch, Postgres, and Redis pod within the pool, and total sized requests fitting within the `platform` and `osdu` NodePool limits.
- **Claim check and reconciliation.** After Azure provisioning and before the first write to the cluster, `spi up` compares storage keys against claims already in `platform`. It writes the section's keys to `spi-sizing` with Flux's watch label so changes reconcile at once; an empty section removes the ConfigMap.
- **Rerun behavior.** A declared `core` environment writes `spi-sizing` on every run; an undeclared environment run without `-f` keeps its existing sizing.

### Rejected alternatives

- **Rejected: HelmRelease `valuesFrom` for Helm-based components.** Keeps placeholders out of manifests, but inline `spec.values` take precedence over `valuesFrom`, so an inline `replicaCount: 2` hides an override. Elasticsearch and Postgres are operator objects that need substitution anyway.
- **Rejected: reset an undeclared environment's sizing when `spi up` runs without `-f`.** Keeps the file as the whole truth, but a plain rerun would quietly undo replica and resource choices. A declared environment reads its file on every run and needs no exception.
- **Rejected: enforce a sizing floor that overrides may not go below.** Protects the shared environment's sizing, but the defaults already target that environment and smaller environments are the main reason to size.

## Consequences

- Environments change size without a stack release, and the defaults in Git remain the sizing of any environment that sets no overrides.
- Substitution is textual. A bare number for memory or storage renders as an integer, which Postgres refuses as a storage size, so validation requires a unit. A ConfigMap edited by hand is not validated.
- Validation proves values are well formed and schedulable, not sufficient for a given load, and the NodePool check counts only the sized workloads.
- Elasticsearch and Postgres storage can grow on a running environment because the CLI's StorageClasses allow expansion, but storage never shrinks. Redis keeps its volumes in a StatefulSet claim template that Kubernetes cannot change on upgrade, so changing Redis storage on a running environment fails the Helm upgrade. `spi up` refuses Elasticsearch or Postgres storage below the existing claims, and any Redis storage that differs from them.
- Postgres keeps one synchronous replica, and the operator rejects a cluster whose instance count does not exceed it, so Postgres runs at least two instances.
- On an existing environment, the 13 services, Redis, and Airflow each trigger a Helm upgrade because their values now set `replicaCount` and `resources` explicitly or carry `cpu: 1` where they previously carried `cpu: "1"`. The stored Kubernetes objects are unchanged, so no pod restarts.
- `scripts/validate_manifests.sh` validates each placeholder as its default.
- A declaration gains `resources:` only once its `stackVersion` names a release whose CLI reads the section; an older CLI refuses the key and `env-upgrade` stops before deploying.
