# ADR-017: Per-Deploy Image Lock via ConfigMap + Flux Substitution

## Context

Each service image comes from GHCR, published by the repository its canonical source names (ADR-033) under a moving `main-snapshot` tag and per-commit `sha-<12>` tags. Two operational realities sit underneath that model:

- **Tag churn.** Tags move and versions get pruned. A chart that names a moving tag rotates silently, while one that names a `sha-*` tag breaks once retention deletes it.
- **Cluster drift over a long-lived deploy.** Without a pin, two `spi up` runs on different days against `main` install different images, making bug reproduction a moving target.

The simple options both fail. Pinning images inside each service's `HelmRelease.values` couples chart edits to image bumps and creates noisy Git diffs on every refresh. Letting Flux follow `latest` creates the inverse failure mode: every reconcile risks a silent service rotation mid-test.

ADR-004 (a local Helm chart per service) and ADR-009 (Flux for in-cluster reconciliation) provide natural seams to inject pinned values without editing per-service manifests.

## Decision

Resolve OSDU images into one `osdu-image-lock` ConfigMap in `osdu-flux`, and have each service and schema-load Kustomization consume that ConfigMap via Flux `postBuild.substituteFrom`. The image lock is generated, not committed.

- **Initial and repeated deploys.** A first `spi up` resolves the full set. A re-run against a cluster holding a lock preserves existing entries and pins; only an explicit `--refresh-images` (on `up` or `reconcile`) moves canonical entries.
- **New services added to `IMAGE_REGISTRY`.** When a newer stack adds a service the lock lacks, `spi up` and `spi reconcile` resolve and add it without `--refresh-images`. Existing entries, pins, and `IMAGE_RESOLVED_AT` stay unchanged.
- **Schema pair integrity.** Schema and schema-load resolve only as a pair, so a lock holding one without the other is refused until `--refresh-images`. Pins move one service's deployed image through their own recorded flow.

### Canonical resolution

- **Policy-driven source selection.** `src/spi/images.py` resolves each service in `IMAGE_REGISTRY` from its canonical-source policy (ADR-033), not from repository trust. `spi up` loads that policy from the reviewed declaration or retained RG source tags before image resolution. Standing-cluster refresh reads its projection from the lock's `spi-stack.osdu.dev/canonical-sources` annotation.
- **Digest and tag pairing.** Each service resolves the GHCR `main` image of its Azure repository or recorded mirror: the digest `main-snapshot` names, recorded under the `sha-<12>` tag of the `main` commit that built it. The schema-load image is the loader built from the same schema commit and fails fast when absent.
- **Environment-owned scope.** Which repository a service follows is environment state (ADR-033), not a field in CLI code. It reaches only the resolution path in `src/spi/images.py` and the pin flow's provenance checks. The lock, substitution seam, refresh semantics, and pin semantics hold regardless of repository.

### Lock ConfigMap and Flux substitution

- **Bootstrap keys.** The CLI applies `osdu-image-lock` during K8s bootstrap before Flux reconciles. Keys use uppercase service names: `PARTITION_IMAGE`, `PARTITION_IMAGE_TAG`, `PARTITION_IMAGE_DIGEST`, and so on.
- **Generic chart values.** Service Kustomizations under `software/stacks/osdu/profiles/core/` reference `osdu-image-lock` via `spec.postBuild.substituteFrom`, expanding `${PARTITION_IMAGE}` at apply time. Helm chart values stay generic while the lock holds the pin.
- **Load-bearing digests.** The `osdu-spi-service` chart accepts `image.digest` and renders `repository@digest` when set or `repository:tag` otherwise. Service YAMLs pass `${<SERVICE>_IMAGE_DIGEST}`. An entry without a digest falls back to its tag so locks written before digests joined still render.
- **Schema-load Job substitution.** The schema-load Job is a raw manifest and cannot branch on an empty key. The lock therefore carries a composed `SCHEMA_LOAD_IMAGE_REF` (`repository@digest` when a digest is recorded, `repository:tag` otherwise) that the Job consumes as a single substitution. Because a completed Kubernetes Job cannot update in place, its Flux Kustomization sets `force: true` so a changed image tag replaces the Job and re-runs the loader.
- **Ordered refresh.** `spi reconcile --refresh-images` re-resolves and re-applies the ConfigMap, then reconciles the service Kustomizations and `spi-osdu-schema-load` before `spi-osdu-reference`.

### Per-service pins

Validating a change requires running the exact image it built on a live cluster before merge. Because the lock is the single substitution source and is CLI-owned, pins ride the lock rather than Flux:

- **Applying pins.** `spi service pin <service> --image <repository>@<digest>` pins a fork-built GHCR digest, and `--source <checkout>` pins a local build pushed to the environment's registry. Both overwrite the service's lock keys and record provenance plus the canonical image in a lock annotation. Fork CI deploys ride the same annotation as digest pins marked ephemeral (ADR-031).
- **Inspecting and clearing pins.** `spi service list` shows active pins, and `spi service reset` restores the canonical entries exactly.
- **Refresh preservation.** Both lock re-render paths (`spi reconcile --refresh-images` and a re-run `spi up --refresh-images`) re-assert active pins, including digest and created-at metadata, and name them in output. A refresh cannot silently revert a pin or blank its metadata.

### Rejected alternatives

- **Rejected: pin tags inside each service's `HelmRelease.values`.** Keeps versions right beside each service manifest, but every image refresh requires N service-file edits, produces noisy Git diffs, and risks skew across services.
- **Rejected: follow `latest` and rely on `reconcileStrategy: Revision`.** Fits production GitOps freshness, but produces the exact silent-upgrade failure mode ADR-014 prevents.
- **Rejected: commit a static `osdu-image-lock.yaml`.** Reproducible and reviewable in Git, but refreshes still require N Git edits and the file goes stale between deploys.
- **Rejected: use a Helm post-renderer or Kustomize patch chain.** Avoids a separate ConfigMap resource, but moves pins into render-time template logic; a flat ConfigMap is inspectable with `kubectl get cm osdu-image-lock -o yaml`.
- **Rejected: pin via a suspended Kustomization and a patched HelmRelease.** Needs no lock annotation protocol, but freezes every sibling service under the same owner and turns off drift correction.

## Consequences

- Each `spi up` deploys one resolved image set, reproducible from the ConfigMap. `spi info` surfaces the lock's resolution timestamp and per-service tags.
- Canonical refreshes are explicit, not ambient. Only `--refresh-images` moves canonical entries (pins move a single service through their own flow). Re-running `spi up` or `spi reconcile` without `--refresh-images` leaves existing entries intact and adds only services the lock lacks.
- Adding a new OSDU service to the stack takes one entry in `IMAGE_REGISTRY` plus one service YAML consuming `${SERVICE_IMAGE}`. No template changes are needed, and a standing cluster gains the entry on its next `spi up` or `spi reconcile`.
- Image resolution requires GHCR reachability from the CLI host. `spi check` covers tool prerequisites and Azure permissions; registry reachability surfaces as a hard error during K8s bootstrap.
- Any one-shot image added to the live lock needs a Kustomization that tolerates immutable resource updates, such as `force: true` on Jobs whose Pod templates include lock substitutions.
- Validation uses only digest-identified images, and pin state is declared on the cluster in the lock annotation.
