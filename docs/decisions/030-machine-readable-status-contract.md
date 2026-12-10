# ADR-030: Machine-Readable Status and the Deploy Record

## Context

Fork CI jobs and environment ops workflows need two answers without parsing Rich tables or raw `kubectl` output: whether the environment can accept a deploy, and what version it runs. `spi status` renders human-only output, and the deployed revision exists only in `GitRepository.status.artifact.revision`, which no CLI surface reads. Letting external consumers shell out to `kubectl` directly couples eight fork repositories to object names and labels this repository is free to reshape.

## Decision

`spi status --json` emits a versioned envelope with typed exit codes. Flux's applied state supplies the running version, and a deploy record written at the end of `spi up` records how the environment was last provisioned.

### Status envelope and exit codes

`spi status --json` emits an envelope at `apiVersion: spi.osdu.dev/v1` with these top-level fields:

| Field | Contents |
|---|---|
| `apiVersion` | Contract version (`spi.osdu.dev/v1`). |
| `ready`, `deployable` | Independent booleans separating Flux convergence from deploy admission. |
| `reason` | Typed code naming the first blocker when `deployable` is false (failed Kustomization, `maintenance` flag, missing deploy record, failed `entitlements-members` Job as `bootstrap_failed`, or incomplete current Job as `bootstrap_pending`), or the first converging Kustomization as `kustomization_converging` when deployable is true and `ready` is false. |
| `suspended`, `maintenance` | Source suspension state and the lifecycle `maintenance` flag. |
| `kustomizations` | `total` and `ready` counts across every Kustomization, plus the `notReady` list. |
| `environment` | Environment name, stack version, resolved commit, profile, deploy timestamp, CLI version, and live `running` block. |
| `images` | Lock branch, resolved-at timestamp, service count, pinned service names, and a `pins` map carrying each pin's provenance. |
| `baseUrl` | Environment base URL. |

| Exit code | Meaning |
|---|---|
| `0` | Deployable. |
| `2` | Not deployable, with typed `reason`. |
| `1` | Cluster unreachable or guard failure. |

Fork CI gates on the exit code alone. Lifecycle workflows run while `maintenance` is set, so they read `ready` from JSON instead of checking the exit code.

### Readiness vs. deployability

`ready` and `deployable` answer different questions:

- **`ready` measures Flux convergence.** It is true when every gating Kustomization reports `Ready=True`, matching the predicate `scripts/wait_for_flux_ready.sh` polls. Kustomizations labeled `spi-stack.gating: "false"` (seeding work such as `spi-osdu-legal`) stay visible in `kustomizations.notReady` with their typed reason but never flip `ready`: "ready" and "seeded" are separate signals (ADR-015). Core DAG registration uses the same label at layer 6 (ADR-044); its failure stays visible without blocking `deployable`, and the row proves registration rather than an ingestion run.
- **Counts include non-gating Kustomizations.** `kustomizations.total` and `kustomizations.ready` count every Kustomization, gating or not, so `ready` does not equal `kustomizations.ready == kustomizations.total`; consumers read the boolean. When no gating Kustomization is visible, `ready` is false and reports `no_kustomizations` instead of vacuous success.
- **`deployable` does not wait for `ready`.** A gating Kustomization blocks `deployable` only when it has failed, or waits via `dependsOn` on one that has, reporting `kustomization_not_ready` naming the failing Kustomization rather than its dependents. `Progressing`, and `DependencyNotReady` behind Kustomizations that are Ready or converging, indicates convergence rather than a blocker; `ProgressingWithRetry` follows a failed attempt and blocks. Every image-lock write re-reconciles the lock's consumers and their dependents, so on a shared environment some Kustomization is nearly always converging, and each borrower verifies its own rollout after pinning (ADR-031).
- **Additional `deployable` gates.** Beyond Kustomization health, `deployable` requires `maintenance` unset, a deploy record present, and the `entitlements-members` Job named by the live init values Complete for every partition. `spi service pin` (ADR-031) enforces the same rule, refusing while a Kustomization has failed, `maintenance` is set, the deploy record is absent, or members bootstrap has failed or not finished. Init values written before the CLI listed members name no Job, so older environments are not gated.

### Running version, stack stamp, and deploy record

- **Dual deploy record.** `spi up` writes the deploy record twice for two audiences. Resource group tags (`spi-stack-version`, `spi-deployed-utc`) are readable without cluster access. A `spi-deploy-record` ConfigMap in `osdu-flux` (ADR-019) holds the ref, resolved commit from `GitRepository.status.artifact.revision`, CLI version, profile, environment name, and timestamp. `spi-deploy-record` also holds the `maintenance` flag; status surfaces it and derives `deployable`, while ADR-029 governs when it is set and cleared and the fail-closed rules around it.
- **Stack release stamp.** `software/components/stack-version` renders a `spi-stack-version` ConfigMap in `osdu-flux` carrying `version` for the release. Every profile applies it, and release-please rewrites that line on each release via `extra-files` in `.release-please-config.json`. A commit between releases carries the last release's number, so the stamp identifies the release a tree descends from while the applied commit shows whether it matches that release's tag.
- **Live `environment.running` block.** Read from Flux on every call, never from the deploy record:
  - `ref` and `commit` from the `osdu-spi-stack-system` `GitRepository`'s `status.artifact.revision`.
  - `release` from the applied `spi-stack-version` stamp.
  - `version` formatted as `vX.Y.Z` on a tag or `X.Y.Z+<12-char commit>` on a branch.
  - `converged` set true once the source has fetched the ref its spec requests and every gating Kustomization's `lastAppliedRevision` matches that revision.
  Because a branch environment advances on `spi reconcile` without writing a new record, the flat record fields describe the last `spi up` while `running` describes the live state.
- **Shared `environment` block.** One function builds `environment` from the deploy record and running version, and `spi info --json` publishes it unchanged so a fork job binding facts from `info` and gating on `status` reads one identity. `name` is the `env` provisioned with (the declaration's `env` for lifecycle-managed environments, `--env` for personal ones), recorded because kubectl contexts are client-side and renamable; empty strings mean no deploy record.
- **Human dashboard rendering.** Dashboards print `running.version` (or `ref@<12-char commit>` on trees predating the stamp), flag unconverged rollouts, and label the record "Last spi up". They also warn when the executing CLI is older than `running.release` because pin and reconcile logic ships in the CLI. `spi status` prints the Summary panel last so the verdict remains visible after tables scroll; `spi info` opens with name and profile beside the ingress mode; `spi service pin`, `verify`, and `reset` name the environment in their confirmation.

### Environment facts in `spi info --json`

Endpoints, partitions, and non-secret Azure coordinates live in `spi info --json`, which carries the same `apiVersion` field alongside:

- **`azure.tenant_id` and `azure.data_plane_application_id`.** The tenant id and the `AAD_CLIENT_ID` resource services request service-to-service tokens for.
- **`azure.token_audience`.** The resource acceptance suites mint tokens for: `https://management.azure.com` unless an operator overrode `AAD_CLIENT_ID` to an app registration, in which case it is that id. The application id is not mintable when it names the platform's managed identity (the default), so the two facts stay separate; consumers read the audience per run rather than deriving it from the application id. The CLI detects the override by comparing `AAD_CLIENT_ID` against the client id on the `osdu/workload-identity-sa` annotation, falling back to the management audience (accepted by the v1 issuer rule on every environment) when that annotation cannot be read.
- **`azure.openid_issuer`.** The OIDC v2.0 issuer URL, published explicitly rather than derived by consumers from the tenant id. It is an empty string until the cluster reports its tenant; consumers treat present-but-empty as unavailable.
- **`partitions[].legal_tag` and `partitions[].legal_tag_desired`.** `legal_tag` follows the same present-but-empty idiom as observed state: it names the default tag only after that partition's `legal-init` Job succeeds, and stays empty while seeding is pending, failed, or unrun. Because legal seeding is non-gating, an environment can be `ready` and `deployable` without the tag, so consumers needing a compliant tag gate on `legal_tag` rather than `deployable`. `partitions[].legal_tag_desired` always carries the configured name (ADR-015) for diagnosing an unlanded seed.
- **`osdu_versions`.** The image lock's branch and resolve time, plus each service's repository, tag, digest, build time, `pinned` flag, and pin origin for every service in the lock.
- **`loads`.** One entry per load named in the environment's registry (ADR-040): `state`, `source`, `version`, and `partitions` (each holding `state`, `completedAt`, `records` when the loader's outcome line was captured, and `message` on failure). It is an empty object when the stack version delivers no registry. Because loads are non-gating like legal seeding, consumers needing seeded data gate on `state` being `complete` or `stale`.

### Rejected alternatives

- **Rejected: resolve the release at read time by comparing the applied commit against repository tags.** Exact for any commit, but requires GitHub access on every status read and compares environments deployed from another repository against the wrong tags.
- **Rejected: a separate `spi facts` command.** Offers a clean consumer-facing name, but adds a third overlapping surface beside `status` and `info` with no content of its own.
- **Rejected: include endpoints inside the status envelope.** Saves consumers one call, but duplicates `info`'s contract and drags secret-reference rendering into a health probe.
- **Rejected: consumers read `kubectl get kustomizations -o json` directly.** Needs no CLI change, but freezes internal object names and labels into eight external repositories.
- **Rejected: fold `maintenance` into `ready`.** Exposes one field to consumers, but deprives ops workflows of the convergence signal while `maintenance` is set.
- **Rejected: gate `deployable` on every gating Kustomization being Ready.** Stricter, but each borrower's write takes the tree out of Ready longer than the write itself, starving concurrent lanes of an idle window instead of letting them proceed.
- **Rejected: a lease that serializes borrowers.** Lock writes are compare-and-swap and each lane verifies its own digest, so concurrent borrows of different services are already safe; a lease trades a false refusal for queueing behind every other lane's entire test run.

## Consequences

- The envelope is a compatibility contract: renaming a field breaks fork CI, hence the `apiVersion` gate.
- Environments provisioned before the deploy record existed refuse pins until a re-run of `spi up` writes one; fail-closed is chosen over a bypass flag.
- The human renderer and JSON path share one collector in `src/spi/status.py`, so the Rich table and machine output cannot disagree.
- `spi status --json` reports Flux convergence, not application correctness; a service can report Ready while failing its acceptance suite. Probes remain the ops workflows' responsibility.
