# ADR-038: Local Builds Pin from the Environment Registry

## Context

A pin names a GHCR digest published by a fork's workflow (ADR-031), so a change reaches an environment only after a fork runs the template build with a GitHub App and its own package. A contributor with a plain fork and a personal environment has neither: fork workflows stay off until adoption, and a hand-pushed GHCR package starts private and unpullable.

Each environment already provisions an Azure Container Registry (`infra/modules/acr.bicep`) that nothing writes to. The canonical service Dockerfile copies a JAR built outside the image, so no Maven runs inside the image build.

## Decision

`spi build <service> --source <checkout>` builds the checkout into the environment's own registry, and `spi service pin <service> --source <checkout>` builds, pins, and waits for the rollout. The resulting pin is an operator pin whose `origin` is `local`.

### Registry target and build pipeline

- **One repository per service.** Images land at `<registry>/local/<service>`, tagged `sha-<12>` or `sha-<12>-dirty`, and are pinned by digest. `pin_service_image` in `src/spi/pins.py` accepts that repository on the connected environment's registry and no other non-GHCR host. The registry is the single container registry in the resource group recorded by `spi-cluster-config`.
- **Host JAR build.** `src/spi/build.py` runs Maven with the template profiles (`clean install -P core,azure -DskipTests`) and finds the Spring Boot JAR in the order the template's `resolve-jar.sh` searches. It stages a context holding `build/`, root attribution files (`LICENSE`, `NOTICE`, `NOTICE-OSDU-SPI`), and the JAR.
- **ACR image build.** `az acr run` executes a two-step task with `DOCKER_BUILDKIT=1` for `linux/amd64`. `az acr build` is unused because its quick build runs the classic builder and rejects `ADD --checksum`. The first step uses a `cmd` step running `docker build` rather than a `build` step because ACR's `build`-step dependency scanner rejects the agent stage's `FROM --platform=$BUILDPLATFORM`.
- **Matching Java runtime.** The task passes `JAVA_VERSION` alongside `JAR_FILE`, resolved from the root pom in the same order as the template's `java-release` resolver: `maven.compiler.release`, then `java.version`, else `17`. An unresolvable reference in the pom, or a release with no `runtime-<n>` stage in `build/Dockerfile`, refuses the build before Maven runs. Otherwise the Dockerfile's default of `17` would launch a newer release's JAR on a runtime unable to load it.

### Checkout verification and pin metadata

- **Verified checkout state.** The descriptor's `service.name` must equal the requested service, and the checkout must be a git tree. The pin records the commit in `source_sha`, suffixed `-dirty` if uncommitted changes existed before or after Maven ran. It adds `-prebuilt` when Maven did not write the JAR in the same run (as under `--skip-maven`), because git cannot date a prebuilt artifact. Only a clean tree built by Maven in the same run records a bare commit SHA.
- **No new annotation field.** `origin`, `source_sha`, and the absent `ephemeral` marker carry the whole record. A CLI predating local pins decodes one as an operator pin and leaves it standing.
- **Test provenance.** `spi test --source` labels against the pinned build: a clean checkout at the pinned commit reads as `matched`; a dirty or prebuilt build reads as `unmatched` for every checkout.

### Pull permissions and pin precedence

- **Kubelet pull identity.** `infra/aks.bicep` outputs the kubelet identity and `infra/modules/rbac.bicep` grants it `AcrPull` on the registry. A pin refuses before changing the lock while that assignment is absent, and names `spi up` as the step that creates it.
- **Precedence with borrows and lifecycle.** A local pin refuses while the service's live pin is ephemeral; a fork workflow owns the service until its restore completes. Reset, refresh, and the stale sweep treat a local pin like any operator pin: reset restores the captured canonical, refresh skips the service, and the sweep ignores it.

### Rejected alternatives

- **Rejected: push the hand-built image to the contributor's GHCR namespace.** Involves no Azure registry, but the package must be made public by hand. Pushing also needs a token scope the contributor's CLI session lacks, and an arm64 laptop needs an emulated or cross build.
- **Rejected: build with the local Docker daemon and push to the registry.** Reuses the layer cache between builds, but requires Docker for a path that otherwise needs only Maven and `az`, and reintroduces cross-platform builds.
- **Rejected: grant the kubelet identity from the CLI on the first local pin.** Works on a standing environment without a redeploy, but places a role assignment outside the templates ADR-035 audits. A later `spi up` declaring the same assignment under its own name then fails on the duplicate.
- **Rejected: refuse local pins on declared environments.** Protects the shared environment from an unreviewed image, but an operator there can already pin any public GHCR digest (ADR-031), and personal environments are declared too.

## Consequences

- An environment provisioned before the kubelet grant refuses local pins until `spi up` runs once on a release carrying it. Where the kubelet identity already holds `AcrPull` under another assignment name (such as one left by `az aks update --attach-acr`), that `spi up` fails on the duplicate until the earlier assignment is removed.
- Schema's loader is not built. A local schema pin releases any loader pinned by an earlier merge request or run and runs the canonical loader beside the local service image.
- Unit tests do not run in the default build, and the profiles are fixed at `core,azure`. Arguments after `--` on `spi build` replace the Maven arguments; `spi service pin --source` takes none.
- Nothing prunes `local/` repositories. A dirty rebuild moves its tag and leaves the earlier manifest untagged in a Basic registry.
- The build needs registry write access and a kube context, which the fork deploy identity lacks (ADR-032); fork CI cannot place a local pin.
- A contributor with a plain fork proves a change on a personal environment with `spi service pin --source` and `spi test --source` before the pull request, without adopting the fork.
