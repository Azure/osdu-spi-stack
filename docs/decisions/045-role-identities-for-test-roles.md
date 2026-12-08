# ADR-045: Role Identities for Test Roles the Three Callers Cannot Play

## Context

An acceptance suite names its callers by role and reads one token per role.
The environment has three test callers (ADR-032): deploy, member, and
no-access. Most suites map onto them, with deploy as the privileged user and
member as the known caller who lacks the role or access a test needs.
Secret's suite cannot. It protects each secret with an access list that
deploy builds before every test, so deploy is on every list. Its `ADMIN` must
pass without being on the list, its `OWNER_USER` must be refused by a list it
is not on, and its `VIEWER` must be refused a write it holds no editor role
for. Those are three different identities, none of them deploy, and member
can be at most one. Entitlements keys every membership by client id, and a
managed identity's client id exists only once Azure creates it.

## Decision

A service's test role that the three callers cannot play gets a managed
identity of its own, created and seeded by the stack. `src/spi/test_roles.py`
is the configuration: per service, each role the suite names, who plays it,
the groups the stack writes, the groups it must not hold, and the roles it
must differ from.

- **One identity per role, per service.** `infra/modules/identity.bicep`
  creates `<cluster>-<service>-<role>` for each role whose caller is `role`,
  with a federated credential for the `spi-test/spi-<service>-<role>`
  ServiceAccount, so `spi token --role <service>:<ROLE>` mints its bearer the
  way `--member` does. Secret has three: `admin`, `owner`, `viewer`.
- **Groups are set at deploy or upgrade.** `spi up` writes
  `entitlementsRoleSeeds`, `<client id>=<group>` pairs, into `spi-init-values`.
  The members Job adds each identity to `users`, `service.entitlements.user`,
  and its role's groups, and adds the groups a role played by deploy needs to
  deploy, `service.secret.editor` for secret's `PRIVILEGED_USER`. The Job only
  adds: a group dropped from the configuration stays until someone removes it.
  Runs never change these memberships.
- **`spi info --json` publishes the roles.** `test_roles.<service>.<ROLE>`
  carries the caller, the identity and its client id (empty until it exists),
  and the required, forbidden, and distinct-from rules, so a run reads the
  rules of the stack version the environment runs.
- **Only the owning service's fork is trusted.** `spi onboard` and the
  declared reconcile write a role identity's GitHub credential for its own
  service's fork alone, and revoke it with that fork. Another fork's lane
  cannot mint a secret role's token.
- **`spi users` refuses the role identities** and the no-access identity, like
  the other seeded callers.

Rejected: grant a run's groups at the start of each run and clear them after.
It keeps no standing memberships, but adds a write, a wait for entitlements to
report the groups, and a cleanup that a killed run skips, while no run ever
needs a different set. Overlapping runs would also see each other's grants.

Rejected: play every role with deploy and member. Deploy builds each test's
access lists, so as the owner it is never refused and as the admin it passes
without proving the bypass.

## Consequences

- A suite that needs another role adds an entry to `TEST_ROLES` and ships in a
  stack release; the identity, its ServiceAccount, its groups, and its trust
  follow on the next `spi up`.
- Deploy's `service.secret.editor` is visible to every fork that can mint
  deploy's token. Deploy already holds the root groups and
  `users.datalake.ops`, which can add any id to any group, so role identities
  keep memberships tidy at rest; they are not a boundary against a fork that
  holds deploy's token.
- The members Job budgets for up to twelve role seeds; its deadline is 3240
  seconds (ADR-015).
- Each role identity holds two federated credentials, the cluster's and its
  fork's, well under Azure's twenty.
