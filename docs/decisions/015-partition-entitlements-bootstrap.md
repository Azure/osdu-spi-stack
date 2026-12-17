# ADR-015: Partition, Entitlements, and Legal Bootstrap via a Flux Helm Chart

## Context

On a fresh cluster, OSDU's Azure provider needs three pieces of state before any record, schema, or entitlements call can succeed:

1. **A partition record.** Services call `partition-service` to resolve per-partition backends (Cosmos DB endpoint, Service Bus namespace, storage account, Elasticsearch credentials). Without a record, those lookups return nothing.
2. **Entitlements root groups.** Authorization checks look up the caller's `appid` in `users.data.root@{partition}...` and sibling groups. When the entitlements database is empty, every call returns 401 regardless of caller identity. System-schema and system-workflow writes authorize separately, against `service.system-schema-service.editors` and `service.workflow.system-admin` in the partition each service is configured with; the Azure provider's `tenant-provisioning` endpoint creates neither group.
3. **A default legal tag.** Every stored record requires a legal tag, and `legal` validates `countryOfOrigin` against a catalog blob in its configuration container. Without a compliant tag, ingestion and fork acceptance suites have nothing to reference.

All three are mechanical, one-shot operations required once per partition per environment. They present the same structural problem ADR-013 solved for schema loading, extended to per-partition identity provisioning.

## Decision

Bootstrap partitions, entitlements, and legal tags with a Flux-managed Helm chart (`software/charts/osdu-spi-init/`) that renders four one-shot Jobs per partition. All four Job templates (`partition-init.yaml`, `entitlements-init.yaml`, `legal-init.yaml`, `entitlements-members.yaml`, alongside `partition-record.yaml` and `scripts.yaml`) loop over `.Values.partitions`, so multi-partition deployments require no extra manifests.

### The four bootstrap Jobs

| Job | Release & Kustomization | Gating | Responsibility |
|---|---|---|---|
| `partition-init-{partition}-{hash}` | `osdu-spi-init` / `spi-osdu-init` (Layer 5a) | Yes (`ready`) | Creates or patches the partition record in `partition-service`. |
| `entitlements-init-{partition}-{hash}` | `osdu-spi-init` / `spi-osdu-init` (Layer 5a) | Yes (`ready`) | Runs `tenant-provisioning` and, in the primary partition, creates `systemGroups`. |
| `legal-init-{partition}-{hash}` | `osdu-spi-legal` / `spi-osdu-legal` (Layer 5c) | No (`spi-stack.gating: "false"`) | Uploads the country-of-origin catalog and creates `{partition}-demo-legaltag`. |
| `entitlements-members-{partition}-{hash}` | `osdu-spi-members` / `spi-osdu-members` | No for `ready`; blocks `deployable` | Seeds deploy, member, and service test-role identities into entitlements groups. |

- **`partition-init`.** POSTs the partition record to `partition-service`, or PATCHes the same properties if the record already exists. The record carries the OSDU workload identity client id under two keys supplied through `spi-init-values`: `app-dev-sp-username` (read by `core-lib-azure` into `TenantInfo.serviceAccount`) and `serviceAccount` (read by community acceptance suites). Partition record entries use bare Key Vault secret suffixes (`cosmos-endpoint`, `sb-namespace`, etc.) rather than partition-prefixed names. `partition-azure` automatically prefixes the partition id onto every `sensitive: true` value at write time, so embedding the prefix in the chart double-prefixes stored values and breaks downstream lookups.
- **`entitlements-init`.** POSTs `tenant-provisioning` so entitlements creates the root groups with the caller's `appid` as `OWNER`. In the primary partition (the first partition in the list and the only one hosting the system database), the Job also creates each group in `systemGroups`: `service.system-schema-service.editors` and `service.workflow.system-admin`. The OSDU identity creates both and becomes their `OWNER`, which is the membership `schema-load` and the DAG registration Job (ADR-044) present. The schema and workflow releases set `AZURE_SYSTEM_AUTHORIZATIONPARTITION` from `PRIMARY_PARTITION` in `osdu-config` so each group and its authorization check share one partition. If it is unset, schema falls back to `system` (which no environment provisions), workflow refuses the request, and writes fail closed.
- **`legal-init`.** Resolves the partition's blob endpoint from the `{partition}-storage-account-blob-endpoint` Key Vault secret, uploads the country-of-origin catalog into the partition's `legal-service-azure-configuration` container (created by `partition.bicep`), and POSTs `{partition}-demo-legaltag`. `legal-azure` resolves that container from `AZURE_STORAGE_CONTAINER_NAME` plus the partition record, so there is no bucket property to PATCH onto the partition record and no Azure equivalent of that upstream step. The catalog overrides entries in `DefaultCountryCode.json` rather than replacing the full list. It must remain a superset of the legal acceptance suite's `TenantConfigTestingPurpose.json`: those tests create `MY` tags expecting 201, and the suite's own uploader skips a blob that already exists. Because the tag is the deliverable, a failed catalog upload records `catalog_not_staged`, still POSTs the tag, and exits non-zero so the gap stays visible. Every exit prints one typed `legal-init outcome: <code>` line for log diagnosis without re-running.
- **`entitlements-members`.** Seeds two standard callers (ADR-032) plus per-service test-role identities:
  - **Deploy identity:** added to `users`, `users.datalake.ops`, `users.datalake.admins`, `users.data.root`, `users.datalake.delegation`, and `users.datalake.impersonation`. This gives fork CI a recognized caller and lets the OSDU identity act on its behalf during ingestion (ADR-044). In the primary partition, the deploy identity also joins `systemGroups` so the schema and workflow acceptance and integration suites can write system schemas and system workflows. Because Azure `tenant-provisioning` does not create `users.datalake.delegation` or `users.datalake.impersonation`, the Job creates them when absent; the OSDU identity becomes their `OWNER` (already placing it in delegation, so DAGs need no extra delegator grant).
  - **Member identity:** added to `users`, every `service.<name>.user` group in the listing, and `service.storage.admin` (never `systemGroups`). This gives fork CI a caller that can reach each service without holding data-manager rights. Storage defines no `.user` group and its acceptance suite requires `service.storage.admin`, so a listing missing that group fails the Job before any write.

### Authentication and CLI-driven inputs

All four Jobs share the `workload-identity-sa` ServiceAccount (ADR-005) and the chart's `auth.py`, which exchanges the federated token at the Entra v1.0 endpoint so the token carries `appid`. That `appid` is the OSDU UAMI client id: the value `partition-azure` stores as `TenantInfo.service-account` and `entitlements-azure` authorizes as bootstrap admin on an empty database.

The CLI drives the chart through `spi-init-values`, a ConfigMap consumed via `valuesFrom`:

- `--partition` flags populate the partition list, making partition additions a CLI argument change rather than a Git edit.
- `spi up` writes `entitlementsMembers` (the deploy identity client id) and `spi reconcile` refreshes it from `spi-cluster-config`; no members Job renders while that list is empty.
- `spi-init-values` carries Flux's watch label, so a changed partition list reconciles the init, legal, and members releases immediately instead of waiting for the 30-minute interval.

### Layering and gating

- **`spi-osdu-init`** (`software/stacks/osdu/init/`) sits at Layer 5a in the `core` profile (after `spi-osdu-services`, before `spi-osdu-schema-load`, ADR-007). `schema-load` depends on `spi-osdu-init` so schema POSTs always see a provisioned tenant.
- **`spi-osdu-legal`** (`software/stacks/osdu/legal/`, Layer 5c) and **`spi-osdu-members`** render the same chart in separate HelmReleases using `legalEnabled` / `coreEnabled` toggles, labeled `spi-stack.gating: "false"` (ADR-030). Because `helm-controller` waits for every Job in a release, separating them keeps legal seeding and member seeding off the `ready` path and out of `schema-load`'s way. `ready` and `seeded` stay independent signals.

### Job immutability, retries, and budgets

Kubernetes Job specs are immutable, so Helm cannot patch a changed Job in place and upgrades fail if a Job's name stays constant:

- **Hash-versioned names.** `partition-init` hashes the record body and Job spec; `entitlements-init` and `legal-init` hash the Job spec. `entitlements-members` keeps a name the CLI computes from both member lists, a seed generation shared by the chart and CLI, and whether the partition is primary; spec changes to `entitlements-members` bump the seed generation. Any hash change renders a new Job and Helm prunes the old one. `spi info` locates `legal-init` by its component and partition labels. A cluster test installs the base revision's chart and upgrades it to the working tree.
- **No `ttlSecondsAfterFinished`.** Consistent with ADR-013, Jobs are never auto-deleted because Flux would recreate them and turn one-shot bootstrap into a periodic loop.
- **Istio init-container guard.** Every Job defines a `podFailurePolicy` that ignores exit code `126` from any container. Istio's `istio-validation` init container exits `126` while a new node's CNI is still coming up, before the Job script runs, which would otherwise burn `backoffLimit: 2`. Because Istio injects that container at admission, the rule cannot specify `containerName` (the API server rejects names absent from the pod template). Bootstrap scripts exit `0` or `1`, never `126`, and `activeDeadlineSeconds` bounds a CNI that never initializes.
- **Members Job budgets.** Three changes set explicit timeout ceilings:

  | Milestone | Scope | Request budget | Job deadline (worst case) | HelmRelease / Kustomization timeout |
  |---|---|---|---|---|
  | Generation 6 | Adds `systemGroups` for deploy identity | 1620 s | 2520 s (2472 s computed) | 45 min / 50 min |
  | Role seeds | Adds up to 12 write/read pairs for service test roles | 2340 s | 3240 s (3192 s computed) | 60 min / 65 min |
  | Generation 7 | Adds a second system group, `service.workflow.system-admin` | 2400 s | 3300 s (3252 s computed) | 60 min / 65 min |

### Ordering, cache lag, and pod rollout

Within the gating release, `partition-init` and `entitlements-init` start in parallel; adding a partition later starts all four Jobs together. The Jobs coordinate themselves against two caching hazards:

1. **Negative-cache poison on `partition-service`.** `partition-service` sends `Cache-Control: private, max-age=300` on both 404 and 200 responses, and `os-core-common`'s `PartitionFactory` honors it. Any service replica queried before the partition exists answers 403 for five minutes after creation while other replicas answer normally.
   - To avoid poisoning replicas, `entitlements-init`, `legal-init`, and `entitlements-members` wait in `wait_for_partition` for an authenticated `GET /partitions/{partition}` to return 200 before calling any downstream service (unauthenticated lookups return 403 both before and after creation). If the record never appears, the Job exits non-zero without calling a service.
   - Because another caller can still hit a replica early, `entitlements-init` retries tenant provisioning on `Invalid data partition id`, and `entitlements-members` retries that response on any call. Each Job's retries and record wait share one budget: `entitlements-init` fits them in its 840-second deadline, and `entitlements-members` allows 10 minutes.
   - On an upgrade, the init and members releases can start together. `entitlements-members` rereads the group listing within the same 10 minutes while a system group is absent, so it waits for `entitlements-init` to create the group. A group that never appears therefore fails the Job after the wait, not at once.
   - `legal-init` runs after `spi-osdu-init` completes, so on a fresh deploy its gates absorb cache lag rather than ordering. It also waits for an authenticated `GET /legaltags` to return 200 because entitlements and legal cache their group views.
2. **Stale tenant caches on other replicas.** A Job succeeding proves only that the replicas it hit know the new partition. Entitlements' `AuthorizationFilter` and legal's `LegalTagRepositoryFactoryImpl` both reject unknown partitions with 403 `Invalid data partition id` from `core-lib-azure`'s tenant factory; a lagging entitlements replica kept rejecting a new partition for 4 to 12 minutes after `entitlements-members` succeeded.
   - To flush every replica, `spi up` writes `DATA_PARTITIONS_HASH` (a sha256 over the sorted partition list) into a separate `spi-partitions` ConfigMap right after `spi-init-values`.
   - `spi-osdu-services` substitutes it as `partitionsHash` into the entitlements, legal, storage, and search releases. The service chart stamps `osdu.spi/partitions-hash` on the pod template and rolls those Deployments. (Storage and search use the same tenant factory; their post-add lag is unmeasured, so they roll alongside entitlements and legal.)
   - The hash cannot live in `spi-init-values` because Flux rejects substitution sources containing non-variable keys such as `values.yaml`. `spi-partitions` carries Flux's watch label and is optional to the Kustomization, so environments without it render no annotation.

### Idempotence

| Operation | Success responses | Retry / conflict handling |
|---|---|---|
| `partition-service` create | 201 | 409 triggers PATCH (204 is success). |
| `entitlements` tenant-provisioning | 200, 409 | 403 `Invalid data partition id` retries during cache convergence; other 403s fail immediately. |
| Legal catalog upload | Overwrites | Failed upload logs `catalog_not_staged`, still creates tag, exits non-zero. |
| `legaltags` create | 201 | 409 succeeds only after verifying stored properties match the Job's body and `legaltags:validate` passes; mismatch, invalid tag, or failed check exits `legal_tag_conflict`. |

### Rejected alternatives

- **Rejected: a dedicated `system` partition for the system groups.** Matches the community layout, but requires an extra partition record plus its own Cosmos DB, Service Bus, and storage wiring to hold two groups.
- **Rejected: reusing `service.workflow.admin` for system workflows.** Needs no new group, but it is a role in one partition, and a system workflow is shared by every partition.
- **Rejected: an imperative CLI bootstrap step.** Keeps sequencing simple in Python, but re-opens the problems ADR-011 and ADR-013 closed: hidden CLI dependency, no in-cluster re-run, and invisibility to `flux get kustomizations`.
- **Rejected: per-partition Flux Kustomization stamping.** Isolates each partition's lifecycle, but duplicates all Kustomization wiring; one chart looping over `.Values.partitions` achieves the same result with less YAML.
- **Rejected: partition-prefixed secret names in the chart's `partition.json`.** Matches raw Key Vault secret names directly, but `partition-azure` prefixes them again and causes `Invalid data partition id` on first dereference.
- **Rejected: service releases reading `spi-init-values` through `valuesFrom`.** Avoids the second `spi-partitions` ConfigMap, but couples the shared service chart to the init chart's values schema and triggers upgrades on four service releases whenever the member list changes.
- **Rejected: a bootstrap Job restarting service Deployments.** Orders the rollout strictly after `partition-init`, but grants the bootstrap Job's identity permission to patch Deployments in `osdu`.

## Consequences

- Fresh deployments reach a schema-loaded cluster with no CLI post-step and no manual entitlements provisioning.
- Multi-partition environments enable with `spi up --env dev1 --partition p1 --partition p2`; the chart renders all four Jobs per partition with no manifest edits.
- A partition change rolls entitlements, legal, storage, and search concurrently with `partition-init`. A restarted pod that reads the partition list before the record exists still lags until its own cache refresh; the members Job's 10-minute retry window covers that lag, and none of the init Jobs trigger it because none calls a service before the record exists. The first `spi up` on an environment without `spi-partitions` rolls those four services once even with an unchanged partition list.
- `partition.bicep` declares four per-partition Key Vault secrets: `{p}-storage-account-blob-endpoint`, plus `"DISABLED"` placeholders for `{p}-cosmos-connection`, `{p}-sb-connection`, and `{p}-storage-account-key` so the partition record resolves under Workload Identity without storing real connection strings (ADR-023). The `{p}-sb-connection` placeholder leaves the community `indexer-queue` image unable to authenticate (ADR-005).
- Manual re-run requires deleting the target Job(s) and reconciling the owning Kustomization:
  - Partition and entitlements: `kubectl delete job -n osdu partition-init-{p}-{hash} entitlements-init-{p}-{hash}` then `flux reconcile kustomization spi-osdu-init`.
  - Legal seeding: `kubectl delete job -n osdu legal-init-{p}-{hash}` then `flux reconcile kustomization spi-osdu-legal`.
  - Member seeding: `kubectl delete job -n osdu entitlements-members-{p}-{hash}` then `flux reconcile kustomization spi-osdu-members`.
  On re-run, 409 succeeds for entitlements and members, updates the record for partition, and succeeds for legal once the existing tag verifies.
- `spi info --json` (ADR-030) publishes `partitions[].legal_tag` only after `legal-init` succeeds (keeping the configured name visible as `legal_tag_desired`) and publishes `entitlements_seeded.{partition}` from the members Job matching the current member list. Acceptance suites therefore reference observed cluster state rather than assuming a seed ran.
- System-schema and system-workflow write access depends on `service.system-schema-service.editors` and `service.workflow.system-admin` in the primary partition (OSDU identity as `OWNER`, deploy identity as member). No `spi users` preset adds a person to either group, but members of `users.datalake.ops` can manage the membership of both (ADR-039). Because creating the groups is part of the gating release, a failed create of either blocks `schema-load` and later layers. Only the primary partition's `entitlements-init` carries `SYSTEM_GROUPS`, so editing `systemGroups` reruns that Job alone; because the members Job hash does not cover `systemGroups`, adding a group also requires bumping `membersGeneration` to seed the deploy identity. A schema image without configurable authorization partition support ignores both the variable and the group.
- Separating `osdu-spi-members` into `spi-osdu-members` keeps member seeding from blocking `schema-load`, while still treating a failed members Job as a `deployable` blocker (`bootstrap_failed`, ADR-030) so fork CI fails with a clear cause instead of a 401 inside an acceptance suite.
- Bootstrap covers neither reference data (`spi load`, ADR-040) nor human users (`spi users`, ADR-039).
