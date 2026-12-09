# ADR-026: Automated Gateway Deployment in platform

## Context

AKS managed Istio runs the Gateway API deployment controller. A `Gateway` of class `istio` in a stack-owned namespace gets its own workload and LoadBalancer Service (`<gateway>-istio`), rendered from the add-on's template. The `aks-managed-restrict-istio-gateway-deployments` admission policy holds that workload to the add-on's images, a baseline security context, and a ban on protected namespaces.

The add-on's own external ingress Service in `aks-istio-ingress` sits behind `aks-managed-protect-system-namespaces`, which denies writes from identities outside an AKS-maintained exemption list. Flux controllers are not on that list, and `azure-dns-label-name` is not among the annotations AKS supports on that Service.

Azure mode requires `azure-dns-label-name` on whichever LoadBalancer Service fronts the Gateway so the public IP gains its `<label>.<region>.cloudapp.azure.com` FQDN. Setting that label directly on the public IP resource is blocked by the node resource group deny assignment.

## Decision

Place the Gateway in `platform` with no `addresses`, and let Istio's automated deployment provision `spi-gateway-istio` from it (`software/components/gateway/`). Disable the add-on's external ingress gateway in `infra/aks.bicep`, so each cluster runs one ingress LoadBalancer and an existing cluster releases its DNS label from the add-on's public IP for the Gateway's public IP to claim.

Routes, ClusterIssuer solvers, and certificates all reference the Gateway in `platform`. No stack-owned object lives in a managed namespace.

### Ingress mode annotations

Azure mode carries the DNS label in `spec.infrastructure.annotations`, which the controller copies onto the generated Service (`software/overlays/gateway-tls-single-host/`). DNS and IP modes add nothing there.

### Upgrade handoff from `aks-istio-ingress`

A cluster deployed while the Gateway lived in `aks-istio-ingress` retains that object because admission denies Flux both delete and update:

- **Retired owner.** `spi-gateway-tls` retires into the ADR-025 handoff shape (an empty path, `prune: false`, `deletionPolicy: Orphan`). Listed objects, including the old Gateway, stay in place rather than getting pruned on spec changes or Kustomization deletion.
- **New owner.** `spi-ingress-gateway` renders the Gateway in `platform` with pruning intact.
- **Fresh clusters.** A fresh cluster carries the retired `spi-gateway-tls` name as an empty inventory.

### Rejected alternatives

- **Rejected: bind the Gateway to the add-on's external ingress Service by `Hostname` address and let Flux apply the DNS label there.** Reuses the public IP AKS already provisioned, but every write to that Service passes an AKS exemption list the stack does not control.
- **Rejected: set the DNS label on the public IP resource in the node resource group.** Avoids Kubernetes admission policies, but the deny assignment overrides the deployer's role assignments.
- **Rejected: annotate the Service imperatively from the CLI.** Bypasses Flux's service account, but admission still denies the write and impersonating an exempt identity is also blocked.

## Consequences

- Upgrading an existing cluster changes its public IP. Disabling the add-on gateway in Bicep removes its Service and public IP, and the FQDN resolves again once the Gateway's Service claims the label. Azure mode clients follow the FQDN; `ip` mode clients must re-read the address.
- Every write ingress needs lands in `platform`, where Flux, cert-manager, and the deployer hold ordinary RBAC. Ingress no longer depends on an AKS exemption list.
- The gateway workload runs under the add-on's template on stack nodes. Replicas, affinity, and Service fields are tunable only within the AKS allow list through a `spec.infrastructure.parametersRef` ConfigMap.
- On clusters predating the move, the legacy Gateway and the ReferenceGrant that served it stay until the cluster is recreated. The retired `spi-gateway-tls` handoff stays in every tree until the rollout that removes it.
