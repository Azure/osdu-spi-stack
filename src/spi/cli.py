# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""SPI CLI - Deploy OSDU SPI Stack on Azure AKS Automatic."""

import contextlib
import json
import os
import re
import shlex
import sys
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Any, Collection, Dict, List, Mapping, NoReturn, Optional, Tuple

import shellingham
import typer
from rich.panel import Panel
from rich.table import Table
from typer.completion import completion_init, install_callback, show_callback

from . import __version__
from .bootstrap import create_istio_revision_configmap, refresh_spi_init_values
from .build import BuildError, build_image
from .checks import PREREQ_TOOLS, check_prerequisites
from .config import Config, IngressMode, Profile
from .console import console, display_result, error_console
from .environment import Declared
from .guard import get_suspend_status, verify_spi_cluster
from .images import (
    SCHEMA_LOAD_SERVICE_NAME,
    SCHEMA_SERVICE_NAME,
    ImageResolutionError,
    resolve_image_lock,
)
from .ingress import resolve_acme_email, resolve_ingress_mode
from .pins import (
    LOCAL_ORIGIN,
    PinError,
    ResetRefusedError,
    VerifyError,
    apply_image_lock,
    await_service_image,
    describe_pin,
    live_pins,
    local_build,
    pin_service_image,
    read_lock,
    refresh_command,
    refresh_fork_services,
    refresh_services,
    require_local_pinnable,
    reset_service,
    sweep_stale_ephemeral_pins,
    trusted_canonical_sources,
    verify_service_image,
)
from .shell import run_command
from .templates import TESTER_NAMESPACE

app = typer.Typer(
    name="spi",
    help="SPI Stack - deploy, monitor, and manage OSDU on Azure AKS Automatic.",
    add_completion=False,
)

service_app = typer.Typer(
    help="Pin individual services to merge-request, fork-built, or locally built images "
    "for validation."
)
app.add_typer(service_app, name="service")

maintenance_app = typer.Typer(help="Manage backing-environment maintenance state.")
app.add_typer(maintenance_app, name="maintenance")

users_app = typer.Typer(help="Let people call the OSDU APIs: entitlements membership by role.")
app.add_typer(users_app, name="users")

# Wired by hand rather than add_completion=True: Typer's stock installer runs
# "Set-ExecutionPolicy Unrestricted" on PowerShell.
completion_init()

_POWERSHELL_SHELLS = {"powershell", "pwsh"}


def _detected_shell() -> str:
    try:
        name, _cmd = shellingham.detect_shell()
    except Exception:
        return ""
    return (name or "").lower()


def _install_completion_callback(
    ctx: typer.Context, param: typer.CallbackParam, value: object
) -> object:
    if not value or ctx.resilient_parsing:
        return value
    shell = value.lower() if isinstance(value, str) else _detected_shell()
    if not shell:
        console.print(
            "[error]Could not detect your shell.[/error] Run "
            "[cyan]spi --show-completion[/cyan] and install the script yourself."
        )
        raise typer.Exit(code=1)
    if shell in _POWERSHELL_SHELLS:
        console.print(
            "[warning]spi does not install completion on PowerShell.[/warning] Typer's "
            "installer runs [cyan]Set-ExecutionPolicy Unrestricted -Scope CurrentUser[/cyan], "
            "which loosens script signing for every script under your account."
        )
        console.print(
            "Run [cyan]spi --show-completion[/cyan] and append the output to your "
            "PowerShell [cyan]$PROFILE[/cyan] instead."
        )
        raise typer.Exit(code=1)
    # Forward the vetted shell: re-detecting inside Typer could resolve to PowerShell.
    return install_callback(ctx, param, shell)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"spi {__version__}")
        raise typer.Exit()


def _emit_outcome(outcome: str, code: Optional[str], detail: str, **extra) -> None:
    """Print the machine-readable envelope for a `--json` service command.

    One compact line, printed last on stdout: unlike `spi status --json`,
    these commands show Rich command panels while they work, so consumers
    parse the final stdout line rather than the whole stream.
    """
    from .status import STATUS_API_VERSION

    payload: Dict[str, Any] = {
        "apiVersion": STATUS_API_VERSION,
        "outcome": outcome,
        "code": code,
        "detail": detail,
    }
    payload.update(extra)
    print(json.dumps(payload))


def _usage_error(message: str, output_json: bool) -> typer.Exit:
    """Report a refused invocation, as the envelope when `--json` asks for one."""
    if output_json:
        _emit_outcome("error", None, message)
    else:
        console.print(f"[error]{message}[/error]")
    return typer.Exit(code=1)


def _environment_facts() -> Dict[str, Any]:
    """Identity of the connected environment for confirmations; never raises."""
    from .deploy_record import DeployRecordError, environment_facts, read_deploy_record
    from .stack_version import collect_running_version

    running = collect_running_version()
    try:
        return environment_facts(read_deploy_record(required=False), running)
    except DeployRecordError:
        return environment_facts(None, running)


def _environment_label() -> str:
    from .deploy_record import environment_label

    return environment_label(_environment_facts())


def _verify_cluster(*, stderr: bool) -> str:
    """Run the cluster guard; with ``stderr`` its diagnosis stays off stdout."""
    if not stderr:
        return verify_spi_cluster()
    # Rich resolves sys.stdout on every print, so this moves the guard's console too.
    with contextlib.redirect_stdout(sys.stderr):
        return verify_spi_cluster()


def _guarded_context(output_json: bool) -> str:
    """Run the cluster guard, keeping the `--json` final-line contract.

    The guard prints its diagnosis and exits 1; a `--json` caller still needs
    the envelope as the last stdout line to classify the failure.
    """
    try:
        return verify_spi_cluster()
    except typer.Exit:
        if output_json:
            _emit_outcome("error", None, "cluster guard failed; see the log above")
        raise


@app.callback()
def main(
    version: Optional[bool] = typer.Option(
        None,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show the spi version and exit.",
    ),
    install_completion: Optional[bool] = typer.Option(
        None,
        "--install-completion",
        callback=_install_completion_callback,
        expose_value=False,
        help="Install completion for the current shell.",
    ),
    show_completion: Optional[bool] = typer.Option(
        None,
        "--show-completion",
        callback=show_callback,
        expose_value=False,
        help="Show completion for the current shell, to copy it or customize the installation.",
    ),
) -> None:
    """SPI Stack - deploy, monitor, and manage OSDU on Azure AKS Automatic."""


def _show_config(config: Config):
    table = Table(title="SPI Stack Deployment", border_style="cyan")
    table.add_column("Setting", style="cyan")
    table.add_column("Value", style="green")

    table.add_row("Profile", config.profile.value)
    if config.env:
        table.add_row("Environment", config.env)
    table.add_row("Cluster Name", config.cluster_name)
    table.add_row("Resource Group", config.resource_group)
    table.add_row("Location", config.location)
    table.add_row("Repository", config.repo_url)
    if config.repo_tag:
        table.add_row("Tag", config.repo_tag)
    else:
        table.add_row("Branch", config.repo_branch)
    table.add_row("Data Partitions", ", ".join(config.data_partitions))
    table.add_row("Key Vault", config.keyvault_name)
    table.add_row("Secret Vault", config.secret_vault_name)
    if config.profile is not Profile.BARE:
        table.add_row("Ingress Mode", config.ingress_mode.value)
        if config.ingress_mode == IngressMode.DNS and config.dns_zone:
            table.add_row("DNS Zone", f"{config.dns_zone} (rg: {config.dns_zone_rg})")

    aad_override = os.environ.get("AAD_CLIENT_ID", "").strip()
    if aad_override:
        table.add_row("AAD Client ID", f"{aad_override} [dim](env override)[/dim]")
    else:
        table.add_row("AAD Client ID", "[dim](default: UAMI client id)[/dim]")

    console.print(table)


def _show_next_steps(config: Config):
    console.print("\n[bold]Deployment initiated. Next steps:[/bold]")

    table = Table(border_style="dim")
    table.add_column("Action", style="cyan")
    table.add_column("Command", style="yellow")

    table.add_row("Watch progress", "kubectl get kustomizations -n osdu-flux --watch")
    if config.profile is not Profile.BARE:
        table.add_row("Check operators", "kubectl get pods -n foundation")
        table.add_row("Check middleware", "kubectl get pods -n platform")
        table.add_row("Check services", "kubectl get pods -n osdu")
    table.add_row("View status", "spi status")
    if config.profile is Profile.CORE:
        table.add_row("Load reference data", "spi load")
    table.add_row("Cleanup", f"spi down{config.env_flag}")

    console.print(table)


def _trigger_kustomization(name: str, requested_at: str) -> None:
    run_command(
        [
            "kubectl",
            "annotate",
            "--overwrite",
            f"kustomization/{name}",
            "-n",
            "osdu-flux",
            f"reconcile.fluxcd.io/requestedAt={requested_at}",
        ],
        description=f"Trigger Kustomization reconciliation ({name})",
        check=False,
    )


def _reset_helmrelease(namespace: str, name: str, requested_at: str) -> None:
    # helm-controller honors resetAt and forceAt only when they equal requestedAt.
    run_command(
        [
            "kubectl",
            "annotate",
            "--overwrite",
            f"helmrelease/{name}",
            "-n",
            namespace,
            f"reconcile.fluxcd.io/requestedAt={requested_at}",
            f"reconcile.fluxcd.io/resetAt={requested_at}",
            f"reconcile.fluxcd.io/forceAt={requested_at}",
        ],
        description=f"Reset stalled HelmRelease ({name})",
    )


def _kustomization_exists(name: str) -> bool:
    """Report whether a Kustomization is declared on this cluster.

    `--ignore-not-found` keeps genuine absence (a profile that never declares
    the resource) an empty result, while authorization errors, API timeouts,
    and context failures still abort instead of being read as "not present".
    """
    result = run_command(
        [
            "kubectl",
            "get",
            "kustomization",
            name,
            "-n",
            "osdu-flux",
            "--ignore-not-found",
            "-o",
            "name",
        ],
        description=f"Check Kustomization exists ({name})",
        display=False,
    )
    return bool(result.stdout.strip())


def _reconcile_kustomization(name: str) -> None:
    run_command(
        [
            "flux",
            "reconcile",
            "kustomization",
            name,
            "-n",
            "osdu-flux",
            "--timeout",
            "40m",
        ],
        description=f"Trigger and wait for Kustomization reconciliation ({name})",
    )


def _build_config(
    profile: Profile = Profile.CORE,
    env: str = "",
    repo_url: str = "https://github.com/Azure/osdu-spi-stack.git",
    branch: str = "main",
    tag: str = "",
    location: str = "westus3",
    data_partitions: Optional[List[str]] = None,
    ingress_mode: IngressMode = IngressMode.AZURE,
    dns_zone: str = "",
    ingress_prefix: str = "",
    acme_email: str = "",
    name_suffix: str = "",
) -> Config:
    return Config.from_env(
        env=env,
        name_suffix=name_suffix,
        profile=profile,
        repo_url=repo_url,
        repo_branch=branch,
        repo_tag=tag,
        location=location,
        data_partitions=data_partitions or ["opendes"],
        ingress_mode=ingress_mode,
        dns_zone=dns_zone,
        ingress_prefix=ingress_prefix,
        acme_email=acme_email,
    )


def _resolve_name_suffix(
    env: str,
    for_up: bool,
    requested_suffix: str | None = None,
) -> str:
    """Resolve the per-deployment name suffix from the resource group tag.

    The tag wins when present; an empty tag or a legacy unsuffixed Key Vault
    pins the environment to unsuffixed names; otherwise a suffix is minted.
    Only `up` persists the result, so `down` reads what is in Azure.
    """
    from .config import generate_name_suffix

    if not env:
        if requested_suffix is not None:
            raise typer.BadParameter("--name-suffix requires --env", param_hint="--name-suffix")
        return ""
    if requested_suffix is not None and requested_suffix != "":
        if not re.fullmatch(r"[a-z0-9]{5}", requested_suffix):
            raise typer.BadParameter(
                "must be exactly five lowercase alphanumeric characters",
                param_hint="--name-suffix",
            )

    from .azure_infra import detect_legacy_keyvault, read_rg_suffix_tag, write_rg_suffix_tag

    rg = f"spi-stack-{env}"
    existing = read_rg_suffix_tag(rg)
    if existing is not None:
        if requested_suffix is not None and requested_suffix != existing:
            raise typer.BadParameter(
                f"does not match the resource group's recorded suffix {existing!r}",
                param_hint="--name-suffix",
            )
        return existing

    # No tag: distinguish a legacy deployment from a fresh one.
    if detect_legacy_keyvault(rg, env):
        if requested_suffix:
            raise typer.BadParameter(
                "cannot be set on a legacy unsuffixed environment",
                param_hint="--name-suffix",
            )
        if for_up:
            write_rg_suffix_tag(rg, "")
        return ""

    suffix = requested_suffix if requested_suffix is not None else generate_name_suffix()
    if for_up:
        # A new RG is tagged by create_resource_group; an existing untagged
        # one is tagged now so subsequent runs are stable.
        rg_exists = run_command(
            ["az", "group", "exists", "--name", rg],
            description=f"Check resource group exists: {rg}",
            display=False,
            check=False,
        )
        if rg_exists.returncode == 0 and rg_exists.stdout.strip().lower() == "true":
            write_rg_suffix_tag(rg, suffix)
    return suffix


def _resolve_up_context(
    env: str,
    requested_suffix: str | None = None,
) -> Tuple[str, Dict[str, Any], Tuple[str, str]]:
    """Resolve read-only Azure identity state and permissions before suffix persistence."""
    from .azure_infra import _get_azure_account, _resolve_deployer_principal
    from .permissions import require_deploy_permissions

    account = _get_azure_account()
    deployer_principal = _resolve_deployer_principal(account)
    require_deploy_permissions(account, deployer_principal, Config.from_env(env).resource_group)
    name_suffix = _resolve_name_suffix(
        env,
        for_up=True,
        requested_suffix=requested_suffix,
    )
    return name_suffix, account, deployer_principal


@app.command()
def check(
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Validate the required CLI tools and the signed-in identity's Azure permissions."""
    from .checks import results_to_json, run_checks
    from .permissions import check_azure, print_azure_check

    results = run_checks()
    missing = sum(1 for r in results if not r["installed"])
    az_installed = any(r["name"] == "az" and r["installed"] for r in results)
    azure = check_azure(az_installed)
    failed = bool(missing) or not azure.ok

    if output_json:
        print(results_to_json(results, azure=azure.to_json()))
        raise typer.Exit(code=1 if failed else 0)

    table = Table(title="SPI Stack Prerequisites", border_style="cyan")
    table.add_column("Tool", style="cyan", min_width=10)
    table.add_column("Status", justify="center", min_width=8)
    table.add_column("Detail")

    for r in results:
        if r["installed"]:
            status = "[success]OK[/success]"
            detail = r["version"]
        else:
            status = "[error]MISSING[/error]"
            hint = r.get("install_cmd", "")
            detail = f"[info]{hint}[/info]" if hint else "[dim]no install hint[/dim]"
        table.add_row(r["name"], status, detail)

    console.print()
    console.print(table)

    installed = sum(1 for r in results if r["installed"])
    if missing == 0:
        console.print(f"\n[success]All {len(results)} tools available.[/success]")
    else:
        console.print(
            f"\n[warning]{installed}/{len(results)} installed, {missing} missing.[/warning]"
        )

    print_azure_check(azure)
    if failed:
        raise typer.Exit(code=1)


def _check_tag(tag: Optional[str], branch: Optional[str]) -> None:
    """Refuse a tag this process cannot deploy: with a branch, malformed, or another release."""
    if tag and branch is not None:
        raise typer.BadParameter(
            "--tag cannot be combined with an explicit --branch",
            param_hint="--tag",
        )
    if tag and not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise typer.BadParameter(
            "must match vX.Y.Z",
            param_hint="--tag",
        )
    if tag and __version__ == "0.0.0+source":
        raise typer.BadParameter(
            "requires the released spi wheel matching the requested tag",
            param_hint="--tag",
        )
    if tag and tag.removeprefix("v") != __version__:
        raise typer.BadParameter(
            f"requires spi {tag.removeprefix('v')}, but this process is spi {__version__}",
            param_hint="--tag",
        )


def _up_declaration(env: str, option: Optional[str]) -> Optional[Declared]:
    """The declaration that owns this environment: the option, or the locator its group retains.

    An option that names another file than the retained locator is refused,
    and a locator that cannot be loaded stops the run instead of provisioning
    the environment as undeclared.
    """
    from .environment import EnvironmentDeclarationError, fetch_declared, parse_locator
    from .onboard import OnboardError, read_group_tags, retained_locator

    resource_group = Config.from_env(env).resource_group
    try:
        retained = retained_locator(read_group_tags(resource_group, missing_ok=True))
        locator = parse_locator(option or retained) if option or retained else None
        if locator is None:
            return None
        if option and retained and not locator.same_file(parse_locator(retained)):
            raise typer.BadParameter(
                f"{resource_group} is already declared by {retained}",
                param_hint="--declaration",
            )
        declared = fetch_declared(locator)
    except (EnvironmentDeclarationError, OnboardError) as exc:
        console.print(f"\n[error]{exc}[/error]")
        raise typer.Exit(code=1)
    if declared.declaration.env != env:
        raise typer.BadParameter(
            f"{locator} declares env {declared.declaration.env!r}",
            param_hint="--env",
        )
    return declared


def _up_stack_file(path: Optional[Path], profile: Optional[Profile]) -> Optional[dict[str, str]]:
    """The sizing a stack file sets, or None to leave the environment's sizing alone."""
    from .environment import EnvironmentDeclarationError, load_stack_file

    if path is None:
        return None
    if profile not in (None, Profile.CORE):
        raise typer.BadParameter(
            "a stack file always builds on core; bare and minimal take none",
            param_hint="--profile",
        )
    try:
        return load_stack_file(path)
    except EnvironmentDeclarationError as exc:
        raise typer.BadParameter(str(exc), param_hint="--file") from exc


def _declared_value(flag: str, given: Any, declared: Any) -> Any:
    """The declared value; an explicit option that disagrees with it is refused."""
    if given is not None and given != declared:
        shown = getattr(declared, "value", declared)
        raise typer.BadParameter(
            f"conflicts with the declaration, which sets {shown}", param_hint=flag
        )
    return declared


@app.command()
def up(
    profile: Optional[Profile] = typer.Option(
        None,
        help="Deployment profile: core (default; middleware + OSDU services) or "
        "minimal (middleware only, no OSDU services), or bare "
        "(infra + activated GitOps only; no middleware).",
    ),
    env: str = typer.Option(..., "--env", help="Environment name (required, e.g. dev1, test)"),
    repo_url: str = typer.Option(
        "https://github.com/Azure/osdu-spi-stack.git",
        "--repo",
        help="Git repository URL",
    ),
    branch: Optional[str] = typer.Option(
        None,
        "--branch",
        help="Git branch. Defaults to main when --tag is not used.",
    ),
    tag: Optional[str] = typer.Option(
        None,
        "--tag",
        help="Immutable release tag for the GitOps source, e.g. v0.6.0.",
    ),
    location: Optional[str] = typer.Option(
        None,
        "--location",
        help="Azure region; westus3 by default (eastus2/centralus have shown API Server "
        "VNet Integration capacity constraints)",
    ),
    data_partitions: Optional[List[str]] = typer.Option(
        None, "--partition", help="Data partition names (can specify multiple)"
    ),
    ingress_mode: Optional[IngressMode] = typer.Option(
        None,
        "--ingress-mode",
        help="Ingress mode: azure (default; auto-FQDN + TLS) or dns (custom zone). "
        "Also honors SPI_INGRESS_MODE env var.",
    ),
    dns_zone: str = typer.Option(
        "",
        "--dns-zone",
        help="Azure DNS zone to use in dns mode. Auto-discovered from the current "
        "subscription if omitted and exactly one zone exists.",
    ),
    ingress_prefix: str = typer.Option(
        "",
        "--ingress-prefix",
        help="Hostname prefix used in dns mode. Defaults to the --env value.",
    ),
    acme_email: str = typer.Option(
        "",
        "--acme-email",
        help="Contact email for Let's Encrypt ACME account. Also honors SPI_ACME_EMAIL.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview Azure PaaS changes via Bicep what-if. Creates the resource group "
        "(required by what-if) but skips AKS, Kubernetes bootstrap, and GitOps.",
    ),
    refresh_images: Optional[bool] = typer.Option(
        None,
        "--refresh-images/--no-refresh-images",
        help="Refresh canonical service images, or preserve an existing image lock by default.",
    ),
    name_suffix: Optional[str] = typer.Option(
        None,
        "--name-suffix",
        help="Stable five-character resource-name suffix for a declared environment.",
    ),
    declaration: Optional[str] = typer.Option(
        None,
        "--declaration",
        help="Reviewed environment declaration as <owner>/<repo>:<path>, read from main. "
        "It supplies the provisioning options and the trusted forks; later runs reuse it.",
    ),
    stack_file: Optional[Path] = typer.Option(
        None,
        "--file",
        "-f",
        help="Stack file that builds on core. Its resources: section sizes services and "
        "middleware; without -f an existing sizing is left as it is.",
    ),
):
    """Provision Azure infrastructure and deploy the OSDU SPI stack."""
    # Argument errors surface before the first Azure read.
    _check_tag(tag, branch)
    sizing = _up_stack_file(stack_file, profile)
    declared = _up_declaration(env, declaration)
    if declared is not None:
        intent = declared.declaration
        if stack_file is not None:
            raise typer.BadParameter(
                f"{declared.locator} declares this environment; set resources: there",
                param_hint="--file",
            )
        if intent.profile is Profile.CORE:
            sizing = intent.sizing()
        if branch is not None:
            raise typer.BadParameter(
                f"conflicts with the declaration, which pins {intent.stack_version}",
                param_hint="--branch",
            )
        profile = _declared_value("--profile", profile, intent.profile)
        tag = _declared_value("--tag", tag, intent.stack_version)
        location = _declared_value("--location", location, intent.location)
        name_suffix = _declared_value("--name-suffix", name_suffix, intent.name_suffix)
        # bare deploys no ingress substrate, so its declared mode is not applied.
        if profile is not Profile.BARE:
            ingress_mode = _declared_value("--ingress-mode", ingress_mode, intent.ingress_mode)
    location = location or "westus3"
    _check_tag(tag, branch)
    resolved_branch = branch or "main"

    if profile is None:
        profile = Profile.CORE

    if profile is Profile.BARE:
        if ingress_mode is not None:
            raise typer.BadParameter(
                "profile 'bare' deploys no ingress substrate; this option is not supported",
                param_hint="--ingress-mode",
            )
        if dns_zone:
            raise typer.BadParameter(
                "profile 'bare' deploys no ingress substrate; this option is not supported",
                param_hint="--dns-zone",
            )
        resolved_ingress = IngressMode.AZURE
    else:
        resolved_ingress = resolve_ingress_mode(ingress_mode)

    title = "[bold]SPI Stack[/bold] - Azure-native OSDU Software Stack"
    if dry_run:
        title += "\n[warning]DRY RUN: previewing Bicep changes only[/warning]"
    else:
        title += "\nAKS Automatic + Azure PaaS + Flux CD GitOps"

    console.print(Panel(title, border_style="cyan"))
    check_prerequisites(PREREQ_TOOLS)

    # Resolve the deployer before suffix persistence so an identity failure
    # cannot mutate an existing untagged resource group.
    name_suffix, azure_account, deployer_principal = _resolve_up_context(
        env,
        requested_suffix=name_suffix,
    )

    config = _build_config(
        profile=profile,
        env=env,
        repo_url=repo_url,
        branch=resolved_branch,
        tag=tag or "",
        location=location,
        data_partitions=data_partitions,
        ingress_mode=resolved_ingress,
        dns_zone=dns_zone,
        ingress_prefix=ingress_prefix,
        acme_email=resolve_acme_email(acme_email),
        name_suffix=name_suffix,
    )
    # A preview provisions nothing, so it does not hand the environment to the declaration.
    if declared is not None and not dry_run:
        config.declaration_locator = str(declared.locator)

    _show_config(config)

    try:
        from .deploy import deploy_azure

        deploy_azure(
            config,
            dry_run=dry_run,
            refresh_images=refresh_images,
            azure_account=azure_account,
            deployer_principal=deployer_principal,
            declared=declared,
            sizing=sizing,
        )
        if dry_run:
            console.print(
                "\n[success]Dry-run complete. No AKS cluster or Kubernetes workloads "
                "were provisioned.[/success]"
            )
            console.print(
                "[dim]Federated credentials and anything that depends on the AKS OIDC "
                "issuer are skipped in the preview; a real run will add them.[/dim]\n"
            )
        else:
            _show_next_steps(config)
            console.print(
                "\n[success]SPI Stack deployment initiated. Flux is reconciling in the background.[/success]"
            )
            if config.repo_tag:
                console.print(
                    f"[dim]Environment is pinned to {config.repo_tag} with maintenance enabled. "
                    "Clear maintenance only after readiness and probes pass.[/dim]\n"
                )
            else:
                console.print(
                    f"[dim]Environment is pinned to the resolved commit on {config.repo_branch}. "
                    "Run 'spi reconcile' when you want the latest commit on the branch.[/dim]\n"
                )
    except Exception as e:
        console.print(f"\n[error]Deployment failed: {e}[/error]")
        raise typer.Exit(code=1)


def _stdin_is_tty() -> bool:
    return sys.stdin.isatty()


def _confirm_teardown(config: Config, *, purge: bool, force: bool) -> bool:
    """Gate destructive teardown. Only 'y'/'Y' proceeds; --force skips."""
    if force:
        return True
    if not _stdin_is_tty():
        console.print(
            "[error]spi down needs confirmation; pass --force when running "
            "non-interactively[/error]"
        )
        raise typer.Exit(code=1)

    rg = config.resource_group
    nodes = config.node_resource_group
    if purge:
        target = (
            f"resource group '{rg}' with its managed identities, the managed nodes group "
            f"'{nodes}', and the stack's role assignments outside the group "
            "(the ExternalDNS zone grant)"
        )
    else:
        target = (
            f"every resource in '{rg}' and the managed nodes group '{nodes}'; "
            "the managed identities and the group are kept"
        )
    console.print(f"\n[warning]This permanently deletes {target}.[/warning]")
    answer = typer.prompt("Type 'y' to confirm", default="", show_default=False)
    return answer.strip() in ("y", "Y")


@app.command()
def down(
    env: str = typer.Option(..., "--env", help="Environment name"),
    purge: bool = typer.Option(
        False,
        "--purge",
        help="Delete the resource group itself, including the managed identities",
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Skip the confirmation prompt (non-interactive)."
    ),
):
    """Tear down the environment's resources; managed identities survive unless --purge."""
    console.print(Panel("[bold]SPI Stack Cleanup[/bold]", border_style="cyan"))
    check_prerequisites(["az"])

    # Read-only, so the displayed config reflects what is in Azure.
    name_suffix = _resolve_name_suffix(env, for_up=False)
    config = _build_config(env=env, name_suffix=name_suffix)
    _show_config(config)

    if not _confirm_teardown(config, purge=purge, force=force):
        console.print("[dim]Teardown cancelled. Nothing was deleted.[/dim]")
        raise typer.Exit(code=1)

    from .teardown import TeardownError, purge_environment, teardown_environment

    try:
        if purge:
            purge_environment(config)
        else:
            teardown_environment(config)
    except TeardownError as exc:
        console.print(f"\n[error]{exc}[/error]")
        raise typer.Exit(code=1)


@app.command()
def connect(
    resource_group: str = typer.Option(
        ...,
        "--resource-group",
        help="Resource group containing the AKS cluster.",
    ),
    cluster: str = typer.Option(
        ...,
        "--cluster",
        help="AKS cluster name.",
    ),
):
    """Connect kubectl to an existing SPI Stack cluster."""
    check_prerequisites(["az", "kubectl", "kubelogin"])

    from .azure_infra import connect_cluster

    connect_cluster(resource_group, cluster)
    ctx = verify_spi_cluster()
    console.print(f"[success]Connected to SPI Stack cluster: {ctx}[/success]")


@app.command()
def info(
    show_secrets: bool = typer.Option(
        False, "--show-secrets", help="Display live Kubernetes credentials"
    ),
    show_apis: bool = typer.Option(
        False, "--show-apis", help="Expand the full OSDU API endpoint list"
    ),
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Show cluster access endpoints and optional credentials."""
    if show_secrets and output_json:
        raise typer.BadParameter(
            "--show-secrets cannot be combined with --json",
            param_hint="--json",
        )

    ctx = _verify_cluster(stderr=output_json)

    from .bootstrap import ClusterConfigError
    from .deploy_record import DeployRecordError
    from .info import render_info
    from .pins import PinError

    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")
    try:
        render_info(show_secrets=show_secrets, show_apis=show_apis, output_json=output_json)
    except (ClusterConfigError, DeployRecordError, PinError) as exc:
        if output_json:
            typer.echo(str(exc), err=True)
        else:
            console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)


@app.command()
def token(
    member: bool = typer.Option(
        False,
        "--member",
        help="Mint as the member identity: users, service user groups, and storage admin",
    ),
    no_access: bool = typer.Option(
        False, "--no-access", help="Mint as the no-access identity for 401 tests"
    ),
    me: bool = typer.Option(
        False, "--me", help="Print your own az token instead of minting as an identity"
    ),
    role: Optional[str] = typer.Option(
        None,
        "--role",
        metavar="SERVICE:ROLE",
        help="Mint as a service's test role identity, for example secret:ADMIN",
    ),
    resource: Optional[str] = typer.Option(
        None,
        "--resource",
        help="Token audience; defaults to azure.token_audience from spi info",
    ),
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Mint a bearer token as the deploy, member, no-access, or a role identity, or print your own.

    The deploy identity is the default. --me prints the signed-in person's
    token, which calls the APIs once 'spi users add --me' has made them a
    member. The token is written to stdout alone, so it composes:
    INTEGRATION_TESTER_ACCESS_TOKEN=$(spi token).
    """
    ctx = _verify_cluster(stderr=True)

    from .bootstrap import ClusterConfigError
    from .identity import IdentityError, person_token
    from .token import TokenError, mint_token

    error_console.print(f"  [dim]Cluster context: {ctx}[/dim]")
    if sum((member, no_access, me, bool(role))) > 1:
        error_console.print("[error]Choose one of --member, --no-access, --role, and --me.[/error]")
        raise typer.Exit(code=1)
    if me:
        try:
            person = person_token(resource)
        except (ClusterConfigError, IdentityError) as exc:
            error_console.print(f"[error]{exc}[/error]")
            raise typer.Exit(code=1)
        error_console.print(
            f"  [dim]Signed in as {person.user_id} ({person.claim}) for {person.audience}[/dim]"
        )
        if output_json:
            typer.echo(json.dumps(person.as_dict(), indent=2))
        else:
            typer.echo(person.access_token)
        return
    caller = "member" if member else "no_access" if no_access else "deploy"
    try:
        minted = mint_token(caller=caller, resource=resource, role=role or "")
    except (ClusterConfigError, TokenError) as exc:
        error_console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)
    error_console.print(
        f"  [dim]Minted as {minted.client_id} via {TESTER_NAMESPACE}/{minted.service_account} "
        f"for {minted.audience}[/dim]"
    )
    if output_json:
        typer.echo(json.dumps(minted.as_dict(), indent=2))
    else:
        typer.echo(minted.access_token)


def _source_checkout(source: str, output_json: bool = False) -> Path:
    checkout = Path(source).expanduser()
    if not checkout.is_dir():
        if output_json:
            raise _usage_error(f"--source {source} is not a directory.", output_json)
        raise typer.BadParameter(f"{source} is not a directory", param_hint="--source")
    return checkout


@app.command(
    "build",
    context_settings={"allow_extra_args": True},
)
def spi_build(
    ctx: typer.Context,
    service: str = typer.Argument(help="Service the checkout builds, for example partition."),
    source: str = typer.Option(
        ..., "--source", help="Checkout of the service's fork to build the image from."
    ),
    skip_maven: bool = typer.Option(
        False, "--skip-maven", help="Reuse the JAR already built in the checkout."
    ),
    jar: str = typer.Option(
        "",
        "--jar",
        help="Spring Boot JAR to package, relative to the checkout; needed only when the "
        "checkout builds more than one Azure JAR.",
    ),
    output_json: bool = typer.Option(
        False, "--json", help="Emit the outcome as a final machine-readable JSON line."
    ),
):
    """Build a service image from a checkout into this environment's registry.

    Maven builds the JAR on this machine and an ACR task packages it with the
    checkout's build/Dockerfile as <registry>/local/<service>. Tokens after --
    replace the Maven arguments. Nothing on the cluster changes; pin the
    digest with 'spi service pin <service> --image', or build and pin in one
    step with 'spi service pin <service> --source'.
    """
    if skip_maven and ctx.args:
        raise _usage_error("--skip-maven runs no Maven to take arguments.", output_json)
    checkout = _source_checkout(source, output_json)
    ctx_name = _guarded_context(output_json)
    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx_name}[/dim]")

    try:
        built = build_image(
            service, checkout, skip_maven=skip_maven, maven_arguments=list(ctx.args), jar=jar
        )
    except BuildError as exc:
        if output_json:
            _emit_outcome("error", None, str(exc), service=service)
        else:
            console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)

    if output_json:
        _emit_outcome(
            "built",
            None,
            f"{built.repository}:{built.tag}",
            service=service,
            image=built.reference,
            commit=built.commit,
            dirty=built.dirty,
            prebuilt=built.prebuilt,
        )
        return
    state = ""
    if built.dirty:
        state = " with uncommitted changes"
    elif built.prebuilt:
        state = ", packaging the JAR already there"
    console.print(f"  [success]{service}[/success] built from {built.commit[:12]}{state}:")
    # Unwrapped, so the reference copies as one token.
    console.print(f"  {built.reference}", soft_wrap=True)
    console.print(
        f"[dim]Pin with: spi service pin {service} --image {built.reference}[/dim]",
        soft_wrap=True,
    )


def _parse_overrides(values: List[str]) -> Dict[str, str]:
    overrides: Dict[str, str] = {}
    for value in values:
        name, sep, setting = value.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise typer.BadParameter(f"{value!r} is not NAME=VALUE", param_hint="--set")
        overrides[name] = setting
    return overrides


ALL_SUITES = "all"


class DagCaller(str, Enum):
    deploy = "deploy"
    me = "me"


def _inspect_suite(
    reports: Path,
    secrets: Collection[str],
    run: Optional[Mapping[str, Any]] = None,
    *,
    suite: str,
    bundle: Optional[Path],
    kept: set,
    unbundled: List[str],
) -> Optional[Dict[str, Any]]:
    """The facts of a run for its report; a report that cannot be built costs no verdict.

    With a ``bundle``, the suite's sources are set aside for the review before
    the run's directory is discarded. A suite whose sources could not be set
    aside is named in ``unbundled`` and keeps its facts.
    """
    from .suite_report import collect
    from .suite_review import add_suite

    kept.update(secrets)
    try:
        facts = collect(reports, secrets)
    except Exception as exc:  # noqa: BLE001
        _report_warning(f"No report for {suite}", exc)
        return None
    try:
        if bundle is not None:
            add_suite(bundle, suite, reports, facts, run)
    except Exception as exc:  # noqa: BLE001
        unbundled.append(suite)
        _report_warning(f"No review: the sources of {suite} could not be set aside", exc)
    return facts


def _report_warning(what: str, exc: object) -> None:
    from rich.markup import escape

    error_console.print(f"  [warning]{escape(what)}: {escape(str(exc))}[/warning]")


def _review_suites(
    service: str, suites: Dict[str, Dict[str, Any]], bundle: Path, secrets: Collection[str]
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    from rich.markup import escape

    """``(contract, review)`` for the report; either is None when it cannot be had."""
    from .info import collect_endpoint
    from .suite_contract import fetch_contract
    from .suite_review import review_suites

    contract = review = None
    try:
        contract = fetch_contract(collect_endpoint(service))
    except Exception as exc:  # noqa: BLE001
        _report_warning("No published contract", exc)
    try:
        review = review_suites(
            bundle,
            suites,
            contract,
            secrets,
            service=service,
            progress=lambda line: console.print(f"  [dim]{escape(line)}[/dim]"),
        )
    except Exception as exc:  # noqa: BLE001
        _report_warning("No review", exc)
    if review and review["unrecognized"]:
        _report_warning(
            "The review cited tests this run did not report; they are left out",
            review["unrecognized"],
        )
    if review and review.get("error"):
        _report_warning("No findings", review["error"])
    if review and review.get("classes_unread"):
        unread = review["classes_unread"]
        _report_warning(
            "Classes left unread",
            "; ".join(f"{name}: {reason}" if reason else name for name, reason in unread.items()),
        )
    if review and review.get("unmapped"):
        held = ", ".join(f"{suite} {version}" for suite, version in review["unmapped"].items())
        _report_warning(
            "No client map ships for os-core-test here, so no test is called covered", held
        )
    return contract, review


def _shared(results: List[Any], field: str) -> str:
    """What every suite ran at; nothing when a rollout came between two of them."""

    values = {getattr(result, field) for result in results}
    return values.pop() if len(values) == 1 else ""


def _write_suite_report(
    service: str,
    results: List[Any],
    environment: Dict[str, Any],
    bundle: Optional[Path],
    secrets: Collection[str],
) -> Optional[Path]:
    """Write the service's page and the scoreboard of the pages saved; return the page.

    Nothing that goes wrong here reaches the caller: the suites have their verdicts.
    """
    from datetime import datetime, timezone

    from .deploy_record import environment_label
    from .suite_page import PAGE_SCHEMA, SCOREBOARD_NAME, read_pages, render, render_scoreboard
    from .suite_report import report_folder, saved_pages, write

    reported = [result for result in results if result.report]
    if not reported:
        return None
    try:
        suites = [
            {
                **result.report,
                "name": result.suite,
                "passed": result.passed,
                "verdict": result.verdict,
                "provenance": f"{result.mode}, {result.label}" if result.label else result.mode,
                "image": result.image,
                "commit": result.commit,
            }
            for result in reported
        ]
        run = {
            "service": service,
            "commit": _shared(reported, "commit"),
            "environment": environment_label(environment),
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "cli": __version__,
        }
        facts: Dict[str, Any] = {"schema": PAGE_SCHEMA, "run": run, "suites": suites}
        if bundle is not None:
            facts["contract"], facts["review"] = _review_suites(
                service, {result.suite: result.report for result in reported}, bundle, secrets
            )
        try:
            drawn = render(facts)
        except Exception as exc:  # noqa: BLE001
            if not facts.get("review"):
                raise
            # The run's own facts still make a page when the review cannot be drawn.
            _report_warning("No review: it could not be drawn", exc)
            facts["contract"] = facts["review"] = None
            drawn = render(facts)
        folder = report_folder()
        page = write(drawn, folder, service, "+".join(s["name"] for s in suites))
    except Exception as exc:  # noqa: BLE001
        _report_warning("The report could not be written", exc)
        return None
    try:
        write(render_scoreboard(read_pages(saved_pages(folder)), run), folder, SCOREBOARD_NAME)
    except Exception as exc:  # noqa: BLE001
        _report_warning("The scoreboard could not be written", exc)
    return page


@app.command(
    "test",
    context_settings={"allow_extra_args": True},
)
def spi_test(
    ctx: typer.Context,
    service: str = typer.Argument(
        help="Service whose suite runs, or 'dags' for core Workflow and ingestion smoke."
    ),
    suites: List[str] = typer.Option(
        ["acceptance"],
        "--suite",
        help="Suite the descriptor declares; repeat it for several, or 'all' for every one.",
    ),
    source: Optional[str] = typer.Option(
        None,
        "--source",
        help="Run natively from this checkout's descriptor, resolver, and suite.",
    ),
    overrides: List[str] = typer.Option(
        [], "--set", help="NAME=VALUE the resolver takes over a fact; repeatable."
    ),
    report: bool = typer.Option(
        False, "--report", help="Write a one-page report of the run and open it; dags too."
    ),
    review: bool = typer.Option(
        False,
        "--review",
        help="Add an agent's reading of the suites to the report: what each test sends and "
        "checks, which contract rows it protects and how strongly, and which tests repeat an "
        "acceptance test. Implies --report.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show the command and variables a run would use, credentials left out, "
        "and run nothing.",
    ),
    env_file: Optional[str] = typer.Option(
        None,
        "--env-file",
        help="With --dry-run, write the variables to this file with their credentials, "
        "for an IDE run configuration.",
    ),
    output_json: bool = typer.Option(
        False, "--json", help="Emit the outcome as a final machine-readable JSON line."
    ),
    caller: Optional[DagCaller] = typer.Option(
        None, "--as", help="With 'dags', use deploy (default) or your own signed-in token (me)."
    ),
    partition: Optional[str] = typer.Option(
        None, "--partition", help="With 'dags', select a declared partition; defaults to primary."
    ),
    timeout: Optional[int] = typer.Option(
        None,
        "--timeout",
        min=1,
        help="With 'dags', seconds to wait per Workflow run (default 900).",
    ),
):
    """Run a service's suite as the commit this environment runs shipped it.

    By default the suite runs in the acceptance image recorded with the
    service's fork canonical, bound by that commit's own descriptor and
    resolver. Tokens after -- replace the suite's mavenArguments. Exit 0
    passed, 3 failed, 2 not run or discarded because the environment or
    service was not in a state to test, 1 not run for any other reason.
    --dry-run exits 0 once the suite is bound and gives no verdict.
    'spi test dags' runs Echo_DAG and Osdu_ingest through Workflow, then
    checks the ingested record's createUser. It retains the smoke record.
    """
    import tempfile

    from .testing import SuiteNotRun, run_suite

    if service == "dags":
        if source or overrides or review or env_file or ctx.args or suites != ["acceptance"]:
            raise _usage_error(
                "'spi test dags' takes --as, --partition, --timeout, --report, --dry-run and "
                "--json; descriptor, Maven and review options apply to service suites.",
                output_json,
            )
        if dry_run and report:
            raise _usage_error("--dry-run runs nothing to report on.", output_json)
        _test_core_dags(
            caller.value if caller else "deploy",
            partition,
            timeout or 900,
            dry_run,
            output_json,
            report,
        )
        return
    if caller is not None or partition is not None or timeout is not None:
        raise _usage_error(
            "--as, --partition and --timeout apply only to 'spi test dags'.", output_json
        )

    wanted = list(dict.fromkeys(suites))
    every = ALL_SUITES in wanted
    queue = ["acceptance"] if every else wanted
    if ctx.args and (every or len(queue) > 1):
        raise _usage_error("Arguments after -- replace one suite's; name one --suite.", output_json)
    if env_file and not dry_run:
        raise _usage_error("--env-file applies only to --dry-run.", output_json)
    if env_file and (every or len(queue) > 1):
        raise _usage_error("--env-file holds one suite's variables; name one --suite.", output_json)
    if dry_run and (report or review):
        raise _usage_error("--dry-run runs nothing to report on.", output_json)

    ctx_name = _guarded_context(output_json)
    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx_name}[/dim]")
    settings = _parse_overrides(overrides)
    checkout = _source_checkout(source, output_json) if source is not None else None

    if dry_run:
        _plan_suites(
            service, queue, every, checkout, settings, list(ctx.args), env_file, output_json
        )

    environment = _environment_facts()
    results: List[Any] = []
    refused: Optional[Tuple[str, SuiteNotRun]] = None
    kept: set = set()
    unbundled: List[str] = []
    with contextlib.ExitStack() as stack:
        bundle = None
        if review:
            try:
                held = tempfile.TemporaryDirectory(prefix="spi-review-")
                bundle = Path(stack.enter_context(held))
            except OSError as exc:
                _report_warning("No review: its sources have nowhere to be set aside", exc)
        while queue and refused is None:
            suite = queue.pop(0)
            inspect = None
            if report or review:
                inspect = partial(
                    _inspect_suite, suite=suite, bundle=bundle, kept=kept, unbundled=unbundled
                )
            try:
                result = run_suite(
                    service,
                    suite=suite,
                    checkout=checkout,
                    overrides=settings,
                    maven_arguments=list(ctx.args),
                    inspect=inspect,
                )
            except SuiteNotRun as exc:
                refused = (suite, exc)
                continue
            results.append(result)
            if every:
                ran = {done.suite for done in results}
                queue += [name for name in result.declared if name not in ran | set(queue)]
            if not output_json:
                _print_suite_result(result, environment)
        # The suites that ran keep their page when a later one is not run.
        reviewed = None if unbundled else bundle
        page = _write_suite_report(service, results, environment, reviewed, kept)

    several = len(results) + bool(refused) > 1
    extra: Dict[str, Any] = {"report": str(page)} if page else {}
    if several:
        extra["suites"] = [
            {
                "suite": result.suite,
                "outcome": "passed" if result.passed else "failed",
                "detail": result.verdict,
                "tests": result.tests,
                "image": result.image or None,
                "commit": result.commit or None,
            }
            for result in results
        ]
        if len({result.commit for result in results}) > 1 and not output_json:
            console.print(
                "  [warning]The suites ran at different commits: "
                "the service rolled out between them.[/warning]"
            )
    if page and not output_json:
        from .suite_report import show

        show(page)
        console.print(f"  Report: {page}")
    if refused is not None:
        suite, exc = refused
        if output_json:
            outcome = "refused" if exc.exit_code == 2 else "error"
            _emit_outcome(outcome, exc.code, str(exc), service=service, suite=suite, **extra)
        else:
            style = "warning" if exc.exit_code == 2 else "error"
            console.print(f"[{style}]{service} {suite} not run ({exc.code}): {exc}[/{style}]")
        raise typer.Exit(code=exc.exit_code)

    failed = [result for result in results if not result.passed]
    if output_json:
        first = results[0]
        _emit_outcome(
            "failed" if failed else "passed",
            None,
            "; ".join(f"{result.suite}: {result.verdict}" for result in results)
            if several
            else first.verdict,
            service=service,
            suite=None if several else first.suite,
            mode=first.mode,
            label=first.label or None,
            image=_shared(results, "image") or None,
            commit=_shared(results, "commit") or None,
            tests=None if several else first.tests,
            environment=environment,
            **extra,
        )
    raise typer.Exit(code=failed[0].exit_code if failed else 0)


def _test_core_dags(
    caller: str,
    partition: Optional[str],
    timeout: int,
    dry_run: bool,
    output_json: bool,
    report: bool = False,
) -> None:
    from rich.text import Text

    from .dag_testing import Trace, run_dags
    from .testing import SuiteNotRun

    ctx_name = _guarded_context(output_json)
    if not output_json:
        console.print(Text(f"  Cluster context: {ctx_name}"))

    def progress(message: str) -> None:
        (error_console if output_json else console).print(Text("  " + message))

    def written(smoke: Dict[str, Any]) -> Dict[str, Any]:
        page = _write_dag_report(smoke) if report else None
        if page is None:
            return {}
        if not output_json:
            from .suite_report import show

            show(page)
            console.print(Text(f"  Report: {page}"))
        return {"report": str(page)}

    trace = Trace()
    try:
        result = run_dags(
            caller=caller,
            partition=partition,
            timeout=timeout,
            dry_run=dry_run,
            progress=progress,
            trace=trace,
        )
    except SuiteNotRun as exc:
        outcome = "refused" if exc.exit_code == 2 else "error"
        if not output_json:
            console.print(Text(f"DAG smoke not run ({exc.code}): {exc}", style="error"))
        facts: Dict[str, Any] = {}
        extra: Dict[str, Any] = {}
        if trace.partition:
            facts = {
                "caller": {"as": trace.caller, "id": trace.user_id} if trace.caller else None,
                "partition": trace.partition,
                "environment": trace.environment,
                "checks": [],
                **trace.facts(),
            }
            extra = written({**facts, "outcome": outcome, "code": exc.code, "detail": str(exc)})
        elif report:
            _report_warning("No report", "the smoke was refused before a partition was selected")
        if output_json:
            _emit_outcome(outcome, exc.code, str(exc), check="core-dags", **facts, **extra)
        raise typer.Exit(code=exc.exit_code)
    if not output_json:
        table = Table(title=Text(f"Core DAG smoke: {result.partition} as {result.user_id}"))
        table.add_column("DAG")
        table.add_column("Outcome")
        table.add_column("Run")
        table.add_column("Record / detail", overflow="fold")
        for check in result.checks:
            table.add_row(
                check.dag, check.state, check.run_id or "-", Text(check.record_id or check.detail)
            )
        console.print(table)
        console.print(Text(result.detail))
    facts = result.facts()
    extra = written(
        {**facts, "outcome": result.outcome, "code": result.code, "detail": result.detail}
    )
    if output_json:
        _emit_outcome(result.outcome, result.code, result.detail, **facts, **extra)
    raise typer.Exit(code=result.exit_code)


def _write_dag_report(smoke: Dict[str, Any]) -> Optional[Path]:
    """Write the DAG smoke's page and return it; a failure here never changes the verdict."""
    from datetime import datetime, timezone

    from .dag_page import DAG_PAGE_SCHEMA, PAGE_KIND, render
    from .deploy_record import environment_label
    from .suite_report import report_folder, write

    try:
        environment = smoke.get("environment") or {}
        run = {
            "environment": environment_label(environment),
            "commit": (environment.get("running") or {}).get("commit") or "",
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "cli": __version__,
        }
        facts = {"kind": PAGE_KIND, "schema": DAG_PAGE_SCHEMA, "run": run, "smoke": smoke}
        return write(render(facts), report_folder(), PAGE_KIND, smoke["partition"])
    except Exception as exc:  # noqa: BLE001
        _report_warning("The report could not be written", exc)
        return None


def _plan_suites(
    service: str,
    queue: List[str],
    every: bool,
    checkout: Optional[Path],
    settings: Dict[str, str],
    maven_arguments: List[str],
    env_file: Optional[str],
    output_json: bool,
) -> NoReturn:
    """Bind each suite as a run would, show what it would start, and exit."""
    from .testing import SuiteNotRun, plan_suite, write_env_file

    def planned() -> List[Dict[str, Any]]:
        return [
            {
                "suite": plan.suite,
                "mode": plan.mode,
                "label": plan.label or None,
                "image": plan.image or None,
                "commit": plan.commit or None,
                "directory": plan.directory,
                "command": list(plan.command),
                "timeout_minutes": plan.timeout_minutes,
                "expires": plan.expires or None,
                "forwards": list(plan.forwards),
                "variables": plan.shown,
            }
            for plan in plans
        ]

    plans: List[Any] = []
    written = Path(env_file).expanduser() if env_file else None
    suite = ""
    try:
        while queue:
            suite = queue.pop(0)
            plan = plan_suite(
                service,
                suite=suite,
                checkout=checkout,
                overrides=settings,
                maven_arguments=maven_arguments,
                env_file=str(written or ""),
            )
            plans.append(plan)
            if every:
                seen = {done.suite for done in plans}
                queue += [name for name in plan.declared if name not in seen | set(queue)]
            if written:
                try:
                    write_env_file(written, plan.variables)
                except OSError as exc:
                    raise SuiteNotRun("env_file_unwritable", f"{written}: {exc}") from exc
            if not output_json:
                _print_suite_plan(plan, written)
    except SuiteNotRun as exc:
        if output_json:
            outcome = "refused" if exc.exit_code == 2 else "error"
            extra = {"suites": planned()} if plans else {}
            _emit_outcome(outcome, exc.code, str(exc), service=service, suite=suite, **extra)
        else:
            style = "warning" if exc.exit_code == 2 else "error"
            console.print(f"[{style}]{service} {suite} not planned ({exc.code}): {exc}[/{style}]")
        raise typer.Exit(code=exc.exit_code)
    if output_json:
        _emit_outcome(
            "planned",
            None,
            "dry run; no suite started",
            service=service,
            env_file=str(written) if written else None,
            suites=planned(),
        )
    raise typer.Exit(code=0)


def _print_suite_plan(plan: Any, written: Optional[Path]) -> None:

    from rich.console import Group
    from rich.text import Text

    def grid(rows: List[Tuple[str, str]]) -> Table:
        table = Table.grid(padding=(0, 2))
        table.add_column(style="dim", no_wrap=True)
        table.add_column(overflow="fold")
        for name, value in rows:
            table.add_row(Text(name), Text(value))
        return table

    provenance = f"{plan.mode}, {plan.label}" if plan.label else plan.mode
    where = "Image directory" if plan.image else "Directory"
    facts = [("Mode", provenance), ("Commit", plan.commit)]
    if plan.image:
        facts.append(("Image", plan.image))
    facts += [(where, plan.directory), ("Command", shlex.join(plan.command))]
    if plan.timeout_minutes:
        facts.append(("Timeout", f"{plan.timeout_minutes} minutes"))
    for forward in plan.forwards:
        facts.append(("Forward", f"{forward} (opened, with its CA trusted, when the suite runs)"))
    console.print(
        Panel(
            Group(grid(facts), Text(""), grid(list(plan.shown.items()))),
            title=f"{plan.service} {plan.suite}: dry run",
            border_style="cyan",
        )
    )
    console.print("  Nothing ran, so there is no verdict.")
    lasts = f" until {plan.expires}" if plan.expires else " until they expire"
    if written:
        console.print(
            Text(f"  Variables written to {written} with their credentials, valid{lasts}.")
        )
        if plan.vault_secrets:
            console.print(
                "  [warning]The file also holds vault secrets, which do not expire with "
                "the bearers.[/warning]"
            )
        console.print("  [warning]Keep that file out of version control.[/warning]")
    elif plan.shown != plan.variables:
        console.print(
            Text(f"  --env-file <path> writes these with their credentials, valid{lasts}.")
        )


def _print_suite_result(result: Any, environment: Dict[str, Any]) -> None:
    from .deploy_record import environment_label

    where = environment_label(environment)
    provenance = f"{result.mode}, {result.label}" if result.label else result.mode
    style = "success" if result.passed else "error"
    console.print(
        f"  [{style}]{result.service} {result.suite}[/{style}] on {where}: {result.verdict} "
        f"[dim]({provenance}, {result.image or result.commit})[/dim]"
    )


def _reconcile_declared_forks(target: Any, write: bool) -> None:
    from . import declared as _declared
    from . import onboard as _onboard

    # Only core deploys services a fork can back, so only core can declare forks.
    if target.profile != _onboard.REQUIRED_PROFILE:
        console.print(
            f"[info]Profile {target.profile or 'unknown'} deploys no OSDU services; "
            "there is no fork trust to reconcile.[/info]"
        )
        return
    _onboard.require_target(target)
    owner = _onboard.read_declared(
        target.resource_group, target.values.get("AZURE_SUBSCRIPTION_ID", ""), target.env
    )
    if owner is None:
        console.print(
            "[info]This environment has no declaration; its trust and canonical sources are "
            "the ones 'spi onboard' recorded.[/info]"
        )
        return
    result = _declared.build(target, owner)
    if not write:
        _declared.render(result)
        return
    _onboard.render_rows(result.rows, f"Observed against {owner.locator}")
    _declared.apply(result)
    console.print(f"[success]{target.env or 'Environment'} matches {owner.locator}.[/success]")


@app.command()
def onboard(
    service: Optional[str] = typer.Argument(
        None, help="Service the repository builds, for example partition"
    ),
    repo: Optional[str] = typer.Option(
        None, "--repo", help="Fork repository as <owner>/<name>; optional once trusted"
    ),
    write: bool = typer.Option(False, "--write", help="Apply the plan; default prints it"),
    skip_repo: bool = typer.Option(
        False,
        "--skip-repo",
        help="Leave the spi-stack environment rules, secrets and variables to the repository owner",
    ),
    org: Optional[str] = typer.Option(
        None, "--org", help="Stamp the five values at this GitHub organization instead"
    ),
    list_trusted: bool = typer.Option(False, "--list", help="Show trusted repositories"),
    remove: bool = typer.Option(False, "--remove", help="Revoke the service's repository"),
    canonical_source: Optional[str] = typer.Option(
        None,
        "--canonical-source",
        help="fork: the next image refresh follows the fork's main as a mirror; azure: it "
        "follows the service's Azure repository. Omitted keeps the recorded source.",
    ),
    reconcile_declared: bool = typer.Option(
        False,
        "--reconcile",
        help="Restore the trust and canonical sources the environment's declaration lists, "
        "and revoke what it does not; nothing to do on an undeclared environment.",
    ),
):
    """Trust a fork repository to deploy against the connected environment."""
    from . import onboard as _onboard

    if list_trusted and (
        service
        or repo
        or remove
        or write
        or org
        or skip_repo
        or canonical_source
        or reconcile_declared
    ):
        raise typer.BadParameter("--list takes no other options", param_hint="--list")
    if reconcile_declared and (service or repo or remove or org or skip_repo or canonical_source):
        raise typer.BadParameter(
            "cannot be combined with a service or its options", param_hint="--reconcile"
        )
    if remove and (repo or org or skip_repo or canonical_source):
        raise typer.BadParameter(
            "--remove takes only the service and --write", param_hint="--remove"
        )
    if canonical_source not in (None, _onboard.FORK_SOURCE, _onboard.AZURE_SOURCE):
        raise typer.BadParameter(
            f"expected {_onboard.FORK_SOURCE} or {_onboard.AZURE_SOURCE}",
            param_hint="--canonical-source",
        )
    if org and skip_repo:
        raise typer.BadParameter(
            "--org stamps GitHub values, which --skip-repo leaves alone", param_hint="--org"
        )
    if not list_trusted and not reconcile_declared and not service:
        raise typer.BadParameter("name the service to onboard", param_hint="SERVICE")

    ctx = verify_spi_cluster()
    console.print(f"  [dim]Cluster context: {ctx}[/dim]")

    from .bootstrap import ClusterConfigError
    from .deploy_record import DeployRecordError

    try:
        target = _onboard.load_target()
        if list_trusted:
            rows = _onboard.list_trust(target)
            if rows:
                _onboard.render_rows(rows, f"Trusted repositories on {target.env or 'environment'}")
            else:
                console.print("[info]No repository is trusted on this environment yet.[/info]")
            return
        if reconcile_declared:
            _reconcile_declared_forks(target, write)
            return
        assert service is not None
        if remove:
            plan = _onboard.plan_remove(target, service)
        else:
            plan = _onboard.plan_onboard(
                target,
                service,
                (repo or "").strip(),
                org=(org or "").strip(),
                skip_repo=skip_repo,
                canonical_source=canonical_source or "",
            )
        if not write:
            _onboard.render_plan(plan)
            return
        rows = _onboard.apply_plan(plan)
        if remove:
            _onboard.render_rows(rows, f"Trust removed for {service}")
            return
        _onboard.render_rows(rows, f"{service} onboarded from {plan.repo}")
        console.print(
            "\n[info]The first workflow run in the fork's spi-stack environment proves the "
            "credential; onboard cannot mint the fork's OIDC token itself.[/info]"
        )
        if plan.promotion:
            console.print(
                f"[info]{service} runs its current image until 'spi service refresh "
                f"{service}' resolves {plan.promotion}.[/info]"
            )
    except (_onboard.OnboardError, PinError, ClusterConfigError, DeployRecordError) as exc:
        console.print(f"\n[error]{exc}[/error]")
        raise typer.Exit(code=1)


@app.command()
def status(
    watch: bool = typer.Option(False, "--watch", "-w", help="Continuous refresh"),
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Show deployment health and reconciliation progress."""
    if watch and output_json:
        raise typer.BadParameter(
            "--watch cannot be combined with --json",
            param_hint="--json",
        )

    ctx = _verify_cluster(stderr=output_json)

    from .status import StatusError, collect_status, render_status, status_exit_code, watch_status

    if watch:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")
        watch_status()
        return

    if output_json:
        try:
            snapshot = collect_status()
        except StatusError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1)
        print(json.dumps(snapshot.to_dict(), indent=2))
        raise typer.Exit(code=status_exit_code(snapshot))

    console.print(f"  [dim]Cluster context: {ctx}[/dim]")
    try:
        render_status()
    except StatusError as exc:
        console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)


@maintenance_app.command("set")
def maintenance_set():
    """Prevent deploys while lifecycle maintenance is in progress."""
    verify_spi_cluster()

    from .deploy_record import DeployRecordError, set_maintenance

    try:
        set_maintenance(True)
    except DeployRecordError as exc:
        console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)
    console.print("[warning]Environment maintenance enabled.[/warning]")


@maintenance_app.command("clear")
def maintenance_clear():
    """Allow deploys after readiness and probes have passed."""
    verify_spi_cluster()

    from .deploy_record import DeployRecordError, set_maintenance

    try:
        set_maintenance(False)
    except DeployRecordError as exc:
        console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)
    console.print("[success]Environment maintenance cleared.[/success]")


class UserRole(str, Enum):
    viewer = "viewer"
    editor = "editor"
    admin = "admin"
    ops = "ops"


_USERS_MEMBER_HELP = "The id the mesh gives the person's token, usually their sign-in address"
_USERS_PARTITION_HELP = "Limit to one partition; every partition by default"


def _users_fail(message: str, output_json: bool, code: int = 1) -> typer.Exit:
    """Report a users failure off stdout under `--json`, which carries only the document."""
    if output_json:
        typer.echo(message, err=True)
    else:
        console.print(f"[error]{message}[/error]")
    return typer.Exit(code=code)


def _users_target(member: Optional[str], me: bool, output_json: bool) -> None:
    if bool(member) == me:
        raise _users_fail("Give either --me or one member id.", output_json)


@users_app.command("add")
def users_add(
    member: Optional[str] = typer.Argument(None, help=_USERS_MEMBER_HELP),
    me: bool = typer.Option(False, "--me", help="Add yourself, then verify with your own token"),
    role: UserRole = typer.Option(
        UserRole.admin, "--role", "-r", help="The role to set; replaces any role held"
    ),
    partition: Optional[str] = typer.Option(None, "--partition", help=_USERS_PARTITION_HELP),
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Set a person's role so their own token can call the OSDU APIs.

    With --me the member id is read from your az token and the result is
    verified with that token. An id given for someone else is stored as
    typed and cannot be verified.
    """
    _users_target(member, me, output_json)
    ctx = _verify_cluster(stderr=output_json)

    from .bootstrap import ClusterConfigError
    from .identity import IdentityError, person_token
    from .status import STATUS_API_VERSION
    from .token import TokenError, mint_token
    from .users import VERIFY_TIMEOUT, UsersError, add_user, load_environment, select_partitions
    from .users import verify as verify_person

    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")
    try:
        env = load_environment()
        partitions = select_partitions(env, partition)
        person = person_token() if me else None
        member_id = person.user_id if person else str(member)
        deploy = mint_token(caller="deploy")
        result = add_user(env, deploy.access_token, member_id, role.value, partitions)
    except UsersError as exc:
        raise _users_fail(str(exc), output_json, code=2 if exc.code == "seeded_identity" else 1)
    except (ClusterConfigError, IdentityError, TokenError) as exc:
        raise _users_fail(str(exc), output_json)

    previous = result["previousRole"]
    if not output_json:
        source = f"{person.claim}, from your az token" if person else "as given"
        changed = previous and previous != role.value
        console.print(f"  Member: {member_id} [dim]({source})[/dim]")
        console.print(f"  Role:   {f'{previous} -> {role.value}' if changed else role.value}\n")
        for name, changes in result["partitions"].items():
            for group, change in changes.items():
                console.print(f"  {name}  {change:<8} {group}")
        console.print()

    verified = None
    if person:
        try:
            if output_json:
                verified = verify_person(env, person.access_token, partitions[0])
            else:
                with console.status("Verifying with your token..."):
                    verified = verify_person(env, person.access_token, partitions[0])
        except UsersError as exc:
            raise _users_fail(str(exc), output_json)

    if output_json:
        document = {
            "apiVersion": STATUS_API_VERSION,
            "member": member_id,
            "claim": person.claim if person else None,
            "role": role.value,
            "previousRole": previous,
            "previousRoles": result["previousRoles"],
            "partitions": result["partitions"],
            "verified": verified,
        }
        typer.echo(json.dumps(document, indent=2))
    if person is None or verified is None:
        if not output_json:
            console.print(
                f"  [warning]not verified[/warning]: only {member_id} can prove this id "
                "matches their token."
            )
            console.print(
                f"  They can confirm with: [cyan]spi users add --me --role {role.value}[/cyan]"
            )
        return
    if verified["ok"]:
        if not output_json:
            console.print(
                f"  [success]verified[/success] your token calls OSDU APIs "
                f"({verified['groups']} groups)"
            )
        return
    if verified["layer"] == "mesh":
        message = (
            f"The mesh refused your token ({verified['status']}: {verified['detail']}). "
            "Membership is not the cause; check the token audience against 'spi info'."
        )
    else:
        message = (
            f"Entitlements still refuses your token after {VERIFY_TIMEOUT:.0f} s "
            f"({verified['status']}). The membership was written for {member_id} "
            f"({person.claim}), so the mesh is giving your token a different id."
        )
    raise _users_fail(message, output_json)


@users_app.command("list")
def users_list(
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Show every member of each partition with its kind and role."""
    ctx = _verify_cluster(stderr=output_json)

    from .bootstrap import ClusterConfigError
    from .identity import IdentityError, person_token
    from .status import STATUS_API_VERSION
    from .token import TokenError, mint_token
    from .users import UsersError, list_users, load_environment

    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")
    try:
        env = load_environment()
        listing = list_users(env, mint_token(caller="deploy").access_token)
    except (ClusterConfigError, TokenError, UsersError) as exc:
        raise _users_fail(str(exc), output_json)
    try:
        person = person_token()
    except (ClusterConfigError, IdentityError):
        person = None

    you = person.user_id.lower() if person else None
    missing = [
        name for name, rows in listing.items() if you not in {row["member"].lower() for row in rows}
    ]
    for rows in listing.values():
        for row in rows:
            row["you"] = row["member"].lower() == you

    if output_json:
        document = {
            "apiVersion": STATUS_API_VERSION,
            "partitions": listing,
            "you": {"member": person.user_id, "claim": person.claim, "isMember": not missing}
            if person
            else None,
        }
        typer.echo(json.dumps(document, indent=2))
        return

    for name, rows in listing.items():
        table = Table(title=f"Members of {name}")
        table.add_column("Member", overflow="fold")
        for column in ("Kind", "Role", "Groups"):
            table.add_column(column)
        for row in rows:
            groups = row["groups"]
            shown = ", ".join(groups[:2]) + (f" (+{len(groups) - 2})" if len(groups) > 2 else "")
            label = f"{row['member']} (you)" if row["you"] else row["member"]
            table.add_row(label, row["kind"], row["role"], shown)
        if person and name in missing:
            table.add_row(
                f"{person.user_id} (you)",
                "user",
                "none",
                "[warning]cannot call OSDU APIs[/warning]",
            )
        console.print(table)
    if person and missing:
        console.print("  Add yourself with: [cyan]spi users add --me[/cyan]")


@users_app.command("remove")
def users_remove(
    member: Optional[str] = typer.Argument(None, help=_USERS_MEMBER_HELP),
    me: bool = typer.Option(False, "--me", help="Remove yourself"),
    partition: Optional[str] = typer.Option(None, "--partition", help=_USERS_PARTITION_HELP),
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Remove a person from every group. The seeded identities are refused."""
    _users_target(member, me, output_json)
    ctx = _verify_cluster(stderr=output_json)

    from .bootstrap import ClusterConfigError
    from .identity import IdentityError, person_token
    from .status import STATUS_API_VERSION
    from .token import TokenError, mint_token
    from .users import UsersError, load_environment, remove_user, select_partitions

    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")
    try:
        env = load_environment()
        partitions = select_partitions(env, partition)
        member_id = person_token().user_id if me else str(member)
        outcome = remove_user(env, mint_token(caller="deploy").access_token, member_id, partitions)
    except UsersError as exc:
        raise _users_fail(str(exc), output_json, code=2 if exc.code == "seeded_identity" else 1)
    except (ClusterConfigError, IdentityError, TokenError) as exc:
        raise _users_fail(str(exc), output_json)

    if output_json:
        document = {"apiVersion": STATUS_API_VERSION, "member": member_id, "partitions": outcome}
        typer.echo(json.dumps(document, indent=2))
        return
    for name, change in outcome.items():
        console.print(f"  {name}  {change:<8} {member_id}")


@app.command()
def load(
    dataset: Optional[List[str]] = typer.Option(
        None, "--dataset", "-d", help="A load to run; repeatable. The default set when omitted"
    ),
    partition: Optional[str] = typer.Option(
        None, "--partition", help="Limit to one partition; every partition by default"
    ),
    force: bool = typer.Option(False, "--force", help="Run a load again although it is complete"),
    show_status: bool = typer.Option(False, "--status", help="Show the loads and change nothing"),
    no_wait: bool = typer.Option(False, "--no-wait", help="Start the Jobs and return"),
    output_json: bool = typer.Option(False, "--json", help="Machine-readable JSON output"),
):
    """Load schemas and reference data, each from the source the environment pins.

    Exit 0 when every selected load is complete or was left running with
    --no-wait, 1 when a load failed, 2 when it was refused before anything
    changed.
    """
    ctx = _verify_cluster(stderr=output_json) if show_status else _guarded_context(output_json)

    from .loads import (
        LoadError,
        current_facts,
        loads_table,
        read_registry,
        read_target,
        run_loads,
    )
    from .pins import PinError
    from .status import STATUS_API_VERSION

    def fail(code: str, message: str, exit_code: int) -> typer.Exit:
        if show_status and output_json:
            typer.echo(message, err=True)
        elif output_json:
            _emit_outcome("refused" if exit_code == 2 else "error", code, message)
        else:
            console.print(f"[error]{message}[/error]")
        return typer.Exit(code=exit_code)

    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")
    try:
        registry = read_registry()
        if registry is None:
            raise fail(
                "no_registry",
                "This environment delivers no load registry: its profile runs no OSDU "
                "services, or its stack version predates 'spi load'.",
                2,
            )
        target = read_target()
        if show_status:
            facts = current_facts(registry, target)
            if output_json:
                document = {"apiVersion": STATUS_API_VERSION, "loads": facts}
                typer.echo(json.dumps(document, indent=2))
            else:
                console.print(loads_table(facts))
            return
        console.print(f"  Environment: {_environment_label()}")
        run_loads(registry, target, dataset or [], partition, force, not no_wait)
        facts = current_facts(registry, target)
    except LoadError as exc:
        raise fail(exc.code, str(exc), 2 if exc.refused else 1)
    except PinError as exc:
        raise fail("read_failed", str(exc), 1)
    if output_json:
        _emit_outcome("ok", None, "", loads=facts)


@app.command()
def reconcile(
    suspend: bool = typer.Option(False, "--suspend", help="Freeze: stop Flux auto-reconciliation"),
    resume: bool = typer.Option(
        False, "--resume", help="Unfreeze: resume Flux auto-reconciliation"
    ),
    refresh_images: bool = typer.Option(
        False,
        "--refresh-images",
        help="Resolve current service images, from Azure or the mirror each service follows, "
        "and update osdu-image-lock before reconciling.",
    ),
):
    """Force Flux to reconcile the git source and stack."""
    import datetime

    from .status import StatusError, resettable_helmreleases

    if suspend and resume:
        console.print("[error]Cannot use --suspend and --resume together.[/error]")
        raise typer.Exit(code=1)
    if refresh_images and (suspend or resume):
        console.print(
            "[error]--refresh-images cannot be combined with --suspend or --resume.[/error]"
        )
        raise typer.Exit(code=1)

    ctx = verify_spi_cluster()
    console.print(f"  [dim]Cluster context: {ctx}[/dim]")

    if suspend:
        console.print("\n[bold]Suspending GitRepository...[/bold]")
        run_command(
            [
                "kubectl",
                "patch",
                "gitrepository",
                "osdu-spi-stack-system",
                "-n",
                "osdu-flux",
                "-p",
                '{"spec":{"suspend":true}}',
                "--type=merge",
            ],
            description="Suspend GitRepository (freeze reconciliation)",
        )
        console.print("[warning]GitRepository suspended.[/warning]")
        console.print("[dim]Run 'spi reconcile --resume' to unfreeze.[/dim]")
        return

    # spi-namespaces substitutes ISTIO_REVISION from spi-cluster-config and
    # gates every layer above it, so the ConfigMap is refreshed before any
    # commit is applied; a stale or missing revision stalls the whole tree.
    console.print("\n[bold]Refreshing cluster config for Flux substitution...[/bold]")
    create_istio_revision_configmap()
    refresh_spi_init_values()

    # A branch-tracking cluster takes new services here; a refresh rewrites the whole lock below.
    if not refresh_images:
        from .deploy import backfill_lock_entries

        try:
            lock = read_lock(required=False)
            if lock is not None:
                backfill_lock_entries(lock, trusted_canonical_sources(lock))
        except ImageResolutionError:
            raise typer.Exit(code=1)
        except PinError as exc:
            console.print(f"[error]Unable to add missing services to the image lock: {exc}[/error]")
            raise typer.Exit(code=1)

    if resume:
        console.print("\n[bold]Resuming GitRepository...[/bold]")
        run_command(
            [
                "kubectl",
                "patch",
                "gitrepository",
                "osdu-spi-stack-system",
                "-n",
                "osdu-flux",
                "-p",
                '{"spec":{"suspend":false}}',
                "--type=merge",
            ],
            description="Resume GitRepository (unfreeze reconciliation)",
        )
        console.print("[success]GitRepository resumed.[/success]")
        return

    if refresh_images:
        console.print("\n[bold]Resolving OSDU service images...[/bold]")
        try:
            lock = read_lock(required=False)
            sources = trusted_canonical_sources(lock) if lock else {}
            resolved = resolve_image_lock(sources=sources)
        except (ImageResolutionError, PinError) as exc:
            console.print(f"[error]Unable to resolve OSDU service images: {exc}[/error]")
            raise typer.Exit(code=1)

        for name, image in resolved.items():
            console.print(
                f"  [success]{name}[/success] -> {image.repository.split('/')[-1]}:{image.tag[:12]}"
            )

        try:
            pins = apply_image_lock(
                resolved,
                description="Refresh the osdu-image-lock ConfigMap",
            )
        except PinError as exc:
            console.print(f"[error]{exc}[/error]")
            console.print(
                "[error]Refusing to refresh the image lock while pin state is "
                "unreadable; a refresh could silently revert an active pin.[/error]"
            )
            raise typer.Exit(code=1)
        display_result("osdu-image-lock ConfigMap updated")
        for name, pin in sorted(pins.items()):
            console.print(
                f"  [warning]{name} stays pinned to {describe_pin(pin)}; "
                f"release with 'spi service reset {name}'[/warning]"
            )

    if get_suspend_status():
        console.print(
            Panel(
                "[bold yellow]GitRepository is currently SUSPENDED.[/bold yellow]\n"
                "This reconcile is a one-shot trigger; Flux will not auto-reconcile future commits.\n"
                "[dim]Use --resume to unfreeze, or --suspend to re-freeze after.[/dim]",
                border_style="yellow",
            )
        )

    ts = datetime.datetime.now().isoformat()
    console.print("\n[bold]Reconciling...[/bold]")

    run_command(
        [
            "kubectl",
            "annotate",
            "--overwrite",
            "gitrepository/osdu-spi-stack-system",
            "-n",
            "osdu-flux",
            f"reconcile.fluxcd.io/requestedAt={ts}",
        ],
        description="Trigger GitRepository reconciliation",
    )

    try:
        resettable = resettable_helmreleases()
    except StatusError as exc:
        console.print(f"[error]Could not check for stalled HelmReleases: {exc}[/error]")
        raise typer.Exit(code=1)
    if resettable:
        names = ", ".join(name for _namespace, name in resettable)
        console.print(f"\n[bold]Resetting HelmReleases that exhausted retries:[/bold] {names}")
        for namespace, name in resettable:
            _reset_helmrelease(namespace, name, ts)

    for name in [
        "osdu-spi-stack",
        "osdu-spi-stack-system-stack",
        "stack",
    ]:
        _trigger_kustomization(name, ts)

    core_kustomizations = [
        "spi-osdu-services",
        "spi-osdu-schema-load",
        "spi-osdu-reference",
    ]

    if refresh_images:
        # Schema-service must run the new tag before schema-load is recreated
        # against it, and schema-load must finish before reference re-seeds.
        console.print(
            "\n[bold]Waiting for image refresh to propagate in dependency order...[/bold]"
        )
        for name in core_kustomizations:
            if not _kustomization_exists(name):
                console.print(f"  [dim]Skipping {name} (not present in this profile).[/dim]")
                continue
            _reconcile_kustomization(name)
    else:
        for name in core_kustomizations:
            _trigger_kustomization(name, ts)

    console.print("[success]Reconciliation triggered.[/success]")


@service_app.command("pin")
def service_pin(
    service: str = typer.Argument(help="Service name, e.g. schema (see 'spi service list')."),
    image: Optional[str] = typer.Option(
        None,
        "--image",
        help="Fork-built GHCR image, or this environment's local build, as "
        "<repository>@sha256:<digest>; tags are rejected.",
    ),
    source: Optional[str] = typer.Option(
        None,
        "--source",
        help="Build this checkout into the environment's registry, pin it, and wait for "
        "the rollout.",
    ),
    skip_maven: bool = typer.Option(
        False, "--skip-maven", help="With --source: reuse the JAR already built in the checkout."
    ),
    jar: str = typer.Option(
        "",
        "--jar",
        help="With --source: the Spring Boot JAR to package, relative to the checkout.",
    ),
    ephemeral: bool = typer.Option(
        False,
        "--ephemeral",
        help="Mark the pin CI-owned so the stale sweep may reclaim it (requires --run-id).",
    ),
    run_id: str = typer.Option(
        "", "--run-id", help="Owning GitHub Actions run id; required with --ephemeral."
    ),
    source_repo: str = typer.Option(
        "", "--source-repo", help="Repository that built the image, as <org>/<repo>."
    ),
    source_sha: str = typer.Option("", "--source-sha", help="Commit the image was built from."),
    source_run_url: str = typer.Option(
        "", "--source-run-url", help="Workflow run URL, recorded for display only."
    ),
):
    """Pin a service to a fork-built GHCR digest or a local build."""
    if sum(option is not None for option in (image, source)) != 1:
        console.print("[error]Provide exactly one of --image or --source.[/error]")
        raise typer.Exit(code=1)
    provenance = run_id or source_repo or source_sha or source_run_url
    if image is None and (ephemeral or provenance):
        console.print(
            "[error]--ephemeral and --run-id/--source-* apply only to --image pins.[/error]"
        )
        raise typer.Exit(code=1)
    if not ephemeral and provenance:
        console.print("[error]--run-id and --source-* require --ephemeral.[/error]")
        raise typer.Exit(code=1)
    if (skip_maven or jar) and source is None:
        console.print("[error]--skip-maven and --jar apply only to --source pins.[/error]")
        raise typer.Exit(code=1)
    checkout = _source_checkout(source) if source is not None else None

    ctx = verify_spi_cluster()
    console.print(f"  [dim]Cluster context: {ctx}[/dim]")

    if checkout is not None:
        # Refused before Maven runs, so a pin the environment would not take costs no build.
        try:
            require_local_pinnable(service)
            built = build_image(service, checkout, skip_maven=skip_maven, jar=jar)
        except (PinError, BuildError) as exc:
            console.print(f"[error]{exc}[/error]")
            raise typer.Exit(code=1)
        image, source_sha = built.reference, built.source_sha

    assert image is not None
    try:
        applied = pin_service_image(
            service,
            image,
            ephemeral=ephemeral,
            run_id=run_id,
            source_repo=source_repo,
            source_sha=source_sha,
            source_run_url=source_run_url,
        )
    except (PinError, ImageResolutionError) as exc:
        console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)
    pin = dict(applied)[service]
    marker = f" (ephemeral, run {pin.run_id})" if pin.ephemeral else ""
    if pin.origin == LOCAL_ORIGIN:
        marker = f" ({local_build(pin)})"
    console.print(
        f"  [success]{service}[/success] pinned to {pin.digest[:19]}{marker} "
        f"on {_environment_label()}"
    )
    for name, paired in applied:
        if name != service:
            console.print(
                f"  [success]{name}[/success] paired to {paired.digest[:19]} from the same commit"
            )
    if pin.ephemeral and service == SCHEMA_SERVICE_NAME and len(applied) == 1:
        console.print(
            f"  [dim]{SCHEMA_LOAD_SERVICE_NAME} stays canonical: the fork published "
            "no loader image for this commit[/dim]"
        )
    if pin.ephemeral:
        console.print(f"[dim]Release with: spi service reset {service} --if-run {pin.run_id}[/dim]")
    else:
        console.print(f"[dim]Release with: spi service reset {service}[/dim]")
    if checkout is not None:
        _await_local_rollout(service, image, source or "")


def _await_local_rollout(service: str, image: str, source: str) -> None:
    """Hold a build-and-pin until the cluster runs the digest, so the next step can test it."""
    console.print(f"  [dim]Waiting for {service} to run the build...[/dim]")
    try:
        result = await_service_image(service, image)
    except VerifyError as exc:
        console.print(
            f"[error]{service} is pinned but does not run the build ({exc.code}): {exc}[/error]"
        )
        raise typer.Exit(code=2)
    except PinError as exc:
        console.print(
            f"[error]{service} is pinned, but the rollout could not be read: {exc}[/error]"
        )
        raise typer.Exit(code=1)
    console.print(f"  [success]{service}[/success] runs the build in pod {result.pod}")
    console.print(
        f"Test with: spi test {service} --source {shlex.quote(source)}",
        style="dim",
        markup=False,
    )


@service_app.command("verify")
def service_verify(
    service: str = typer.Argument(help="Service whose Deployment must run the digest."),
    image: str = typer.Option(
        ..., "--image", help="Expected image as <repository>@sha256:<digest>."
    ),
    deployment: Optional[str] = typer.Option(
        None,
        "--deployment",
        envvar="K8S_DEPLOYMENT_NAME",
        help="Deployment name; defaults to osdu-<service>.",
    ),
    container: Optional[str] = typer.Option(
        None,
        "--container",
        envvar="K8S_CONTAINER_NAME",
        help="Container name; defaults to the deployment name.",
    ),
    output_json: bool = typer.Option(
        False, "--json", help="Emit the outcome as a final machine-readable JSON line."
    ),
):
    """Assert the Deployment pod template and a running pod carry the digest.

    Exit 0 when verified, 2 with a typed reason when the workload does not
    provably run the digest, 1 when the cluster is unreachable.
    """
    ctx = _guarded_context(output_json)
    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")

    try:
        result = verify_service_image(service, image, deployment=deployment, container=container)
    except VerifyError as exc:
        if output_json:
            _emit_outcome("failed", exc.code, str(exc))
        else:
            console.print(f"[error]verify failed ({exc.code}): {exc}[/error]")
        raise typer.Exit(code=2)
    except (PinError, ImageResolutionError) as exc:
        if output_json:
            _emit_outcome("error", None, str(exc))
        else:
            console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)

    detail = f"{result.deployment} pod {result.pod} runs {result.image_id}"
    environment = _environment_facts()
    if output_json:
        _emit_outcome(
            "verified",
            None,
            detail,
            deployment=result.deployment,
            container=result.container,
            pod=result.pod,
            imageId=result.image_id,
            environment=environment,
        )
        return
    from .deploy_record import environment_label

    console.print(
        f"  [success]{service}[/success] verified on {environment_label(environment)}: {detail}"
    )


@service_app.command("reset")
def service_reset(
    service: Optional[str] = typer.Argument(None, help="Pinned service name to release."),
    if_run: Optional[str] = typer.Option(
        None,
        "--if-run",
        help="Only reset while the live pin belongs to this workflow run; "
        "a non-matching pin is left standing (exit 2).",
    ),
    ephemeral: bool = typer.Option(
        False, "--ephemeral", help="With --stale-only: sweep abandoned ephemeral pins."
    ),
    stale_only: bool = typer.Option(
        False,
        "--stale-only",
        help="With --ephemeral: sweep only pins whose owning run ended or that aged out.",
    ),
    output_json: bool = typer.Option(
        False, "--json", help="Emit the outcome as a final machine-readable JSON line."
    ),
):
    """Release a service pin and restore its recorded canonical image."""

    if if_run is not None and not if_run.strip():
        raise _usage_error("--if-run requires a workflow run id; got an empty value.", output_json)

    sweep = ephemeral or stale_only
    if sweep and not (ephemeral and stale_only):
        raise _usage_error("--ephemeral and --stale-only must be used together.", output_json)
    if sweep and (service is not None or if_run):
        raise _usage_error("The stale sweep takes no service argument or --if-run.", output_json)
    if not sweep and service is None:
        raise _usage_error(
            "Provide a service name, or --ephemeral --stale-only to sweep.", output_json
        )

    ctx = _guarded_context(output_json)
    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")

    from .deploy_record import environment_label

    environment = _environment_facts()
    label = environment_label(environment)

    if sweep:
        try:
            outcome = sweep_stale_ephemeral_pins()
        except (PinError, ImageResolutionError) as exc:
            if output_json:
                _emit_outcome("error", None, str(exc))
            else:
                console.print(f"[error]{exc}[/error]")
            raise typer.Exit(code=1)
        if output_json:
            _emit_outcome(
                "swept",
                None,
                f"swept {len(outcome.swept)}, kept {len(outcome.kept)}, "
                f"refresh required {len(outcome.refresh_required)}",
                swept=list(outcome.swept),
                kept=[{"service": name, "reason": why} for name, why in outcome.kept],
                refreshRequired=list(outcome.refresh_required),
                environment=environment,
            )
            return
        for name in outcome.swept:
            console.print(
                f"  [success]{name}[/success] stale pin swept on {label}; canonical image restored"
            )
        for name, why in outcome.kept:
            console.print(f"  [dim]{name} kept: {why}[/dim]")
        for name in outcome.refresh_required:
            console.print(
                f"  [warning]{name} stale pin removed on {label}, but no canonical image was "
                "recorded[/warning]"
            )
        if outcome.refresh_required:
            console.print(
                f"[warning]Run '{refresh_command(outcome.refresh_required)}' now to "
                "resolve and apply canonical images.[/warning]"
            )
        if not (outcome.swept or outcome.kept or outcome.refresh_required):
            console.print(f"No ephemeral pins to sweep on {label}.")
        return

    assert service is not None
    try:
        result = reset_service(service, if_run=if_run or "")
    except ResetRefusedError as exc:
        if output_json:
            _emit_outcome("refused", exc.code, str(exc))
        else:
            console.print(f"[warning]reset refused ({exc.code}): {exc}[/warning]")
        raise typer.Exit(code=2)
    except (PinError, ImageResolutionError) as exc:
        if output_json:
            _emit_outcome("error", None, str(exc))
        else:
            console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)

    if output_json:
        parts = []
        if result.restored:
            parts.append(f"restored {', '.join(result.restored)} to canonical")
        if result.refresh_required:
            parts.append(
                f"removed {', '.join(result.refresh_required)} without a recorded "
                f"canonical; run '{refresh_command(result.refresh_required)}'"
            )
        _emit_outcome(
            "reset",
            None,
            "; ".join(parts),
            restored=list(result.restored),
            refreshRequired=list(result.refresh_required),
            environment=environment,
        )
        return

    for name in result.restored:
        console.print(f"  [success]{name}[/success] restored to canonical image on {label}")
    for name in result.refresh_required:
        console.print(
            f"  [warning]{name} pin removed on {label}, but no canonical image was "
            "recorded[/warning]"
        )
    if result.refresh_required:
        console.print(
            f"[warning]Run '{refresh_command(result.refresh_required)}' now to resolve "
            "and apply canonical images.[/warning]"
        )


@service_app.command("refresh")
def service_refresh(
    services: Optional[List[str]] = typer.Argument(
        None, help="Services to re-resolve; every other lock entry stays as it is."
    ),
    forks: bool = typer.Option(
        False, "--forks", help="Re-resolve every service whose canonical source is a fork."
    ),
    output_json: bool = typer.Option(
        False, "--json", help="Emit the outcome as a final machine-readable JSON line."
    ),
):
    """Advance services to their current canonical image under the source policy."""

    if forks and services:
        raise _usage_error("--forks takes no service arguments.", output_json)
    if not forks and not services:
        raise _usage_error("Provide a service name, or --forks.", output_json)

    ctx = _guarded_context(output_json)
    if not output_json:
        console.print(f"  [dim]Cluster context: {ctx}[/dim]")

    from .deploy_record import environment_label

    environment = _environment_facts()
    try:
        result = refresh_fork_services() if forks else refresh_services(services or [])
    except PinError as exc:
        if output_json:
            _emit_outcome("error", None, str(exc))
        else:
            console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)

    refs = {name: f"{image.repository}@{image.digest}" for name, image in result.refreshed.items()}
    nothing = forks and not (refs or result.pinned)
    if output_json:
        _emit_outcome(
            "refreshed",
            None,
            "no fork-sourced services; nothing to refresh"
            if nothing
            else f"refreshed {len(refs)}, pinned {len(result.pinned)}",
            refreshed=refs,
            pinned=list(result.pinned),
            environment=environment,
        )
        return
    label = environment_label(environment)
    if nothing:
        console.print(f"No fork-sourced services to refresh on {label}.")
        return
    for name, image in result.refreshed.items():
        console.print(
            f"  [success]{name}[/success] canonical on {label} is now "
            f"{image.repository}:{image.tag or image.digest[:19]}"
        )
    for name in result.pinned:
        console.print(
            f"  [warning]{name} stays pinned; its canonical is unchanged until "
            f"'spi service reset {name}' and a refresh[/warning]"
        )
    for name, ref in refs.items():
        if name != SCHEMA_LOAD_SERVICE_NAME:
            console.print(f"  [dim]spi service verify {name} --image {ref}[/dim]")


@service_app.command("list")
def service_list():
    """Show services currently pinned away from their canonical images."""
    ctx = verify_spi_cluster()
    console.print(f"  [dim]Cluster context: {ctx}[/dim]")

    try:
        pins = live_pins()
    except PinError as exc:
        console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)
    if not pins:
        console.print("No services are pinned.")
        return

    table = Table(title="Pinned services")
    table.add_column("Service")
    table.add_column("Source")
    table.add_column("Image")
    table.add_column("Ephemeral")
    table.add_column("Pinned at")
    for name, pin in sorted(pins.items()):
        if pin.mr:
            source = f"MR !{pin.mr} ({pin.branch})"
            image_short = pin.tag[:12]
        elif pin.origin == LOCAL_ORIGIN:
            source = local_build(pin)
            image_short = pin.digest[:19]
        else:
            source = pin.source_repo or "github"
            if pin.run_id:
                source += f" run {pin.run_id}"
            image_short = pin.digest[:19]
        table.add_row(name, source, image_short, "yes" if pin.ephemeral else "", pin.applied_at)
    console.print(table)


@app.command()
def update(
    check: bool = typer.Option(False, "--check", help="Check for an update; do not install."),
    force: bool = typer.Option(
        False, "--force", help="Reinstall even if already on the latest version."
    ),
    silent: bool = typer.Option(
        False, "--silent", help="Suppress changelog and command panels; print only the outcome."
    ),
    token: Optional[str] = typer.Option(
        None, "--token", help="GitHub token for release-notes fetch (overrides env / gh auth)."
    ),
):
    """Check for and install the latest spi release from GitHub Releases."""
    from packaging.version import InvalidVersion
    from packaging.version import Version as _Version
    from rich.markdown import Markdown

    from . import update as _update

    if __version__ == "0.0.0+source":
        console.print("[info]you are running from a source checkout; pull with git instead.[/info]")
        raise typer.Exit(code=0)

    try:
        current = _Version(__version__)
    except InvalidVersion:
        console.print(f"[error]cannot parse current spi version '{__version__}'.[/error]")
        raise typer.Exit(code=1)

    installer = _update.detect_installer()
    if installer is None:
        console.print(
            "[error]spi was not installed by uv tool or pipx; manual upgrade required.[/error]"
        )
        console.print("[dim]If you cloned the repo, use `git pull` instead.[/dim]")
        raise typer.Exit(code=1)

    tok = _update.resolve_github_token(token)

    try:
        release = _update.fetch_latest_release(token=tok)
        latest = _update.parse_version_from_release(release)
    except _update.UpdateError as exc:
        console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)

    up_to_date = current >= latest

    if check:
        if up_to_date:
            console.print(f"spi {current} (already on latest)")
        else:
            console.print(f"spi {current} -> {latest} (update available)")
        raise typer.Exit(code=0)

    if up_to_date and not force:
        if silent:
            typer.echo(f"spi {current}")
        else:
            console.print(f"[success]spi {current} (already on latest)[/success]")
        raise typer.Exit(code=0)

    try:
        wheel_url = _update.find_wheel_asset_url(release)
    except _update.UpdateError as exc:
        console.print(f"[error]{exc}[/error]")
        raise typer.Exit(code=1)

    if not silent:
        notes = _update.fetch_release_notes(current, latest, token=tok)
        if notes:
            console.print(
                Panel(
                    Markdown(notes),
                    title=f"Changelog {current} -> {latest}",
                    border_style="cyan",
                )
            )
        else:
            console.print(
                "[info](unable to fetch release notes; "
                "set GITHUB_TOKEN or `gh auth login` to raise rate limits)[/info]"
            )

    if _update.defers_upgrade(installer):
        try:
            log_path = _update.schedule_upgrade(wheel_url, display=not silent)
        except _update.UpdateError as exc:
            if silent:
                typer.echo(str(exc), err=True)
            else:
                console.print(f"[error]{exc}[/error]", soft_wrap=True)
            raise typer.Exit(code=1)
        if silent:
            typer.echo(f"spi {latest} installs after this command exits; log: {log_path}")
        else:
            console.print(
                Panel(
                    f"[success]spi {current} -> {latest} installs after this command exits."
                    "[/success]\n"
                    f"Log: {log_path}\n"
                    "Run `spi --version` once the log shows uv exited with code 0.",
                    border_style="green",
                )
            )
        raise typer.Exit(code=0)

    try:
        rc = _update.run_upgrade(installer, wheel_url, display=not silent)
    except _update.UpdateError as exc:
        if silent:
            typer.echo(str(exc), err=True)
        else:
            console.print(f"[error]{exc}[/error]", soft_wrap=True)
        raise typer.Exit(code=1)
    if rc != 0:
        if silent:
            typer.echo(f"spi upgrade failed (exit {rc})", err=True)
        raise typer.Exit(code=1)

    on_disk = _update.installed_version()
    if on_disk is None or on_disk < latest:
        actual = on_disk if on_disk is not None else current
        if silent:
            typer.echo(f"spi upgrade no-op: still on {actual}", err=True)
        else:
            console.print(
                f"[error]upgrade reported success but installed version is still {actual}.[/error]"
            )
        raise typer.Exit(code=1)

    if silent:
        typer.echo(f"spi {on_disk}")
    else:
        console.print(
            Panel(
                f"[success]Updated spi {current} -> {on_disk}[/success]",
                border_style="green",
            )
        )
