# ADR-031: Fork-Built Images Deploy as Ephemeral Lock Pins

## Context

The `Azure/osdu-spi` engineering system publishes service images to public GHCR packages named after the repository (`ghcr.io/<lowercase-owner>/<lowercase-repository>`) or after the service when the fork's `SERVICE_NAME` variable names it. It mandates the manifest digest, not a tag, as the deploy identity; `sha-*` tags are pruned after 30 days.

A fork's PR pipeline must deploy that digest into the shared environment (ADR-028), test against it, and restore without breaking sibling services. Under ADR-014, Kustomizations continue reconciling from the cached source artifact, so any deploy bypassing desired state (such as mutating a Deployment directly) reverts on the next reconcile interval. A fork deploy must land in the image lock (ADR-017), not on the workload.

## Decision

A fork deploy is an ephemeral pin on the image lock, owned by the workflow run that placed it and removed by an always-run restore with a scheduled backstop behind it. The operational sequence, command surface, and annotation schema live in `docs/design/fork-deployment.md`.

### Pin admission and provenance

- **Digest pins with provenance.** The CLI writes the service's lock keys from a GHCR digest reference and records provenance in the pin annotation: source repository, commit, owning workflow run, and the `ephemeral` marker.
- **Ephemeral pins.** Require `source_repo` to match the projected trust roster and the image path to match a package that repository publishes: `ghcr.io/<lowercase-owner>/<lowercase-repository>`, or `ghcr.io/<lowercase-owner>/<service>` when the fork's `SERVICE_NAME` variable names the service (ADR-033). The manifest digest must resolve from the public package. GHCR host and path validation apply with no fleet-wide Azure-owner restriction. These are provenance consistency checks, not authentication of a repository against a writable lock (ADR-032).
- **Operator pins.** Omit the `ephemeral` marker and can name an explicit public GHCR digest outside the onboarded roster or a local build in the environment's own registry (ADR-038).
- **Deployability and maintenance guards.** Pinning refuses while the environment is not deployable (ADR-030). After writing, the CLI re-reads `maintenance` and rolls its own write back if the flag appeared during the write window (ADR-029).

### Reconcile, verification, and rendering

- **A lock write is the whole deploy.** The lock carries `reconcile.fluxcd.io/watch: Enabled`, so Flux reconciles consuming Kustomizations when the ConfigMap changes. Fork CI mutates nothing in Flux and holds no Flux write permission (ADR-032).
- **Verified deploys.** The CLI verifies the running image digest after pinning, before the lane mints callers and runs suites. The shipped lane does not re-assert the digest immediately before each suite; a replacement after verification sits outside that check's coverage.
- **Digest rendering.** The `osdu-spi-service` chart accepts `image.digest` and renders `repository@digest` when present and `repository:tag` otherwise (ADR-017). GitLab-resolved canonicals gain pull-by-digest protection against upstream tag pruning as a side effect.
- **Push builds use the same lane.** A push to a trusted branch pins its digest ephemerally, tests it, and attempts ownership-checked restoration, identical to a pull request. The template's [ADR-041](https://github.com/Azure/osdu-spi/blob/main/doc/src/adr/041-borrow-prove-restore-lane.md) owns this lane. Canonical advancement follows the service's source policy (ADR-033) and environment refresh independently of the test transaction.

### Ownership, restoration, and concurrency

- **Ownership-conditional return.** The always-run restore resets a pin only while the live pin still belongs to its own workflow run, leaving any newer run's pin intact.
- **Scheduled backstop.** The weekday backstop (ADR-029) sweeps only ephemeral pins whose owning run has reached a terminal state, or whose age exceeds the threshold when run state is unreachable. Operator pins never carry the `ephemeral` marker and are never swept.
- **Per-service serialization and compare-and-set writes.** Deploy jobs serialize per service; nothing serializes across services. Because every service shares one lock object and one pins annotation, every lock mutation (pin, reset, refresh, and the render paths in `spi up` and `--refresh-images`) submits its update conditioned on the lock's `resourceVersion` and retries on conflict. Concurrent pins for two services serialize at the API server instead of a later annotation write dropping an earlier pin's ownership and restore target.
- **No wider lock for bootstrap dependencies.** Partition and entitlements need no cross-service lock: `HelmRelease` rollout semantics keep old pods serving until new pods pass readiness, and a failed rollout remediates back, so an image failing readiness never takes traffic. An image that passes readiness while behaviorally broken can still serve traffic; that residual risk is accepted below.

### Rejected alternatives

- **Rejected: `kubectl set image` on the Deployment.** Most direct mechanism, but the next `HelmRelease` reconcile reverts it under ADR-014 and it leaves the lock out of sync with what runs.
- **Rejected: per-deploy chart publication with a re-pointed `HelmRelease` source.** Carries chart changes alongside image changes, but every image-only deploy then bumps a chart version and needs a registry re-point and restore dance; chart changes stay stack-owned PRs here (ADR-004).
- **Rejected: a cluster-wide deploy lock.** Strongest isolation, but serializes eight repositories behind each other's reconcile waits to prevent a collision the verify pre-flight already converts into a cheap re-run.
- **Rejected: suspending the owning Kustomization for the pin's duration.** Holds the pin without CLI involvement, but freezes drift correction for sibling services under the same owner, which ADR-017 already declined.

## Consequences

- A test job can observe a sibling service's rolling restart mid-run. The shipped lane does not enforce descriptor dependency health checks, so that window can fail a suite. A candidate passing readiness while behaviorally broken can also fail a concurrently running sibling suite; exposure lasts until restore or sweep, and the accepted recovery is re-running that sibling rather than adding isolation.
- A borrow's rollout disturbs the node pool. A surge pod whose node lacks room brings a new node; the old pod's exit leaves slack, and `osdu` underutilization consolidation repacks a node minutes later on every borrow and restore. A single-replica dependency on the repacked node drops during image pull and startup, failing dependent suites on both the initial run and re-runs. Core dependencies (storage, schema, indexer, search, plus partition, entitlements, and legal) run two replicas behind a `PodDisruptionBudget` by default (ADR-018), so one replica serves through repacks.
- The `ephemeral` marker and recorded owner form the boundary automation respects: restore and sweep touch only pins they can prove are theirs or stale, so an operator's investigation pin survives overnight.
- An ephemeral pin protects its pod's node from consolidation. Pin, restore, sweep, and refresh writes derive `<SERVICE>_DO_NOT_DISRUPT` from the `ephemeral` marker, and the service chart renders `karpenter.sh/do-not-disrupt`, preventing the `osdu` pool's underutilization consolidation from evicting the borrowed pod mid-suite. The annotation rides the pin's rollout and clears on restore or sweep; it does not prevent a spot reclaim or forced node expiry, and operator pins keep normal consolidation.
- The lock's digest keys are load-bearing: `render_lock_with_pins()` must carry the pin's digest and created-at through the overlay instead of blanking them (ADR-017).
- Chart-contract changes do not cross this seam: a service PR requiring a new env var or chart behavior lands a stack PR first, the environment picks it up on upgrade, and the fork PR deploys against it.
- Fork CI becomes a CLI consumer: the deploy job installs the latest release to connect, reads `environment.stackVersion` from `spi status --json`, and installs the matching wheel when that value names a release tag. Branch or unrecorded versions keep the latest release. Version discovery comes from the connected environment, not a declaration file on the stack's `main`. Annotation-schema changes must keep old pins decodable across the bump window.
