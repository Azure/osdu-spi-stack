# ADR-016: Istio JWT Projection for Azure-Provider OSDU Services

## Context

The Azure-provider OSDU service images ship an in-process Spring filter chain that reads the caller's application identity from a request header rather than from the bearer token. That filter chain cannot be disabled by configuration.

The application expects the Istio sidecar to populate that header before the request reaches Java. Without an Istio policy performing that projection, requests carrying a valid bearer fail with `401` or `403` and `app-id=` empty in the service request log before any business logic runs. Choosing the Azure provider (ADR-001) therefore brings a runtime contract: something in the request path must extract the JWT payload and surface it as the header the service expects.

## Decision

Three Istio resources satisfy this contract. The CLI applies them imperatively during the same Kubernetes bootstrap step that writes `osdu-config`, because the CLI already holds the tenant ID and OSDU UAMI client ID that the issuer and audience rules require:

- **`RequestAuthentication` `spi-osdu-jwt-authn`.** Accepts the AAD v1 and v2 issuers and audiences `{client_id}` and `https://management.azure.com[/]`, with `outputPayloadToHeader: x-payload` and `forwardOriginalToken: true`.
- **`EnvoyFilter` `spi-osdu-identity-filter`.** Installed in `osdu` on `SIDECAR_INBOUND`. Its Lua reads `jwt_authn` dynamic metadata and writes `x-app-id` from the token's own `appid` (v1) or `azp` (v2) claim and `x-user-id` from the issuer-specific claims. No audience maps to a fixed principal; each caller is projected as itself, and entitlements decides what it may do.
- **`PeerAuthentication` `spi-osdu-mtls`.** Set to mode `PERMISSIVE` in `osdu`, defending against managed-mesh defaults that could break init Jobs.

### Sidecar injection and audience coverage

- **Dynamic sidecar revision.** Sidecar injection is a prerequisite, so the `osdu` namespace `istio.io/rev` label is not pinned in Git. Flux substitution reads it from the live cluster revision stored in the `osdu-flux/spi-cluster-config` ConfigMap.
- **Complete audience list.** The audience list must include every value services use to mint tokens. Bootstrap Jobs use `aud=https://management.azure.com/`, while `core-lib-azure` mints service-to-service calls with scope `${aadClientId}/.default`.
- **Separate `AAD_CLIENT_ID` overrides.** When `AAD_CLIENT_ID` is overridden to a separate app registration, that app ID must also appear in the audience list. Otherwise `jwt_authn` skips validation, the Lua exits early, and downstream services return `403` with `app-id=` empty. `istio_auth_resources()` accepts both `entra_client_id` and `aad_client_id` and emits both, deduplicated when they match.

### Rejected alternatives

- **Rejected: substitute the OSDU UAMI client ID for any management-audience caller.** Lets bootstrap Jobs arrive with the owner's app ID, but those Jobs already run as that UAMI, so their own `appid` already holds that value. For every other caller it opens an impersonation path: any tenant principal with a management-audience token reaches entitlements as the group owner, and the deploy identity cannot be told apart from the no-access identity.
- **Rejected: `RequestAuthentication` plus `AuthorizationPolicy` keyed on JWT claims.** Avoids custom Envoy Lua and works for images whose Spring chain reads `RequestPrincipal` directly, but the Azure provider's chain does not.
- **Rejected: per-service default-deny `AuthorizationPolicy` as defense in depth.** Adds a second enforcement layer at the mesh, but the Spring chain already enforces identity and default-deny on traffic-serving services carries a wider blast radius. It remains available for a later hardening pass.
- **Rejected: pre-populate entitlements without going through the service API.** Bypasses the auth chain during bootstrap, but ties bootstrap to entitlements schema internals, reintroducing the burden ADR-013 and ADR-015 removed.

## Consequences

- The Istio resources exist before any caller authenticates, so bootstrap Jobs and service-to-service traffic both receive populated `x-app-id` headers.
- Envoy Lua sits between deployment and authorization. JWKS reachability failures, `RequestAuthentication` drift, or sidecar skew surface as `app-id=` empty rather than a clear auth error; check the `EnvoyFilter` and `RequestAuthentication` first when Jobs return `401` or `403`.
- The Lua is coupled to Entra's claim names (`appid`, `azp`, `oid`, `unique_name`, `upn`), so an issuer change requires revisiting it. Adding a new caller requires updating only the audience list, not the Lua.
- A human's own token reaches services as that human, named by `unique_name` on a v1 token. Entitlements refuses it until `spi users add --me` makes that ID a member (ADR-039); an app-only token from a seeded identity is the other way to hand-test an entitlements-backed API.
