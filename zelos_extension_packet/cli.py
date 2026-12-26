"""App-config mode (how the supervisor launches us) plus explicit subcommands."""

from __future__ import annotations

import logging
import signal
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

import rich_click as click
import zelos_sdk
from zelos_sdk.extensions import ConfigValidationError, load_config

from . import ACTION_PREFIX, pkg
from . import actions as packet_actions
from .agent_filter import resolve_agent_endpoint as _resolve_agent_endpoint
from .capture import (
    DEFAULT_CAN_PREFIX,
    DEFAULT_STORED_FRAME_BYTES,
    AutoEthConfig,
    CanConfig,
    CaptureDeniedError,
    CaptureSession,
    ConfigError,
    InterfaceConfig,
    parse_autoeth,
    parse_can,
    parse_interfaces,
    probe_permissions,
    replay_pcap,
)
from .capture import (
    list_interfaces as _list_interfaces,
)
from .converter import capture_stem, convert_paths

logger = logging.getLogger(__name__)

SOURCE_PREFIX = ACTION_PREFIX


def _attach_trace_logging() -> None:
    """Log records ride the extension's own trace source, `Packet/log`, next to
    the captures rather than as a `Packet_log` sibling. After `init`, so the
    global source exists; once per process, since commands can nest in tests."""
    from zelos_sdk.hooks.logging import TraceLoggingHandler

    root = logging.getLogger()
    if any(isinstance(h, TraceLoggingHandler) for h in root.handlers):
        return
    handler = TraceLoggingHandler(zelos_sdk.init_global_source(SOURCE_PREFIX))
    handler.setLevel(logging.INFO)
    root.addHandler(handler)


def _apply_log_level(config: dict) -> None:
    level_name = (config.get("advanced") or {}).get("log_level", "INFO")
    level = getattr(logging, str(level_name), None)
    if isinstance(level, int):
        logging.getLogger().setLevel(level)
    else:
        logger.warning("Invalid log level %r, using INFO", level_name)
        logging.getLogger().setLevel(logging.INFO)


def _install_shutdown(stop_event: threading.Event) -> None:
    def handler(signum: int, _frame: FrameType | None) -> None:
        logger.info("Received signal %d, shutting down packet capture...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def _install_replay_shutdown() -> None:
    """Turn a supervisor Stop during a replay into an unwind, not a kill.

    Default SIGTERM handling tears the process down without running any
    `finally`, which leaves a half-written .trz behind. Raising instead lets the
    `TraceWriter` context manager close the file. A paced `convert_file`
    checks for signals every 100 ms, so the handler fires mid-file.
    """

    def handler(signum: int, _frame: FrameType | None) -> None:
        logger.info("Received signal %d, stopping replay...", signum)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def _run_sessions(sessions: list[CaptureSession]) -> None:
    """Start every session, wait for shutdown, then stop them in reverse order.

    A capture that ends while running is one ERROR line; the rest keep
    capturing. When the last one ends this raises, and the caller exits
    non-zero. Unwinding (rather than `os._exit`) matters: the SDK registers an
    atexit hook that drains the global trace namespace and blocks until every
    queued event has been delivered.
    """
    stop_event = threading.Event()
    _install_shutdown(stop_event)

    started: list[CaptureSession] = []
    try:
        for session in sessions:
            session.start()
            started.append(session)
        logger.info(
            "Capturing on %d interface%s; waiting for stop",
            len(started),
            "s" if len(started) != 1 else "",
        )
        # Polled: a bare wait() ignores Ctrl+C on Windows, the agent's stop signal there.
        ended: set[str] = set()
        while not stop_event.wait(0.5):
            for session in started:
                if session.name in ended or not (reason := session.failure()):
                    continue
                ended.add(session.name)
                message = f"Capture on {session.config.label} ended: {reason}"
                if len(ended) == len(started):
                    # Nothing left to capture: the caller logs this and exits non-zero.
                    raise RuntimeError(f"{message}. Capture has stopped on all interfaces.")
                logger.error("%s", message)
    finally:
        for session in reversed(started):
            session.stop()


def _fail(message: str) -> None:
    """Log a legible one-line reason and exit non-zero.

    The supervisor does not restart a crashed extension, so a clear final log
    line in `extension.log` is the whole user experience of a failed start.
    """
    logger.error("%s", message)
    sys.exit(1)


def _resolve_output_file(file: Path | None) -> Path | None:
    if file is None:
        return None
    if str(file) == ".":
        return Path(f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.trz")
    return file


def run_app_mode(file: Path | None = None) -> None:
    """Run from the Zelos App / supervisor configuration (no subcommand)."""
    try:
        config = load_config()
    except ConfigValidationError as exc:
        _fail("Invalid configuration: " + "; ".join(m.strip(" •") for m in exc.errors))
    _apply_log_level(config)

    advanced = config.get("advanced") or {}
    log_frames = bool(advanced.get("log_frames", True))
    stored_frame_bytes = advanced.get("stored_frame_bytes", DEFAULT_STORED_FRAME_BYTES)
    replay = str(advanced.get("replay_pcap") or "").strip()
    try:
        autoeth = parse_autoeth(config)
        can = parse_can(config)
    except ConfigError as exc:
        _fail(str(exc))

    interfaces: list[InterfaceConfig] = []
    if not replay:
        try:
            interfaces = parse_interfaces(config)
        except ConfigError as exc:
            _fail(str(exc))
        if not interfaces:
            _fail(
                "Nothing to do: no interfaces or remote devices are configured and no "
                "replay file is set. Add an interface (run the 'List interfaces' action to "
                "see what this machine has), add a remote device, or set 'Replay PCAP File' "
                "to decode a capture instead."
            )

    output_file = _resolve_output_file(file)

    # Actions are registered before init(); the `Packet/` prefix comes from init().
    packet_actions.register_actions(zelos_sdk.actions_registry)
    zelos_sdk.init(name=SOURCE_PREFIX, log_level="info", actions=True)
    _attach_trace_logging()

    if not pkg.available():
        _fail(pkg.skip_reason())

    if replay:
        logger.info("Replay mode: decoding %s (no capture handle is opened)", replay)
        _install_replay_shutdown()
        try:
            replay_kwargs = {
                "name": capture_stem(Path(replay)),
                "log_frames": log_frames,
                "stored_frame_bytes": stored_frame_bytes,
                "autoeth": autoeth,
                "can": can,
            }
            if output_file:
                with zelos_sdk.TraceWriter(str(output_file)):
                    replay_pcap(replay, **replay_kwargs)
            else:
                replay_pcap(replay, **replay_kwargs)
        except ConfigError as exc:
            _fail(str(exc))
        except KeyboardInterrupt:
            # The writer is closed by the unwind; say so rather than exiting mute.
            logger.warning("Replay of %s stopped before it finished", replay)
        except Exception as exc:
            logger.exception("Replay failed")
            _fail(f"Replay of {replay} failed: {exc}")
        return

    try:
        endpoint = _resolve_agent_endpoint()
    except ConfigError as exc:
        # An agent host that resolves to nothing: capturing without the exclusion feeds back.
        _fail(str(exc))
    logger.info("Excluding agent traffic: %s", endpoint.describe())
    sessions = [
        CaptureSession(
            cfg,
            endpoint=endpoint,
            log_frames=log_frames,
            stored_frame_bytes=stored_frame_bytes,
            autoeth=autoeth,
            can=can,
        )
        for cfg in interfaces
    ]
    for session in sessions:
        packet_actions.CAPTURES[session.name] = session

    try:
        if output_file:
            logger.info("Recording trace to: %s", output_file)
            with zelos_sdk.TraceWriter(str(output_file)):
                _run_sessions(sessions)
        else:
            _run_sessions(sessions)
    except CaptureDeniedError as exc:
        # Exit cleanly with the remediation, rather than a traceback: the
        # supervisor does not restart on crash, so this message is the fix.
        logger.error("%s\n\n%s", exc, exc.remediation)
        sys.exit(1)
    except (ValueError, RuntimeError, PermissionError) as exc:
        # A typo'd interface (InterfaceNotFoundError, a ValueError), a native
        # capture failure (RuntimeError) or a remote host's refusal
        # (PermissionError): one legible line, not a traceback.
        _fail(str(exc))
    finally:
        packet_actions.CAPTURES.clear()


# ─── Subcommands ────────────────────────────────────────────────────────────


def _autoeth_options(command):
    """`--arxml`, `--someip-port`, `--no-someip-sd`, `--no-doip`: the app's
    Advanced SOME/IP, DoIP and ARXML settings."""
    for option in reversed(
        [
            click.option(
                "--arxml",
                multiple=True,
                type=click.Path(path_type=Path),
                help="AUTOSAR ARXML file to decode SOME/IP payloads by. Repeatable: one system.",
            ),
            click.option(
                "--someip-port",
                multiple=True,
                type=click.IntRange(1, 65535),
                help="Another SOME/IP port, beyond those SD offers and the ARXML name. Repeatable.",
            ),
            click.option("--no-someip-sd", is_flag=True, help="Do not dissect SOME/IP-SD (30490)."),
            click.option("--no-doip", is_flag=True, help="Do not dissect DoIP (13400)."),
        ]
    ):
        command = option(command)
    return command


def _autoeth(
    arxml: tuple[Path, ...], someip_port: tuple[int, ...], no_someip_sd: bool, no_doip: bool
) -> AutoEthConfig:
    """The CLI flags through the app config's parser, so paths resolve alike."""
    advanced: dict = {"arxml": [str(a) for a in arxml], "someip": {"ports": list(someip_port)}}
    if no_someip_sd:
        advanced["someip"]["sd_port"] = None
    if no_doip:
        advanced["doip"] = {"port": None}
    try:
        return parse_autoeth({"advanced": advanced})
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _can_options(command):
    """`--can-database`, `--can-cluster`, `--can-prefix`: the app's Advanced CAN settings."""
    for option in reversed(
        [
            click.option(
                "--can-database",
                multiple=True,
                type=click.Path(path_type=Path),
                help="DBC or ARXML file to decode CAN frames by. Repeatable: a later file wins.",
            ),
            click.option("--can-cluster", default="", help="CAN cluster of the CAN ARXML."),
            click.option(
                "--can-prefix",
                default=DEFAULT_CAN_PREFIX,
                show_default=True,
                help="Trace source the CAN rows land under.",
            ),
        ]
    ):
        command = option(command)
    return command


def _can(can_database: tuple[Path, ...], can_cluster: str, can_prefix: str) -> CanConfig:
    """The CLI flags through the app config's parser, so paths resolve alike."""
    can = {
        "database_files": [str(d) for d in can_database],
        "cluster": can_cluster,
        "prefix": can_prefix,
    }
    try:
        return parse_can({"advanced": {"can": can}})
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("interfaces")
def interfaces_cmd() -> None:
    """List capturable network interfaces."""
    if not pkg.available():
        raise click.ClickException(pkg.skip_reason())
    for iface in _list_interfaces():
        flags = []
        if iface.get("is_up"):
            flags.append("up")
        if iface.get("is_loopback"):
            flags.append("loopback")
        addresses = ", ".join(str(a) for a in iface.get("addresses") or []) or "-"
        click.echo(f"{iface['name']:<16} {'/'.join(flags) or '-':<14} {addresses}")


@click.command("check")
@click.option(
    "--interface", default="", help="Interface to name in the result; the check is machine-wide."
)
def check_cmd(interface: str) -> None:
    """Probe whether live capture is permitted, and print how to fix it."""
    result = probe_permissions(interface.strip() or None)
    if result.get("can_capture"):
        click.echo(f"Capture is permitted on {result.get('interface') or 'this machine'}.")
        return
    click.echo(result.get("reason") or "Capture is not permitted.")
    if result.get("remediation"):
        click.echo("")
        click.echo(result["remediation"])
    raise SystemExit(1)


@click.command("capture")
@click.argument("interface", nargs=-1, required=True)
@click.option(
    "--snaplen",
    type=int,
    default=None,
    help="Bytes per packet. [default: 512; 1518 with --arxml or --someip-port]",
)
@click.option("--promiscuous", is_flag=True, help="Capture frames not addressed to this host.")
@click.option(
    "--buffer-size", type=int, default=8 * 1024 * 1024, show_default=True, help="Kernel buffer."
)
@click.option("--no-frames", is_flag=True, help="Do not populate the `frame` Binary column.")
@click.option(
    "--file",
    type=click.Path(path_type=Path),
    default=None,
    is_flag=False,
    flag_value=".",
    help="Record trace to .trz (defaults to a UTC-stamped name).",
)
@_autoeth_options
@_can_options
def capture_cmd(
    interface: tuple[str, ...],
    snaplen: int | None,
    promiscuous: bool,
    buffer_size: int,
    no_frames: bool,
    file: Path | None,
    arxml: tuple[Path, ...],
    someip_port: tuple[int, ...],
    no_someip_sd: bool,
    no_doip: bool,
    can_database: tuple[Path, ...],
    can_cluster: str,
    can_prefix: str,
) -> None:
    """Capture one or more interfaces without app configuration.

    Examples:

      zelos-extension-packet capture eth0

      zelos-extension-packet capture eth0 eth1 --snaplen 1518 --file
    """
    # The app's duplicate-name check: `capture eth0.1 eth0:1` sanitizes to one name.
    try:
        configs = parse_interfaces(
            {
                "interfaces": [{"interface": name} for name in interface],
                "advanced": {
                    "snaplen": snaplen,
                    "promiscuous": promiscuous,
                    "buffer_size": buffer_size,
                    # an unset --snaplen follows these, as the app's settings
                    "arxml": [str(a) for a in arxml],
                    "someip": {"ports": list(someip_port)},
                },
            }
        )
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    autoeth = _autoeth(arxml, someip_port, no_someip_sd, no_doip)
    can = _can(can_database, can_cluster, can_prefix)

    packet_actions.register_actions(zelos_sdk.actions_registry)
    zelos_sdk.init(name=SOURCE_PREFIX, log_level="info", actions=True)
    _attach_trace_logging()

    if not pkg.available():
        raise click.ClickException(pkg.skip_reason())

    try:
        endpoint = _resolve_agent_endpoint()
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    logger.info("Excluding agent traffic: %s", endpoint.describe())

    sessions = [
        CaptureSession(cfg, endpoint=endpoint, log_frames=not no_frames, autoeth=autoeth, can=can)
        for cfg in configs
    ]
    for session in sessions:
        packet_actions.CAPTURES[session.name] = session

    output_file = _resolve_output_file(file)
    try:
        if output_file:
            logger.info("Recording trace to: %s", output_file)
            with zelos_sdk.TraceWriter(str(output_file)):
                _run_sessions(sessions)
        else:
            _run_sessions(sessions)
    except CaptureDeniedError as exc:
        raise click.ClickException(f"{exc}\n\n{exc.remediation}") from exc
    except (ValueError, RuntimeError, PermissionError) as exc:
        # Same one-line failure as app mode: a typo'd interface must not print
        # a traceback. ClickException is this command's `_fail`.
        raise click.ClickException(str(exc)) from exc
    finally:
        packet_actions.CAPTURES.clear()


@click.command("replay")
@click.argument("pcap", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--name",
    default="",
    help="Names this capture's branch in the signal tree (default: the file stem).",
)
@click.option("--no-frames", is_flag=True, help="Do not populate the `frame` Binary column.")
@click.option(
    "--file",
    type=click.Path(path_type=Path),
    default=None,
    is_flag=False,
    flag_value=".",
    help="Record trace to .trz (defaults to a UTC-stamped name).",
)
@_autoeth_options
@_can_options
def replay_cmd(
    pcap: Path,
    name: str,
    no_frames: bool,
    file: Path | None,
    arxml: tuple[Path, ...],
    someip_port: tuple[int, ...],
    no_someip_sd: bool,
    no_doip: bool,
    can_database: tuple[Path, ...],
    can_cluster: str,
    can_prefix: str,
) -> None:
    """Decode a PCAP file into a trace. Needs no capture privileges."""
    autoeth = _autoeth(arxml, someip_port, no_someip_sd, no_doip)
    can = _can(can_database, can_cluster, can_prefix)
    zelos_sdk.init(name=SOURCE_PREFIX, log_level="info")
    _attach_trace_logging()
    if not pkg.available():
        raise click.ClickException(pkg.skip_reason())

    output_file = _resolve_output_file(file)
    replay_kwargs = {
        "name": name or capture_stem(pcap),
        "log_frames": not no_frames,
        "autoeth": autoeth,
        "can": can,
    }
    _install_replay_shutdown()
    try:
        if output_file:
            logger.info("Recording trace to: %s", output_file)
            with zelos_sdk.TraceWriter(str(output_file)):
                replay_pcap(pcap, **replay_kwargs)
        else:
            replay_pcap(pcap, **replay_kwargs)
    except KeyboardInterrupt:
        logger.warning("Replay of %s stopped before it finished", pcap)


@click.command("convert")
@click.argument("inputs", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(path_type=Path),
    default=None,
    help="Output .trz path. Single input only; use --output-dir for a batch.",
)
@click.option(
    "-d",
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Write every .trz into this directory instead of alongside its input.",
)
@click.option("-f", "--force", is_flag=True, help="Overwrite outputs that already exist.")
@click.option("--no-frames", is_flag=True, help="Do not populate the `frame` Binary column.")
@click.option("--no-progress", is_flag=True, help="Disable progress bars.")
@_autoeth_options
@_can_options
def convert_cmd(
    inputs: tuple[Path, ...],
    output: Path | None,
    output_dir: Path | None,
    force: bool,
    no_frames: bool,
    no_progress: bool,
    arxml: tuple[Path, ...],
    someip_port: tuple[int, ...],
    no_someip_sd: bool,
    no_doip: bool,
    can_database: tuple[Path, ...],
    can_cluster: str,
    can_prefix: str,
) -> None:
    """Convert PCAP files to Zelos traces (.trz).

    Needs no capture privileges and no agent - nothing is published, the trace
    is written straight to disk. One input file produces one .trz; a directory
    converts every .pcap/.pcapng directly inside it. Inputs may be gzip or zstd
    compressed (.pcap.gz, .pcapng.zst). A failure on one file does
    not stop the rest, and the command exits non-zero if any failed.

    Examples:

      zelos-extension-packet convert capture.pcap

      zelos-extension-packet convert *.pcapng --output-dir traces/

      zelos-extension-packet convert ./captures -f --no-frames

      zelos-extension-packet convert tap.pcapng --arxml ecu-extract.arxml

      zelos-extension-packet convert can0.pcapng --can-database vehicle.dbc
    """
    if not pkg.available():
        raise click.ClickException(pkg.skip_reason())
    autoeth = _autoeth(arxml, someip_port, no_someip_sd, no_doip)
    can = _can(can_database, can_cluster, can_prefix)

    try:
        results = convert_paths(
            inputs,
            output=output,
            output_dir=output_dir,
            log_frames=not no_frames,
            overwrite=force,
            progress=not no_progress,
            autoeth=autoeth,
            can=can,
        )
    except ValueError as exc:  # ConfigError is a ValueError
        raise click.ClickException(str(exc)) from exc

    failures = 0
    for result in results:
        if result["status"] == "success":
            click.echo(
                f"{result['input_file']} -> {result['output_file']} ({result['packets']:,} packets)"
            )
            if warning := result.get("warning"):
                click.echo(warning, err=True)
        else:
            failures += 1
            click.echo(f"{result['input_file']}: {result['message']}", err=True)

    click.echo(f"{len(results) - failures}/{len(results)} converted")
    if failures:
        raise SystemExit(1)
