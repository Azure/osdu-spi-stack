# ADR-021: Middleware-Only `minimal` Profile, Replacing the Unbacked `full`

## Context

The `Profile` enum offered `core` and `full`, while only `software/stacks/osdu/profiles/core/` existed on disk. Running `--profile full` provisioned the full Azure estate and then pointed the Flux `stack` Kustomization at a nonexistent path, turning an up-front validation error into a ~45-minute deploy ending in a reconcile failure.

Separately, no profile deployed only the middleware substrate. Iterating on an HTTPRoute or trust-manager CA distribution meant waiting on ten OSDU services that contributed nothing to that work.

## Decision

Add `minimal` and drop `full`, defining `Profile` as `bare | minimal | core`:

| Profile | Stack layers | Ingress tree | Scope |
|---|---|---|---|
| `bare` | Release stamp only (ADR-030) | Empty ingress tree | Infrastructure plus activated GitOps |
| `minimal` | Layers `0a` through `4b` (excluding `0c`), stopping before `spi-osdu-services` | `ingress/<mode>/` | Middleware substrate without OSDU services |
| `core` | Includes `minimal` by reference plus OSDU service layers | `ingress/<mode>/` | Full OSDU stack |

`software/stacks/osdu/profiles/minimal/` declares layers 0a through 4b, apart from 0c, stopping at the boundary where `spi-osdu-services` starts. `core` includes that tree by reference and declares the layers it adds. Its single middleware exception is `spi-airflow`: `core` patches that owner's path to an overlay with LocalExecutor, OSDU DAGs, and larger resources (ADR-044). Every remaining middleware definition is shared unchanged.

### Ingress routing and profile validation

The ingress trees previously declared a single `spi-osdu-routes` Kustomization with `dependsOn: spi-osdu-services`. Under `minimal`, that dependency never appears and Flux stalls the Kustomization on `DependencyNotReady` indefinitely. Two changes resolve this:

- **Split routes by scope.** `middleware/` (Kibana, Airflow, and their ReferenceGrants) and `osdu/` (the OSDU APIs) reconcile as separate Kustomizations, so each waits only on what it routes to. `spi-osdu-routes` waits only on the Gateway, not on `spi-osdu-services`; under `minimal`, the OSDU routes exist with no backend and return errors.
- **Share one ingress tree per mode and validate pairings.** `infra/flux.bicep` routes `bare` to the empty ingress tree and every other profile to `ingress/<mode>/`, so `minimal` and `core` share one tree per mode. `profile` and `ingressMode` carry `@allowed` constraints so unbacked values fail at template validation. `tests/test_profiles.py` asserts for each pairing that every referenced path exists and no `dependsOn` names an undeclared Kustomization.

### Returning to `bare`

Dropping back to `bare` removes the middleware workloads. Because Redis is a cache (ADR-003), its StatefulSets set `persistentVolumeClaimRetentionPolicy` to `Delete` on both `whenDeleted` and `whenScaled`. Rolling upgrades preserve data, while profile removal deletes the PVCs and their Azure disks instead of leaving billable unattached volumes.

Helm retains operator CRDs on uninstall, so `bare` promises no active workloads, not cluster-scoped CRD cleanup.

### Rejected alternatives

- **Rejected: build out `full` with a tree of additional services.** Backs the enum value with real manifests, but this repo has no additional services; every OSDU service already ships under `core`.
- **Rejected: leave `full` documented as unimplemented.** Avoids an enum removal, but keeps advertising a broken flag.
- **Rejected: keep a `-minimal` copy of each ingress tree without OSDU routes.** Hides unbacked OSDU routes under `minimal`, but forces every ingress edit to touch two files per mode only to hide routes that return errors.
- **Rejected: copy the middleware layers verbatim into each profile.** Decouples the two profile directories, but forces every middleware edit to touch two files and lets `core` drift from what `minimal` validated.

## Consequences

- Every accepted `--profile` value resolves to a tree that reconciles to `Ready`, and dangling-dependency bugs fail in unit tests instead of after a timed-out cloud deploy.
- Middleware work gets a deploy with no OSDU services, and `core` shares those layers except for its Airflow overlay.
- Under `minimal`, OSDU API paths remain routed and return errors because no service backs them.
- `ip` mode routes no middleware UIs; reaching them requires `kubectl port-forward`.
- Returning to `bare` deletes Redis volumes, while operator CRDs can remain behind with no running workload or storage cost.
