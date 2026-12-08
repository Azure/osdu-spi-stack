# Workload Identity and request authentication

There are two identity paths in SPI Stack. A workload uses **Workload Identity
to obtain an Azure access token**. An OSDU service uses **Istio JWT validation
and header projection to identify an incoming API caller**. A successful token
exchange does not prove that an OSDU request will be accepted.

![Outbound Azure token exchange is separate from inbound OSDU JWT validation and identity-header projection](../diagrams/workload-identity.png)

## Calling Azure from a pod

The OSDU workloads share a user-assigned managed identity (UAMI), named
`spi-stack-<env>-osdu-identity`. Its federated credentials bind Kubernetes
ServiceAccount subjects to the AKS OpenID Connect (OIDC) issuer.

The exchange works as follows:

1. The CLI creates `workload-identity-sa` in `osdu` and `platform`, annotated
   with the UAMI client ID and tenant ID.
2. A pod uses that ServiceAccount and opts in with
   `azure.workload.identity/use: "true"`.
3. The AKS Workload Identity webhook mounts a projected ServiceAccount token
   and injects the client, tenant, and token-file settings.
4. The Azure SDK exchanges that token with Entra ID for an access token for
   the requested resource. The federated credential must match the issuer,
   subject, and token-exchange audience.
5. The Azure resource authorizes the resulting identity according to its
   access configuration.

The projected token is a file mounted in the pod, not a stored client secret.
Its audience, `api://AzureADTokenExchange`, is distinct from the audience of the
Azure access token returned by Entra ID.

`identity.bicep` currently declares federated bindings for `osdu` and `platform`
plus additional namespaces retained in its default list. Bootstrap does not
create ServiceAccounts in all of those namespaces. The module's
`federatedNamespaces` parameter is the authoritative binding list.

## Access and isolation

The shared UAMI receives Key Vault Secrets User, Storage Blob Data Contributor,
Service Bus Data Sender/Receiver/Owner, and AcrPull assignments. Data Owner lets register create and delete subscriptions on the partition topics. Key Vault Crypto User on each partition's `<partition>-encryption-key` lets register encrypt and decrypt subscriber secrets. The current RBAC
module grants Storage Table Data Contributor on common Storage; its
per-partition Storage assignments are for blobs.

Cosmos SQL and Gremlin Data Contributor grants are Cosmos-native assignments,
declared in the partition and Gremlin modules. They do not appear in
`az role assignment` output. Container pulls use the kubelet identity, not the
pod's Workload Identity; `spi up` passes the cluster's `kubeletIdentityObjectId`
from `aks.bicep` and `rbac.bicep` grants it AcrPull, so a pod can run a local
build from the environment's registry (ADR-038).

These assignments simplify provisioning, but do not isolate one OSDU service's
Azure access from another's. The cluster control-plane identity used for
networking is separate. In `dns` mode, ExternalDNS also gets a separate identity,
federated to its `foundation/external-dns` ServiceAccount and granted DNS access.

Cosmos and Service Bus disable local authentication; Storage disables
shared-key access. Key and connection-string entries retained for partition
compatibility contain `DISABLED`, not usable credentials. Images whose clients
still require keys or SAS cannot operate against that data plane; the default
community indexer-queue is the known case, since its subscription client builds
a Service Bus connection string regardless of the Workload Identity flag
([ADR-005](../decisions/005-workload-identity.md)). The infrastructure does not
add a fallback for them: it requires Workload-Identity-capable images
([ADR-023](../decisions/023-entra-only-data-plane.md)).

Middleware passwords and Airflow signing material remain stored in Kubernetes
Secrets; the Redis and Elasticsearch passwords are also mirrored into Key Vault. [Secret lifecycle](secret-lifecycle.md) describes those
values separately from Azure token exchange.

Core's Airflow scheduler also uses `platform/workload-identity-sa`; its
LocalExecutor tasks share that identity. The DAG processor and API server
use chart-created accounts without federation, and the chart grants no
pod-launch rights to the scheduler. `AZURE_RESOURCE_ID` comes from
`spi-cluster-config/OSDU_TOKEN_AUDIENCE`, resolved with `spi token`'s policy
on `spi up` and refreshed from `osdu-config` by `spi reconcile`. A managed
identity is not a mintable audience (ADR-030), so the default uses the
management audience; an application-registration override is retained. An absent key
uses the management audience already accepted by the mesh, not an empty
resource. The core DAG inputs and pinned library source links are in
[`software/stacks/osdu/dags`](../../software/stacks/osdu/dags/README.md);
[ADR-044](../decisions/044-core-profile-dags.md) owns the shared-authority boundary.

## Environment deploy identity

`spi up` also provisions `spi-stack-<env>-deployer`, separate from the OSDU
workload identity and the signed-in principal running bootstrap. It receives
AKS Cluster User and Key Vault Secrets User roles. The core profile deploys
`spi-fork-deployer` in `osdu-flux` and `spi-fork-verifier` in `osdu`; their
RoleBindings use its principal ID from `spi-cluster-config`.

Those Roles permit image-lock patches and workload reads, without granting
Kubernetes Secret access or writes to the deploy record and maintenance flag.
A trusted writer can patch the whole lock, so this does not isolate one
service's image keys from another's. `spi info --json` publishes the deploy
client ID.

Trust for a fork repository is a separate step. Initial provisioning adds no
repository federated credential. `spi onboard` plans trust activation, and
`--write` applies repository protection, the five connection values,
federation, and the lock's trusted-repository projection; `spi up` rebuilds
that projection from retained identity credentials. Canonical-source promotion
is built; declaration enforcement remains unbuilt. See
[ADR-032](../decisions/032-environment-deploy-identity.md) and
[fork deployment](fork-deployment.md) for the access contract.

Ordinary `spi down` retains these managed identities; `--purge` removes them
after external-grant cleanup ([ADR-034](../decisions/034-deploy-identity-survives-down.md)).

### Minting through the cluster issuer

The three identities also trust one ServiceAccount each on the cluster's OIDC
issuer: `spi-test/spi-deployer`, `spi-test/spi-member`, and
`spi-test/spi-no-access`, applied by
`spi up` with the matching `azure.workload.identity/client-id` annotation.
Each role identity a service's suite needs (ADR-045), such as
`<cluster>-secret-admin`, trusts `spi-test/spi-<service>-<role>` the same way,
and `spi token --role secret:ADMIN` mints through it.
`spi token` runs `kubectl create token` for the account with audience
`api://AzureADTokenExchange` and a ten-minute lifetime, then posts it as a
client assertion to `https://login.microsoftonline.com/<tenant>/oauth2/token`
with `resource` set to `azure.token_audience`. The v1 endpoint is deliberate:
v2 emits `azp` and omits `appid`, and the Spring filters read `appid`. The
bearer goes to stdout alone, so `INTEGRATION_TESTER_ACCESS_TOKEN=$(spi token)`
composes; status lines go to stderr. `--json` adds the client id, the
ServiceAccount, the audience, and `expires_on`. Entra's default lifetime is
about an hour, so a suite that runs longer sees a 401 mid-run that is an
expired bearer, not a product fault.

The same exchange happens with no CLI inside the cluster: a Job in
`spi-test` on `spi-deployer` with the `azure.workload.identity/use` label
receives the projected token file from the webhook. Check the federation
without minting:

```bash
az identity federated-credential list -g <rg> --identity-name spi-stack-<env>-deployer -o table
kubectl get serviceaccount spi-deployer -n spi-test -o yaml
```

## Receiving an OSDU API request

External callers reach OSDU through the gateway. Internal callers can reach
services directly. In both cases, the receiving service's Istio sidecar applies
the identity policies before the request reaches the Java service.

The CLI renders these resources from `templates.py` and applies them in `osdu`:

| Resource | Responsibility |
|---|---|
| `RequestAuthentication/spi-osdu-jwt-authn` | Validate a supplied JWT against the configured Entra issuers and audiences; forward the original token and expose its payload |
| `EnvoyFilter/spi-osdu-identity-filter` | Read validated JWT metadata and populate `x-app-id` and `x-user-id` for the Azure-provider Spring filters |
| `PeerAuthentication/spi-osdu-mtls` | Set mesh peer authentication to `PERMISSIVE`, including for bootstrap traffic |

JWT validation, mesh mTLS, and application authorization are separate checks.
For example, `RequestAuthentication` does not by itself require every request
to contain a token. Do not interpret the presence of that resource as a complete
authorization policy.

The Lua filter removes incoming identity headers before projecting its own.
`x-app-id` is the token's own application id (`appid` on a v1 token, `azp` on
a v2 token) and `x-user-id` follows issuer-specific claims. No audience is
mapped to a fixed principal: a bootstrap Job, the deploy identity, the
no-access identity, and a human all reach the Spring filters as themselves,
and entitlements decides what each may do. The exact claim handling is in
[`istio_auth_resources()`](../../src/spi/templates.py), not in the federation
module.

### People

A person's `az` token for `azure.token_audience` is a v1 token, and the filter
names its caller by `unique_name`. Entitlements holds no groups for that id
until `spi users add --me` writes them
([ADR-039](../decisions/039-people-join-entitlements-through-the-cli.md)). The
command reads the id from the person's own token with the filter's claim
order ([`identity.py`](../../src/spi/identity.py)), mints the deploy identity's
bearer the way `spi token` does, and adds the id to `users` and the groups of
one role through the entitlements API. It then calls entitlements with the
person's token until it answers 200, for up to a minute.

| Role | Groups |
|---|---|
| `viewer` | `users`, `users.datalake.viewers` |
| `editor` | `users`, `users.datalake.editors`, `users.datalake.impersonation` |
| `admin` (default) | `users`, `users.datalake.admins`, `users.datalake.ops`, `users.datalake.impersonation` |
| `ops` | `users`, `users.data.root`, `users.datalake.ops`, `users.datalake.impersonation` |

Running `add` with another role replaces the role. `spi users add <id>` writes
the same groups for an id typed for someone else and verifies nothing.
`spi users list` shows each partition's members with kind and role, and
`spi users remove` deletes a member from every group, refusing the three
seeded identities. `spi token --me` prints the person's bearer for use with
`curl`. Membership is not declared anywhere, so a reset removes it.

The impersonation group permits the OSDU identity to call services on the
person's behalf during a DAG run. The scheduler's token supplies the
identity and the run's `userId` supplies `on-behalf-of`; Storage records
that caller as `createUser`. The identity already owns the delegation group
it creates in the members Job. People gain no delegation rights, and
record ACLs still apply. Downgrading to viewer or removing a person revokes
impersonation.

People added before the DAG upgrade retain their existing memberships.
Their old editor, admin or ops preset appears as `custom` until they
reapply the intended role with `spi users add --me --role <role>`, or an
operator reapplies it for their stored ID. No `spi up` run enrolls a person.

## Audiences used by OSDU callers

Bootstrap Jobs and acceptance callers obtain management-scoped tokens.
Service-to-service code uses the configured OSDU application ID as its token
scope.

| Token path | Configuration |
|---|---|
| Bootstrap Jobs | Management audience, accepted by the template's Entra v1 issuer rule with or without a trailing slash |
| Acceptance callers (deploy, member, no-access, and role identities) | `azure.token_audience` from `spi info --json`; the management audience unless an operator overrides `AAD_CLIENT_ID` |
| OSDU service-to-service calls | `${aadClientId}/.default` scope; application audience accepted by the v1 and v2 issuer rules |
| Core Airflow tasks | `spi-cluster-config/OSDU_TOKEN_AUDIENCE`, resolved with the same policy as acceptance callers, plus the run's caller in `on-behalf-of` |

A managed identity cannot be a token audience (Entra answers
`AADSTS100040`), so on a default environment the UAMI client id in
`AAD_CLIENT_ID` is not something an external caller can mint for. The
management audience is; the Entra v1 issuer rule accepts it, and because the
filter projects the caller's own `appid`, the token's audience does not
change who the service sees.

`AAD_CLIENT_ID` defaults to the OSDU UAMI client ID. An environment-variable
override can select a separate OSDU app registration. `deploy.py` passes that
same value to both `osdu-config` and the Istio policy template, which includes
it as an additional audience when it differs from the UAMI ID.

The application ID is not the identity's principal/object ID. Changing an
audience in the Istio policy also does not grant Azure permissions or establish
the app registration needed to obtain that token.

## Locating an authentication failure

First identify the failing boundary. A 401 or 403 alone does not tell you
whether token acquisition, JWT validation, or application authorization failed.

| Failure boundary | Inspect |
|---|---|
| SDK cannot acquire a token | Pod ServiceAccount and opt-in label; injected token-file settings; matching UAMI federation issuer and subject |
| Azure resource rejects a token | Requested resource/audience, identity principal, resource role assignments and propagation |
| Sidecar rejects an OSDU request | JWT issuer/audience and the deployed RequestAuthentication |
| Java service sees missing or unexpected identity | JWT validation outcome, deployed EnvoyFilter, its metadata-to-header mapping |
| Identity is present but API access is denied | Service authorization, partition configuration, and entitlements |

Start with configuration and conditions, without printing tokens:

```bash
kubectl get serviceaccount workload-identity-sa -n osdu -o yaml
kubectl get deployment partition -n osdu -o yaml
kubectl get requestauthentication spi-osdu-jwt-authn -n osdu -o yaml
kubectl get envoyfilter spi-osdu-identity-filter -n osdu -o yaml
kubectl logs deployment/partition -n osdu -c partition --tail=50
```

Inspect proxy logs as needed, but do not assume default proxy logging emits a
line for every successful JWT validation. Do not paste bearer tokens or decoded
payloads containing user data into issues.

For Cosmos, inspect native SQL or Gremlin role assignments as well as the
identity. A successful ARM role grant is not evidence that a Cosmos data-plane
grant exists or has propagated.

## Decisions and implementation

- [ADR-005](../decisions/005-workload-identity.md): shared workload identity.
- [ADR-023](../decisions/023-entra-only-data-plane.md): disabled key/SAS authentication and image-compatibility constraint.
- [ADR-016](../decisions/016-istio-jwt-projection.md): incoming request identity projection.
- [Identity module](../../infra/modules/identity.bicep) and [RBAC module](../../infra/modules/rbac.bicep): federation and grants.
- [ExternalDNS identity](../../infra/modules/external-dns-identity.bicep): separate DNS federation.
- [Templates](../../src/spi/templates.py): ServiceAccount and Istio resources.
- [Deployment](../../src/spi/deploy.py): shared application-ID resolution and policy application.
- [Onboarding](../../src/spi/onboard.py): protected-repository trust and lock projection.
- [Service chart](../../software/charts/osdu-spi-service/templates/deployment.yaml): pod identity opt-in.
