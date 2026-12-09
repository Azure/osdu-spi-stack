# ADR-032: Environment Deploy Identity and Namespace RBAC

## Context

A fork's deploy and test jobs (ADR-031) authenticate to Azure with GitHub OIDC and need four capabilities: fetch a kubeconfig, write the image lock and trigger reconciles, read workload state for verification, and read acceptance-test secrets. GitHub mints the generic `pull_request` federated subject for any pull-request job, including untrusted fork PRs, so it cannot anchor a privileged credential; the trustable unit on GitHub is a protected environment. Enforcement is credential-side rather than network-side: the API server is reachable from any runner, so an untrusted job must lack the ability to authenticate.

The same stack deploys as a shared automated environment, a developer's personal stack, and a customer's own environment. Object ids and fork sources vary per environment, so no environment-specific values can live in released manifests or CLI code.

## Decision

Every environment owns one deploy identity provisioned by `spi up`. A repository gains access when a federated credential naming its protected deployment environment is added to that identity. Cluster authorization consists of three namespace-scoped Roles bound to the identity through cluster configuration.

### Deploy, negative-path, and cluster-issued identities

- **Deploy identity on every stack.** `infra/modules/identity.bicep` creates UAMI `spi-stack-<env>-deployer` in the environment resource group alongside the workload identity, with Azure Kubernetes Service Cluster User Role on the cluster and Key Vault Secrets User on the environment vault (`infra/modules/rbac.bicep`). Its only standing federated credential is the cluster's (for `spi token` below); no repository can act as it until activated. `spi info --json` publishes its client id alongside the tenant, subscription, resource group, and cluster: the five values a fork holds.
- **Negative-path caller identities.** `spi up` creates two additional UAMIs to test the non-admin 403 path and the unknown-caller 401 path declared by OSDU acceptance suites:
  - `spi-stack-<env>-member`: seeded by the `entitlements-members` Job into `users`, every `service.<name>.user` group, and `service.storage.admin` (and nothing else). This caller passes service role checks without holding data-manager rights, so record ACLs govern its 403s. `service.storage.admin` is the role storage's suite declares for that member; it opens storage's admin endpoints, where purge still requires record ownership and by-kind listing returns record ids without an ACL check. Because `users` sits in `data.default.viewers` and `data.default.owners` after Azure tenant bootstrap, the member reads and writes records ACL'd to those groups.
  - `spi-stack-<env>-noaccess`: holds no Azure role and no entitlements group, drawing 401 as an unknown caller.
  - **Federation and discovery.** `spi onboard` federates both on the same `fork-<service>` credential and subject as the deployer and revokes all three together. When GitHub exposes no repository (such as a private fork a workflow token cannot read), declared reconciliation copies a well-formed standing deployer credential's subject onto both negative-path identities and the service's own role identities (ADR-045). A new deployer credential still requires readable rules. `spi info --json` publishes these as `deploy_identity.member_client_id` and `deploy_identity.no_access_client_id`, so forks read them per run instead of holding more repository values.
- **Cluster OIDC issuer for local and in-cluster minting.**
  - `infra/modules/identity.bicep` federates the deployer to `system:serviceaccount:spi-test:spi-deployer`, the member identity to `system:serviceaccount:spi-test:spi-member`, and the no-access identity to `system:serviceaccount:spi-test:spi-no-access` on the AKS OIDC issuer. `spi up` applies those three ServiceAccounts, annotated for workload identity, in the `spi-test` namespace created outside the mesh.
  - A developer's own `az account get-access-token` passes the mesh but holds no entitlements groups until `spi users` adds them (ADR-039), so suites need a seeded caller.
  - `spi token` requests a ten-minute projected token for the ServiceAccount and exchanges it at the Entra v1 endpoint for a bearer whose `appid` is the deploy identity (the same principal fork CI holds via GitHub federation). `--member` and `--no-access` mint the two negative-path bearers.
  - Minting authority is Kubernetes RBAC for token creation on those ServiceAccounts, which the fork Roles deny, keeping CI on the GitHub path. A Job on `spi-deployer` mints in-cluster through the webhook with no CLI step. `spi onboard --list` shows this credential as the cluster issuer and never projects it as a trusted repository.

### Repository activation, canonical subjects, and roster limits

- **Per-repository activation.** `spi onboard <service> --repo <org>/<fork>` adds one federated credential for the subject GitHub signs for the repository's `spi-stack` environment (`src/spi/onboard.py`). The credential list on the identity is the roster of trusted repositories; deleting one credential revokes one repository.
  - The `spi-stack` environment exists and admits every branch before activation. Deploy and test jobs run there on pushes to `main` and `fork_integration`, and on the fork's own pull requests.
  - Write access is the boundary: a pull request from another repository runs without an OIDC token and cannot mint the deploy identity regardless of branch policy. A branch list only excludes same-repo pull requests, so `spi onboard` treats one as drift.
  - Maintainers wanting a human pause before a borrow add required reviewers to the environment, holding the job before its first credentialed step with no workflow change.
  - `fork_upstream` never enters because its builds are core-only without the Azure provider and produce no image to borrow. Trust does not choose a canonical image source; ADR-033 owns that policy and its promotion.
- **Canonical repository names and OIDC subjects.** GitHub resolves `<org>/<fork>` case-insensitively but mints the OIDC subject using stored casing, and Entra matches federated subjects exactly:
  - Onboarding resolves `--repo` through the GitHub API and writes the returned `full_name` into resource group tags, the lock's roster and `source_repo` fields, and the credential subject where its form carries a name; those fields compare exactly. A declaration entry matches its repository case-insensitively and reports casing-only differences as drift rather than as a different repository.
  - The subject matches what GitHub reports it will sign (`sub_claim_prefix` from the OIDC customization endpoint), which by default carries owner and repository ids (`repo:<owner>@<id>/<name>@<id>`). Onboard reads it instead of composing the classic form, and treats any other form as drift to rewrite.
  - A custom template is rendered from its claim keys in template order when they are `repository_id` and `context`, optionally with `repository_owner_id`. The `Azure` organization signs `repository_owner_id:<id>:repository_id:<id>:environment:spi-stack`, which `sub_claim_prefix` does not describe. Any other template is refused.
  - Because an id-only subject carries no name, the roster resolves it via GitHub's `repositories/<id>` endpoint and drops any repository whose owner id no longer matches. When GitHub is unreadable (`spi up` without `gh`), the name the lock last projected stands and `--list` reports it as unverified. A rebuilt cluster has no prior projection, so `spi up` names each unresolved id credential and projects the rest; lifecycle workflows pass `GH_TOKEN` so that case does not arise for them. A repository deleted and recreated under the same name gets a new id and must be onboarded again.
- **Unique repository keying and Azure's 20-credential cap.** Azure enforces unique issuer-plus-subject pairs per identity and allows twenty federated credentials per UAMI. Because the cluster credential holds one slot, each repository backs one service and an environment trusts at most nineteen repositories. `repo` is unique across the roster and declaration. Planning counts every credential on the identity and refuses a second service naming an already-trusted repository, or an entry past the cap, before any phase writes. Growing past the cap requires a new decision because a second identity needs its own `RoleBindings`, not a retry.
- **Serial credential writes.** Onboarding and lifecycle reconciliation await each credential create, update, or delete before starting the next. Bicep loops use `@batchSize(1)` (matching `infra/modules/identity.bicep`), and CLI reconciliation uses an ordered loop because the Managed Identity RP rejects concurrent writes on one UAMI. Conflicts from competing invocations trigger bounded backoff and a roster re-read instead of parallel retries or an unbounded reconciliation loop.

### Declared intent and onboarding workflow

- **Declared intent wins.** Declared environments record `service`, `repo`, and `canonicalSource` per entry in `forks:`:
  - The first declared provision takes `spi up --declaration <owner>/<repo>:<path>`, loads the reviewed file on `main` before image resolution, and stores that locator in the resource group tag `spi-environment-declaration`. The declaration supplies provisioning fields as well as fork intent, and conflicting explicit flags are refused.
  - Later `spi up` runs read the retained locator when the flag is omitted; an explicitly supplied locator must match it.
  - `spi onboard` reads the declaration and refuses any addition, removal, repository change, or source choice that disagrees with it; the declaration changes through a reviewed PR first.
  - Lifecycle runs reconcile credentials and source policy from declared intent rather than a stale retained roster. An unreadable declaration blocks mutation and never converts a declared environment into an undeclared one.
- **Plan-by-default onboarding.** `spi onboard` prints the `az`, `spi`, and `gh` commands it would run, grouped by system, and changes nothing until `--write`:
  - Onboarding requires the `core` profile read from the `environment` block in `spi info --json`. `minimal` and `bare` deploy no OSDU services (ADR-021), so trust granted there has no deploy target; refusal occurs before phase 1 writes, and a declaration pairing `forks:` with another profile is invalid.
  - Phases run in order: establish repository protection, enable trust, then apply source policy and cluster projections. `--skip-repo` omits GitHub writes without skipping the read-only protection precondition; missing or unreadable rules block activation.
  - `--org` sets the five values at organization level once. Re-running compares values and rules, marking rows as correct, drifted, missing, or unverified.
  - An interrupted apply exits nonzero, names completed and pending phases, and resumes from observed state; a failed prerequisite never advances source promotion. Command mechanics live in `docs/design/fork-deployment.md`.

### Namespace RBAC and target guard

Three Roles in the platform manifests separate reads from writes. Their `RoleBindings` name the deploy identity's principal id as a `User` subject, substituted from `spi-cluster-config` the same way the Istio revision is. Managed-identity tokens carry no group claims, so a `Group` binding never matches.

| Role | Namespace | Verbs and resources | Purpose |
|---|---|---|---|
| `spi-fork-deployer` | `osdu-flux` | `configmaps` get/list; `configmaps` patch restricted by `resourceNames` to `osdu-image-lock`; `kustomizations` get/list/watch (no patch); `gitrepositories` get; `helmreleases` get/list | Lock writes without touching `spi-deploy-record`, `maintenance`, or other GitOps inputs; converge wait (the lock's watch label drives reconcile, ADR-031); guard fingerprint check |
| `spi-fork-verifier` | `osdu` | `deployments` get/list/watch; `pods` get/list; `pods/log` get; `events` list; `configmaps` get/list; `jobs` get | Rollout verification and `legal-init` Job observation for `spi info --json` |
| `spi-fork-forwarder` | `platform` | `pods` get; `pods/portforward` create restricted by `resourceNames` to targets `spi info --json` publishes under `forwards` (such as `elasticsearch-es-default-0`) | Suites asserting against Elasticsearch directly |

No `create` exists beyond that port-forward, no `delete` on any resource, and no Kubernetes `secrets` verb in any namespace: acceptance secrets come from Key Vault.

Fork jobs pass the target guard rather than bypassing it: they acquire kubeconfig through the CLI, yielding a context the guard's fingerprint check accepts, and `SPI_SKIP_GUARD` stays out of CI.

### Rejected alternatives

- **Rejected: one managed identity per fork in a separate persistent resource group.** Gives distinct principal names in the cluster audit log, but keeps the same lock-object blast radius. It also adds ten identities and fifty repository values for a customer with ten forks, plus a second resource group whose only purpose was surviving `spi down` (now ADR-034).
- **Rejected: the generic `pull_request` federated subject.** Avoids per-fork environment setup, but GitHub mints that subject for untrusted fork PRs too, handing them a path to the credential.
- **Rejected: RoleBinding subjects written into stack manifests by PR.** Provides one reviewed line per fork, but the principal id is per environment, so the released manifest would ship the shared environment's id into every personal and customer stack.
- **Rejected: bind an Entra group instead of explicit subjects.** Allows onboarding without a cluster-state change, but managed-identity app-only tokens carry no group claims, so the binding never authorizes anyone.
- **Rejected: `SPI_SKIP_GUARD=1` in CI with an arbitrary kube context.** Removes one CLI step from the job, but discards the fingerprint check that stops a mis-targeted kubeconfig from writing another cluster's lock.
- **Rejected: store acceptance credentials as Kubernetes Secrets.** Saves the Key Vault round-trip, but grants fork CI a `secrets` verb the Roles otherwise never carry.

## Consequences

- The enforced boundary is the lock object, not a service's keys within it: any trusted repository can rewrite a sibling service's lock entry, and CLI validation is convention rather than authorization. That is accepted for a single-trust-level environment, with pin provenance and template trust gating as compensating controls. Separate trust levels require separate writable lock objects with scoped authorization, mediated writes, or separate environments. Adding another identity with the same lock permission adds attribution, not isolation.
- Every fork appears as one principal in the cluster audit log. The pin annotation records claimed repository provenance rather than independently authenticated attribution; a trusted writer can modify both the pin and the roster projection in the lock.
- Because the five values are identical across an organization's forks, a customer sets them once at organization level; a personal stack's operator runs one command per fork against their own environment.
- The permission list is a contract with the CLI's implementation: any new `kubectl` call in the pin, verify, or info paths fails in CI until the Role grows with it.
- A repository can be trusted manually using the printed commands by someone who never installs the CLI on the GitHub side.
