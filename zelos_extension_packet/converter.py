"""pcap -> .trz conversion, shared by the `convert` CLI command and the
`Convert Pcap` action so the two surfaces cannot diverge.

Distinct from `capture.replay_pcap`, which decodes into the *live* namespace so
rows stream to a running agent. Conversion produces a file and nothing else: it
builds its own `TraceNamespace` + `TraceWriter`, so `zelos_sdk.init()` never
runs, no publish client is stood up, and no agent has to be reachable.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any

from . import pkg
from .capture import (
    DEFAULT_AUTOETH,
    DEFAULT_CAN,
    AutoEthConfig,
    CanConfig,
    ConfigError,
    make_decoder,
)

logger = logging.getLogger(__name__)

SUPPORTED_FORMATS = (".pcap", ".pcapng")
#: Decoded by zelos-packet, which decides by magic bytes, not by name.
COMPRESSED_SUFFIXES = (".gz", ".zst")

#: How often the in-file bar samples the decoder. Cheap (a counter read), but
#: not free (a GIL acquire per sample), so it is not a tight loop.
_POLL_INTERVAL_S = 0.25


# ─── Progress (tqdm is optional) ────────────────────────────────────────────


@cache
def _tqdm() -> Any:
    """The `tqdm` class, or None. Absence is a logged hint, never an error.

    Cached so the hint is logged once per process rather than once per file.
    """
    try:
        from tqdm import tqdm
    except ImportError:
        logger.info("Install tqdm for progress bars: pip install zelos-extension-packet[cli]")
        return None
    return tqdm


@contextmanager
def _tqdm_logging() -> Iterator[None]:
    """Keep log lines from smearing an active bar, when tqdm is present."""
    try:
        from tqdm.contrib.logging import logging_redirect_tqdm
    except ImportError:
        yield
        return
    with logging_redirect_tqdm():
        yield


@contextmanager
def _packet_progress(decoder: Any, input_file: Path, *, enabled: bool) -> Iterator[None]:
    """Poll `decoder.metrics()` from a daemon thread while `convert_file` blocks.

    `convert_file` is a single Rust call that releases the GIL and returns only
    at the end, so there is no Python-side loop to count. `metrics()` reads the
    shared counters without taking the codec lock, so it stays answerable for
    the whole decode - that is what makes polling viable at all.

    The bar deliberately has **no total**: the decoder counts packets, and
    packets are not derivable from a file size without inventing an average
    frame length. It is an honest indeterminate counter; the file size goes in
    the label instead, so the scale is still visible.
    """
    tqdm_cls = _tqdm() if enabled else None
    if tqdm_cls is None:
        yield
        return

    size_mb = input_file.stat().st_size / 1e6
    bar = tqdm_cls(unit="pkt", unit_scale=True, desc=f"{input_file.name} ({size_mb:.1f} MB)")
    done = threading.Event()

    def poll() -> None:
        seen = 0
        while not done.wait(_POLL_INTERVAL_S):
            received = decoder.metrics().packets_received
            bar.update(received - seen)
            seen = received

    thread = threading.Thread(target=poll, name="pcap-progress", daemon=True)
    thread.start()
    try:
        yield
    finally:
        # Join before the final read: two threads updating one bar double-count.
        done.set()
        thread.join(timeout=1.0)
        bar.update(decoder.metrics().packets_received - bar.n)
        bar.close()


def _track_files(files: list[Path], *, enabled: bool) -> Iterable[Path]:
    """One bar over the file list, in batch mode."""
    tqdm_cls = _tqdm() if enabled else None
    if tqdm_cls is None:
        return files
    return tqdm_cls(files, unit="file", desc="Converting")


# ─── Path resolution ────────────────────────────────────────────────────────


def _strip_suffix(name: str, suffixes: tuple[str, ...]) -> str:
    """`name` without one of `suffixes`, case-insensitive. On the string, not
    `Path.with_suffix`, which raises on names like `..gz`."""
    for suffix in suffixes:
        if name.lower().endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def capture_stem(path: Path) -> str:
    """`run1` for run1.pcap, run1.pcapng.gz and run1.zst alike."""
    return _strip_suffix(_strip_suffix(path.name, COMPRESSED_SUFFIXES), SUPPORTED_FORMATS)


def _is_capture_name(path: Path) -> bool:
    """A directory sweep takes .pcap/.pcapng, compressed or not. A bare .gz
    could be anything, so it converts only when named explicitly."""
    inner = _strip_suffix(path.name, COMPRESSED_SUFFIXES)
    return _strip_suffix(inner, SUPPORTED_FORMATS) != inner


def expand_inputs(paths: Iterable[str | Path]) -> list[Path]:
    """Resolve CLI/action inputs to a list of capture files.

    A directory expands to the `.pcap`/`.pcapng` files directly inside it, plain
    or `.gz`/`.zst` compressed (not
    recursive - a recursive sweep of a home directory is not what anyone means
    by `convert ~`). Globs are already expanded by the shell. Duplicates are
    dropped so `convert *.pcap dump.pcap` does not write one output twice.
    """
    resolved: list[Path] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if path.is_dir():
            found = sorted(p for p in path.iterdir() if _is_capture_name(p))
            if not found:
                raise ConfigError(f"No .pcap or .pcapng files (plain, .gz or .zst) in {path}")
            resolved.extend(found)
        else:
            resolved.append(path)

    seen: set[Path] = set()
    unique: list[Path] = []
    for path in resolved:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def output_path(
    input_file: Path, output: Path | None = None, *, output_dir: Path | None = None
) -> Path:
    """Where one input's `.trz` goes. Defaults to the input's capture stem plus
    `.trz`, so run1.pcap.gz lands at run1.trz."""
    if output is not None:
        out = Path(output).expanduser()
    elif output_dir is not None:
        out = Path(output_dir).expanduser() / f"{capture_stem(input_file)}.trz"
    else:
        out = input_file.with_name(f"{capture_stem(input_file)}.trz")
    return out if out.suffix.lower() == ".trz" else out.with_suffix(".trz")


def resolve_output(
    input_file: Path,
    output: Path | None = None,
    *,
    output_dir: Path | None = None,
    overwrite: bool = False,
) -> Path:
    """`output_path`, checked against the input and any existing file.

    Raises:
        ValueError: the resolved output is the input file.
        FileExistsError: the output exists and `overwrite` is False. In a batch
            this fails one file, not the run - two inputs with the same stem in
            different directories collide here rather than silently clobbering.
    """
    out = output_path(input_file, output, output_dir=output_dir)
    if out == input_file:
        raise ValueError(f"Output path is the input file: {out}")
    if out.exists():
        if not overwrite:
            raise FileExistsError(f"Output exists: {out} (use --force / enable Overwrite)")
        out.unlink()
    return out


# ─── Conversion ─────────────────────────────────────────────────────────────


def convert_pcap(
    input_file: str | Path,
    output_file: str | Path,
    *,
    log_frames: bool = True,
    progress: bool = False,
    autoeth: AutoEthConfig = DEFAULT_AUTOETH,
    can: CanConfig = DEFAULT_CAN,
) -> dict[str, Any]:
    """Convert one pcap/pcapng, optionally gzip or zstd compressed, to
    `output_file`. No agent, no `zelos_sdk.init()`.

    The result carries a `warning` when CAN databases were given and no CAN
    frame of the capture matched them: the trace then holds raw frames only.

    A compressed file that stops decoding part-way (cut short, corrupt) keeps
    the trace of every packet before the damage and raises
    `zelos_packet.CaptureTruncatedError` naming it.

    The format is decided by the file's magic bytes, not its name, so a
    misnamed capture still converts and a non-capture fails in the decoder.

    Raises:
        FileNotFoundError: the input does not exist.
    """
    import zelos_sdk

    source = Path(input_file).expanduser()
    destination = Path(output_file).expanduser()
    if not source.is_file():
        raise FileNotFoundError(f"Input file not found: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    logger.info("Converting %s -> %s", source, destination)
    # Its own namespace and writer: converted rows never mix with live data, and
    # nothing here needs the global namespace `init()` would create.
    namespace = zelos_sdk.TraceNamespace("converter")
    try:
        with zelos_sdk.TraceWriter(str(destination), namespace=namespace):
            # `cached=False`: nothing reads a last value out of a file
            # conversion, and only a plain TraceSource takes the batch emit.
            decoder = make_decoder(
                capture_stem(source),
                log_frames=log_frames,
                namespace=namespace,
                cached=False,
                autoeth=autoeth,
                can=can,
            )
            with _packet_progress(decoder, source, enabled=progress):
                packets = decoder.convert_file(str(source))
            decoder.flush()
            metrics = decoder.metrics()
    except KeyboardInterrupt:
        # The package aborts between batches, so the rows drained so far are a valid trace.
        logger.error("Aborted; partial trace kept: %s", destination)
        raise
    except BaseException as exc:
        if _is_truncated(exc):
            # Every packet before the damage is in the trace: keep it, and still fail.
            logger.error("%s is incomplete; partial trace kept: %s", source.name, destination)
            raise type(exc)(f"{exc}. Partial trace: {destination}") from exc
        # A failed decode leaves a stub that reads as an empty capture; this path was ours to write.
        destination.unlink(missing_ok=True)
        logger.error("Conversion of %s failed; removed partial %s", source.name, destination)
        raise

    logger.info("Converted %s: %d packets -> %s", source.name, packets, destination)
    result = {
        "status": "success",
        "input_file": str(source),
        "output_file": str(destination),
        "packets": packets,
        "can_messages_received": metrics.can_messages_received,
        "can_messages_decoded": metrics.can_messages_decoded,
    }
    warnings = []
    if can.databases and metrics.can_messages_received and not metrics.can_messages_decoded:
        warnings.append(
            f"No CAN frame in {source.name} matched the CAN databases: "
            f"{metrics.can_messages_received:,} raw frames written, none decoded"
        )
    if metrics.can_frames_any_interface:
        warnings.append(
            f"{source.name} was captured on every interface at once and does not record which "
            f"one each CAN frame came from: {metrics.can_frames_any_interface:,} frames are "
            "decoded as one bus. If it holds several buses, their messages are mixed"
        )
    if warnings:
        result["warning"] = ". ".join(warnings)
    return result


def _is_truncated(exc: BaseException) -> bool:
    """zelos-packet raises `CaptureTruncatedError` for a compressed capture
    that stopped decoding part-way, after flushing every packet before it."""
    return isinstance(exc, pkg.module().CaptureTruncatedError)


def convert_paths(
    inputs: Iterable[str | Path],
    *,
    output: Path | None = None,
    output_dir: Path | None = None,
    log_frames: bool = True,
    overwrite: bool = False,
    progress: bool = False,
    autoeth: AutoEthConfig = DEFAULT_AUTOETH,
    can: CanConfig = DEFAULT_CAN,
) -> list[dict[str, Any]]:
    """Convert every input to its own `.trz`. One input file, one output file.

    Merging is not done here on purpose: `zelos trace merge` already exists, and
    a batch that silently fused unrelated captures would be unrecoverable.

    A failure converts to a result entry rather than aborting the batch - a
    truncated capture in the middle of an overnight directory must not cost the
    other files.
    """
    files = expand_inputs(inputs)
    if not files:
        raise ConfigError("No input files given")
    if output is not None and len(files) > 1:
        raise ConfigError(
            f"--output names a single file but {len(files)} inputs were given; "
            "use --output-dir for a batch"
        )

    results: list[dict[str, Any]] = []
    # run1.pcap and run1.pcap.gz both default to run1.trz: the second must
    # fail rather than overwrite the first one's fresh output under --force.
    claimed: dict[Path, Path] = {}
    with _tqdm_logging():
        for path in _track_files(files, enabled=progress and len(files) > 1):
            try:
                target = output_path(path, output, output_dir=output_dir)
                if target in claimed:
                    raise FileExistsError(
                        f"{path.name} and {claimed[target].name} both convert to {target}; "
                        "convert one of them on its own with --output"
                    )
                claimed[target] = path
                destination = resolve_output(
                    path, output, output_dir=output_dir, overwrite=overwrite
                )
                results.append(
                    convert_pcap(
                        path,
                        destination,
                        log_frames=log_frames,
                        progress=progress,
                        autoeth=autoeth,
                        can=can,
                    )
                )
            except Exception as exc:
                # Any failure, deliberately: this is the isolation boundary that
                # keeps one bad file from ending the batch.
                logger.error("Conversion of %s failed: %s", path, exc)
                results.append(
                    {
                        "status": "error",
                        "input_file": str(path),
                        "message": f"{type(exc).__name__}: {exc}",
                    }
                )
    return results
