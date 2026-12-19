"""vmware-storage CLI — Datastore, iSCSI, and vSAN management."""

from __future__ import annotations

from typing import Optional
import functools
import json
import ssl
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from vmware_policy import PolicyDenied, audited, cli_local, guarded

from vmware_storage.config import load_config
from vmware_storage.connection import NOT_AUTHENTICATED_HINT, ConnectionManager
from vmware_storage.notify.audit import AuditLogger
from vmware_storage.ops.datastore_browser import DatastoreBrowseError
from vmware_storage.ops.iscsi_config import HostNotFoundError, ISCSIError
from vmware_storage.ops.storage_paths import StoragePathError
from vmware_storage.ops.vsan import VSANError
# Registers this skill's environment resolver, so environment-scoped policy
# rules apply to @guarded CLI writes exactly as they do to MCP tools.
import vmware_storage.policy_environment  # noqa: E402,F401


def _harden_console_encoding() -> None:
    """Never let one unrepresentable glyph kill a command.

    On a console whose encoding cannot carry the characters we print -- cp936 on
    the Chinese Windows boxes this family is tested on, or any ASCII locale --
    ``print`` raises ``UnicodeEncodeError`` and the whole command dies with a
    traceback. ``--help`` died that way in four repos. A mangled dash is a
    cosmetic loss; a dead ``--help`` is an outage, so the error handler is
    relaxed rather than the vocabulary narrowed.

    Best effort: ``reconfigure`` is absent when stdout has been replaced by a
    plain object (pytest capture, some MCP hosts), and losing the hardening
    there is not worth an exception at import.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


_harden_console_encoding()

app = typer.Typer(
    name="vmware-storage",
    help="VMware vSphere storage management: datastores, iSCSI, vSAN.",
    no_args_is_help=True,
)

console = Console()
_audit = AuditLogger()


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

# Expected operational failures: print a red teaching line, exit 1 — never a
# raw traceback (the message itself already carries the remediation hint).
_EXPECTED_ERRORS = (
    DatastoreBrowseError,
    HostNotFoundError,
    ISCSIError,
    StoragePathError,
    VSANError,
    ValueError,
    OSError,  # includes FileNotFoundError, PermissionError, socket errors
    FileNotFoundError,  # explicit for readability (subclass of OSError)
    KeyError,
    ssl.SSLError,  # TLS cert verification — teach verify_ssl: false toggle
)


def _expected_error_types() -> tuple[type[BaseException], ...]:
    """Expected error types, including the lazily-imported SOAP auth fault."""
    from pyVmomi import vim

    return (*_EXPECTED_ERRORS, vim.fault.InvalidLogin, vim.fault.NotAuthenticated)


def handle_cli_errors(fn):
    """Decorator: translate expected errors into a red message + exit code 1.

    Bad host names, missing config/password env vars, login failures, and TLS
    cert problems print a single teaching message instead of a Python
    traceback, pointing at the exact file + env var to fix.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except typer.Exit:
            raise
        except PolicyDenied as e:
            # A deny rule or maintenance window refused this write — @guarded ran
            # guard() before the body and already wrote the status="denied" audit
            # row. Teach the operator which rule fired instead of a traceback.
            rule = f" [dim](rule: {e.result.rule})[/]" if e.result.rule else ""
            console.print(f"[red]Denied by policy: {e.result.reason}[/]{rule}")
            raise typer.Exit(1) from e
        except _expected_error_types() as e:
            from pyVmomi import vim

            if isinstance(e, KeyError):
                # KeyError stringifies to just the quoted key — add context.
                msg = f"missing key {e}"
            elif isinstance(e, vim.fault.InvalidLogin):
                # The SDK message ("incorrect user name or password") doesn't
                # say WHERE to fix it — point at the exact file + env var. Use a
                # clean base so an unset SDK msg doesn't leak the raw fault repr.
                msg = (
                    "Login failed (incorrect username or password). → Check the "
                    "password in ~/.vmware-storage/.env (env var "
                    "VMWARE_<TARGET>_PASSWORD) and the username in "
                    "~/.vmware-storage/config.yaml. Re-run 'vmware-storage init' to reset both."
                )
            elif isinstance(e, vim.fault.NotAuthenticated):
                # Not a credentials problem: the session expired, or the
                # account has no vSphere role (AIops#47). Say both.
                msg = NOT_AUTHENTICATED_HINT
            elif isinstance(e, ssl.SSLError):
                # Self-signed lab certs are the usual cause; teach the toggle.
                msg = (
                    f"TLS certificate verification failed: {e} → For a "
                    "self-signed lab, set verify_ssl: false on the target in "
                    "~/.vmware-storage/config.yaml (or re-run 'vmware-storage init')."
                )
            else:
                msg = str(e)
            console.print(f"[bold red]Error:[/] {msg}")
            raise typer.Exit(1) from None

    return wrapper


def _get_connection(target: str | None, config_path: str | None = None):
    config = load_config(Path(config_path) if config_path else None)
    conn_mgr = ConnectionManager(config)
    return conn_mgr.connect(target)


def _print_json(data) -> None:
    console.print_json(json.dumps(data, default=str, ensure_ascii=False))


def _double_confirm(action: str, detail: str) -> bool:
    """Two-step confirmation for destructive operations."""
    console.print(f"\n[bold yellow]WARNING:[/] {action}")
    console.print(f"  {detail}\n")
    first = typer.confirm("Are you sure?", default=False)
    if not first:
        console.print("[dim]Cancelled.[/]")
        return False
    second = typer.confirm(
        "This modifies host storage configuration. Confirm again?", default=False
    )
    if not second:
        console.print("[dim]Cancelled.[/]")
        return False
    return True


# ---------------------------------------------------------------------------
# Datastore commands
# ---------------------------------------------------------------------------

ds_app = typer.Typer(help="Datastore browsing and image discovery.")
app.add_typer(ds_app, name="datastore")

#: Above this, a datastore's usage is shown in red.
_USAGE_ALERT_PCT = 85


def _usage_cell(usage_pct: float | None) -> Text:
    """Render one datastore's usage, red past the alert threshold.

    Returns ``Text`` rather than a markup string. The previous form was
    ``f"[{style}]{pct}%[/]"`` with ``style`` empty below the threshold, which
    handed Rich ``[]12.5%[/]`` — a close tag with nothing to close — and raised
    ``MarkupError`` on every healthy datastore. So ``datastore list`` failed
    100% of the time on the VCF 9.1 estate while working in any lab that
    happened to have a datastore over 85% full: the passing case was the broken
    one. Carrying the style as a style, not as text, removes the failure mode
    rather than patching the empty string.

    ``None`` is a real answer here — four of that estate's eight hosts were
    ``notResponding`` — and it renders as ``n/a`` instead of being compared to
    an int, which is a ``TypeError``.
    """
    if usage_pct is None:
        return Text("n/a", style="dim")
    return Text(
        f"{usage_pct}%", style="red" if usage_pct > _USAGE_ALERT_PCT else ""
    )


@ds_app.command("list")
@handle_cli_errors
@audited("list_all_datastores")
def ds_list(
    as_json: bool = typer.Option(False, "--json", help="Return the complete result envelope"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """List all datastores with capacity info."""
    from vmware_storage.ops.inventory import list_datastores

    si = _get_connection(target, config)
    result = list_datastores(si, include_vm_count=True)
    _audit.log_query(target=target or "default", resource="datastores", query_type="list")
    if as_json:
        _print_json(result)
        return
    table = Table(title="Datastores")
    table.add_column("Name", style="bold")
    table.add_column("Type")
    table.add_column("Total GB", justify="right")
    table.add_column("Free GB", justify="right")
    table.add_column("Usage %", justify="right")
    table.add_column("VMs", justify="right")
    for ds in result["items"]:
        table.add_row(
            # Text(), not str: a datastore may legally be called "[SSD] prod",
            # and vCenter's name is data, not markup we wrote.
            Text(str(ds["name"])),
            Text(str(ds["type"])),
            Text(str(ds["total_gb"])),
            Text(str(ds["free_gb"])),
            _usage_cell(ds["usage_pct"]),
            Text(str(ds["vm_count"])),
        )
    console.print(table)


@ds_app.command("browse")
@handle_cli_errors
@audited("browse_datastore")
def ds_browse(
    ds_name: str = typer.Argument(help="Datastore name"),
    path: str = typer.Option("", help="Subdirectory path"),
    pattern: str = typer.Option("*", help="Glob pattern"),
    as_json: bool = typer.Option(False, "--json", help="Return the complete result envelope"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Browse files in a datastore."""
    from vmware_storage.ops.datastore_browser import browse_datastore

    si = _get_connection(target, config)
    result = browse_datastore(si, ds_name, path=path, pattern=pattern)
    _audit.log_query(target=target or "default", resource=ds_name, query_type="browse")
    _print_json(result if as_json else result["items"])


@ds_app.command("scan-images")
@handle_cli_errors
@audited("scan_datastore_images")
def ds_scan_images(
    ds_name: str = typer.Argument(help="Datastore name"),
    as_json: bool = typer.Option(False, "--json", help="Return the complete result envelope"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Scan a datastore for deployable images (OVA/ISO/OVF/VMDK)."""
    from vmware_storage.ops.datastore_browser import scan_images

    conn_mgr = ConnectionManager(load_config(Path(config) if config else None))
    name = conn_mgr.resolve_target_name(target)
    si = conn_mgr.connect(name)
    result = scan_images(si, ds_name, target=name)
    _audit.log_query(target=target or "default", resource=ds_name, query_type="scan_images")
    _print_json(result if as_json else result["items"])


# ---------------------------------------------------------------------------
# iSCSI commands
# ---------------------------------------------------------------------------

iscsi_app = typer.Typer(help="iSCSI adapter and target management.")
app.add_typer(iscsi_app, name="iscsi")


@iscsi_app.command("enable")
@handle_cli_errors
@guarded("enable_iscsi", risk_level="medium")
def iscsi_enable(
    host_name: str = typer.Argument(help="ESXi host name"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without executing"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Enable software iSCSI adapter on a host."""
    if dry_run:
        console.print(f"[dim][DRY-RUN] Would enable software iSCSI on host '{host_name}'[/]")
        return
    if not _double_confirm(
        "Enable software iSCSI adapter",
        f"Host: {host_name}",
    ):
        return
    from vmware_storage.ops.iscsi_config import enable_software_iscsi

    si = _get_connection(target, config)
    result = enable_software_iscsi(si, host_name)
    _audit.log(
        target=target or "default",
        operation="iscsi_enable",
        resource=host_name,
        parameters={"host_name": host_name},
        result=result,
    )
    console.print(result)


@iscsi_app.command("status")
@handle_cli_errors
@audited("get_iscsi_status")
def iscsi_status(
    host_name: str = typer.Argument(help="ESXi host name"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Show iSCSI adapter status and targets."""
    from vmware_storage.ops.iscsi_config import get_iscsi_status

    si = _get_connection(target, config)
    _print_json(get_iscsi_status(si, host_name))


@iscsi_app.command("add-target")
@handle_cli_errors
@guarded("add_iscsi_target", risk_level="medium")
def iscsi_add_target(
    host_name: str = typer.Argument(help="ESXi host name"),
    address: str = typer.Argument(help="iSCSI target IP address"),
    port: int = typer.Option(3260, help="iSCSI target port"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without executing"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Add an iSCSI send target and rescan storage."""
    if dry_run:
        console.print(
            f"[dim][DRY-RUN] Would add iSCSI target {address}:{port} "
            f"to host '{host_name}' and rescan[/]"
        )
        return
    if not _double_confirm(
        "Add iSCSI send target + rescan storage",
        f"Host: {host_name}  Target: {address}:{port}",
    ):
        return
    from vmware_storage.ops.iscsi_config import add_iscsi_target

    si = _get_connection(target, config)
    result = add_iscsi_target(si, host_name, address, port)
    _audit.log(
        target=target or "default",
        operation="iscsi_add_target",
        resource=host_name,
        parameters={"host_name": host_name, "address": address, "port": port},
        result=result,
    )
    console.print(result)


@iscsi_app.command("remove-target")
@handle_cli_errors
@guarded("remove_iscsi_target", risk_level="high")
def iscsi_remove_target(
    host_name: str = typer.Argument(help="ESXi host name"),
    address: str = typer.Argument(help="iSCSI target IP address"),
    port: int = typer.Option(3260, help="iSCSI target port"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without executing"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Remove an iSCSI send target and rescan storage."""
    if dry_run:
        console.print(
            f"[dim][DRY-RUN] Would remove iSCSI target {address}:{port} "
            f"from host '{host_name}' and rescan[/]"
        )
        return
    if not _double_confirm(
        "Remove iSCSI send target + rescan storage",
        f"Host: {host_name}  Target: {address}:{port}",
    ):
        return
    from vmware_storage.ops.iscsi_config import remove_iscsi_target

    si = _get_connection(target, config)
    result = remove_iscsi_target(si, host_name, address, port)
    _audit.log(
        target=target or "default",
        operation="iscsi_remove_target",
        resource=host_name,
        parameters={"host_name": host_name, "address": address, "port": port},
        result=result,
    )
    console.print(result)


@iscsi_app.command("rescan")
@handle_cli_errors
@guarded("rescan_storage", risk_level="medium")
def iscsi_rescan(
    host_name: str = typer.Argument(help="ESXi host name"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without executing"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Rescan all HBAs and VMFS volumes."""
    if dry_run:
        console.print(f"[dim][DRY-RUN] Would rescan all HBAs and VMFS on host '{host_name}'[/]")
        return
    from vmware_storage.ops.iscsi_config import rescan_storage

    si = _get_connection(target, config)
    result = rescan_storage(si, host_name)
    _audit.log(
        target=target or "default",
        operation="rescan_storage",
        resource=host_name,
        parameters={"host_name": host_name},
        result=result,
    )
    console.print(result)


# ---------------------------------------------------------------------------
# vSAN commands
# ---------------------------------------------------------------------------

vsan_app = typer.Typer(help="vSAN health and capacity monitoring.")
app.add_typer(vsan_app, name="vsan")


@vsan_app.command("health")
@handle_cli_errors
@audited("get_vsan_health")
def vsan_health_cmd(
    cluster_name: str = typer.Argument(help="Cluster name"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Get vSAN cluster health summary."""
    from vmware_storage.ops.vsan import get_vsan_health

    si = _get_connection(target, config)
    _print_json(get_vsan_health(si, cluster_name))


@vsan_app.command("capacity")
@handle_cli_errors
@audited("get_vsan_capacity")
def vsan_capacity_cmd(
    cluster_name: str = typer.Argument(help="Cluster name"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Get vSAN capacity overview."""
    from vmware_storage.ops.vsan import get_vsan_capacity

    si = _get_connection(target, config)
    _print_json(get_vsan_capacity(si, cluster_name))


@vsan_app.command("efficiency")
@handle_cli_errors
@audited("get_vsan_efficiency")
def vsan_efficiency_cmd(
    cluster_name: str = typer.Argument(help="Cluster name"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Get vSAN data-efficiency (dedup + compression) status."""
    from vmware_storage.ops.vsan_efficiency import get_vsan_efficiency

    si = _get_connection(target, config)
    _print_json(get_vsan_efficiency(si, cluster_name))


# ---------------------------------------------------------------------------
# Fibre Channel / multipath (read-only)
# ---------------------------------------------------------------------------

paths_app = typer.Typer(help="Fibre Channel adapters and SCSI multipath state (read-only).")
app.add_typer(paths_app, name="paths")


@paths_app.command("fc-adapters")
@handle_cli_errors
@audited("list_fc_adapters")
def paths_fc_adapters(
    cluster: str | None = typer.Option(None, help="Cluster name"),
    host: str | None = typer.Option(None, help="ESXi host name"),
    limit: int = typer.Option(50, help="Rows per page (1-200)"),
    offset: int = typer.Option(0, help="Rows to skip"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """List FC/FCoE HBAs with WWPN/WWNN per host."""
    from vmware_storage.ops.storage_paths import list_fc_adapters

    si = _get_connection(target, config)
    _print_json(list_fc_adapters(si, cluster=cluster, host=host, limit=limit, offset=offset))


@paths_app.command("devices")
@handle_cli_errors
@audited("list_storage_device_paths")
def paths_devices(
    cluster: str | None = typer.Option(None, help="Cluster name"),
    host: str | None = typer.Option(None, help="ESXi host name"),
    datastore: str | None = typer.Option(None, help="Datastore name"),
    device: str | None = typer.Option(None, help="Device canonical name (naa.…)"),
    adapter: str | None = typer.Option(None, help="vmhba name"),
    only_differences: bool = typer.Option(
        False, "--only-differences", help="Only devices whose visibility or path count differs"
    ),
    limit: int = typer.Option(50, help="Devices per page (1-200)"),
    offset: int = typer.Option(0, help="Devices to skip"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Show per-device multipath state for one cluster, host or datastore."""
    from vmware_storage.ops.multipath import device_paths

    si = _get_connection(target, config)
    _print_json(device_paths(
        si, cluster=cluster, host=host, datastore=datastore, device=device,
        adapter=adapter, only_differences=only_differences, limit=limit, offset=offset,
    ))


# ---------------------------------------------------------------------------
# Access self-diagnosis
# ---------------------------------------------------------------------------


@app.command("access-info")
@handle_cli_errors
@audited("get_access_info")
def access_info(
    tool: str | None = typer.Option(None, "--tool", help="One MCP tool name; omit for every tool"),
    target: str | None = typer.Option(None, help="Target name"),
    config: str | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Show which account is used on a target and whether it holds each tool's privileges.

    Checked on the root folder: not_granted_at_root may still be granted on a
    specific cluster, host or datastore.
    """
    from vmware_policy.access import unknown_tool_message, vsphere_access_info

    from vmware_storage.access_requirements import REQUIREMENTS

    unknown = unknown_tool_message(tool, REQUIREMENTS)  # before connecting: no login for a typo
    if unknown:
        typer.echo(unknown, err=True)
        raise typer.Exit(2)
    mgr = ConnectionManager(load_config(Path(config) if config else None))
    name = mgr.resolve_target_name(target)
    si = mgr.connect(name)
    _print_json(vsphere_access_info(si, target=name, requirements=REQUIREMENTS, tool=tool))


# ---------------------------------------------------------------------------
# Onboarding
# ---------------------------------------------------------------------------


@app.command("init")
@handle_cli_errors
@audited("init")
def init(
    force: bool = typer.Option(False, "--force", help="Overwrite an existing config"),
    skip_test: bool = typer.Option(False, "--skip-test", help="Skip the connection test"),
) -> None:
    """Interactive first-run setup: write config.yaml + .env (grep-safe), then verify."""
    from vmware_storage.init_wizard import run_init

    sys.exit(run_init(force=force, skip_test=skip_test))


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


@app.command()
@handle_cli_errors
@audited("doctor")
def doctor(
    skip_auth: bool = typer.Option(False, "--skip-auth", help="Skip auth check"),
) -> None:
    """Run environment diagnostics."""
    from vmware_storage.doctor import run_doctor

    sys.exit(run_doctor(skip_auth=skip_auth))


@app.command("mcp")
@handle_cli_errors
@cli_local("starts the MCP server; its tools audit themselves")
def mcp_cmd(
    expose: Optional[str] = typer.Option(
        None,
        "--expose",
        help="Which tools to offer: all (default) or read. Limits what clients see; "
        "not authorization: the account's permissions still decide.",
    ),
    allow_write: Optional[str] = typer.Option(
        None,
        "--allow-write",
        help="With --expose read: comma-separated write tools to offer as well.",
    ),
    transport: Optional[str] = typer.Option(
        None,
        "--transport",
        help="stdio (default), https, or http (loopback only, behind a TLS reverse proxy). "
        "https/http need a token: 'vmware-audit token create NAME'.",
    ),
    host: Optional[str] = typer.Option(None, "--host", help="Bind address (default 127.0.0.1)."),
    port: Optional[int] = typer.Option(None, "--port", help="Port (default 8443)."),
    cert: Optional[str] = typer.Option(None, "--cert", help="TLS certificate (PEM) for https."),
    key: Optional[str] = typer.Option(None, "--key", help="TLS private key (PEM) for https."),
    public_name: Optional[str] = typer.Option(
        None,
        "--public-name",
        help="Host names clients use, comma-separated; other Host/Origin values are refused.",
    ),
    token_file: Optional[str] = typer.Option(
        None, "--token-file", help="Token hash file (default $OPS_HOME/mcp-tokens)."
    ),
) -> None:
    """Start the MCP server (stdio by default; --transport https serves the network).

    Single-command entry point for MCP clients:
        vmware-storage mcp

    Equivalent to the legacy `vmware-storage-mcp` console script for stdio (the console script takes no flags).
    """
    import sys

    if sys.version_info < (3, 10):
        msg = (
            f"ERROR: vmware-storage MCP server requires Python >= 3.10 "
            f"(got {sys.version_info.major}.{sys.version_info.minor}).\n"
            f"Interpreter: {sys.executable}\n"
            "Fix: uv python install 3.12 && "
            "uv tool install --python 3.12 --force vmware-storage"
        )
        typer.echo(msg, err=True)
        raise typer.Exit(2)

    from vmware_storage.mcp_server.server import main as _mcp_main

    _mcp_main(
        expose=expose, allow_write=allow_write, transport=transport, host=host, port=port,
        cert=cert, key=key, public_name=public_name, token_file=token_file,
    )


object_store_app = typer.Typer(help="Read native S3 buckets on an explicit object-store target.")
app.add_typer(object_store_app, name="object-store")


@object_store_app.command("list-buckets")
@audited(tool="list_object_store_buckets")
def object_store_list(
    target: str = typer.Option(..., "--target"),
    limit: int = 50,
    continuation_token: Optional[str] = None,
    prefix: Optional[str] = None,
) -> None:
    """List caller-owned buckets and an opaque next token."""
    from vmware_storage.object_store import list_buckets

    try:
        typer.echo(
            json.dumps(list_buckets(target, limit, continuation_token, prefix), ensure_ascii=False)
        )
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None


@object_store_app.command("bucket-access")
@audited(tool="get_object_store_bucket_access")
def object_store_access(
    bucket: str, target: str = typer.Option(..., "--target"), expected_owner: Optional[str] = None
) -> None:
    """Check HEAD access using the current explicit credentials."""
    from vmware_storage.object_store import bucket_access

    try:
        typer.echo(json.dumps(bucket_access(target, bucket, expected_owner), ensure_ascii=False))
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
