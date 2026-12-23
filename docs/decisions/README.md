# Architectural Decision Records (ADRs)

An Architectural Decision (AD) is a justified software design choice that addresses a functional or non-functional requirement that is architecturally significant. An Architectural Decision Record (ADR) captures a single AD and its rationale.

## The register model

This directory is a decision register, not a time-boxed log. Each record states the ruling as it stands; git history carries the chronology, authorship, and every prior form. Records therefore have no status, no dates, no deciders, and no amendment trail; a record exists exactly as long as its decision stands.

- **A decision that changes is rewritten in place** through a PR, with the old choice moved to a one-line `Rejected:` entry when the contrast still teaches something.
- **A decision that stops standing alone is folded** into the record that owns its subject, and the corpus is renumbered to stay contiguous, with references updated across the repository.
- **A record must earn its file.** The test is operational: without it, would a competent contributor plausibly re-propose the rejected alternative or walk into the trap it documents? If not, the content belongs in a design doc or in the code.

## How to add an ADR

1. Copy `adr-template.md` to `NNN-title-with-dashes.md`, where NNN is the next number in sequence. Check open PRs so you do not collide on a number.
2. Shape: `# ADR-NNN: Title`, `## Context`, `## Decision` with inline `Rejected:` one-liners, `## Consequences`. No frontmatter.
3. For each rejected option, write one line preserving its real advantage. The decision is what was chosen; alternatives get enough space to show the trade-off, no more.
4. Prose follows [docs/STYLE.md](../STYLE.md): impersonal active voice, claims backed by a named artifact or exact number, no moment-in-time status.

## ADR style

- **No `## Validation` sections.** Phase-by-phase acceptance logs belong in the PR description.
- **No incident narrative in Context.** State the structural problem the decision addresses; triggering incidents and specific clusters age poorly.
- **One-line option rejections.** Write "Rejected: <one clause>" rather than paragraphs re-litigating prior attempts.
- **Consequences mix good and bad unsorted**, and the honest limitation is worth leading with.

## When to create an ADR

Create an ADR for a decision that could plausibly have gone a different way and where the alternative would be defensible:

- Architecture patterns (deployment strategies, dependency ordering, GitOps boundaries).
- Technology choices (middleware selection, operators, provisioning tools).
- Design patterns (namespace model, credential handling, ingress strategy).
- Security posture (identity model, certificate distribution, admission policy).

## ADR Index

Each row states the ruling so the index can answer "what was decided" on its own; open the ADR for the drivers, rejected options, and consequences.

| ADR | Title | Decision |
|-----|-------|----------|
| [001](001-azure-paas-for-data.md) | Azure PaaS for OSDU Data Services | Every data service with a managed equivalent runs as Azure PaaS; the stack is Azure-only by design. |
| [002](002-aks-automatic.md) | AKS Automatic as Compute Substrate | The cluster is AKS Automatic with a Kubernetes 1.36 floor; Karpenter, managed Istio, and Deployment Safeguards come from the platform. |
| [003](003-in-cluster-middleware-scope.md) | In-Cluster Middleware Scope | Exactly three stateful systems run in-cluster: Elasticsearch (ECK), Redis (Bitnami chart), and PostgreSQL for Airflow (CNPG). |
| [004](004-local-helm-chart-safeguards.md) | Local Helm Chart for Safeguards Compliance | One local chart (`osdu-spi-service`) bakes Safeguards compliance into its templates; HelmReleases supply only image, env, and resource overrides. |
| [005](005-workload-identity.md) | Workload Identity for Azure PaaS Access | A UAMI federated with `workload-identity-sa` carries OSDU service PaaS access; `dns` ingress mode adds a separate UAMI for ExternalDNS. No stored credentials. |
| [006](006-three-namespace-model.md) | Three-Namespace Model | Workloads split across `foundation` (operators), `platform` (middleware), and `osdu` (services). |
| [007](007-layered-kustomization-ordering.md) | Layered Flux Kustomization Ordering | The stack reconciles as ordered layers (0a through 6) wired by explicit `dependsOn`; same-layer Kustomizations run in parallel. |
| [008](008-bicep-for-azure-provisioning.md) | Bicep for Azure Provisioning | Azure resources are declared in hand-written Bicep at pinned API versions; the CLI owns the lifecycle seams: resource group, Key Vault soft-delete recovery, kubeconfig, CNI chaining, deployer cluster-admin grant, K8s bootstrap, runtime secrets. |
| [009](009-flux-cd-for-gitops.md) | Flux CD + AKS GitOps Extension | The AKS native Flux extension reconciles all in-cluster state from one `fluxConfigurations` with two top-level Kustomizations (stack, ingress). |
| [010](010-keyvault-secret-management.md) | Key Vault + ConfigMap Secret Model | Secrets split by class: Entra tokens for PaaS access, Key Vault for stored values, CLI-generated Kubernetes Secrets for in-cluster middleware. |
| [011](011-trust-manager-ca-distribution.md) | Cross-Namespace CA Distribution via trust-manager | trust-manager Bundles mirror the Redis and Elasticsearch CAs into `osdu`; a DestinationRule disables Istio mTLS toward Redis. |
| [012](012-ingress-profiles.md) | Three Ingress Profiles (azure, dns, ip) | Ingress is one of three self-contained Flux trees selected by `--ingress-mode`; `azure` (Azure-assigned hostname) is the default. |
| [013](013-schema-load-flux-job.md) | Schema Load via a Flux-Managed Job | A Flux-managed Job runs the loader built beside the schema service's canonical image, at the same commit, under `workload-identity-sa` against the in-cluster schema service. |
| [014](014-suspend-gitops-after-deploy.md) | Suspend GitOps Reconciliation After Deploy | `spi up` ends by suspending the Flux GitRepository; the environment stays pinned to its deploy commit until `spi reconcile`. |
| [015](015-partition-entitlements-bootstrap.md) | Partition, Entitlements, and Legal Bootstrap via a Flux Helm Chart | A Flux Helm chart renders per-partition one-shot Jobs that create the partition record, provision entitlements root groups and the primary partition's system groups, and seed the default legal tag. |
| [016](016-istio-jwt-projection.md) | Istio JWT Projection for Azure-Provider OSDU Services | RequestAuthentication plus a Lua EnvoyFilter validate AAD JWTs and project the `x-app-id` and `x-user-id` headers the Azure provider expects. |
| [017](017-osdu-image-lock.md) | Per-Deploy Image Lock via ConfigMap + Flux Substitution | Images resolve from GHCR into the `osdu-image-lock` ConfigMap and Flux substitutes them, by digest when one is recorded; pins overlay the lock, refreshes preserve them, and only `--refresh-images` moves an existing lock. |
| [018](018-karpenter-nodepool-authoring.md) | Karpenter NodePool Authoring as Workload Manifests | NodePools and AKSNodeClasses are Flux-managed manifests: tainted `platform` and `osdu` pools selected by the stack-owned `spi-pool` label. `platform` is fixed-shape, on-demand, `WhenEmpty`; `osdu` is a size range, spot with on-demand fallback, consolidated when underutilized; stateful members carry required hostname anti-affinity. |
| [019](019-osdu-flux-gitops-namespace.md) | SPI-Owned GitOps Objects in a Dedicated osdu-flux Namespace | The CLI creates `osdu-flux` at bootstrap and seeds all SPI-owned GitOps ConfigMaps and Secrets there. |
| [020](020-optional-application-insights.md) | Opt-In Application Insights Provisioning | Application Insights and Log Analytics deploy only when `enableApplicationInsights` is set; the default is off. |
| [021](021-middleware-only-minimal-profile.md) | Middleware-Only `minimal` Profile, Replacing the Unbacked `full` | Profile values are `bare`, `minimal`, and `core`; the unbacked `full` value is removed. |
| [022](022-tls-certificates-in-platform.md) | TLS Certificates in platform | Certificates issue into `platform` beside the Gateway, where cert-manager can write status; nothing the stack owns lives in a managed namespace. |
| [023](023-entra-only-data-plane.md) | Entra-Only Data Plane: Disable Local Auth on Cosmos and Service Bus | `disableLocalAuth: true` on every Cosmos account and Service Bus namespace; Workload Identity is the only data-plane path. |
| [024](024-windows-batch-shim-launcher.md) | Windows Batch Shim Launcher via an Escaped cmd.exe Command Line | Batch shims launch through one escaped `cmd.exe` command line at the single `spi.shell.run_process` chokepoint. |
| [025](025-single-flux-inventory-owner.md) | One Flux Inventory Owner per Kubernetes Object | Every object has exactly one Flux owner; all ingress modes render the Gateway under the same `spi-gateway-tls` name. |
| [026](026-automated-gateway-deployment.md) | Automated Gateway Deployment in platform | The Gateway lives in `platform` and managed Istio deploys its workload and LoadBalancer Service from it; the Azure DNS label rides on the Gateway's infrastructure annotations, and the add-on's own ingress gateway is disabled. |
| [027](027-subscription-resolved-availability-zones.md) | Subscription-Resolved System Pool Availability Zones | The CLI resolves the system pool's usable zones from the subscription's SKU catalogue before deploying; a restricted or missing zone is a preflight CLI error, not an ARM failure. |
| [028](028-version-pinned-shared-environment.md) | Version-Pinned Shared Backing Environment | The shared environment for fork CI deploys a release tag, never a branch; its declaration is one reviewed file (`ops/environments/shared.yaml`), and a release opens the bump PR automatically. |
| [029](029-environment-lifecycle-and-reset-boundary.md) | Environment Lifecycle Verbs and the Reset Boundary | Refresh changes runtime state, upgrade is `spi up` re-run at the new tag, and only the weekly full reset clears both cluster and PaaS state; lifecycle workflows own the fail-closed `maintenance` flag. |
| [030](030-machine-readable-status-contract.md) | Machine-Readable Status and the Deploy Record | `spi status --json` emits a versioned envelope whose exit code gates on `deployable`, with `ready` for convergence as a field; the running version is read from what Flux applied plus a release-stamped ConfigMap, and `spi up` records its own run in RG tags and a `spi-deploy-record` ConfigMap. |
| [031](031-fork-image-deploys-as-ephemeral-pins.md) | Fork-Built Images Deploy as Ephemeral Lock Pins | A fork deploy is a GHCR digest pin on the image lock, marked ephemeral and owned by its workflow run; restore and the weekday sweep act only on pins proven theirs or stale. |
| [032](032-environment-deploy-identity.md) | Environment Deploy Identity and Namespace RBAC | `spi up` provisions one deploy identity per environment; `spi onboard` trusts a repository by adding a federated credential for its protected deploy environment; three Roles bind the identity through the cluster config, reads split from a `resourceNames`-scoped lock write, with no create beyond port-forward, no delete, and no secrets verbs. |
| [033](033-explicit-canonical-image-source-policy.md) | Explicit Canonical Image Source Policy | Every service follows its `Azure/osdu-spi-<service>` repository's `main` image unless a retained RG tag records a trusted mirror; credentials record trust, tags record source, and reviewed declarations own both on declared environments. |
| [034](034-deploy-identity-survives-down.md) | Managed Identities Survive `spi down` | `spi down` keeps managed identities, the group, its tags, and external grants; `--purge` confirms external-grant cleanup before deleting the group and identities. |
| [035](035-deployer-permission-model.md) | Deployer Permission Model and Preflight Check | The deployer holds Contributor plus Role Based Access Control Administrator conditioned to the stack's thirteen roles at subscription scope; `spi check`, `spi up`, and `spi down --purge` read ARM permissions and stop before the first change when one is missing. |
| [036](036-spi-test-runs-the-deployed-commit.md) | `spi test` Runs the Deployed Commit's Own Suites | `spi test` runs a service's suite from the acceptance image paired with the deployed commit, by the digest canonical resolution recorded, bound by that commit's own descriptor and resolver fetched from the trusted fork, or natively from a checkout with `--source`; the resolver sees only an allowlisted environment. |
| [037](037-spi-test-reports-what-a-suite-proves.md) | `spi test` Reports What a Suite Proves | `spi test --report` writes one self-contained page per run to the temporary directory from the Surefire reports and the suite's sources, marking passing tests whose body holds no statement; `--review` has a read-only reviewer CLI record what each test calls and checks, from which code grades the service's published contract and lists the tests that repeat an acceptance test. Neither takes part in a verdict. |
| [038](038-local-builds-pin-from-the-environment-registry.md) | Local Builds Pin from the Environment Registry | `spi build --source` builds a checkout into the environment's own registry through an ACR task, and `spi service pin --source` pins that digest as an operator pin with origin `local`; the kubelet identity's AcrPull comes from `rbac.bicep`, and a local pin never displaces a workflow run's borrow. |
| [039](039-people-join-entitlements-through-the-cli.md) | People Join Entitlements Through the CLI | `spi users add --me` stores the id the identity filter projects for the person's own token, sets one of four role presets as the deploy identity through the entitlements API, and verifies with that person's token; an id typed for someone else is stored unverified, and membership does not survive a reset. |
| [040](040-named-loads.md) | Named Loads Run Through the CLI and Publish Their State | A registry delivered with the stack version names each load; `spi load` reports the Flux-owned schema Job and creates one reference-data Job per partition from a commit-pinned archive, refused until every kind it uses is registered; the Jobs are the state `spi info --json` publishes as `loads`, and a load never changes `ready` or `deployable`. |
| [043](043-sizing-through-one-substituted-configmap.md) | Sizing Through One Substituted ConfigMap | Every sized value in the service and middleware manifests is a `${KEY:=default}` placeholder that Flux fills from the optional `spi-sizing` ConfigMap in `osdu-flux`; `src/spi/sizing.py` names the keys and defaults, and an environment that sets nothing renders the defaults. |
| [044](044-core-profile-dags.md) | Core Profile DAGs | Core overlays Airflow with LocalExecutor, verified DAG families and locked libraries; a non-gating Job registers system workflows, and caller impersonation preserves ingestion provenance. Minimal remains unchanged. |
| [045](045-role-identities-for-test-roles.md) | Role Identities for Test Roles the Three Callers Cannot Play | A test role deploy, member, and no-access cannot play gets a managed identity per service role, seeded by the members Job at deploy or upgrade, published under `test_roles` in `spi info --json`, minted with `spi token --role`, and trusted only by its own service's fork. |
