# ADR-033: Explicit Canonical Image Source Policy

## Context

Every OSDU service the stack deploys has an `Azure/osdu-spi-<service>` repository carrying the Azure provider. Each repository publishes its `main` branch to GHCR with digest identity and 30-day retention on `sha-*` versions. The community GitLab registry no longer ships Azure provider code, so its images cannot run on this stack.

A service can still need another repository's build for a sustained period, such as a mirror of its Azure repository that an operator develops against. That choice is environment state, not CLI code. Because the canonical entry is what a pin restores to, what refresh re-resolves, and what the environment runs between deploys, each service has one canonical source at a time.

## Decision

Every service follows its Azure repository unless the environment records a trusted mirror for it, one service at a time.

### Sources and package naming

- **Azure is the default.** A service with no recorded source resolves the last image `Azure/osdu-spi-<service>` published from `main` (`azure_source` and `resolve_images` in `src/spi/images.py`). Resolution records the digest `main-snapshot` names under the `sha-<12>` tag of the commit that built it. Schema's loader is `ghcr.io/azure/osdu-spi-schema-load` at the same commit. No trust record is needed because the packages are public.
- **A mirror is explicit and trusted.** The resource-group tag `spi-source-<service>` records `azure` or `<owner>/<repo>`. A missing tag means `azure`, and a legacy `community` value reads as `azure`. A mirror source must match the repository the deploy identity trusts for that service via its `fork-<service>` credential (ADR-032). Both records survive `spi down` (ADR-034). An unreadable or invalid tag is an error.
- **Package naming is shared.** A source repository `<owner>/<repo>` publishes `ghcr.io/<lowercase-owner>/<lowercase-repo>`, or `ghcr.io/<lowercase-owner>/<service>` when its `SERVICE_NAME` variable names the service. Schema's loader is that package plus `-load` at the schema commit. A missing or private package fails resolution and never falls back to another source.

### Selection, projection, and retention

- **Selection.** `spi onboard --canonical-source fork` sets the trusted repository as the service's mirror; `--canonical-source azure` returns it to Azure without revoking trust. Omitting the option preserves the recorded source. Declared environments carry `canonicalSource` (`azure` or `fork`, default `azure`; `community` reads as `azure`) in each `forks:` entry. The declaration is authoritative over the tags and credentials it reconciles; removing an entry records `azure` and revokes its credential.
- **Projection.** `spi up` loads the declaration or retained tags before resolving images. The `osdu-image-lock` ConfigMap (`src/spi/pins.py`) holds the trusted-repository roster and mirror policy in separate annotations, rebuilt at bootstrap. `spi service refresh` and `spi reconcile --refresh-images` read those annotations. Changing the policy alone does not rewrite a resolved image or an active pin; the next refresh applies it.
- **Schema's precondition.** Schema follows a mirror only when the mirror published the paired loader at the same commit. Otherwise onboarding refuses the promotion and schema stays on Azure.
- **Retention.** Every canonical is a GHCR image under 30-day retention. The weekday refresh (`spi service refresh --forks`) re-resolves every service, and `spi status` and `spi info` flag any canonical built more than 21 days ago. A pin captures its restore target when written (ADR-017), so a policy change while a pin is active does not retarget it.

### Rejected alternatives

- **Rejected: community GitLab images as the default.** Tracks upstream with no fork to maintain, but those images no longer carry the Azure provider.
- **Rejected: Azure as the only source, with no mirror policy.** Removes one durable record, but an operator could not run a mirror's `main` as canonical without a CLI change.
- **Rejected: infer the source from the credential roster.** Keeps a single durable record, but cannot represent a repository trusted for ephemeral deploys while its service stays on Azure.
- **Rejected: dual-source fallback per service.** Tolerates a missing image, but two possible answers for one canonical entry turn "what should this service run" into a runtime question.

## Consequences

- A bare `spi up` deploys the same image lineage the shared environment runs and the Azure repositories' gates certify; there is no image branch to choose.
- Every environment inherits GHCR retention coupling. If the weekday refresh stalls past the retention window while builds continue, a recorded canonical can age into a deleted version whose digest no longer pulls.
- An environment that recorded `community` before this policy keeps working: the tag reads as `azure`, and `spi info` marks each running community image `azure (next refresh)` until a refresh moves it.
- Two durable records (credentials for trust and tags for source) require drift reporting and resumable reconciliation; `spi onboard --list` shows both even when the cluster is gone.
