# ADR-044: Core Profile DAGs

## Context

Workflow reaches Airflow `3.2.2` through its `osdu-workflow` login, but the middleware profile loads no DAGs or OSDU Python libraries, and its `KubernetesExecutor` has no task pod template. A `core` environment therefore cannot run a manifest ingestion. Issue [#392](https://github.com/Azure/osdu-spi-stack/issues/392) and its *Core Profile DAGs* design define the missing execution path.

## Decision

Core loads the DAGs that perform ingestion or have no DDMS dependency. Two families ship: `spi-smoke` (`Echo_DAG`, `airflow_monitoring`) and `core-ingestion` (`Osdu_ingest`, `manifest_ingestion`).

The ingestion files come from `ingestion-dags` at the full `v0.30.0` commit. By-reference, CSV, WITSML, and EDS wait for their missing services or worker images; DDMS families follow their service groups. No declaration or stack-file `dags:` key is introduced.

### Airflow overlay, executor, and sizing

- **One Airflow owner.** The `core` profile patches `spi-airflow`'s path to `software/stacks/osdu/airflow`, which includes the middleware component. The HelmRelease name and Flux inventory owner stay unchanged (ADR-025). `bare` and `minimal` do not receive the overlay.
- **Local tasks.** Core runs `LocalExecutor` with parallelism `2`. The scheduler uses the existing `platform/workload-identity-sa` and Workload Identity pod label with `allowPodLaunching: false`, while the DAG processor and API server retain chart-created ServiceAccounts without Workload Identity. Setting `workers.persistence.enabled: false` keeps the scheduler a Deployment. Tasks share the scheduler's CPU, memory, and Azure authority; logs stay on that pod, and `airflow.utils.net.get_host_ip_address` makes them addressable by pod IP.
- **Core sizing.** Non-empty `spi-sizing` placeholders carry core's defaults, while API server and triggerer values stay unchanged. `sizing.py` models `core`, the only profile accepting sizing inputs (ADR-043); `minimal` retains its own defaults.

| Component | CPU request / limit | Memory request / limit |
|---|---|---|
| Scheduler | `1` / `2` | `2Gi` / `4Gi` |
| DAG processor | `250m` / `1` | `512Mi` / `2Gi` |

### Reviewed inputs, delivery, and locked libraries

- **Reviewed inputs.** The catalog, requirements lock, loader, and SDK smoke files live separately under `software/stacks/osdu/dags`. A local-config generator and kustomize replacements embed them in chart `extraConfigMaps` rather than an independently applied ConfigMap. The chart's checksum rolls the scheduler and DAG processor when an input changes. Embedded files may not contain a Flux substitution opener.
- **Fail-closed delivery.** A loader init container on both pods validates unique family names and DAG IDs, full commits, required remote SHA-256 hashes, and family-relative paths before staging files. Invalid archive members and escaping paths are rejected before any write. Any fetch or hash failure names the file and exits `1`, holding the pod in init.
- **Locked libraries.** `osdu-api`, `osdu-airflow`, `osdu-ingestion`, and their dependencies install at container start with `--require-hashes` and `--only-binary :all:`, resolved against the image's Airflow `3.2.2` Python `3.13` constraints. OSDU GitLab package registries act as `--find-links`, not indexes, and no extras are installed. Startup and liveness budgets allow for the install; a failed install never starts a scheduler or parser.

### System registration

- **Layer and Job identity.** Non-gating layer 6 `spi-osdu-dag-registration` depends on `spi-airflow` and `spi-osdu-init`, not on members. Its finite-deadline Job runs with the OSDU identity in `platform`, uses the pinned Airflow image and a catalog-hashed name, and sets no TTL.
- **Freshness gate.** Through the `osdu-workflow` login, the Job waits for the exact declared DAG set, zero import errors, and a fresh `last_parsed_time` for each declared ID before any registration or unpause. The freshness check prevents an older catalog's parse from satisfying a new registration Job.
- **Registration authority.** Workflow authorizes system `POST`s against `service.workflow.system-admin` in the primary partition, which `entitlements-init` creates with the OSDU identity as `OWNER` (ADR-015).
- **Conflict and shadow checks.** System `POST`s omit `data-partition-id`. A `409` requires a matching system record read back in each partition. Because Workflow hides its system flag, each partition's combined workflow list must also contain one exact-name match equal to the read-back; a second match is a shadow. Conflicting DAG names fail with `registration_conflict`; partition shadows are reported and never deleted or adopted.
- **Pause state.** Airflow creates new DAGs paused. Declared IDs are unpaused, removed IDs are paused, and workflow records are never deleted.
- **Authorization retry window.** Workflow and Partition authorization can lag init while tenant caches warm. Their `403`s, and `401`s after one token refresh, retry within a shared `900`-second request budget, with status-change progress and a bounded response excerpt on failure. This window does not reset the `1800`-second Job deadline or make other client errors retryable.

### Caller provenance and impersonation

- **Delegated token audience.** Tasks use the OSDU identity's token with the run's `userId` in `on-behalf-of`. `AZURE_RESOURCE_ID` uses `spi-cluster-config/OSDU_TOKEN_AUDIENCE`, resolved as for `spi token` (ADR-030): an application override, or the management audience when `osdu-config/AAD_CLIENT_ID` names the managed identity. Copying that managed-identity ID verbatim fails with `AADSTS100040`.
- **Impersonation groups.** The OSDU identity already owns `users.datalake.delegation`, and the members Job adds the deploy identity to `users.datalake.impersonation`.
- **Human access presets.** People gain impersonation through `spi users` presets `editor`, `admin`, or `ops`, never `viewer`; downgrade or removal takes it away. Existing people must have their intended preset reapplied because upgrading does not enumerate and enroll people, and running `spi up` enrolls no operator.

### Acceptance testing

- **End-to-end smoke.** `spi test dags` exercises `Echo_DAG` through Workflow, then submits a Manifest containing one new `UnitOfMeasure` reference record. Storage must return that record with its unique data marker and `createUser` equal to the caller.
- **Identity and partition flags.** `--as deploy` is the default; `--as me` uses the signed-in person's own token. `--partition` selects any declared partition, defaulting to the primary. The CLI supplies neither `userId` nor `createUser`, so Workflow and Storage must derive them.
- **Guards and preflight.** The command reuses the `Deployable` and Workflow/Storage target guards from ADR-036, but is stack-owned rather than a paired descriptor suite. It neither grants a role nor seeds a schema or legal tag. Preflight refuses a legal tag rejected by Legal's `legaltags:validate` and an ACL outside the caller's group domain, the two rejections `Osdu_ingest` records as skips while its run still succeeds.
- **Dry runs and evidence.** `--dry-run` performs read-only preflight without starting a Workflow run. Runs and the ingested record remain as evidence. Registration readiness is not proof of ingestion.

### Rejected alternatives

- **Rejected: a stack-built Airflow image.** Removes package resolution from pod startup, but adds a repository, release, and image lifecycle before the catalog settles. Revisit if source availability or upstream Azure library support makes runtime installation untenable.
- **Rejected: a `dags:` selection key.** Permits deploying DAG subsets, but duplicates the service-group model and makes a core capability optional.
- **Rejected: `KubernetesExecutor`.** Isolates task resources, but repeats the loader, dependency installation, Workload Identity, and admission-compliant pod configuration in each task pod.
- **Rejected: `git-sync`, Airflow DAG bundles, or blob-synced DAGs.** Supports repository refresh, but OSDU GitLab requires `git-sync` authentication and a clone provides no per-file hash. Blob-synced DAGs add a writer and a second copy that can drift.
- **Rejected: per-partition registration or mesh caller projection.** Per-partition registration duplicates a system workflow; mesh caller projection adds identity-filter behavior that membership management must mirror. Explicit impersonation membership uses the existing Entitlements contract.
- **Rejected: warn and continue on failed delivery.** Keeps pods available, but hides an incomplete catalog.
- **Rejected: Helm `valuesFrom` for catalog inputs.** Avoids inline payloads, but inline Helm values override `valuesFrom`; kustomize patches do not (ADR-043).

## Consequences

- Pod startup depends on community GitLab and package sources. Rolling Deployments keep the old pod until the new one is ready, but rescheduling during an outage has no old pod to retain; Karpenter consolidation has the same exposure as node loss.
- Upgrading a `v0.30.x` core environment changes the executor, resources, and DAG delivery: Airflow components restart, four workflows are registered and unpaused, and the changed members values rerun the impersonation seed. The CLI must populate the OSDU audience in `spi-cluster-config` before reconciliation because older environments cannot substitute an empty audience.
- Existing explicit `spi-sizing` overrides remain in effect; the upgrade does not erase an operator's resource choices. Partial Airflow overrides must be revalidated against the larger defaults, because an old limit override can fall below a new default request.
- A catalog update restarts the scheduler. Tasks still running when the old pod terminates stop with it, and logs are not durable. Parallelism bounds task processes, not memory or simultaneous workflow runs.
- A catalog review approves code execution under the shared OSDU identity. Hashes deliver immutability, not publisher authenticity. Every new file needs a reviewed commit and hash, and a changed requirements lock is also code.
- Registration failures remain visible in `spi status` without blocking `Deployable`. Ingestion remains unavailable until registration and caller membership succeed, and no workflow record is overwritten or deleted.
- The initial resource values are starting limits, not measured capacity. Fresh-deploy and `v0.30.x` upgrade validation must run ingestion as both identities in two partitions with `createUser` equal to the caller.
