# CI Setup

One-time setup required to run the GitHub Actions workflows in this repo.
The workflows themselves are version-controlled; the infrastructure they
depend on (Azure identity, branch protection) is not, and must be applied
out-of-band.

## Azure OIDC federation

GitHub Actions workflows in this repo authenticate to Azure via OpenID
Connect (OIDC) federated credentials; no client secrets are stored in
GitHub. The federation is one App Registration with three federated
credentials, one per OIDC context the workflows run as.

### Already configured

App Registration `osdu-spi-stack-github` exists in the
`<SUBSCRIPTION_NAME>` subscription with:

| Resource | Value |
|---|---|
| App / Client ID | `<APP_CLIENT_ID>` |
| Federated context (PR builds) | Pull request |
| Federated context (main builds) | `refs/heads/main` |
| Federated context (Smoke + Sweeper) | Environment `azure-smoke` |
| Federated context (env-upgrade, env-refresh, env-reset) | Environment `azure-shared` |
| RBAC | `Contributor` + conditioned `Role Based Access Control Administrator` at subscription scope ([Permissions](install.md#permissions)) |

The exact `sub` values are controlled by the repository's GitHub OIDC subject
customization and must match the Entra federated credentials exactly. Do not
infer or copy a subject shape from this document.

GitHub repo secrets:
- `AZURE_CLIENT_ID`
- `AZURE_TENANT_ID`
- `AZURE_SUBSCRIPTION_ID`

Azure resources used by CI:
- Resource group `spi-ci-whatif` (in `centralus`), the what-if target for the
  `bicep-whatif` validation job. The job creates it when it is missing.

### To reproduce from scratch

```bash
# 1. Create App Registration + Service Principal
APP_ID=$(az ad app create --display-name "osdu-spi-stack-github" --query appId -o tsv)
az ad sp create --id "$APP_ID"

# 2. Add one federated credential for each context. Replace every placeholder
# with the exact subject emitted by GitHub for this repository's current OIDC
# customization; the subject format itself is not prescribed here.
for ENTRY in \
  "pull-request:<PULL_REQUEST_SUBJECT>" \
  "main:<MAIN_BRANCH_SUBJECT>" \
  "azure-smoke:<AZURE_SMOKE_ENVIRONMENT_SUBJECT>" \
  "azure-shared:<AZURE_SHARED_ENVIRONMENT_SUBJECT>"; do
  NAME="${ENTRY%%:*}"
  SUBJECT="${ENTRY#*:}"
  az ad app federated-credential create --id "$APP_ID" --parameters "{
    \"name\": \"github-$NAME\",
    \"issuer\": \"https://token.actions.githubusercontent.com\",
    \"subject\": \"$SUBJECT\",
    \"audiences\": [\"api://AzureADTokenExchange\"]
  }"
done

# 3. RBAC at subscription scope: Contributor plus the conditioned grant
SP_OID=$(az ad sp show --id "$APP_ID" --query id -o tsv)
az role assignment create \
  --role "Contributor" \
  --assignee-object-id "$SP_OID" \
  --assignee-principal-type ServicePrincipal \
  --scope /subscriptions/<SUBSCRIPTION_ID>
az role assignment create \
  --role "Role Based Access Control Administrator" \
  --assignee-object-id "$SP_OID" \
  --assignee-principal-type ServicePrincipal \
  --scope /subscriptions/<SUBSCRIPTION_ID> \
  --condition-version 2.0 \
  --condition '((!(ActionMatches{'\''Microsoft.Authorization/roleAssignments/write'\''})) OR (@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {4d97b98b-1d4f-4787-a291-c67834d212e7, b1ff04bb-8a4e-4dc4-8eb5-8693973ce19b, 4abbcc35-e782-43d8-92c5-2d3f1bd2253f, b86a8fe4-44ce-4948-aee5-eccb2c155cd7, 4633458b-17de-408a-b874-0445c86b69e6, 12338af0-0e69-4776-bea7-57ae8d297424, ba92f5b4-2d11-453d-a403-e96b0029c9fe, 0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3, 69a216fc-b8fb-44d8-bc22-1f3c2cd27a39, 4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0, 090c5cfd-751d-490a-894a-3ce6f1109419, 7f951dda-4ed3-4680-a7ca-43fe172d538d, befefa01-2a29-4197-83a8-272ff33ce314})) AND ((!(ActionMatches{'\''Microsoft.Authorization/roleAssignments/delete'\''})) OR (@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {4d97b98b-1d4f-4787-a291-c67834d212e7, b1ff04bb-8a4e-4dc4-8eb5-8693973ce19b, 4abbcc35-e782-43d8-92c5-2d3f1bd2253f, b86a8fe4-44ce-4948-aee5-eccb2c155cd7, 4633458b-17de-408a-b874-0445c86b69e6, 12338af0-0e69-4776-bea7-57ae8d297424, ba92f5b4-2d11-453d-a403-e96b0029c9fe, 0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3, 69a216fc-b8fb-44d8-bc22-1f3c2cd27a39, 4f6d3b9b-027b-4f4c-9142-0e5a2a2247e0, 090c5cfd-751d-490a-894a-3ce6f1109419, 7f951dda-4ed3-4680-a7ca-43fe172d538d, befefa01-2a29-4197-83a8-272ff33ce314}))'

# 4. GitHub repository secrets
gh secret set AZURE_CLIENT_ID --body "$APP_ID" --repo Azure/osdu-spi-stack
gh secret set AZURE_TENANT_ID --body "<TENANT_ID>" --repo Azure/osdu-spi-stack
gh secret set AZURE_SUBSCRIPTION_ID --body "<SUBSCRIPTION_ID>" --repo Azure/osdu-spi-stack

# 5. Pre-create the bicep-whatif RG (optional; the job creates it if absent)
az group create --name "spi-ci-whatif" --location "centralus" \
  --tags purpose=ci-whatif owner=osdu-spi-stack

# 6. Reviewer-free azure-smoke environment, restricted to protected branches
gh api -X PUT "repos/Azure/osdu-spi-stack/environments/azure-smoke" \
  --input - <<EOF
{
  "wait_timer": 0,
  "reviewers": [],
  "deployment_branch_policy": {
    "protected_branches": true,
    "custom_branch_policies": false
  },
  "can_admins_bypass": true
}
EOF
```

An identity set up before the conditioned grant existed holds User Access
Administrator instead. Once the two assignments above are in place, remove it:

```bash
az role assignment delete --role "User Access Administrator" \
  --assignee "$APP_ID" --scope /subscriptions/<SUBSCRIPTION_ID>
```

The environment-scoped OIDC subject is branch-agnostic. Restricting deployments
to protected branches prevents a workflow modified on an arbitrary branch from
obtaining the subscription-scoped identity, while scheduled runs from protected
`main` remain reviewer-free.

## Branch protection on `main`

Applied via `gh api`. The spec carries `{owner_name}` as the bypass principal
rather than a hard-coded account, so substitute it on the way in:

```bash
sed 's/{owner_name}/<github-username>/' docs/branch-protection.json \
  | gh api -X PUT repos/Azure/osdu-spi-stack/branches/main/protection --input -
```

The JSON spec at `docs/branch-protection.json` enforces:

| Setting | Value |
|---|---|
| Required status checks | `lint`, `lock`, `mirror-deps`, `typecheck`, `test`, `windows-shims`, `manifests`, `bicep-whatif`, `pr-title` |
| Strict status checks | Branches must be up-to-date before merging |
| Direct pushes | Blocked |
| Force pushes | Blocked |
| Branch deletion | Blocked |
| Linear history | Required (rebase or squash, no merge commits) |
| Conversation resolution | Required before merge |
| Stale reviews | Dismissed on new commits |
| CODEOWNERS review | Required |
| Admins | Bypass allowed (`enforce_admins: false`) |
| Owner bypass | The repo owner merges without the required review |
| Required reviewers | 0 |

### Notes on the solo-maintainer configuration

- `required_approving_review_count: 0` because a single maintainer cannot
  approve their own PR. When the team grows past one maintainer, raise it to
  `1`; CODEOWNERS review then has teeth for everyone outside the bypass list.
- `bypass_pull_request_allowances` names the repo owner, who can therefore
  merge once CI is green without a second human and without elevating to admin.
  The allowance is evaluated against whoever performs the merge, not against the
  PR's author, so it covers every PR the owner merges rather than only their
  own. It waives the pull request review requirement as a whole rather than the
  CODEOWNERS rule specifically, so raising `required_approving_review_count`
  later binds everyone except this account. Everyone else still needs a code
  owner approval. The case it exists for
  is the owner's own PR, where GitHub never counts the author's approval and
  `@Azure/azure-global-energy` is the only code owner left. Swap the user for a
  team when a second maintainer arrives.
- `allow_fork_syncing` applies only when `lock_branch` is `true`, which it is
  not, so GitHub normalizes it to `false` on every apply and the spec records
  `false` to stay reproducible. It has no bearing on forks opening pull requests
  against this repo; `allow_forking` on the repository governs that.
- `enforce_admins: false` is deliberate, and gives the second escape hatch: a
  code owner who elevates to admin merges without a review, and the elevation
  is recorded. That audit trail is the reason this path stays open to the team
  while the bypass list above, which leaves no such record, stays limited to a
  single account.
- `require_code_owner_reviews: true` is still useful in a solo configuration:
  it keeps the CODEOWNERS file honored if additional reviewers are added
  later.

### To verify settings are applied

```bash
gh api repos/Azure/osdu-spi-stack/branches/main/protection \
  --jq '{
    checks: .required_status_checks.checks | map(.context),
    enforce_admins: .enforce_admins.enabled,
    code_owners: .required_pull_request_reviews.require_code_owner_reviews,
    linear_history: .required_linear_history.enabled
  }'
```

## GitHub Environment `azure-smoke`

Used by all three `smoke.yml` jobs. It has no protection rule:
scheduled smoke must provision, verify, and tear down without a human approval
gate. A required reviewer leaves the cron run in `waiting`; because Smoke also
uses one concurrency group, that waiting run blocks every later schedule and
turns the daily reliability signal into a series of silent cancellations.

Smoke and Sweeper use this same environment. With no environment-level
`AZURE_*` secrets configured, they inherit the existing repository secrets.
Environment secrets can override them later if these two workflows move to a
different subscription.

The orphan-RG sweeper is the cleanup backstop for full-workflow cancellation.

## GitHub Environment `azure-shared`

Used by every Azure-touching job in `env-upgrade.yml`, `env-refresh.yml`, and
`env-reset.yml`. Same reviewer-free shape as `azure-smoke`, for the same
reason: scheduled `env-refresh` and `env-reset` runs must proceed without a
human approval gate, and the lifecycle workflows share the `env-shared`
concurrency group, so one waiting run would block every later trigger. A
dispatched reset instead requires its `confirm` input to name the declared
environment.

```bash
gh api -X PUT "repos/Azure/osdu-spi-stack/environments/azure-shared" \
  --input - <<EOF
{
  "wait_timer": 0,
  "reviewers": [],
  "deployment_branch_policy": {
    "protected_branches": true,
    "custom_branch_policies": false
  },
  "can_admins_bypass": true
}
EOF
```

With no environment-level `AZURE_*` secrets configured, it inherits the
existing repository secrets. Add its exact OIDC subject to the same App
Registration as the other federated contexts (see
[Azure OIDC federation](#azure-oidc-federation) above) before dispatching
`env-upgrade` for the first time; a mismatched or missing subject fails
`azure/login@v3` with `AADSTS70021` rather than silently using another
identity.

### To verify

```bash
gh api "repos/Azure/osdu-spi-stack/environments/azure-shared" \
  --jq '{reviewers: .protection_rules, branch_policy: .deployment_branch_policy}'
```

## Tag protection (immutable release tags)

`docs/tag-ruleset.json` restricts `update` and `deletion` on any `v*` tag
while leaving `creation` unrestricted, so release-please can still create
the next release tag. This must be active before the first
`env-upgrade` dispatch: a stack version an operator has already deployed and
recorded must not be able to move to a different commit or disappear out
from under a standing environment.

```bash
gh api -X POST repos/Azure/osdu-spi-stack/rulesets \
  --input docs/tag-ruleset.json
```

### To verify

```bash
gh api repos/Azure/osdu-spi-stack/rulesets \
  --jq '.[] | select(.name == "immutable-release-tags") | {target, enforcement, conditions}'
gh api "repos/Azure/osdu-spi-stack/rulesets/$(gh api repos/Azure/osdu-spi-stack/rulesets --jq '.[] | select(.name=="immutable-release-tags") | .id')" \
  --jq '.rules | map(.type)'
```

The second command should print exactly `["update", "deletion"]`.

## Release automation (release-please)

`release.yml` runs release-please on every push to `main`. It maintains a
standing `chore: release X.Y.Z` PR; merging that PR creates a draft GitHub
Release, and the `assets` job builds the wheel, uploads it, and publishes.
After a real new release, a `bump-environment` job opens a PR bumping the
live `ops/environments/shared.yaml` declaration's `stackVersion` to match;
merging that PR triggers `env-upgrade`. `.release-please-config.json`
excludes `ops/environments` from commit parsing, so merging the bump PR
cannot itself start another release. One-time setup:

```bash
# 1. Add this repo to the osdu-spi-automation GitHub App installation.
#    Azure-org app installs are config-as-code: PR the repo name into
#    apps/azure/osdu-spi-automation.yaml in microsoft/github-operations
#    (OSPO reviews and merges; the merge performs the install).
#    Release automation uses: Contents write, Pull requests write,
#    Issues write (the autorelease:* labels go through the issues API).

# 2. App credentials as repo secrets
gh secret set RELEASE_APP_ID --repo Azure/osdu-spi-stack
gh secret set RELEASE_APP_PRIVATE_KEY --repo Azure/osdu-spi-stack

# 3. Squash-only merges; the PR title becomes the commit subject and the
#    body stays blank so PR descriptions cannot inject changelog entries.
gh api -X PATCH repos/Azure/osdu-spi-stack \
  -F allow_squash_merge=true -F allow_merge_commit=false -F allow_rebase_merge=false \
  -f squash_merge_commit_title=PR_TITLE -f squash_merge_commit_message=BLANK

# 4. Remove the labels from the retired label-driven release workflow
for l in release:patch release:minor release:major; do
  gh label delete "$l" --repo Azure/osdu-spi-stack --yes
done
```

Notes:

- PRs opened with `GITHUB_TOKEN` never trigger workflows, so the required
  checks report on the release PR only under the App token.
- The `pr-title` check runs on `pull_request_target`, so it only exists once
  `pr-title.yml` is on `main`. Add it to branch protection after that merge,
  not before, or the PR introducing it deadlocks.
- Never switch the config to `release-type: python`: it would write the real
  version into `pyproject.toml`, breaking the `0.0.0+source` sentinel that
  `spi` uses to detect source checkouts. Stamping stays a build-time step.
- `bump-environment` reuses `RELEASE_APP_ID` and `RELEASE_APP_PRIVATE_KEY`
  (step 2 above) to open the `stackVersion` bump PR, generating its own App
  token rather than reusing release-please's.

## Activation ordering for the shared backing environment

The lifecycle workflows (`env-upgrade.yml`, `env-refresh.yml`,
`env-reset.yml`) exist from the
moment this repository merges them, but they act on nothing until a live
declaration exists. Apply the prerequisites above in this order, once:

1. Apply and verify the immutable `v*` tag ruleset
   ([Tag protection](#tag-protection-immutable-release-tags)).
2. Create and verify the `azure-shared` GitHub environment, and add its exact
   OIDC subject to the App Registration
   ([GitHub Environment `azure-shared`](#github-environment-azure-shared)).
3. Merge the activation PR adding `ops/environments/shared.yaml` (see
   `ops/environments/README.md`). This is an environment-only commit;
   release-please's `exclude-paths` keeps it from starting a release.
4. Dispatch `env-upgrade` manually to perform the first provision; the
   push that created the declaration only reports that manual activation is
   required.
5. Dispatch `env-refresh` once to prove the scheduled path; later weekday
   runs use the same workflow unattended.

Doing this out of order is unsafe: a first provision before the tag ruleset
is active could deploy from a tag that is later moved or deleted out from
under the standing environment.
