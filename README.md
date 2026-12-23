# OSDU SPI Stack

[![GitHub Release](https://img.shields.io/github/v/release/Azure/osdu-spi-stack)](https://github.com/Azure/osdu-spi-stack/releases)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

**Deploy [OSDU](https://osduforum.org/) to AKS Automatic using Azure-native services.**

SPI Stack provisions Azure infrastructure, bootstraps AKS, and hands application
lifecycle management to Flux GitOps. It gives developers and platform engineers a
reproducible environment for evaluating OSDU on Azure.

> [!IMPORTANT]
> SPI Stack is designed for development, testing, and platform evaluation. It is
> not intended for production deployments.

## Quick Start

### 1. Install

Install [`uv`](https://docs.astral.sh/uv/), then install the latest SPI Stack release.

**macOS and Linux**

```bash
uv tool install --default-index https://packagefeedproxy.microsoft.io/pypi/simple/ \
  "$(curl -fsSL https://api.github.com/repos/Azure/osdu-spi-stack/releases/latest \
  | grep -o 'https://github.com/Azure/osdu-spi-stack/releases/download/[^"]*-py3-none-any.whl')"
```

**Windows PowerShell**

```powershell
$wheel = (irm https://api.github.com/repos/Azure/osdu-spi-stack/releases/latest).assets.where({ $_.name -like '*-py3-none-any.whl' }).browser_download_url
uv tool install --default-index https://packagefeedproxy.microsoft.io/pypi/simple/ $wheel
```

Verify the installation:

```bash
spi --version
```

Optionally, add shell completion for bash, zsh, or fish, then open a new shell:

```bash
spi --install-completion
```

On PowerShell, `--install-completion` is refused because Typer's installer runs
`Set-ExecutionPolicy Unrestricted`; append the output of `spi --show-completion` to your
`$PROFILE` instead.

See [Installation](docs/install.md) for pinned versions, upgrades, and troubleshooting.

### 2. Check prerequisites

Deployment requires `az`, Bicep, `kubectl`, `kubelogin`, Flux, and two role assignments
on the Azure subscription: Contributor, and Role Based Access Control Administrator
limited by a condition to the roles the stack assigns. `spi check` verifies the tools and
the signed-in identity's permissions, and prints the grant an administrator runs when one
is missing. See [Permissions](docs/install.md#permissions).

```bash
spi check
```

### 3. Deploy

```bash
spi up --env dev1
```

> [!NOTE]
> A full deployment typically takes 45-50 minutes, dominated by AKS Automatic
> provisioning.

> [!WARNING]
> `spi up` creates billable Azure resources. Cost varies by region, profile,
> partition count, and runtime. Remove the environment when it is no longer needed.

### 4. Inspect and remove

```bash
spi status          # Monitor deployment health
spi info            # View endpoints

# Delete the environment when finished (managed identities stay; add --purge to remove the group)
spi down --env dev1
```

## Why SPI Stack

- **Transparent:** Shows each `az` and `kubectl` command before running it.
- **Azure-native services:** Uses Cosmos DB, Service Bus, Storage, Key Vault, and Entra ID.
- **AKS Automatic:** Includes managed Istio, Karpenter, and Deployment Safeguards.
- **GitOps-driven:** Flux owns in-cluster reconciliation after bootstrap.
- **Secretless authentication:** Workloads access Azure through federated
  Workload Identity.
- **Multi-partition:** Creates isolated Cosmos DB, Service Bus, and Storage resources
  for each OSDU partition.

## Architecture

![SPI Stack architecture](docs/diagrams/architecture.png)

Bicep declares the Azure resources, the `spi` CLI orchestrates provisioning and
cluster bootstrap, and Flux reconciles the Kubernetes workloads from this repository.
OSDU services reach Azure PaaS through Workload Identity; no Azure access keys or
SAS tokens are stored.

See [Architecture](docs/architecture.md) for the control planes, deployment pipeline,
namespace model, and service topology.

## What It Deploys

SPI Stack creates AKS Automatic plus the Azure services required by OSDU: Cosmos DB,
Service Bus, Storage Accounts, Key Vault, Azure Container Registry, and Managed
Identity.

Flux deploys three application namespaces:

| Namespace | Contents |
|-----------|----------|
| `foundation` | ECK, CNPG, cert-manager, and trust-manager |
| `platform` | Elasticsearch, Redis, PostgreSQL, Airflow, and the TLS certificates |
| `osdu` | Core OSDU APIs, bootstrap jobs, schema load, and reference services |

Reference catalog payloads are pinned to immutable upstream commits and verified
with SHA-256 checksums before use. Their download init containers run as non-root
with restricted privileges. See [issue #342](https://github.com/Azure/osdu-spi-stack/issues/342)
and [pull request #343](https://github.com/Azure/osdu-spi-stack/pull/343).

### Profiles

| Profile | Deploys | Use when |
|---------|---------|----------|
| `core` (default) | Middleware, OSDU services, and core ingestion DAGs | Evaluating the full stack |
| `minimal` | Operators and middleware only | Developing or validating the platform layer |
| `bare` | Azure infrastructure and activated GitOps | Iterating on infrastructure, identity, or custom workloads |

See [Stack profiles](docs/architecture.md#stack-profiles) for the exact layer boundaries.

Core's Airflow runs `Echo_DAG`, `airflow_monitoring`, `Osdu_ingest` and
`manifest_ingestion` with LocalExecutor and parallelism 2. A reviewed
catalog pins remote files by commit and SHA-256; libraries install from a
binary-only hash lock at pod start. Minimal loads no OSDU DAGs and retains
its middleware sizing. See [core DAG inputs](software/stacks/osdu/dags/README.md)
and [ADR-044](docs/decisions/044-core-profile-dags.md).
`spi status` shows system registration at layer 6; a failed registration
does not block Deployable, but ingestion remains unavailable.
`spi test dags` runs Echo, then a manifest ingestion through Workflow and
checks that Storage recorded the caller as `createUser`. It defaults to the
deploy identity and primary partition; `--as me` uses your own token, and
`--partition <name>` selects another declared partition. See
[DAG smoke checks](software/stacks/osdu/dags/README.md#smoke-checks).

## Deployment Options

The default command creates the `opendes` partition and uses an Azure-assigned
hostname. Common variations include:

```bash
# Multiple OSDU partitions
spi up --env dev1 --partition opendes --partition tenant1

# Hostnames in an existing Azure DNS zone
spi up --env dev1 --ingress-mode dns --dns-zone example.com

# Middleware without OSDU services
spi up --env dev1 --profile minimal

# Core with replicas, CPU, memory, and storage from a stack file
spi up --env dev1 -f stack.yaml
```

A stack file always builds on core. Its `resources:` section lists only what
differs from the defaults, and `spi up` checks it before it changes the cluster:

```yaml
resources:
  elasticsearch:
    count: 1
    storage: 16Gi
  postgres:
    instances: 2
  partition: {replicas: 1}
```

Running `spi up` again without `-f` keeps the sizing; a stack file with no
`resources:` returns every value to its default. Storage only grows. See
[ADR-043](docs/decisions/043-sizing-through-one-substituted-configmap.md).

See [Ingress modes](docs/architecture.md#ingress-profiles) and
[Deployment lifecycle](docs/design/deployment-lifecycle.md) for the complete behavior.

## Common Commands

| Command | Purpose |
|---------|---------|
| `spi check` | Validate tools and Azure permissions |
| `spi up` | Provision Azure resources and activate GitOps |
| `spi connect` | Point `kubectl` at an existing environment's cluster |
| `spi status` | Show deployment health and reconciliation progress |
| `spi info` | Show cluster endpoints and optional credentials |
| `spi reconcile` | Suspend, resume, or refresh Flux reconciliation |
| `spi build` | Build a service image from a fork checkout into the environment's own registry, as `<registry>/local/<service>` |
| `spi service` | Pin services to merge-request or fork-built images, or with `pin --source <checkout>` build and pin a local one, and `refresh` one service's canonical image, or the fork-sourced ones with `--forks`, without touching the rest |
| `spi onboard` | Trust a fork repository to deploy against the environment, and with `--canonical-source fork` make its `main` the service's canonical image; `--reconcile` restores what the environment's declaration lists; plans by default, `--write` applies |
| `spi token` | Mint an app-only bearer as the deploy identity for acceptance suites; `--member` for the suites' `NO_ACCESS_USER` caller, `--no-access` for 401 tests, `--me` for your own `az` token |
| `spi users` | Let a person call the OSDU APIs with their own token: `add --me` sets your role (`viewer`, `editor`, `admin`, `ops`) and verifies it, `add <id>` sets a colleague's, `list` shows members and roles, `remove` drops one |
| `spi load` | Load the data the environment's registry names: reports the schema load and loads reference data from its pinned release, one Job per partition; `--status` shows each load's state, `--force` runs one again |
| `spi test <service>` | Run a service's suite as its deployed commit shipped it, from the paired acceptance image or natively with `--source <checkout>`; `--dry-run` shows the command and variables a run would use and `--env-file` writes them for an IDE; `--report` writes a page of what ran, `--review` adds which contract rows each test proves and which tests repeat an acceptance test |
| `spi test dags` | Run core's Echo and manifest ingestion checks through Workflow, then verify Storage's `createUser`; `--as deploy` (default) or `--as me`, `--partition <name>`, `--report` writes a page of what it proved, `--dry-run`, and `--json` |
| `spi update` | Check for and install a newer CLI release |
| `spi maintenance` | Set or clear the deploy-blocking maintenance flag |
| `spi down` | Delete the environment's Azure resources; `--purge` removes the group and its identities |

Run `spi --help` or `spi <command> --help` for the complete command reference.

## Documentation

- [Installation](docs/install.md): release installation, version pinning, and upgrades
- [Architecture](docs/architecture.md): system overview and deployed components
- [Deployment lifecycle](docs/design/deployment-lifecycle.md): provisioning and
  reconciliation phases
- [Flux reconciliation](docs/design/flux-reconciliation.md): image locks, refreshes,
  and service pins
- [Gateway and ingress](docs/design/gateway-ingress.md): hostname, TLS, and routing modes
- [Workload Identity](docs/design/workload-identity.md): identity and Azure RBAC flow
- [Design guides](docs/design/README.md): subsystem ownership, diagnostics, and limitations
- [Environment lifecycle](docs/design/environment-lifecycle.md): shared version, maintenance, and upgrades
- [Fork deployment](docs/design/fork-deployment.md): pin, verify, and restore fork images
- [Architecture decisions](docs/decisions/): governing decisions and trade-offs

## Development and Support

To work on the CLI from a checkout:

```bash
git clone https://github.com/Azure/osdu-spi-stack.git
cd osdu-spi-stack
uv sync
uv run spi --help
```

Development workflow and contribution requirements are in
[CONTRIBUTING.md](CONTRIBUTING.md). For support boundaries and reporting guidance, see
[SUPPORT.md](SUPPORT.md). Bugs and feature requests are tracked in [GitHub
Issues](https://github.com/Azure/osdu-spi-stack/issues).

## License

Licensed under the [Apache License 2.0](LICENSE).

## Contributing

This project welcomes contributions and suggestions. Most contributions require you to
agree to a Contributor License Agreement (CLA) declaring that you have the right to, and
actually do, grant us the rights to use your contribution. For details, visit
[https://cla.opensource.microsoft.com](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to
provide a CLA and decorate the PR appropriately (e.g., status check, comment). Follow
the instructions provided by the bot. You will only need to do this once across all repos
using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/)
or contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional
questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use
of Microsoft trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/en-us/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion
or imply Microsoft sponsorship. Any use of third-party trademarks or logos are subject to those
third-party's policies.
