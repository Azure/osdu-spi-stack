# ADR-028: Version-Pinned Shared Backing Environment

## Context

The stack serves as the deploy and test target for the `Azure/osdu-spi-*` service forks: their CI deploys freshly built images into a standing environment (ADR-031) and runs acceptance tests against it. A target tracking a branch changes with every merge. A platform break on a rolling ref blocks the merge gate of eight fork repositories at once and blurs which change caused it.

Without tag support, the Flux configuration (`infra/flux.bicep`) can reference only a branch, and no surface records which revision an environment runs.

## Decision

The shared backing environment deploys a release tag, never a branch, and its full declaration lives in one reviewed file (`ops/environments/shared.yaml`).

### Three version axes

An environment's version spans three independent axes; this decision pins only the first:

| Axis | Scope | How it advances | Recorded in |
|---|---|---|---|
| Stack definition | Manifests, charts, CLI | Reviewed `stackVersion` bump PR | `ops/environments/shared.yaml` |
| Canonical service images | Per-service GHCR images | Refresh under each service's source policy (ADR-017, ADR-033) | Image lock and deploy record (ADR-030) |
| Ephemeral test pins | Fork CI test deployments | Transient by contract (ADR-031) | Image lock and deploy record (ADR-030) |

### Tag pinning across Flux, Bicep, and the CLI

- **Flux tag parameter.** `infra/flux.bicep` adds a `repoTag` parameter. `repositoryRef` selects `{ tag: repoTag }` when `repoTag` is non-empty and `{ branch: repoBranch }` otherwise. `spi up --tag vX.Y.Z` supplies it and is mutually exclusive with a non-default `--branch`. Dev and smoke environments keep branch tracking.
- **Pinned execution path.** The tag pins provisioning code, not only the Flux source. Lifecycle workflows read the declaration from `main`, then install and run the `stackVersion` release wheel. Because `infra` is force-included in the wheel at build time, the CLI, Bicep templates, and Flux `repositoryRef` all match the same release. Without this, an upgrade would run `main`'s provisioning code while Flux reports the tag.
- **No source-checkout substitution.** A source checkout cannot replace the release wheel: it runs as `0.0.0+source` and would record that placeholder in the deploy record's CLI-version field (ADR-030).
- **Release certification.** A `vX.Y.Z` tag from release-please snapshots the full tree (`software/` included), leaving the release process unchanged. The shared environment itself certifies each release: merging the bump upgrades it, probes pass, and until they do the fail-closed `maintenance` flag (ADR-029) holds fork deploys while an operator rolls the pin back. Elasticsearch cannot be downgraded, so a rollback to a release with an older Elasticsearch needs a reset (ADR-029). The nightly smoke proves the provision path, not the tag.
- **Immutable tag protection.** A repository ruleset forbids updating or deleting `v*` tags so each tag names one commit for its lifetime. The deploy record keeps the resolved commit for audit.

### Environment declaration and bump automation

- **Single reviewed declaration.** `ops/environments/shared.yaml` declares the environment: name, `stackVersion`, profile, location, ingress mode, the five-character name suffix, the `forks:` trust roster, and each entry's `canonicalSource` policy (ADR-032, ADR-033). It advances only through a reviewed PR to `main`; merging a `stackVersion` bump triggers the upgrade workflow (ADR-029). Lifecycle workflows read every provisioning argument from this file and duplicate none on a workflow command line. The retained RG declaration locator identifies this owner, so an imperative onboard cannot override reviewed intent.
- **Stable name suffix.** The declaration carries the five-character suffix as the reviewed record of the environment's identity. A first provision and a rebuild after `spi down --purge` derive resource names, hostname, and Key Vault name from it. An ordinary reset reads it from the resource group's `spi-name-suffix` tag, which survives with the group (ADR-034), keeping resource names and Key Vault soft-delete recovery (ADR-029) stable across rebuilds without operator input.
- **Automated bump PRs.** Publishing a release opens the bump PR automatically via a job in `.github/workflows/release.yml` using the release App token so the PR triggers checks. Merging stays with a human.

### Rejected alternatives

- **Rejected: track `main` continuously.** Gives production-correct freshness (the contrast behind ADR-014), but one bad merge stops eight fork merge gates at once.
- **Rejected: pin to a commit SHA.** Byte-for-byte as reproducible as a tag, but unreadable in an RG tag and unnamed in the CHANGELOG.
- **Rejected: hold the declaration in a separate environment repository.** Cleanly separates tool from environment, at the cost of a second repo holding one file while lifecycle workflows live here anyway.

## Consequences

- Freshness costs a full cycle: a stack fix needed by fork CI reaches the shared environment only through a tagged release plus a merged bump PR. No shorter hotfix path exists by design. Service images are not held back by it because they move on their own axes.
- Which stack definition the environment runs is a `git log` of one file (`ops/environments/shared.yaml`); image axes come from the lock and the deploy record. Incident causality for platform changes starts there instead of in Flux status archaeology.
- `infra/flux.bicep` carries two ref shapes, and the CLI must reject the ambiguous combination of `--tag` with an explicit `--branch`.
- Tag protection is load-bearing: without the ruleset, a moved `v*` tag would name different commits at different times, leaving the recorded resolved commit as the only evidence.
- Bump automation depends on the release App token; if it breaks, the fallback is an ordinary hand-opened PR, not a stale environment.
