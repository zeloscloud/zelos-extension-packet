"""CAN frames of a capture: config parsing, the knobs reaching the native
constructors, the convert form's defaults, and a real conversion decoded by a DBC.

The capture is written here: a classic pcap of link type 227 (SocketCAN).
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest
from zelos_sdk.actions import ActionsRegistry
from zelos_sdk.extensions import load_config

from zelos_extension_packet import actions
from zelos_extension_packet.capture import (
    CanConfig,
    CaptureSession,
    ConfigError,
    InterfaceConfig,
    make_decoder,
    parse_can,
)

from .conftest import PCAP_MAGIC, needs_real_packet, trace_column

SCHEMA = Path(__file__).resolve().parents[1] / "config.schema.json"
LINKTYPE_CAN_SOCKETCAN = 227

#: One message, id 0x100, whose first byte is `Speed`.
DBC = """VERSION ""

NS_ :

BS_:

BU_: ECU

BO_ 256 Status: 8 ECU
 SG_ Speed : 0|8@1+ (1,0) [0|255] "km/h" Vector__XXX
"""


def write_can_pcap(path: Path, frames: list[tuple[int, bytes]]) -> Path:
    """A classic pcap of SocketCAN records: CAN id (big-endian), length, 3 pad bytes, data."""
    with path.open("wb") as fh:
        fh.write(struct.pack("<IHHiIII", PCAP_MAGIC, 2, 4, 0, 0, 65535, LINKTYPE_CAN_SOCKETCAN))
        for index, (can_id, data) in enumerate(frames):
            record = struct.pack(">IB3x", can_id, len(data)) + data
            fh.write(struct.pack("<IIII", 1_700_000_000 + index, 0, len(record), len(record)))
            fh.write(record)
    return path


class TestConfig:
    def test_schema_defaults_are_the_parser_defaults(self, tmp_path: Path):
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({}))
        config = load_config(config_path=config_file, schema_path=SCHEMA)
        assert parse_can(config) == parse_can({}) == CanConfig("CAN", (), None)

    def test_databases_resolve(self, tmp_path: Path, monkeypatch):
        (tmp_path / "bus.dbc").write_text(DBC)
        monkeypatch.chdir(tmp_path)
        can = parse_can(
            {"advanced": {"can": {"database_files": ["bus.dbc", " "], "cluster": "Body"}}}
        )
        assert can == CanConfig("CAN", (str((tmp_path / "bus.dbc").resolve()),), "Body")

    def test_missing_database_is_a_config_error(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="CAN database file not found"):
            parse_can({"advanced": {"can": {"database_files": [str(tmp_path / "gone.dbc")]}}})

    @pytest.mark.parametrize("prefix", ["", " ", "Packet", "SOMEIP", "PDU"])
    def test_an_empty_or_taken_prefix_is_a_config_error(self, prefix: str):
        with pytest.raises(ConfigError, match="CAN prefix"):
            parse_can({"advanced": {"can": {"prefix": prefix}}})


class TestForwarding:
    def test_capture_and_decoder_get_the_can_source(self, fake_packet):
        can = CanConfig("Bus", ("/x.dbc",), "Body")
        session = CaptureSession(InterfaceConfig("can0", "can0"), can=can)
        expected = {"can_source_name": "Bus", "can_databases": ["/x.dbc"], "can_cluster": "Body"}
        assert expected.items() <= session.capture_kwargs().items()

        # Always a CAN source, databases or not.
        decoder = make_decoder("x", namespace=object())
        assert decoder.kwargs["can_source"].name == "CAN"
        assert decoder.kwargs["can_databases"] is None


class TestConvertDefaults:
    def test_saved_settings_or_empty_values(self, tmp_path: Path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        empty = {"database_files": [], "cluster": "", "arxml": ""}
        assert actions.convert_defaults(input_file="run.pcap") == empty

        saved = {"can": {"database_files": ["/v.dbc"], "cluster": "Body"}, "arxml": ["/e.arxml"]}
        (tmp_path / "config.json").write_text(json.dumps({"advanced": saved}))
        assert actions.convert_defaults(input_file="run.pcap") == {
            "database_files": ["/v.dbc"],
            "cluster": "Body",
            "arxml": "/e.arxml",
        }


class TestRealPackage:
    @needs_real_packet
    def test_the_action_decodes_can_by_the_saved_or_the_given_databases(
        self, tmp_path: Path, monkeypatch
    ):
        pcap = write_can_pcap(tmp_path / "bus.pcap", [(0x100, bytes([i] * 8)) for i in range(5)])
        (tmp_path / "bus.dbc").write_text(DBC)
        (tmp_path / "other.dbc").write_text(DBC.replace("BO_ 256", "BO_ 512"))
        saved = {"can": {"database_files": [str(tmp_path / "bus.dbc")], "prefix": "Bus"}}
        (tmp_path / "config.json").write_text(json.dumps({"advanced": saved}))
        monkeypatch.chdir(tmp_path)

        # No databases given: the saved ones, under the saved prefix.
        result = actions.convert_pcap(input_file=str(pcap))
        assert (result["can_messages_received"], result["can_messages_decoded"]) == (5, 5)
        assert "warning" not in result
        out = Path(result["output_file"])
        # A pcap names no interface: the bus takes the file's name.
        assert trace_column(out, "Bus/bus/Status.Speed") == [0, 1, 2, 3, 4]
        assert trace_column(out, "Bus/bus/Frame.arbitration_id") == [0x100] * 5

        # The form's starting values are valid parameters and convert alike.
        registry = ActionsRegistry()
        actions.register_actions(registry)
        defaults = actions.convert_defaults(input_file=str(pcap))
        params = {"input_file": str(pcap), "force": True, **defaults}
        assert registry.execute("convert_pcap", params).value["can_messages_decoded"] == 5

        # A database that matches nothing: the trace, with a warning.
        result = actions.convert_pcap(
            input_file=str(pcap), database_files=[str(tmp_path / "other.dbc")], force=True
        )
        assert (result["can_messages_received"], result["can_messages_decoded"]) == (5, 0)
        assert "matched the CAN databases" in result["warning"]
        assert out.exists()
