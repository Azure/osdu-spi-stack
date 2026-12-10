# ADR-039: People Join Entitlements Through the CLI

## Context

A person's own `az` token passes the mesh because the v1 issuer rule accepts the management audience (ADR-016), then gets entitlements' `401`. The members Job seeds the workload, deploy, and member identities and nobody else (ADR-015).

Calling APIs has meant borrowing a seeded identity with `spi token` (ADR-032), so every caller acts as the same principal and a person cannot exercise a real user's role. Entitlements knows a caller by the `x-user-id` header written by the identity filter. For a person's v1 token, the filter writes `unique_name`, which is neither the object id nor reliably the sign-in name or directory UPN.

## Decision

`spi users add`, `list`, and `remove` manage people's entitlements membership from the CLI, and `spi token --me` prints the person's own bearer.

### Identity projection and caller authority

- **Projected member id.** `src/spi/identity.py` obtains the signed-in person's token for `azure.token_audience` from the environment's tenant and applies the claim order of the Lua in `istio_auth_resources()`. `add --me` stores that value (`unique_name` on a default stack). The filter is not changed.
- **Stored as typed for others.** `spi users add <id>` performs no directory lookup and verifies nothing; only the person holding the token can prove the id by running `add --me`.
- **Deploy identity writes.** `src/spi/users.py` calls the public entitlements API with the bearer `spi token` mints. The deploy identity belongs to `users.datalake.ops`, which entitlements lets manage any group and which gates member deletion. Anyone who can mint that token can already call every API as an operator, so granting a person a role adds no authority.
- **Refused targets.** Seeded identities are refused on `add` and `remove`; their client ids come from the cluster config and the workload ServiceAccount, and `spi up` owns them. Group addresses are refused too, because entitlements would nest the group and grant the role to every member inside it.

### Role presets and mutation semantics

A role is one of four presets (default `admin`) and is set, not accumulated.

| Preset | Groups assigned | Notes |
|---|---|---|
| `viewer` | `users`, `users.datalake.viewers` | Read-only; no impersonation. |
| `editor` | `users`, `users.datalake.editors`, `users.datalake.impersonation` | Write access plus impersonation. |
| `admin` (default) | `users`, `users.datalake.admins`, `users.datalake.ops`, `users.datalake.impersonation` | Includes `users.datalake.ops` because entitlements puts only ops in `service.legal.admin` and `service.schema-service.admin` and restricts group-member management to ops. Without it, an admin cannot delete a legal tag or add a colleague. |
| `ops` | `users`, `users.data.root`, `users.datalake.ops`, `users.datalake.impersonation` | Root data access plus ops and impersonation. |

- **Impersonation boundary.** `users.datalake.impersonation` lets the OSDU identity act for a Workflow caller (ADR-044). No preset makes a person a delegator. Downgrading to `viewer` or removing the person revokes impersonation, including any residual grant after a failed preset rollback.
- **Replacement and failure handling.** Running `add` again with a different role removes the other presets' groups, then adds the new preset's groups while keeping `users`.
  - If an addition fails, the CLI removes the new preset's groups the person did not hold before the run in that partition, leaving neither the old role nor half of the new one.
  - If a removal fails, the run stops before adding anything and leaves whatever remains of the old role.
  - Re-running the command finishes either partial state. Partitions written before the failure stay written, and partitions after it are untouched.

### Verification and listing

- **Post-add verification.** `add --me` verifies membership by calling the entitlements group listing with the person's token in the first partition written, retrying for up to one minute. A JSON refusal after that window means the stored id does not match what the mesh projects; a plain-text refusal means the mesh refused the token and is reported immediately.
- **Role listing.** `list` reads role groups rather than every group. Members of `users` form the roster; each entry's role is the preset whose role groups the member holds directly, `custom` for another mix, `none` for `users` alone, and `seeded` for the three seeded identities.

### Rejected alternatives

- **Rejected: store the Entra object id.** Stable identifier, but the filter writes `unique_name` for the v1 token a person holds on a default stack, so an object id matches nothing without changing the filter's Lua.
- **Rejected: resolve another person through Microsoft Graph.** Avoids manual typing, but guests and CI identities often cannot run the lookup. Directory names also do not reliably match the token's `unique_name`, making a resolved id no more certain than a typed one.
- **Rejected: declare people in the environment file and seed them with the members Job.** Membership survives a reset, but changes wait for a reconcile and personal identifiers enter a reviewed file. A Job also cannot verify with the person's token.
- **Rejected: write as the workload identity from an in-cluster Job.** Reuses the bootstrap writer path, but the deploy identity already holds the authority and the CLI already mints its token, so one command writes and verifies.

## Consequences

- Membership lives only in entitlements. An environment reset or a new partition drops it, and each person runs `spi users add --me` again.
- Existing `editor`, `admin`, and `ops` members are not enrolled in impersonation by an upgrade. Their incomplete preset appears as `custom` until reapplied with `spi users add`; `spi up` enrolls no people.
- The id belongs to one token shape. A person added with a v1 token is not a member when presenting a v2 token (for which the filter writes `oid`); changing `AAD_CLIENT_ID` to an app registration means running `add --me` again.
- A mistyped id for someone else is stored silently and discovered only when that person's call is refused.
- `identity.projected_user_id` duplicates the filter's claim order. A change to the Lua must update it too; `tests/test_identity.py` holds the test cases.
- The entitlements `oid_validation` feature flag, unset by the stack, rejects any member id that is not an object id or client id. Turning it on makes `add --me` fail with entitlements' `400` until the filter projects `oid` for people.
- Verification proves entitlements admits the person in the first partition written. It calls no other service and says nothing about data whose ACL names groups the role does not hold.
