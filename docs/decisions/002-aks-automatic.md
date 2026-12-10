# ADR-002: AKS Automatic as Compute Substrate

## Context

Standard AKS requires operators to configure and maintain node pools, service mesh, admission policies, monitoring, CSI drivers, and autoscaling. AKS Automatic bundles these capabilities as managed features with Microsoft-owned defaults.

Because the SPI Stack is an Azure-only dev/test platform (ADR-001), trading low-level configuration control for Automatic's opinionated defaults is an acceptable trade.

## Decision

Deploy the cluster as AKS Automatic (`sku.name: Automatic`) and consume its managed features:

- **Karpenter.** Handles node auto-provisioning with no manual node pools. The stack's workload NodePool CRs (ADR-018) stay user-declared, and Karpenter honors them.
- **Managed Istio.** Runs the service mesh and ingress gateway, with Azure managing installation, upgrades, and CNI chaining.
- **Deployment Safeguards.** Enforces non-root, seccomp `RuntimeDefault`, capability drops, resource requests and limits, and probes through a non-bypassable `ValidatingAdmissionPolicy`. `safeguards-workload-mutating-webhook` also mutates workload specs on admission, raising any CPU request below `100m`, so non-compliance can surface as mutation rather than rejection. ADR-004 covers how the stack's workloads comply.
- **Key Vault CSI.** Installed as part of the SKU but unused; services read Key Vault via the SDK and Workload Identity.
- **Cilium CNI.** Runs in overlay mode.
- **Managed Prometheus and Container Insights.** Send cluster metrics and logs to Azure Monitor and Log Analytics.

### Kubernetes and Istio version floor

`infra/aks.bicep` pins `kubernetesVersion` to `1.36` and the Istio revision to `asm-1-30`.

- **Mutating webhook gate.** Below `1.36`, AKS Automatic blocks creation of any `MutatingWebhookConfiguration` at the authorization layer for every identity regardless of RBAC. Because cert-manager, CloudNativePG, and ECK require mutating webhooks, the operator model cannot reconcile there.
- **Scoped policy from `1.36`.** Starting in `1.36`, the blanket block narrows to a scoped `ValidatingAdmissionPolicy` covering `nodes`, `persistentvolumes`, `certificatesigningrequests`, and `tokenreviews`, which the stack's operator webhooks do not touch.
- **Pinned floor and lockstep mesh.** The `stable` upgrade channel holds clusters at N-1, so the floor is pinned explicitly rather than assumed. The managed Istio revision moves in lockstep with the Kubernetes minimum (`az aks mesh get-revisions`).

### Rejected alternatives

- **Rejected: standard AKS with self-managed Istio.** Grants full control over node pools and mesh tuning, but the installation and upgrade cost outweighs that marginal control for a dev/test stack.
- **Rejected: Kubernetes below `1.36` with webhook-dependent operators removed or replaced.** Expands availability to regions on older minors, but each in-cluster middleware system (ADR-003) rides an operator that ships a mutating webhook; replacing them costs more than requiring a recent minor.

## Consequences

- Safeguards apply cluster-wide and cannot be bypassed. Every Pod, including any from an upstream chart, must comply; ADR-004 is the authoring-time answer for OSDU services.
- Istio is Azure-managed, but CNI chaining still requires one post-deploy imperative call (`az aks mesh enable-istio-cni`) because the resource provider rejects `proxyRedirectionMechanism` at cluster creation (ADR-008).
- Workload Identity is first-class because the AKS OIDC issuer is enabled by default; ADR-005 depends on it.
- The Automatic SKU constrains knobs such as system-pool VM size and outbound network path; `infra/aks.bicep` sets the supported combinations.
- Deployments must track a recent Kubernetes minor; regions where `1.36` is unavailable cannot host the stack until it rolls out.
