# ADR-036: `spi test` Runs the Deployed Commit's Own Suites

## Context

A service fork declares its suites in `.spi/service.yaml`, and the
`Azure/osdu-spi` template owns the resolver that binds a declaration to an
environment (template ADR-040) and the lane that runs every suite during a
borrow (template ADR-041). The template builds `<package>-acceptance:sha-<12>`
from the same commit as the service image, amd64 only, with the descriptor
baked in and the resolver left out. Running a suite against a standing
environment outside that lane needs one answer only the stack holds: which
commit each service runs. For every canonical the image lock records it as
the `sha-<12>` tag (ADR-033). Three constraints shape the command. The
template keeps resolution out of the CLI, because a descriptor and an
installed CLI release drift apart. GHCR retention prunes `sha-*` versions
after 30 days. The resolver's precedence lets an explicit process variable win
over every fact.

## Decision

`spi test <service>` runs a named suite of the commit the environment runs,
with the descriptor, resolver, and verdict script that commit shipped. The CLI
supplies facts, bearers, and the target; it never reads the descriptor itself.
The command lives in `src/spi/cli.py` with its engine in `src/spi/testing.py`.

ADR-044 adds the reserved `dags` target, a stack-owned integration smoke in
`src/spi/dag_testing.py`, not a service descriptor suite. It uses the same
Deployable and before/after target guards, exit codes and JSON envelope,
but calls Workflow and Storage directly. Its `--as` and `--partition` options
do not change the callers or bindings of service suites. Descriptor,
Maven, checkout and report options do not apply to that target.

- **The pair is captured at resolution.** When canonical resolution records
  a fork image (ADR-033), it also reads the digest of
  `<package>-acceptance:sha-<12>` at the same commit and records it as
  `<SERVICE>_ACCEPTANCE_DIGEST` in the lock, or leaves the key absent when
  the fork published no acceptance image. The `sha-<12>` tag is mutable and
  the template publishes the acceptance image without provenance or a
  revision label, so the recorded digest, read in the same pass that ties
  the service digest to its commit, is the pair's identity from then on, as
  the service digest is the service's (ADR-031). A rebuild of the same
  commit caught between the two reads can record the pair from another build
  of that commit; the pair promises the commit, not the build. Pins never
  write the key.
- **Paired mode is the default.** The suite image is the lock's repository
  with `-acceptance` appended, pulled by the recorded digest for
  `linux/amd64` and run with `docker run`. Pairing needs a canonical, from
  the service's Azure repository or its trusted mirror, the only lock entry
  that is both unborrowed and tied to that repository's commit; an operator
  digest pin, an entry its canonical repository did not build, and a
  canonical with no recorded acceptance digest refuse with `unpaired`,
  naming `--source`.
- **The commit's own machinery.** The CLI resolves the lock's short SHA to
  the full commit through the GitHub commits API and refuses unless the
  returned SHA starts with those 12 characters, since that endpoint also
  accepts a branch or tag of the same name. It then fetches
  `.spi/service.yaml`, `.github/actions/acceptance-resolver/resolve.py`, and
  `.github/actions/acceptance-image/suite-verdict.py` at the full SHA. The
  source repository is the service's `Azure/osdu-spi-<service>` repository,
  or its mirror in the `canonical-sources` projection, read through the same
  check against the trusted roster that canonical resolution applies
  (ADR-033). The resolver runs under the CLI's
  own interpreter, since it is standard library only, in `run` mode with the
  facts from `spi info`. The CLI reads the resolver's report
  (`report_schema` 1) for `test_dir`, `maven_arguments`, and
  `timeout_minutes`, and refuses any other schema.
- **Checkout mode, `--source <path>`.** The checkout's own descriptor,
  resolver, and verdict script bind the suite, and native `mvn` runs in
  `<path>/<test_dir>` with `--settings
  <path>/.mvn/community-maven.settings.xml` when that file exists, the same
  invocation as the image's entrypoint. The run is labelled `matched` when
  the checkout's HEAD equals the deployed commit and the tree is clean,
  `unmatched` otherwise, and `unpaired` when the service runs no canonical
  build it can pair with. In either mode a descriptor whose `service.name` is
  not the named service refuses the run. Checkout mode is the only mode for
  such a service and the native-speed loop on arm64.
- **Allowlisted environment.** The resolver process receives `PATH`, the
  three `RESOLVER_*` bearers, a `RESOLVER_ROLE_<ROLE>_TOKEN` for each role
  identity the suite binds, and each `--set NAME=VALUE` override, nothing
  else, so a variable exported for another environment never wins over a
  fact. Native `mvn` receives the resolved map over a fixed base (`PATH`,
  `HOME`, `JAVA_HOME`, `MAVEN_OPTS`, `LANG`, `TMPDIR`). On Windows both also
  receive the system variables a process needs to start, and `mvn` the user
  profile variables; the env file is
  parsed as `NAME=VALUE` data and never sourced. The container receives the
  env file and `SUITE_DIR`, set to the report's `test_dir`, which is how the
  image's entrypoint selects a baked suite, and for a forwarded suite the
  trust store mount and `JAVA_TOOL_OPTIONS`; nothing else.
- **The lane's callers.** The CLI mints the deploy, member, and no-access
  bearers through the path `spi token` uses, for `azure.token_audience`. An
  identity the environment does not provision leaves its variable unset, and
  only a suite that binds it fails as env-not-ready, as in the lane. For each
  `role:<ROLE>:token` the contract-only pass lists in `contract.callers`, the
  CLI mints that role identity's bearer (ADR-045) once the descriptor names
  the service under test; a role the environment assigns to no identity stays
  unset the same way.
- **Secrets, as the lane reads them.** A contract-only pass of the resolver
  names the suite's Key Vault secrets. The CLI reads each with
  `az keyvault secret show` from the vault `spi info` publishes as
  `azure.keyvault`, into an owner-only file the resolver takes through
  `--secrets` and the CLI deletes once the suite is bound. The values join
  the credentials every message leaves out.
- **Forwarded services.** For each target a suite declares in `forwards`,
  the CLI holds a `kubectl port-forward` to the pod `spi info` publishes,
  reopened if it drops, from just before the suite until it ends, and builds
  the suite JVM's trust store with the commit's `forward-truststore.sh`
  (template ADR-041): from the paired image's JDK, mounted read-only at
  `/spi-trust`, or with `--host-jdk` from the JDK Maven uses in checkout
  mode. `JAVA_TOOL_OPTIONS` points the JVM at it. On Linux a paired
  container shares the host network and the forward answers on `localhost`,
  as in the lane. Docker Desktop and Podman run containers in a VM that
  does not share the host's loopback, so the CLI passes the engine's host
  alias (`host.docker.internal`, `host.containers.internal`) as the
  resolver's `--forward-host`. `SPI_FORWARD_HOST` names the host instead,
  for an engine whose host network is not the host's own, such as rootless
  Docker. A commit whose template predates engine 1.3.0 binds a forward
  only on `localhost`, runs its trust store script only with Docker, and
  builds the store only from an image, so a host alias, Podman, or checkout
  mode refuses it with `resolver_outdated`; a paired Docker run on Linux
  still runs it. A forward that does not open or a CA that cannot be added
  runs no suite, and Windows refuses forwarded suites until the trust store
  script is proven there.
- **The container engine.** `SPI_CONTAINER_ENGINE` names `docker` or
  `podman`; unset, the first of the two on `PATH` pulls, runs, copies out
  of, and removes the suite container.
- **Guards before, verdict after.** The run refuses while `spi status`
  reports the environment not deployable (ADR-030), and refuses with
  `service_borrowed`, naming the run id, while an ephemeral pin holds the
  service. `spi test` holds no lease, so a lane can pin the service mid-run:
  the CLI reads the service's lock entry, its running pods' digest, and its
  Deployment's rollout revision before the suite and again after it, and
  discards the result as `target_changed` when the entry or the revision
  changed or a pod was not running the lock's digest. A borrow and its
  restore leave the entry as it was, but each advances the revision. The
  suite runs under the descriptor's `timeoutMinutes`. The verdict is the
  commit's `suite-verdict.py` over the Surefire and Failsafe reports: a zero
  exit, at least one test not skipped, and no failures or errors. A
  selection that runs no test fails.
- **Exit codes and envelope.** 0 passed; 3 the suite ran and failed; 2 not
  run or discarded because the environment is not deployable, a binding is
  not published yet, the service is borrowed, or the target changed during
  the run; 1 not run for any other reason (descriptor rejected, no pair,
  pair pruned, commit mismatch, facts contradiction, a secret or forward
  that cannot be had, the container engine or Maven missing). `--json` prints the `{outcome, code, detail}` envelope other
  service commands print, with the suite, mode, image or commit, provenance
  label, and test counts beside it. A command that ran several suites prints
  each suite's outcome, image, and commit under `suites`, and an `image` and
  a `commit` only where every suite ran at the same one. When a suite is not
  run after others ran,
  the envelope is that suite's, with the ones that ran under `suites`.
- **Arguments pass through.** `--suite <name>` selects a declared suite,
  `acceptance` by default, and repeats to run several in turn (ADR-037).
  Tokens after `--` replace one suite's `mavenArguments` and reach Maven as
  argv, never as a shell string; with more than one suite they are refused.
- **A dry run binds and stops.** `--dry-run` runs the guards, the fetch,
  the mint, the resolver, and the target check a run performs before the
  suite, then prints the command, its directory, and the resolved variables
  and exits 0 with no verdict; `--json` reports `planned`. Docker and Maven
  are not looked for. A value under a credential's name prints as
  `[redacted]`, as does a bearer inside any other value. `--env-file <path>`
  writes the resolved map in full for one suite, mode `0600` where the
  platform has file modes. A debugger attached through that file runs
  outside the target check, so nothing it observes is a result, and its
  bearers expire with the mint.
- **A pruned pair is reported, not repaired.** When the recorded acceptance
  digest no longer pulls, the run fails with `pair_pruned`, and the fixes
  are `spi service refresh <service>` onto a newer commit or `--source` at
  the deployed one.

Rejected: bake the resolver into the acceptance image. Resolution would run
inside the container and one pulled artifact would carry everything, but the
Maven base image has no Python runtime, the change waits on a template
release, and every image already published lacks it.

Rejected: a resolver vendored into the CLI. No GitHub read per run, but two
resolvers drift, and the CLI's release cadence would own test semantics
(template ADR-040).

Rejected: name the pair by its `sha-<12>` tag at run time. It needs no lock
change, but the tag is mutable and carries no provenance, so a repush would
put an image nothing ties to the commit behind a pass.

Rejected: hold a lease that pinning honors. It would keep a lane off the
service for the whole suite, but it adds a lock-side protocol every pinner
must follow, and a before-and-after comparison catches the same interleaving
at no cost to the lane.

Rejected: pass the developer's full environment to the resolver. It keeps the
resolver's explicit-variable escape free of flags, but a stale export silently
overrides a published fact.

Rejected: run the suite in-cluster as a Job. Cluster networking is closer to
production, but the deploy identity holds no create verbs (ADR-032) and a Job
needs its own log and cleanup handling.

## Consequences

- Paired mode on Apple Silicon runs the amd64 image under emulation. The
  partition acceptance image is 1.0 GB and pulled in 49 s; its 11 tests ran
  in 41 s under emulation against 24 s cold and 16 s warm natively from a
  checkout of the same commit. A larger suite scales that ratio. Checkout
  mode is the fast loop and trades the image's JDK and warmed repository for
  the host's.
- A paired run executes fork code on the developer's host: the resolver and
  verdict script, from the repository the environment trusts for that
  service, at the deployed commit. The same repository's image already runs
  in the cluster under the environment's workload identity.
- Each paired run reads GitHub: one commit lookup and three file fetches,
  four for a forwarded suite.
  Without `gh` authentication or `GH_TOKEN`, the anonymous limit is 60
  requests an hour.
- The template's retention job ages a package version from its first push,
  and an acceptance image whose suites did not change keeps one version
  across commits. Once `main-snapshot` moves off that version, the next
  weekly prune can delete it while the service image it pairs with is days
  old. A recorded digest keeps no pruned version alive; `pair_pruned` names
  the state.
- Canonicals recorded before the acceptance digest joined the lock have no
  pair until the next `spi service refresh` or `--refresh-images` resolves
  them again.
- Suites write into the environment (partitions, records, legal tags) as the
  lane's do. Only the target service's borrow is guarded; a lane borrowing a
  sibling service can run at the same time.
- The acceptance image pins suite source and a warmed local repository, not
  version-range metadata, so every run fetches range metadata (the
  `io.cucumber` ranges `os-core-test` pulls) from the repositories its
  settings name, the community Maven repository first. On a network where
  that host accepts the connection and never answers, Maven waits past its
  connect and request timeouts and no test starts before the suite's
  `timeoutMinutes` ends the run; `mvn -o` fails at once because the warmed
  repository holds no range metadata. The run reports the timeout; the CLI
  does not rewrite the suite's repositories.
- Descriptor, resolver, suites, and image come from one commit in the lane
  and in paired mode. The lane knows its image by the digest it pushed in
  that run; paired mode knows it by the digest resolution recorded, so both
  rest on what the registry reported at one moment for that commit's tag.
- Paired mode needs Docker or Podman and checkout mode needs a JDK 17 and
  Maven on the host; neither is part of `spi check`. A forwarded suite also
  needs `bash`, `openssl`, and `kubectl`, and a suite that names secrets
  needs `az`. The developer's own kubeconfig opens the forward and their
  own Azure sign-in reads the vault, so each needs the access the lane's
  deploy identity holds.
