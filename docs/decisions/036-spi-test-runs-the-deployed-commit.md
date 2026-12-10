# ADR-036: `spi test` Runs the Deployed Commit's Own Suites

## Context

Each service fork declares its test suites in `.spi/service.yaml`. The `Azure/osdu-spi` template owns both the resolver that binds those declarations to an environment (template ADR-040) and the CI lane that runs every suite during a borrow (template ADR-041). For every service image, the template also builds `<package>-acceptance:sha-<12>` (amd64 only) from the same commit, baking in the descriptor but leaving out the resolver.

Running a suite against a standing environment outside CI requires one answer only the stack holds: which commit each service is running. For every canonical service, the image lock records that commit as a `sha-<12>` tag (ADR-033).

Three constraints shape the command:
- **No resolver in the CLI.** Descriptors and installed CLI releases move on separate cadences and would drift apart.
- **30-day tag pruning.** GHCR retention prunes `sha-*` image versions after 30 days.
- **Environment-variable precedence.** The resolver lets an explicit process environment variable override every published fact.

## Decision

`spi test <service>` runs a named suite of the commit deployed in the environment, using the descriptor, resolver, and verdict script that commit shipped. The CLI (`src/spi/cli.py`, engine in `src/spi/testing.py`) supplies facts, bearer tokens, and target guards; it never parses `.spi/service.yaml` itself.

(ADR-044 adds a reserved `dags` target in `src/spi/dag_testing.py`. It is a stack-owned integration smoke against Workflow and Storage, not a service descriptor suite. It shares `Deployable`, before/after target guards, exit codes, and the JSON envelope, but its `--as` and `--partition` options do not affect service suites, and descriptor, Maven, checkout, and report options do not apply to it.)

### Capturing the image pair

When canonical resolution records a fork image (ADR-033), it reads the digest of `<package>-acceptance:sha-<12>` for the same commit and writes `<SERVICE>_ACCEPTANCE_DIGEST` to the image lock (leaving the key absent if the fork published no acceptance image).

Because `sha-<12>` is mutable and the template publishes acceptance images without provenance or a revision label, this recorded digest is the pair's identity from that point forward, matching how service digests work (ADR-031). A rebuild of the same commit landing between the two registry reads can pair a service image with another build of that commit; pairing guarantees the commit, not the build. Pins never write `<SERVICE>_ACCEPTANCE_DIGEST`.

### Execution modes

| Aspect | Paired mode (default) | Checkout mode (`--source <path>`) |
|---|---|---|
| Machinery source | Fetched from GitHub at the deployed commit | Local checkout at `<path>` |
| Runner | Container (`docker` or `podman`) running `linux/amd64` acceptance image by digest | Native `mvn` in `<path>/<test_dir>` |
| Eligible services | Canonical entries from the service's Azure repo or trusted mirror with a recorded acceptance digest | Any service (required for unpaired services; fast native loop on arm64) |
| Provenance label | Paired digest + commit | `matched` (clean tree at deployed HEAD), `unmatched`, or `unpaired` (no canonical build) |

In both modes, a descriptor whose `service.name` does not match `<service>` refuses the run.

- **Paired mode (default).** Pulls `<lock repository>-acceptance@<digest>` for `linux/amd64` and runs it via `docker run` (or `podman`). `SPI_CONTAINER_ENGINE` selects `docker` or `podman`; unset uses the first on `PATH` to pull, run, copy reports out, and remove the container. An operator digest pin, a lock entry not built by its canonical repository, or a canonical with no recorded acceptance digest refuses with `unpaired` and names `--source`. If a recorded digest has been pruned from GHCR and no longer pulls, the command reports `pair_pruned` without attempting repair; the operator fixes it with `spi service refresh <service>` or `--source` at the deployed commit.
- **Fetching the commit's machinery.** In paired mode, the CLI resolves the lock's 12-character SHA to a full commit SHA via the GitHub commits API. It refuses unless the returned SHA starts with those 12 characters, because that endpoint also accepts branches or tags with the same name. It then fetches `.spi/service.yaml`, `.github/actions/acceptance-resolver/resolve.py`, and `.github/actions/acceptance-image/suite-verdict.py` at the full SHA from `Azure/osdu-spi-<service>` or its mirror in the `canonical-sources` projection, applying the same trusted-roster check used by canonical resolution (ADR-033). The CLI runs the stdlib-only resolver under its own Python interpreter in `run` mode with facts from `spi info`. It reads `test_dir`, `maven_arguments`, and `timeout_minutes` from the resolver report (`report_schema` 1) and refuses any other schema version.
- **Checkout mode (`--source <path>`).** Uses the checkout's own descriptor, resolver, and verdict script, and invokes native `mvn` in `<path>/<test_dir>` with `--settings <path>/.mvn/community-maven.settings.xml` when present (matching the acceptance image's entrypoint).

### Isolated environment, callers, and secrets

- **Allowlisted environment.** To prevent a stale shell export for another cluster from overriding published facts, each process receives only an explicit allowlist:
  - **Resolver:** `PATH`, the three `RESOLVER_*` bearers, a `RESOLVER_ROLE_<ROLE>_TOKEN` for each bound role identity, and explicit `--set NAME=VALUE` overrides.
  - **Native `mvn`:** the resolved map on top of a fixed base (`PATH`, `HOME`, `JAVA_HOME`, `MAVEN_OPTS`, `LANG`, `TMPDIR`). On Windows, both the resolver and `mvn` also receive required OS startup variables and `mvn` receives user profile variables; env files are parsed as `NAME=VALUE` data and never sourced.
  - **Suite container:** the env file, `SUITE_DIR` set to `test_dir` (selecting the baked suite in the image entrypoint), and for forwarded suites the trust-store mount and `JAVA_TOOL_OPTIONS`.
- **Callers.** The CLI mints deploy, member, and no-access bearer tokens via the `spi token` path for `azure.token_audience`. Any identity not provisioned in the environment stays unset, so only a suite that binds it fails as env-not-ready (matching the CI lane). For each `role:<ROLE>:token` reported in `contract.callers` by a contract-only resolver pass, the CLI mints that role identity's bearer (ADR-045) once the descriptor names the service under test; an unassigned role stays unset the same way.
- **Secrets.** The contract-only pass also lists required Key Vault secrets. The CLI fetches each with `az keyvault secret show` from the vault `spi info` publishes as `azure.keyvault`, writes them into an owner-only file passed via `--secrets`, and deletes the file once binding completes. Secret values are redacted from all output alongside bearer tokens.

### Forwarded in-cluster services

When a suite declares `forwards`, the CLI opens a `kubectl port-forward` to each pod `spi info` publishes (reopening if it drops) for the duration of the run. It then builds a JVM trust store with the commit's `forward-truststore.sh` (template ADR-041): from the paired image's JDK mounted read-only at `/spi-trust`, or with `--host-jdk` from Maven's JDK in checkout mode. `JAVA_TOOL_OPTIONS` points the suite JVM at that store.

- On Linux, a paired container uses host networking and reaches forwards on `localhost`, matching CI.
- On Docker Desktop and Podman, containers run in a VM without host loopback, so the CLI passes the engine's host alias (`host.docker.internal` or `host.containers.internal`) via `--forward-host`. `SPI_FORWARD_HOST` overrides that host for engines whose host network differs from the host's own (such as rootless Docker).
- Commits predating template engine `1.3.0` bind forwards only on `localhost`, invoke `forward-truststore.sh` only with Docker, and build trust stores only from an image. Host aliases, Podman, or checkout mode refuse those commits with `resolver_outdated`; paired Docker on Linux still runs them.
- A forward that fails to open or a CA that cannot be added aborts before running the suite. Windows refuses forwarded suites until `forward-truststore.sh` is proven there.

### Guards, selection, dry runs, and verdicts

- **Pre-run and post-run guards.** The command refuses while `spi status` reports the environment not deployable (ADR-030), and refuses with `service_borrowed` (naming the workflow run id) while an ephemeral pin holds the service. Because `spi test` holds no lease, a CI lane can pin the service mid-run. The CLI snapshots the service's lock entry, its running pods' digest, and its Deployment's rollout revision before and after the suite, discarding the result as `target_changed` if the entry or revision changed or if any pod was not running the lock's digest. (A borrow followed by a restore returns the lock entry to its prior value, but each advances the rollout revision.)
- **Suite selection and argument passthrough.** `--suite <name>` selects a declared suite (default `acceptance`) and may repeat to run multiple suites in sequence (ADR-037). Tokens after `--` replace one suite's `mavenArguments` and pass to Maven as argv rather than a shell string; passthrough tokens are refused when more than one suite is selected.
- **Dry runs and env files.** `--dry-run` runs guards, fetch, token minting, resolution, and the target check, then prints the command, working directory, and resolved variables and exits 0 with no verdict (`--json` reports `planned`). Docker and Maven are not checked. Credential values and any bearer embedded in another value print as `[redacted]`. `--env-file <path>` writes the full resolved map for a single suite (mode `0600` where supported); a debugger attached using that file runs outside target guards (producing no verified result), and its bearers expire on the normal mint schedule.
- **Verdict.** The suite runs under the descriptor's `timeoutMinutes`. The commit's `suite-verdict.py` grades Surefire and Failsafe reports: pass requires exit code 0, at least one non-skipped test, and zero failures or errors. A filter that runs zero tests fails.

### Exit codes and JSON envelope

| Exit code | Meaning |
|---|---|
| `0` | Suite passed (or `--dry-run` planned). |
| `3` | Suite ran and failed. |
| `2` | Not run or discarded: environment not deployable, binding not yet published, service borrowed, or target changed mid-run. |
| `1` | Not run for any other reason: descriptor rejected, no pair, pair pruned, commit mismatch, facts contradiction, unavailable secret or forward, or missing container engine/Maven. |

`--json` emits the `{outcome, code, detail}` envelope shared by other service commands, alongside suite name, mode, image or commit, provenance label, and test counts. Multi-suite runs list each suite's outcome, image, and commit under `suites`, and populate top-level `image` and `commit` only when every suite used the same value. If a later suite fails to run after earlier suites completed, the top-level envelope reports that non-run suite with completed suites under `suites`.

### Rejected alternatives

- **Rejected: bake the resolver into the acceptance image.** Packs everything into one pulled artifact, but the Maven base image has no Python runtime, rollout blocks on a template release, and already-published images lack it.
- **Rejected: vendor the resolver into the CLI.** Eliminates per-run GitHub reads, but two resolvers drift apart and the CLI release cadence would own test semantics (template ADR-040).
- **Rejected: pull the pair by its `sha-<12>` tag at run time.** Avoids image-lock changes, but the tag is mutable and carries no provenance, so a repush could place an unrelated image behind a passing result.
- **Rejected: hold a cluster lease honored by pinning.** Prevents a CI lane from interrupting a local suite, but adds a lock-side protocol every pinner must implement; before-and-after revision checks catch the same interleaving with zero cost to CI lanes.
- **Rejected: pass the developer's full shell environment to the resolver.** Keeps the resolver's explicit-variable escape hatch flag-free, but stale exports silently override published cluster facts.
- **Rejected: run the suite in-cluster as a Kubernetes Job.** Matches cluster networking more closely, but the deploy identity holds no `create` verbs (ADR-032) and a Job adds log-streaming and cleanup machinery.

## Consequences

- Paired mode on Apple Silicon runs the amd64 image under emulation. For the partition service (1.0 GB image, 49 s pull), 11 tests ran in 41 s under emulation versus 24 s cold and 16 s warm natively from a checkout; larger suites scale that ratio. Checkout mode provides the fast loop by trading the image's JDK and warmed Maven repository for the host's.
- A paired run executes fork code (the resolver and verdict script) on the developer's host from the repository the environment trusts for that service, at the deployed commit. That same repository's image already runs in the cluster under the environment's workload identity.
- Each paired run makes four GitHub API requests (one commit lookup plus three file fetches, or four fetches for a forwarded suite). Without `gh` authentication or `GH_TOKEN`, GitHub's anonymous limit is 60 requests per hour.
- GHCR retention ages a package version from its first push. When a service's suites do not change across commits, `main-snapshot` holds one acceptance image version until a suite edit moves it; the next weekly prune can then delete that version while the paired service image is only days old. A recorded digest does not prevent pruning; `pair_pruned` reports the state.
- Canonicals recorded before `<SERVICE>_ACCEPTANCE_DIGEST` joined the lock have no pair until the next `spi service refresh` or `--refresh-images`.
- Suites write data into the environment (partitions, records, legal tags) the same way CI lanes do. Only the target service's borrow is guarded; a lane borrowing a sibling service can run concurrently.
- Acceptance images pin suite sources and a warmed local Maven repository, not version-range metadata (such as the `io.cucumber` ranges pulled by `os-core-test`). Every run fetches range metadata from the configured repositories (community Maven first). If that host accepts connections without responding, Maven stalls past its connect and request timeouts until `timeoutMinutes` aborts the run; `mvn -o` fails immediately because the warmed repository lacks range metadata. The CLI reports the timeout and does not rewrite suite repositories.
- Both the CI lane and paired mode bind descriptor, resolver, suites, and image to one commit. The lane knows the image by the digest it pushed during that run; paired mode knows it by the digest resolution recorded. Both rest on what the registry reported at one point in time for that commit's tag.
- Host prerequisites sit outside `spi check`: Docker or Podman for paired mode, JDK 17 and Maven for checkout mode, `bash`, `openssl`, and `kubectl` for forwarded suites, and `az` for suites that read secrets. The developer's own kubeconfig and Azure sign-in must hold the cluster and Key Vault permissions the CI lane's deploy identity holds.
