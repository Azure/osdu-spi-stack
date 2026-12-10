# ADR-014: Suspend GitOps Reconciliation After Deploy

## Context

The SPI Stack is a dev/test target where engineers run `spi up` against short-lived clusters to verify a specific commit or reproduce an issue. By default, Flux (ADR-009) polls the tracked branch and reconciles every new commit automatically.

In production GitOps that continuous pull is the central feature. In dev/test, a merge to `main` rolls out across connected environments within a minute, and shared-ConfigMap edits trigger Helm upgrades across 10+ slow-starting services. The environment drifts to latest rather than staying on the commit under test. `spi reconcile --suspend` and `--resume` exist, but nothing in the default deploy path invokes them, leaving the safe default separate from the actual default.

## Decision

`spi up` ends by suspending the Flux `GitRepository` source (`osdu-spi-stack-system` in `osdu-flux`, ADR-019). The CLI waits up to `120s` for the source to reach `Ready=True`, then patches `spec.suspend: true`. The wait is non-fatal: on timeout, the CLI warns and suspends anyway.

The environment stays pinned to the commit deployed by `spi up`, and subsequent updates are explicit:

- `spi reconcile`: one-shot pull; fetch latest, reconcile once, and remain suspended.
- `spi reconcile --resume`: re-enable continuous reconciliation.
- `spi reconcile --suspend`: re-pin after a `--resume`.

### Behavior during an active deploy

Suspending the source does not interrupt a deploy already in progress. `spec.suspend` stops `source-controller` from fetching new revisions while leaving the cached artifact intact, so downstream Kustomizations and HelmReleases continue reconciling the full layer chain from that artifact.

`spi up` exits once the source is pinned while the deployment converges to `Ready`. `spi status` displays a `SUSPENDED` banner, and the completion message states that updates require `spi reconcile`.

### Rejected alternatives

- **Rejected: keep Flux's default continuous reconciliation.** Keeps clusters continuously current with `main`, but merges shift live dev clusters mid-investigation.
- **Rejected: add an `spi up` flag to skip suspending.** Saves one command for continuous workflows, but running `spi up` followed by `spi reconcile --resume` covers the same workflow without a second configuration surface.

## Consequences

- Environments remain stable by default; a push to `main` reaches only clusters whose operator runs `spi reconcile`.
- Updates are explicit and reviewable, so the operator knows when the environment changed and why.
- Re-running `spi up` on a suspended environment is safe: the re-applied `GitRepository` template omits `spec.suspend`, so Flux fetches latest, reconciles, and the CLI suspends the source again at the end.
- Freshness costs a manual step; a continuously reconciling workflow must run `spi reconcile --resume` after each `spi up`.
