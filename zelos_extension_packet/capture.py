"""Per-interface capture lifecycle, config parsing, and permission remediation.

One :class:`CaptureSession` per configured interface, each backed by a
``zelos_packet.PacketCapture``. The session is the Start/Stop granularity the
supervisor drives.

``PacketCapture`` runs the capture in the ``zelos-packet-helper`` process on
both platforms. The helper holds whatever privilege the open needs, drops it
before it reads a byte on Linux, and streams decoded rows straight to the
agent over its own SDK connection. Nothing passes through this
process, so no source is handed over and the permission verdict arrives at
Start rather than at construction.

Every session writes into ONE trace source, ``Packet``, and is told apart by
its name, which becomes the prefix of its two events - so the tree reads
``Packet`` -> ``eth0`` -> ``{packets, stats}`` -> fields. That holds on both
backends: the helper is given the same source name and event prefix.

CAN frames of a capture go to a source of their own, ``CAN`` unless configured,
as ``<interface>/Frame`` and, with databases, ``<interface>/<Message>``.

A remote device's interface is a ``zelos_packet.SshPacketCapture`` instead: the
host's own tcpdump over ssh, decoded in this process onto that same source. Its
CAN branch is the capture's name, so two hosts' ``can0`` stay apart.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import pkg

# Re-exported from `agent_filter`, so endpoint resolution raises it without an import cycle.
from .agent_filter import AgentEndpoint, ConfigError, agent_url

logger = logging.getLogger(__name__)

DEFAULT_SNAPLEN = 512
#: Snaplen when ARXML or SOME/IP ports are configured and none is set: a full
#: Ethernet frame, so SOME/IP payloads past ~450 bytes arrive whole.
AUTOETH_SNAPLEN = 1518
DEFAULT_BUFFER_SIZE = 8 * 1024 * 1024
DEFAULT_PROMISCUOUS = False
#: Bytes of each packet stored in the `frame` column. `None` stores every
#: captured byte, which `DEFAULT_SNAPLEN` already bounds.
DEFAULT_STORED_FRAME_BYTES: int | None = None

#: The one trace source every capture writes into; equals `ACTION_PREFIX`.
PACKET_SOURCE_NAME = "Packet"

#: Sources of the ARXML-decoded SOME/IP events (`<Service>/<Element>`) and
#: SoAd PDU events (`<PDU>`), as the package names them for a capture's helper.
SOMEIP_SOURCE_NAME = "SOMEIP"
PDU_SOURCE_NAME = "PDU"

#: Source of a capture's CAN frames and decoded messages, unless `advanced.can.prefix` names one.
DEFAULT_CAN_PREFIX = "CAN"

#: SOME/IP-SD's customary port and DoIP's (ISO 13400-2). `None` turns one off.
DEFAULT_SOMEIP_SD_PORT = 30490
DEFAULT_DOIP_PORT = 13400

#: Catalog path separators (a VLAN interface is named `eth0.100`), for when
#: `zelos_packet.sanitize_name` cannot load.
_PATH_SEPARATORS = re.compile(r"[.:@/\s]+")

#: `zelos_packet.CaptureStats` getters, in full.
STATS_FIELDS = (
    "packets_read",
    "bytes_read",
    "packets_truncated",
    "kernel_packets",
    "kernel_drops",
    "decode_stall_ns",
    "decode_stall_ms",
    "read_errors",
    "kernel_timestamps",
    "fallback_timestamps",
)

#: `zelos_packet.SshCaptureStats` fields, in full. `kernel_*` are None while unknown.
SSH_STATS_FIELDS = (
    "packets_read",
    "bytes_read",
    "packets_truncated",
    "kernel_packets",
    "kernel_drops",
    "reconnects",
    "connected",
)

#: Every `zelos_packet.Metrics` getter except `emit_stall_ns`, which the `_ms` form repeats.
METRICS_FIELDS = (
    "packets_received",
    "packets_emitted",
    "packets_filtered",
    "packets_truncated",
    "bytes_captured",
    "stats_rows_emitted",
    "emit_errors",
    "flush_errors",
    "drain_abandoned",
    "emit_stall_ms",
    "someip_messages",
    "someip_sd_entries",
    "doip_messages",
    "soad_pdus",
    "someip_tp_completed",
    "someip_tp_dropped",
    "someip_unknown",
    "someip_malformed",
    "someip_signal_rows",
    "pdu_signal_rows",
    "pdu_decode_errors",
    "autoeth_malformed",
    "autoeth_truncated",
    "autoeth_resyncs",
    "can_messages_received",
    "can_messages_decoded",
    "can_unknown_messages",
    "can_decode_errors",
)


class CaptureDeniedError(RuntimeError):
    """The OS refused a capture handle. Carries copy-pasteable remediation.

    Deliberately not named ``CapturePermissionError``: that is the typed error
    `zelos-packet` itself raises, and two same-named classes in one traceback
    is a readability trap. This one wraps that one, adding which interface was
    refused and the zero-privilege escape hatch.
    """

    def __init__(self, message: str, remediation: str) -> None:
        super().__init__(message)
        self.remediation = remediation


@dataclass(frozen=True)
class InterfaceConfig:
    """One capture target, with every default already applied.

    With `remote` (a `zelos_packet.RemoteInterface`), `interface` is on that
    host; `promiscuous` and `buffer_size` are the local capture's and do not apply.
    """

    interface: str
    name: str
    snaplen: int = DEFAULT_SNAPLEN
    promiscuous: bool = DEFAULT_PROMISCUOUS
    buffer_size: int = DEFAULT_BUFFER_SIZE
    remote: Any = None

    @property
    def label(self) -> str:
        """The target as messages name it."""
        return self.remote.label if self.remote else self.interface


@dataclass(frozen=True)
class AutoEthConfig:
    """SOME/IP, SOME/IP-SD and DoIP dissection, and the ARXML (absolute paths)
    SOME/IP payloads decode by. Shared by capture, replay and conversion."""

    sd_port: int | None = DEFAULT_SOMEIP_SD_PORT
    someip_ports: tuple[int, ...] = ()
    doip_port: int | None = DEFAULT_DOIP_PORT
    arxml: tuple[str, ...] = ()

    def kwargs(self) -> dict[str, Any]:
        """The native keyword arguments, `PacketCapture` and `PacketDecoder` alike."""
        return {
            "someip_sd_port": self.sd_port,
            "someip_ports": list(self.someip_ports) or None,
            "doip_port": self.doip_port,
            "arxml": list(self.arxml) or None,
        }


DEFAULT_AUTOETH = AutoEthConfig()


@dataclass(frozen=True)
class CanConfig:
    """The source a capture's CAN frames go to and the databases (absolute
    paths) they decode by. Shared by capture, replay and conversion."""

    prefix: str = DEFAULT_CAN_PREFIX
    databases: tuple[str, ...] = ()
    cluster: str | None = None

    def kwargs(self) -> dict[str, Any]:
        """The native database keywords, `PacketCapture` and `PacketDecoder` alike."""
        return {"can_databases": list(self.databases) or None, "can_cluster": self.cluster}


DEFAULT_CAN = CanConfig()


def _resolve_file(raw: str | Path, what: str) -> Path:
    """A path, `~` expanded and relative to the working directory.

    Raises:
        ConfigError: the file does not exist.
    """
    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise ConfigError(f"{what} not found: {path}")
    return path


def _ethernet_arxml(raw: str | Path) -> Path:
    """An Ethernet ARXML file. A DBC is named as what it is: the parser's own
    error does not say where the file belongs."""
    if Path(raw).suffix.lower() == ".dbc":
        raise ConfigError(
            f"{Path(raw).name} is a DBC, which decodes CAN frames: "
            "give it as a CAN database, not as Ethernet ARXML."
        )
    return _resolve_file(raw, "ARXML file")


def parse_autoeth(config: dict) -> AutoEthConfig:
    """`advanced.someip`, `advanced.doip` and `advanced.arxml` as an :class:`AutoEthConfig`.

    `.get` with a default, not `or`: an explicit null port turns that dissector
    off and must survive.

    Raises:
        ConfigError: an ARXML file does not exist, or is a DBC.
    """
    advanced = config.get("advanced") or {}
    someip = advanced.get("someip") or {}
    doip = advanced.get("doip") or {}
    return AutoEthConfig(
        sd_port=someip.get("sd_port", DEFAULT_SOMEIP_SD_PORT),
        someip_ports=tuple(int(p) for p in someip.get("ports") or []),
        doip_port=doip.get("port", DEFAULT_DOIP_PORT),
        arxml=tuple(str(_ethernet_arxml(p)) for p in advanced.get("arxml") or [] if str(p).strip()),
    )


def parse_can(config: dict) -> CanConfig:
    """`advanced.can` as a :class:`CanConfig`.

    Raises:
        ConfigError: a database file does not exist, or the prefix is empty or
        another source of the capture.
    """
    can = (config.get("advanced") or {}).get("can") or {}
    prefix = str(can.get("prefix", DEFAULT_CAN_PREFIX) or "").strip()
    if not prefix:
        raise ConfigError("The CAN prefix is empty. Name the source CAN rows land under.")
    if prefix in (PACKET_SOURCE_NAME, SOMEIP_SOURCE_NAME, PDU_SOURCE_NAME):
        raise ConfigError(
            f"The CAN prefix {prefix!r} is another source of the capture. Pick a different name."
        )
    return CanConfig(
        prefix=prefix,
        databases=tuple(
            str(_resolve_file(p, "CAN database file"))
            for p in can.get("database_files") or []
            if str(p).strip()
        ),
        cluster=str(can.get("cluster") or "").strip() or None,
    )


def sanitize_capture_name(raw: str) -> str:
    """Make `raw` safe as a capture's event-name prefix.

    Dots, colons, '@' and '/' are catalog *path separators* in Zelos, so an
    interface named `eth0.100` (a VLAN) would otherwise produce events that
    cannot be addressed. Collapse them to '_'.

    Defers to `zelos_packet.sanitize_name`: the package applies the rule to
    whatever name it is handed, and this result is what `parse_interfaces` uses
    to reject duplicates, so a disagreement would let two captures collide on
    one event name. The regex below is the fallback for a machine where the
    package is not importable.
    """
    native = pkg.sanitize_name(raw)
    if native is not None:
        return native
    cleaned = _PATH_SEPARATORS.sub("_", raw.strip()).strip("_")
    return cleaned or "capture"


def _remote_interfaces(config: dict) -> list[Any]:
    """The `advanced.remote_devices` section as `zelos_packet.RemoteInterface` values.

    The section's schema and parsing are the package's, shared with every
    extension that captures through it.
    """
    entries = (config.get("advanced") or {}).get("remote_devices")
    if not entries:
        return []
    from zelos_packet.remote_devices import RemoteDeviceConfigError, parse_remote_devices

    try:
        return parse_remote_devices(entries)
    except RemoteDeviceConfigError as exc:
        raise ConfigError(str(exc)) from exc


def parse_interfaces(config: dict) -> list[InterfaceConfig]:
    """Turn `interfaces` and each `advanced.remote_devices` host's `interfaces` into
    :class:`InterfaceConfig` values, local captures first.

    `advanced.snaplen`, `advanced.promiscuous` and `advanced.buffer_size` are
    fanned out to every interface: one byte budget for the whole capture, which
    is how the CLI's single `--snaplen` has always behaved. An unset snaplen is
    `AUTOETH_SNAPLEN` with `advanced.arxml` or `advanced.someip.ports`, else
    `DEFAULT_SNAPLEN`.

    Defaults are applied here as well as in the JSON Schema, so CLI callers -
    which never go through `load_config` - get identical behavior.

    Raises:
        ConfigError: on a missing interface name or a duplicate capture name.
        Duplicates are a hard error rather than a silent rename: the sessions
        share one trace source, and event registration there is strict-create,
        so a duplicate would fail at Start with a native error naming an event
        rather than here naming the config field that caused it.
    """
    entries = config.get("interfaces") or []
    if not isinstance(entries, list):
        raise ConfigError("'interfaces' must be a list of capture configurations")

    advanced = config.get("advanced") or {}
    arxml = any(str(a).strip() for a in advanced.get("arxml") or [])
    payloads = arxml or (advanced.get("someip") or {}).get("ports")
    snaplen = int(advanced.get("snaplen") or (AUTOETH_SNAPLEN if payloads else DEFAULT_SNAPLEN))
    promiscuous = bool(advanced.get("promiscuous", DEFAULT_PROMISCUOUS))
    buffer_size = int(advanced.get("buffer_size") or DEFAULT_BUFFER_SIZE)

    # (interface, configured or default name, remote)
    targets: list[tuple[str, str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ConfigError(f"interfaces[{index}] must be an object")

        interface = str(entry.get("interface") or "").strip()
        if not interface:
            raise ConfigError(
                f"interfaces[{index}] is missing 'interface'. Run the "
                "'List interfaces' action to see the interfaces available on "
                "the machine running the agent."
            )
        targets.append((interface, str(entry.get("name") or "").strip() or interface, None))
    targets += [(remote.interface, remote.name, remote) for remote in _remote_interfaces(config)]

    parsed: list[InterfaceConfig] = []
    seen: dict[str, str] = {}
    for interface, raw_name, remote in targets:
        name = sanitize_capture_name(raw_name)
        if name != raw_name:
            logger.info("Capture name %r sanitized to %r", raw_name, name)

        cfg = InterfaceConfig(
            interface=interface,
            name=name,
            snaplen=snaplen,
            promiscuous=promiscuous,
            buffer_size=buffer_size,
            remote=remote,
        )
        if name in seen:
            raise ConfigError(
                f"Duplicate capture name {name!r} (interfaces {seen[name]!r} "
                f"and {cfg.label!r}). Give each capture a unique 'name'."
            )
        seen[name] = cfg.label
        parsed.append(cfg)
    return parsed


# ─── Permission remediation ─────────────────────────────────────────────────

_REPLAY_HINT = (
    "No capture rights on this machine? Set 'Replay PCAP File' in the extension\n"
    "config to decode a .pcap/.pcapng instead - that path opens no capture handle\n"
    "and needs no privileges."
)


def builtin_grant_instructions(
    *,
    system: str | None = None,
    executable: str | None = None,
) -> str:
    """This extension's own capture-privilege instructions, per platform.

    Pure: no package, no syscalls, so it is testable at the helper seam and is
    available even when `zelos-packet` cannot be imported - which is exactly
    when a user still needs to be told what capture costs here.

    Names `executable` outright rather than an abstract "your python": the
    grant runs `zelos_packet`, so it must be the interpreter this extension
    runs under, and a user copy-pasting `python3` under sudo gets the system
    one, which cannot import the package.
    """
    system = system or platform.system()
    executable = executable or sys.executable or "python3"

    if system == "Linux":
        body = f"""
Live capture needs CAP_NET_RAW. Grant it once, per machine:

    sudo {executable} -m zelos_packet install-helper

That installs a small privileged helper (cap_net_raw only) and adds you to the
zelos-packet group. Members of that group can capture traffic on this machine.
The helper opens the capture socket, drops every capability before it reads a
byte, and streams decoded packets back - it never hands out the socket, so
membership does not let anyone send frames.

Then log out and back in, and restart the agent: a session's groups are fixed
at login. Check the grant with:

    {executable} -m zelos_packet status
"""
    elif system == "Darwin":
        # The SEND caveat is macOS-only: /dev/bpf* opens read-write.
        body = f"""
Live capture reads /dev/bpf*, which is root-only by default on macOS. Grant
access once, per machine:

    sudo {executable} -m zelos_packet install-helper

That installs a boot-time daemon (Wireshark's ChmodBPF shape) putting
/dev/bpf* in the access_bpf group, and adds you to it. Members of that group
can also SEND arbitrary frames on this machine, not only capture them: a bpf
device is opened read-write and capture needs the write side.

Then quit and reopen Zelos: a running app keeps the groups it started with,
and macOS gives a new process the group right away. Check the grant with:

    {executable} -m zelos_packet status
"""
    else:
        body = f"""
Live capture is supported on Linux (AF_PACKET) and macOS (/dev/bpf) only in this
release; this machine reports {system!r}.
"""

    return f"{body.strip()}\n\n{_REPLAY_HINT}"


def capture_grant_instructions(
    *,
    system: str | None = None,
    executable: str | None = None,
) -> str:
    """Copy-pasteable instructions for granting capture rights on this OS.

    Prefers ``zelos_packet.permission_remediation()``: that package opens the
    handle, so its text is authoritative and cannot drift from what the native
    backend actually requires. It is compiled for the running platform, so it
    only applies when `system` is this machine; otherwise, and whenever the
    package is unavailable, fall back to
    :func:`builtin_grant_instructions`.

    Carries no "permission denied" claim, so it can also be handed to a user
    whose Start failed for some other reason (missing package, no NICs).
    """
    resolved = system or platform.system()
    if resolved == platform.system():
        native = pkg.permission_remediation().strip()
        if native:
            gap = _session_group_gap(resolved)
            parts = [gap] if gap else []
            parts.append(native)
            # Only when the native text has not already named this interpreter.
            hint = _this_interpreter_hint(executable)
            if resolved in ("Linux", "Darwin") and _command_of(hint) not in native:
                parts.append(hint)
            # The gap message, when present, says this and more precisely.
            if resolved == "Linux" and not gap:
                parts.append(_SESSION_STEP)
            parts.append(_REPLAY_HINT)
            return "\n\n".join(parts)
    return builtin_grant_instructions(system=system, executable=executable)


#: The Linux group `zelos_packet install-helper` puts the helper in.
LINUX_CAPTURE_GROUP = "zelos-packet"


def _session_group_gap(system: str | None = None) -> str | None:
    """Linux: the user is in the capture group but THIS process is not.

    The grant is complete and `install-helper` says so, yet every start still
    fails: Linux fixes a process's supplementary groups when its login session
    is created, so a session that predates the `usermod -aG` never sees the new
    group, and neither does anything it launches. Restarting the app inside
    that session changes nothing, which is the trap. Detecting it turns a
    generic "run the sudo command again" into the one instruction that works.
    """
    if (system or platform.system()) != "Linux":
        return None
    try:
        import getpass
        import grp

        group = grp.getgrnam(LINUX_CAPTURE_GROUP)
    except (KeyError, ImportError):
        return None  # No group yet: the bootstrap command really is the answer.
    if group.gr_gid in os.getgroups():
        return None  # This process has it; the denial is something else.
    if getpass.getuser() not in group.gr_mem:
        return None  # Genuinely not a member: the bootstrap command applies.
    return (
        f"You are already in the {LINUX_CAPTURE_GROUP} group, but this process is not.\n"
        "Linux fixes a process's groups when its login session starts, and this\n"
        "session started before the grant. The grant itself is fine, and running\n"
        "it again will not help.\n"
        "\n"
        "Closing and reopening Zelos does NOT fix this. Do one of these:\n"
        "\n"
        "    1. Log out of your desktop session completely, then log back in.\n"
        "    2. Or reboot the machine.\n"
        "\n"
        "Then start the extension again."
    )


#: Linux: a new group reaches a process only through a new login session.
_SESSION_STEP = """After granting, your current login session still does not have the new group.
Closing and reopening Zelos is NOT enough:

    1. Log out of your desktop session completely, then log back in
       (rebooting also works).
    2. Start the extension again."""


def _command_of(hint: str) -> str:
    """The bare `sudo ... install-helper` line out of a hint block."""
    for line in hint.splitlines():
        if line.strip().startswith("sudo "):
            return line.strip()
    return hint.strip()


def _this_interpreter_hint(executable: str | None = None) -> str:
    """Pin the native text's bootstrap command to the interpreter that failed.

    A command written as `sudo "$(command -v python3)" ...` is right for someone
    who hit the error in their own venv and wrong here: the agent's extension
    environment is not on the user's PATH, so pasting it into a terminal grants
    the *system* python, which cannot import `zelos_packet`.
    """
    return (
        "The extension runs under this interpreter, so run exactly:\n\n"
        f"    sudo {executable or sys.executable or 'python3'} -m zelos_packet install-helper"
    )


def _diagnosis(exc: BaseException) -> str:
    """The native error's first paragraph: what went wrong, not how to fix it.

    zelos_packet embeds the whole grant block in the error it raises, and
    `remediation_text` appends that same block, so carrying both printed the
    sudo command twice. The remediation is the copy that stays.
    """
    return str(exc).split("\n\n", 1)[0].strip()


def remediation_text(
    interface: str,
    *,
    system: str | None = None,
    executable: str | None = None,
) -> str:
    """What a user sees when a capture handle is refused."""
    return f"Capture is not available on {interface!r}.\n\n" + capture_grant_instructions(
        system=system, executable=executable
    )


# ─── Capture session ────────────────────────────────────────────────────────


#: The live namespace's shared `packet` source, built on first use. See
#: :func:`make_trace_source`.
_live_source: Any = None

#: The live namespace's `SOMEIP`, `PDU` and CAN sources by name, built on
#: first use, for the same one-object reason.
_live_signal_sources: dict[str, Any] = {}


def make_trace_source(namespace: Any = None, *, cached: bool = True) -> Any:
    """The ``packet`` source every capture in this process writes into.

    ONE object, not one per session. Two `TraceSource`s under one name is not
    a duplicate-name error - `TraceNamespace` keys its registry by UUID, so
    both register, and the query layer's `by_path` resolution then buckets them
    together and keeps only the newest, silently hiding the other's rows. It
    also defeats the duplicate-event guard, which is per-source: two same-named
    sources will each accept ``eth0/packets`` without complaint. Sessions are
    kept apart by their event-name prefix instead, which `parse_interfaces`
    guarantees is unique.

    ``cached`` picks the source type, and it is a throughput decision. A
    ``TraceSourceCache`` keeps last-value navigation available, which live
    capture wants; a plain ``TraceSource`` is the only one the native sink can
    hand whole Arrow batches to (a cache has no ``log_batch``, deliberately -
    it would bypass the last-value map). File conversion navigates nothing, so
    it passes ``cached=False``: measured on a 50k-packet convert with frames
    logged, 2870 ns/packet cached vs 801 plain.

    `namespace` of None is the global namespace `zelos_sdk.init()` set up - the
    live path, and the only one that shares. Conversion passes its own
    namespace and gets its own source, so nothing it decodes reaches an agent
    and nothing is retained after it finishes.
    """
    import zelos_sdk

    factory = zelos_sdk.TraceSourceCache if cached else zelos_sdk.TraceSource
    if namespace is not None:
        return factory(PACKET_SOURCE_NAME, namespace=namespace)

    # The first live caller's `cached` choice wins: a second source under one name hides rows.
    global _live_source
    if _live_source is None:
        _live_source = factory(PACKET_SOURCE_NAME, namespace=None)
    return _live_source


def make_signal_source(name: str, namespace: Any = None, *, cached: bool = True) -> Any:
    """Source `name` (``SOMEIP``, ``PDU``, the CAN prefix) of decoded events, beside
    `make_trace_source`'s.

    Same rules: one live object per name and process, a fresh one per
    conversion namespace, and `cached` picks the type.
    """
    import zelos_sdk

    factory = zelos_sdk.TraceSourceCache if cached else zelos_sdk.TraceSource
    if namespace is not None:
        return factory(name, namespace=namespace)
    if name not in _live_signal_sources:
        _live_signal_sources[name] = factory(name, namespace=None)
    return _live_signal_sources[name]


@dataclass
class CaptureSession:
    """Lifecycle wrapper around one ``zelos_packet.PacketCapture``, or one
    ``SshPacketCapture`` when the config names a remote host."""

    config: InterfaceConfig
    endpoint: AgentEndpoint | None = None
    log_frames: bool = True
    stored_frame_bytes: int | None = DEFAULT_STORED_FRAME_BYTES
    autoeth: AutoEthConfig = AutoEthConfig()
    can: CanConfig = CanConfig()
    _capture: Any = field(default=None, init=False, repr=False)

    @property
    def name(self) -> str:
        return self.config.name

    def capture_kwargs(self) -> dict[str, Any]:
        """Arguments handed to ``PacketCapture``. Split out so tests can assert
        the exclusion parameters without constructing anything.

        Keyword names are the native ones; the package is pinned `==`, so
        there is nothing to negotiate.

        ``agent_url`` is passed explicitly even though the package resolves the
        same default: it decides where the helper's rows go, and
        the exclusion literals below were resolved from that same URL. Letting
        the two be derived independently is how a capture ends up excluding one
        endpoint and publishing to another.
        """
        return {
            "interface": self.config.interface,
            # Prefixes this capture's two events, which is what keeps several
            # sessions on the one shared source from colliding.
            "name": self.config.name,
            "snaplen": self.config.snaplen,
            "promiscuous": self.config.promiscuous,
            "buffer_bytes": self.config.buffer_size,
            "agent_url": agent_url(),
            "exclude_agent_addrs": list(self.endpoint.literals) if self.endpoint else None,
            "exclude_agent_port": self.endpoint.port if self.endpoint else None,
            # The helper writes the ARXML-decoded rows to its own SOMEIP and PDU sources.
            **self.autoeth.kwargs(),
            # And CAN frames to the source of this name, decoded by the databases.
            "can_source_name": self.can.prefix,
            **self.can.kwargs(),
        }

    def ssh_kwargs(self) -> dict[str, Any]:
        """Arguments handed to ``SshPacketCapture``.

        The decode runs in this process, so the shared sources are handed over:
        with ARXML, every remote capture decodes into the one `SOMEIP` and the
        one `PDU` source. The agent exclusion is the local capture's: the remote
        capture excludes its own ssh session instead.
        """

        def signals(kind: str) -> Any:
            return make_signal_source(kind) if self.autoeth.arxml else None

        return {
            **self.config.remote.capture_kwargs(),
            "snaplen": self.config.snaplen,
            "name": self.config.name,
            "source": make_trace_source(),
            "signal_source": signals(SOMEIP_SOURCE_NAME),
            "pdu_source": signals(PDU_SOURCE_NAME),
            "log_frames": self.log_frames,
            "stored_frame_bytes": self.stored_frame_bytes,
            **self.autoeth.kwargs(),
            "can_source": make_signal_source(self.can.prefix),
            **self.can.kwargs(),
        }

    def _start_ssh(self) -> None:
        """Errors pass through as raised: they name the host, the stage that
        failed and the ssh command, and the local grant does not apply."""
        try:
            self._capture = pkg.module().SshPacketCapture(**self.ssh_kwargs())
            self._capture.start()
        except Exception:
            self._capture = None
            raise
        logger.info(
            "Capturing %s over ssh into %s.%s/packets (snaplen=%d, sudo=%s, filter=%s)",
            self.config.label,
            PACKET_SOURCE_NAME,
            self.config.name,
            self.config.snaplen,
            self.config.remote.sudo,
            self.config.remote.filter or "-",
        )

    def start(self) -> None:
        """Construct the capture and begin emitting.

        `zelos_sdk.init()` must already have run: the
        source is resolved through the SDK's ABI capsule at construction time.

        A privilege failure surfaces synchronously rather than from a
        background thread: at construction when no runnable helper is
        installed, or from `start()` when the helper ran and the kernel
        refused it. Both are caught below and carry the same remediation.

        No source is handed over: the rows are produced in the helper's process,
        behind its own SDK connection, and passing a source here is a hard error
        so it cannot look like silent data loss.
        """
        if self.config.remote:
            return self._start_ssh()
        try:
            module = pkg.module()
            self._capture = module.PacketCapture(
                log_frames=self.log_frames,
                stored_frame_bytes=self.stored_frame_bytes,
                **self.capture_kwargs(),
            )
            self._capture.start()
        except Exception as exc:
            # Dropping the handle is what stops a constructed-but-unstarted
            # capture from pinning its source for the session's lifetime.
            self._capture = None
            if pkg.is_permission_error(exc):
                raise CaptureDeniedError(
                    f"Capture on {self.config.interface!r} was denied: {_diagnosis(exc)}",
                    remediation_text(self.config.interface),
                ) from exc
            raise

        if not self.log_frames:
            frames = "off"
        elif self.stored_frame_bytes is None:
            frames = "whole frame"
        else:
            frames = f"first {self.stored_frame_bytes} B"
        logger.info(
            "Capturing %s into %s.%s/packets via the helper "
            "(snaplen=%d, promiscuous=%s, buffer=%d B, frames=%s)",
            self.config.interface,
            PACKET_SOURCE_NAME,
            self.config.name,
            self.config.snaplen,
            self.config.promiscuous,
            self.config.buffer_size,
            frames,
        )

    def stats(self) -> dict[str, Any]:
        """Read-loop counters plus decoder counters, or a not-started marker."""
        # One snapshot: a concurrent stop() nulls the field, and re-reading it
        # between the None check and the calls would raise AttributeError.
        cap = self._capture
        if cap is None:
            return {"interface": self.config.interface, "name": self.name, "running": False}
        stats = cap.stats()
        metrics = cap.metrics()
        return {
            "interface": self.config.interface,
            **({"remote_host": self.config.remote.host} if self.config.remote else {}),
            "name": self.name,
            "running": bool(getattr(cap, "is_active", True)),
            "error": getattr(cap, "error", None),
            **{
                field: getattr(stats, field)
                for field in (SSH_STATS_FIELDS if self.config.remote else STATS_FIELDS)
            },
            "metrics": {field: getattr(metrics, field) for field in METRICS_FIELDS},
        }

    def failure(self) -> str | None:
        """Why a started capture is no longer running, or None while it is."""
        cap = self._capture
        if cap is None or getattr(cap, "is_active", True):
            return None
        ended = "the remote capture ended" if self.config.remote else "the capture helper exited"
        return getattr(cap, "error", None) or ended

    def stop(self) -> None:
        """Stop capturing.

        ``PacketCapture.stop()`` is bounded at ~3s on both backends. In-process
        it joins the reader thread and drains the batch in flight, so returning
        implies every row is through the sink; the router itself is drained
        (blocking) by the SDK's atexit hook, which is why the CLI returns
        normally from `main` rather than calling `os._exit`. On the helper
        backend it signals the process, which drains the kernel buffer, emits
        its final ``pkt_stats`` row and lets its own router hand everything to
        the agent inside the same bound, and then reaps it - escalating to
        SIGKILL rather than waiting past the bound.
        """
        if self._capture is None:
            return
        ended = self.failure()
        try:
            self._capture.stop()
        except Exception:
            # An ended capture re-raises the failure already reported.
            if not ended:
                logger.exception("Error stopping capture on %s", self.config.label)
        self._capture = None
        logger.info("Stopped capture on %s", self.config.label)


# ─── Interfaces, replay, permission probe ───────────────────────────────────


def list_interfaces() -> list[dict[str, Any]]:
    """Enumerate NICs on the machine running the agent."""
    interfaces = []
    for iface in pkg.module().list_interfaces():
        interfaces.append(
            {
                "name": iface.name,
                "index": iface.index,
                "is_up": iface.is_up,
                # IFF_RUNNING: administratively up is not the same as "has a
                # carrier", and capturing a down link looks like a hang.
                "is_running": iface.is_running,
                "is_loopback": iface.is_loopback,
                "addresses": list(iface.addresses),
                "mac": iface.mac,
            }
        )
    return interfaces


def make_decoder(
    name: str,
    *,
    log_frames: bool = True,
    stored_frame_bytes: int | None = DEFAULT_STORED_FRAME_BYTES,
    namespace: Any = None,
    cached: bool = True,
    autoeth: AutoEthConfig = DEFAULT_AUTOETH,
    can: CanConfig = DEFAULT_CAN,
) -> Any:
    """A ``PacketDecoder`` emitting into `namespace` under a sanitized `name`.

    Rows land at ``Packet.{name}/packets.<field>``: the decoder shares the
    ``Packet`` source with every live capture and is told apart by `name`,
    exactly as a capture is. CAN frames land on the `can.prefix` source, by
    interface: ``CAN.<interface>/Frame``.

    Shared by replay (global namespace, streaming to an agent) and by
    `converter` (its own namespace, writing a file), so the two cannot drift
    apart on naming or constructor keywords. `cached` is the one thing they
    genuinely disagree on - see `make_trace_source`.
    """
    source = make_trace_source(namespace, cached=cached)

    # The SOMEIP and PDU sources only when an ARXML decodes into them.
    def signals(kind: str) -> Any:
        return make_signal_source(kind, namespace, cached=cached) if autoeth.arxml else None

    return pkg.module().PacketDecoder(
        name=sanitize_capture_name(name),
        source=source,
        log_frames=log_frames,
        stored_frame_bytes=stored_frame_bytes,
        signal_source=signals(SOMEIP_SOURCE_NAME),
        pdu_source=signals(PDU_SOURCE_NAME),
        **autoeth.kwargs(),
        can_source=make_signal_source(can.prefix, namespace, cached=cached),
        **can.kwargs(),
    )


def replay_pcap(
    path: str | Path,
    *,
    name: str = "pcap",
    log_frames: bool = True,
    stored_frame_bytes: int | None = DEFAULT_STORED_FRAME_BYTES,
    autoeth: AutoEthConfig = DEFAULT_AUTOETH,
    can: CanConfig = DEFAULT_CAN,
) -> dict[str, Any]:
    """Decode a pcap/pcapng into the *live* trace namespace. No privileges required.

    Paced at the capture's own rate and shifted by one constant offset so the
    first packet lands at now: spacing is exact, only the epoch moves.

    This is the streaming path: rows go wherever `zelos_sdk.init()` pointed them.
    To write a `.trz` and nothing else, use `converter.convert_pcap` - it needs
    no agent and never calls `init()`.
    """
    pcap = Path(path).expanduser()
    if not pcap.exists():
        raise ConfigError(f"Replay file not found: {pcap}")

    logger.info(
        "Replaying %s into %s.%s/packets", pcap, PACKET_SOURCE_NAME, sanitize_capture_name(name)
    )
    decoder = make_decoder(
        name,
        log_frames=log_frames,
        stored_frame_bytes=stored_frame_bytes,
        autoeth=autoeth,
        can=can,
    )
    count = decoder.convert_file(str(pcap), realtime=True)
    decoder.flush()
    logger.info("Replay of %s complete: %d packets", pcap.name, count)
    return {"file": str(pcap), "packets": count}


def probe_permissions(interface: str | None = None) -> dict[str, Any]:
    """Report whether live capture would work, from `zelos_packet status`, without opening a handle.

    Returns a result dict rather than raising, because this is the answer to
    "will Start work?" and callers want the remediation text either way.

    One honest limit, reported in ``backend``. On Linux without CAP_NET_RAW the
    capture runs in the helper process, and the socket is opened *there* - so
    what this proves is that a runnable, executable helper is installed, not
    that the kernel will honor its capability. A stripped xattr or a nosuid
    mount still fails at Start; ``python -m zelos_packet status`` reports those
    directly.
    """
    system = platform.system()
    # `capture_supported()` is the package's own compiled-in answer; the
    # platform check is the fallback for when it is not importable.
    supported = pkg.capture_supported() if pkg.available() else system in ("Linux", "Darwin")

    def denied(reason: str, target: str | None = None, remediation: str | None = None) -> dict:
        # Every failure carries instructions; only a refusal passes the "not available" header.
        return {
            "supported": supported,
            "can_capture": False,
            "backend": "",
            "platform": system,
            "interface": target or "",
            "reason": reason,
            "remediation": (
                remediation
                if remediation is not None
                else capture_grant_instructions(system=system)
            ),
        }

    if not pkg.available():
        return denied(pkg.skip_reason(), interface)

    # The verdict is the machine's, not an interface's: a name is only echoed back.
    target = interface or ""

    # The package's verdict is reachable only through its CLI; a start would register events.
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "zelos_packet", "status"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        return denied(f"{type(exc).__name__}: {exc}", target)
    if proc.returncode != 0:
        # The verdict line is the last non-empty line `status` prints.
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        return denied(
            lines[-1] if lines else "zelos_packet status reported no capture privilege",
            target,
            remediation=remediation_text(target) if target else None,
        )
    return {
        "supported": True,
        "can_capture": True,
        "backend": "helper",
        "platform": system,
        "interface": target,
        "reason": "",
        "remediation": "",
    }
