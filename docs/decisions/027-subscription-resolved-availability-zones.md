# ADR-027: Subscription-Resolved System Pool Availability Zones

## Context

The AKS system pool is created with an explicit zone list, exposed as the `availabilityZones` parameter on `infra/aks.bicep` with a default of all three zones. Zone availability for a VM size is scoped to the subscription, not only the region. The same size in one region can be offered in three zones to one subscription and two to another, and that set shifts with Azure capacity. The right value is neither a property of the template nor stable enough to record per region.

The failure modes pull in opposite directions:

- **Too many zones.** Naming a zone the subscription cannot use fails provisioning with `AvailabilityZoneNotSupported`.
- **Too few zones.** Naming fewer zones to be safe is also rejected because AKS Automatic requires the full usable set for the size it schedules on.

A deployment that works in one subscription therefore fails in another after the resource group already exists, surfacing as an ARM error rather than an actionable message.

## Decision

The CLI resolves usable zones from the target subscription before creating any resource, including the resource group. `_resolve_system_pool_zones` in `src/spi/azure_infra.py` reads the compute SKU catalogue (`az vm list-skus`) for `SYSTEM_POOL_VM_SIZE` in the target region. It passes the published zone set as `availabilityZones` only when no zone is restricted for the subscription. Because AKS Automatic refuses a reduced list, a restriction stops deployment rather than shrinking the set.

### Size alignment and template fallback

- **Shared SKU constant.** The CLI passes the VM size from `SYSTEM_POOL_VM_SIZE`, so the CLI and `infra/aks.bicep` cannot disagree on which SKU the zones were resolved for.
- **Environment override.** `SPI_SYSTEM_POOL_VM_SIZE` overrides the size for both the catalogue query and the template. Overrides receive the same preflight validation, including the catalogue's `EphemeralOSDiskSupported` capability; local disk capacity remains ARM-validated.
- **Direct deployment support.** `infra/aks.bicep` keeps its `availabilityZones` parameter and default, so a direct `az deployment` without the CLI still works and an explicit pin remains possible.

### Preflight outcomes

| Catalogue result | CLI behavior |
|---|---|
| Published zones exist and none is restricted | Passes the published zone set to `availabilityZones`. |
| Size is not offered in the region | Stops preflight with an error naming the size and region. |
| No zone survives subscription restrictions | Stops preflight with an error naming the size and region. |
| A restriction reduces the set below what is published | Stops preflight with an error naming the size and region. |
| Catalogue read fails (throttling or policy) | Warns and leaves the template default in place; ARM adjudicates. |

### Rejected alternatives

- **Rejected: require operators to override the parameter per environment.** Avoids the extra Azure API call, but the value is discoverable and guessing wrong fails deployment in a subscription the operator may be using for the first time.
- **Rejected: maintain a per-region zone table in the repository.** Eliminates runtime SKU queries, but encodes one subscription's entitlements into a shared template and goes stale silently.
- **Rejected: fail hard when the catalogue read fails.** Guarantees preflight verification on every run, but turns a throttled read into a blocked deployment whose zones were, in every observed subscription, the default anyway.

## Consequences

- The same template deploys unmodified across subscriptions, and a restricted zone is caught before any resource (including the resource group) is created.
- Preflight errors name the size and region, so an operator can pick a different region without reading ARM traces.
- Cluster creation depends on one extra read that can be throttled or blocked by policy; that path degrades to the template default with a warning instead of failing.
- A subscription whose zone offerings change between runs can present a zone set that differs from the existing pool's. ARM rejects the in-place zone change, matching the outcome of the hardcoded default.
