"""Free-floating packet actions registered under ``Packet/<name>``.

Same shape as the CAN extension: free functions (so ``choices=`` can reference a
module-level callable), a shared registry populated by ``cli.py`` at startup, and
one global namespace rather than per-interface action paths.
"""

from __future__ import annotations

import inspect
import logging
import platform
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from zelos_sdk.actions import ActionsRegistry, action
from zelos_sdk.extensions import load_config

from . import capture as capture_mod
from . import pkg

if TYPE_CHECKING:
    from .capture import CaptureSession

logger = logging.getLogger(__name__)

#: Live capture sessions, keyed by capture name. Populated by `cli.py`.
CAPTURES: dict[str, CaptureSession] = {}


def _available_captures(*_args: Any) -> list[str]:
    """`choices=` provider; evaluated at form-render time."""
    return sorted(CAPTURES.keys())


def _interface_choice(iface: dict[str, Any]) -> dict[str, str]:
    """One `choices` entry: the name, and what a user needs to pick it."""
    detail = []
    if isinstance(iface.get("is_up"), bool):
        detail.append("up" if iface["is_up"] else "down")
    if iface.get("is_loopback") is True:
        detail.append("loopback")
    addresses = iface.get("addresses") or []
    if addresses and isinstance(addresses[0], str):
        detail.append(addresses[0])
    return {"value": iface["name"], "detail": " · ".join(detail)}


def _interface_rank(iface: dict[str, Any]) -> tuple[int, str]:
    """Up non-loopback first, then up loopback, then down; names break ties."""
    up = iface.get("is_up") is True
    loopback = iface.get("is_loopback") is True
    return (0 if up and not loopback else 1 if up else 2, iface["name"])


def _scan_interfaces(build: Callable[[list[dict[str, Any]]], dict[str, Any]]) -> dict[str, Any]:
    """Enumerate and rank the host's interfaces, then `build` an answer from them.

    One place says how a scan fails: the packet package missing is the message
    itself; anything else is logged and named.
    """
    try:
        interfaces = sorted(capture_mod.list_interfaces(), key=_interface_rank)
        return build(interfaces)
    except pkg.PacketPackageUnavailable as exc:
        return {"status": "error", "message": str(exc)}
    except Exception as exc:
        logger.exception("Failed to enumerate interfaces")
        return {"status": "error", "message": f"{type(exc).__name__}: {exc}"}


def _auto_config(interfaces: list[dict[str, Any]]) -> dict[str, Any]:
    picked = [
        i["name"] for i in interfaces if i.get("is_up") is True and i.get("is_loopback") is not True
    ]
    if not picked:
        return {"status": "error", "message": "No interface on this host is up and not loopback."}
    return {"status": "success", "config": {"interfaces": [{"interface": n} for n in picked]}}


@action(
    "Auto-configure",
    "A configuration that captures on every interface that is up and not loopback, "
    "for the config form's Auto-configure button. Review it, then save and start.",
    standalone=True,
    hidden=True,
    read_only=True,
)
def auto_config() -> dict[str, Any]:
    """The app's auto-configure contract: `config` replaces the form's keys."""
    return _scan_interfaces(_auto_config)


@action(
    "List Interfaces",
    "Network interfaces on the machine running the agent, as choices for the "
    "config's 'Interface' field, which also accepts a name typed by hand.",
    # Enumerating NICs opens no capture handle and needs no privileges, and the
    # config form wants the list before the extension has ever run.
    standalone=True,
    hidden=True,
    read_only=True,
)
def list_interfaces() -> dict[str, Any]:
    """The app's `action-choices` contract: `choices` in the order to show."""
    return _scan_interfaces(
        lambda interfaces: {
            "status": "success",
            "choices": [_interface_choice(i) for i in interfaces],
        }
    )


@action(
    "Capture Stats",
    "Per-interface read-loop counters (packets_read, bytes_read, "
    "packets_truncated, kernel_drops, decode_stall_ms) plus a 'metrics' "
    "sub-object of decoder counters (packets_filtered - how much agent traffic "
    "the exclusion dropped - and emit_stall_ms). kernel_drops climbing with "
    "emit_stall_ms near zero means the kernel buffer is too small; a high "
    "emit_stall_ms with no drops means the trace pipeline is the bottleneck.",
    hidden=True,
    read_only=True,
)
@action.select(
    "name",
    title="Interface",
    description="Leave empty for every running capture.",
    required=False,
    choices=_available_captures,
)
def capture_stats(name: str | None = None) -> dict[str, Any]:
    if name:
        session = CAPTURES.get(name)
        if session is None:
            return {
                "status": "error",
                "message": f"Unknown capture {name!r}. Running: {_available_captures()}",
            }
        sessions = [session]
    else:
        sessions = [CAPTURES[key] for key in _available_captures()]

    if not sessions:
        return {
            "status": "warning",
            "message": "No captures are running. Configure interfaces and start the extension.",
            "captures": [],
        }
    rows = [s.stats() for s in sessions]
    if ended := [str(r["name"]) for r in rows if not r["running"]]:
        return {
            "status": "error",
            "message": f"Capture ended on {', '.join(ended)}: see its 'error' and the "
            "extension log. Restart the extension to capture again.",
            "captures": rows,
        }
    if down := [str(r["name"]) for r in rows if r.get("connected") is False]:
        return {
            "status": "warning",
            "message": f"Remote link down on {', '.join(down)}: not capturing, reconnecting.",
            "captures": rows,
        }
    return {"status": "success", "captures": rows}


@action(
    "Check Permissions",
    "Probe whether live capture is possible on this machine and, if not, return "
    "the exact command to fix it. Run this before the first Start: it runs "
    "without the extension running.",
    standalone=True,
    read_only=True,
)
@action.text(
    "interface",
    title="Interface",
    description="Optional. The check covers the whole machine; a name is only echoed back.",
    required=False,
    default="",
    placeholder="eth0",
)
def check_permissions(interface: str = "") -> dict[str, Any]:
    result = capture_mod.probe_permissions(interface.strip() or None)
    result["status"] = "success" if result.get("can_capture") else "error"
    result["python"] = sys.executable
    result.setdefault("platform", platform.system())
    return result


def _saved_settings() -> dict[str, Any]:
    """The saved `advanced` settings, {} with none.

    Config is at-rest state, written on Start and kept across Stop, so this
    answers whether or not the extension is running.
    """
    try:
        return (load_config() or {}).get("advanced") or {}
    except Exception:  # no config yet, or one the schema refuses: not an error here
        return {}


def _files(raw: Any) -> list[str]:
    """A saved file list without its blank rows."""
    return [str(f) for f in raw or [] if str(f).strip()]


@action(
    "Convert Pcap Defaults",
    "The convert form's starting values: the saved CAN databases, cluster and Ethernet ARXML.",
    standalone=True,
    read_only=True,
    hidden=True,
)
@action.text("input_file", title="Capture file", required=False, default="")
def convert_defaults(input_file: str = "") -> dict[str, Any]:
    advanced = _saved_settings()
    can = advanced.get("can") or {}
    arxml = _files(advanced.get("arxml"))
    return {
        "database_files": _files(can.get("database_files")),
        "cluster": str(can.get("cluster") or ""),
        # The form's ARXML field holds one path.
        "arxml": arxml[0] if len(arxml) == 1 else "",
    }


@action(
    "Convert Pcap",
    "Convert a .pcap/.pcapng file, optionally gzip or zstd compressed, to a Zelos "
    "trace (.trz). Runs without the "
    "extension running - no capture handle, no interface, no privileges, and no "
    "agent: the trace is written straight to disk. Without CAN databases given, "
    "uses the saved ones.",
    # Decoding a multi-GB file is I/O bound; 30 minutes bounds the pathological case.
    timeout=1800.0,
    standalone=True,
)
@action.text(
    "input_file",
    title="Capture file",
    description="Source .pcap or .pcapng, optionally gzip or zstd compressed",
    widget="file_path_picker",
)
@action.text(
    "output_file",
    title="Output (.trz)",
    description="Defaults to the input's name with a .trz suffix",
    required=False,
    default="",
    widget="file_path_picker",
)
@action.boolean(
    "force", title="Overwrite existing output", required=False, default=False, widget="toggle"
)
@action.boolean(
    "log_frames",
    title="Include raw frames",
    description="Populate the `frame` Binary column with the captured bytes",
    required=False,
    default=True,
    widget="toggle",
)
@action.text(
    "arxml",
    title="Ethernet ARXML",
    description=(
        "AUTOSAR ARXML file, or a list of them, to decode SOME/IP payloads by. "
        "A CAN database goes under CAN Databases."
    ),
    required=False,
    default="",
    widget="file_path_picker",
    ui_options={"accept": ".arxml"},
)
@action.array(
    "database_files",
    # A blank row is skipped, not an error.
    item={
        "type": "text",
        "title": "Database",
        "widget": "file_path_picker",
        "ui_options": {"accept": ".dbc,.arxml"},
        "required": False,
        "default": "",
    },
    title="CAN Databases (.dbc, .arxml)",
    description=(
        "Decode the capture's CAN frames. In precedence order: a later file wins a "
        "message an earlier one defines differently. Empty: the CAN databases saved "
        "in this extension's settings; with none, only raw frames are written."
    ),
    required=False,
    default=[],
)
@action.text(
    "cluster",
    title="ARXML CAN Cluster",
    description="Required when the CAN ARXML describes several CAN clusters. Empty: the saved one",
    required=False,
    default="",
)
def convert_pcap(
    input_file: str,
    output_file: str = "",
    force: bool = False,
    log_frames: bool = True,
    arxml: str | list[str] = "",
    database_files: list[str] | None = None,
    cluster: str = "",
) -> dict[str, Any]:
    """Convert one capture file to .trz.

    Shares `converter.convert_pcap` with the `convert` CLI command, so the two
    surfaces cannot diverge. Failures raise rather than returning an error dict:
    a standalone action's exit status is how the caller learns it failed. A
    capture cut short is not one: its partial trace comes back with a `warning`,
    as does a trace whose CAN frames matched none of the databases.

    CAN rows land under the saved CAN prefix. Without `database_files`, the
    saved databases and cluster apply.
    """
    from .converter import _is_truncated, resolve_output
    from .converter import convert_pcap as _convert

    source = Path(input_file).expanduser()
    if not source.is_file():
        raise FileNotFoundError(f"Input file not found: {source}")
    autoeth = capture_mod.parse_autoeth(
        {"advanced": {"arxml": [arxml] if isinstance(arxml, str) else list(arxml)}}
    )
    saved = _saved_settings().get("can") or {}
    supplied = _files(database_files)
    can = capture_mod.parse_can(
        {
            "advanced": {
                "can": {
                    **saved,
                    "database_files": supplied or saved.get("database_files"),
                    "cluster": cluster.strip() or (None if supplied else saved.get("cluster")),
                }
            }
        }
    )
    destination = resolve_output(
        source,
        Path(output_file).expanduser() if output_file.strip() else None,
        overwrite=force,
    )
    try:
        return _convert(source, destination, log_frames=log_frames, autoeth=autoeth, can=can)
    except Exception as exc:
        if not _is_truncated(exc):
            raise
        # Every packet before the damage is in the trace: a usable result, with the reason.
        return {
            "status": "truncated",
            "input_file": str(source),
            "output_file": str(destination),
            "warning": f"{source.name} is incomplete: {exc.__cause__ or exc}",
        }


def register_actions(registry: ActionsRegistry) -> list[str]:
    """Register every ``@action``-decorated free function by its bare name.

    The ``Packet/`` prefix consumers see comes from
    ``zelos_sdk.init(name="Packet", actions=True)``.
    """
    module = sys.modules[__name__]
    registered: list[str] = []
    for name, obj in inspect.getmembers(module):
        if name.startswith("_"):
            continue
        if inspect.isfunction(obj) and hasattr(obj, "_action"):
            registry.register(obj, name=name)
            registered.append(name)
    logger.info("Registered %d packet actions", len(registered))
    return registered
