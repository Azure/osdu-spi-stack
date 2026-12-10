# ADR-034: Managed Identities Survive `spi down`

## Context

A trusted repository holds five values (ADR-032): `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `SPI_STACK_RESOURCE_GROUP`, and `SPI_STACK_CLUSTER`. Four survive a rebuild unchanged: the tenant and subscription are fixed, and the resource group and cluster names derive from the environment name so `spi up` recreates them.

`AZURE_CLIENT_ID` is the exception. Azure mints a new client id whenever a managed identity is created, and managed identities have no soft delete. Deleting and recreating the resource group strands every repository holding the old value, which is what the weekly reset (ADR-029) does.

## Decision

`spi down` deletes resources inside the environment resource group individually and leaves `Microsoft.ManagedIdentity/userAssignedIdentities`, the resource group, and its tags standing. `spi down --purge` removes external grants before deleting the whole group and its identities.

### Individual teardown (`spi down`)

- **Inventory and plan.** Teardown inventories the group before deletion and re-lists it after each pass. The deletion plan covers every resource type provisioned by the bundled Bicep, including optional resources. An unhandled non-identity resource blocks the plan rather than being ignored or deleted blindly, and an unreadable inventory fails rather than reading as an empty group.
- **Deletion order.** Resources with no in-group dependency (AKS, Cosmos, Service Bus, storage, ACR, Key Vault, and optional telemetry) are requested together and deleted concurrently, matching `az group delete`. The cluster and its managed nodes group must be gone before network teardown begins. Network teardown detaches subnet associations, deletes the NAT gateway, deletes its public IP, and deletes the VNet last. Key Vault soft delete is unaffected, and `spi up` recovers the vault.
- **Retries and completion.** Teardown waits up to a 45-minute deadline. Only transient or dependency failures retry with backoff. Authorization errors, resource locks, and unhandled resource types fail immediately with the affected IDs and reasons. Deadline expiry exits nonzero with the remaining inventory. Success requires a fresh inventory containing only managed identities and confirmation that the managed nodes group is gone; delete acceptance is not completion. Reset never provisions after a failed or timed-out delete.
- **External grants stay intact.** Ordinary `spi down` keeps out-of-group role assignments because the identities survive.

### Full removal (`spi down --purge`)

- **External grant discovery.** Purge inventories out-of-group Azure role assignments for the identities being deleted using their retained principal IDs and subscription-wide enumeration. Discovery does not depend on the cluster still existing, and it does not assume the selected ingress mode describes earlier grants (including grants at an earlier DNS zone).
- **Stack-owned grant cleanup.** The stack-owned ExternalDNS grant is `DNS Zone Contributor` at DNS-zone scope held by the environment's ExternalDNS identity, created by `infra/modules/external-dns-role.bicep`. Purge identifies a grant by that identity, role, and scope kind, deletes it by resource ID, and confirms its absence before requesting group deletion. The external DNS zone and its resource group are not deletion targets.
- **Safety stops.** Discovery failures, missing external-scope permissions, unrecognized external grants, or an unconfirmed removal stop purge with the affected IDs reported and leave the environment group and identities standing. Unrecognized grants require operator cleanup rather than a blanket deletion of role assignments on the external scope.
- **Group deletion deadline.** Purge waits for Azure to report the group gone within the same 45-minute deadline as teardown. An accepted delete that does not finish exits nonzero naming the group, because acceptance is not completion.

### Adoption and reset

- **Incremental adoption on `spi up`.** Running `spi up` against a group holding retained identities adopts them via an incremental ARM deployment and recreates role assignments on the new cluster and vault. Before image resolution, `spi up` loads source intent from the reviewed declaration, or from retained resource-group tags for an undeclared environment (ADR-033). Credentials and source projections reconcile during bootstrap rather than as a post-provision repair.
- **Retained tags.** `spi-name-suffix`, `spi-source-<service>`, and `spi-environment-declaration` survive with the group. A reset preserves names, source choices, and the declared-environment boundary without operator input (ADR-028, ADR-033).
- **Reset wait condition.** The reset sequence in `docs/design/environment-lifecycle.md` waits for confirmed identity-only inventory and managed nodes group deletion instead of waiting for the environment group to disappear.

### Rejected alternatives

- **Rejected: a separate persistent identity resource group.** Survives `az group delete` without a custom deletion graph, but adds a second environment group and separates retained identities from the suffix and source-policy tags. Keeping one group accepts ownership of dependency-aware teardown instead.
- **Rejected: re-stamp the new client id into every repository after a reset.** Keeps `down` simple, but pushes an environment value into N repositories on a schedule. It also requires write access to unowned repositories and cannot reach a customer environment's forks.

## Consequences

- A rebuild never rotates the deploy identity, so a reset touches no repository.
- `spi down` is slower and not atomic: a mid-run failure leaves a partial group. Both `spi up` and a repeated `spi down` are idempotent against that state.
- Provisioning a new resource type adds a teardown obligation. The Bicep inventory and deletion plan must stay aligned; a bounded failure leaves resources and possible charges visible rather than claiming cleanup.
- The workload identity survives too, making its client id stable across rebuilds even though no component requires that.
- Purge requires permission to discover grants in the deployment subscription and delete stack-owned assignments on external scopes. Resource-group delete permission alone is insufficient for DNS ingress; failure leaves the identity available for cleanup instead of orphaning the assignment.
- Removing the resource group requires explicit `--purge`.
