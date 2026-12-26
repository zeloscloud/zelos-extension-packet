"""App-mode wiring: trace logging and the action surface."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from zelos_extension_packet import cli
from zelos_extension_packet.agent_filter import AgentEndpoint
from zelos_extension_packet.capture import InterfaceConfig

ENDPOINT = AgentEndpoint(host="localhost", port=2300, literals=("127.0.0.1", "::1"))


def _iface(name: str, snaplen: int = 512) -> InterfaceConfig:
    return InterfaceConfig(interface=name, name=name.replace(".", "_"), snaplen=snaplen)


def _run(action: str, params: dict) -> dict:
    """Through the SDK's registry, which validates `params` the way every caller's are."""
    from zelos_sdk.actions import ActionsRegistry

    from zelos_extension_packet import actions

    registry = ActionsRegistry()
    actions.register_actions(registry)
    return registry.execute(action, params).value


class TestTraceLogging:
    def test_log_records_ride_the_extensions_own_source(self):
        """`Packet/log` next to the captures, not a `Packet_log` sibling: the handler
        wraps the global source `init` made, and attaching twice adds nothing."""

        import zelos_sdk
        from zelos_sdk.hooks.logging import TraceLoggingHandler

        from .conftest import ensure_sdk_init

        ensure_sdk_init()
        root = logging.getLogger()
        before = [h for h in root.handlers if isinstance(h, TraceLoggingHandler)]
        for h in before:
            root.removeHandler(h)
        try:
            cli._attach_trace_logging()
            cli._attach_trace_logging()
            attached = [h for h in root.handlers if isinstance(h, TraceLoggingHandler)]
            assert len(attached) == 1
            assert attached[0].trace_source is zelos_sdk.get_global_source()
        finally:
            for h in [h for h in root.handlers if isinstance(h, TraceLoggingHandler)]:
                root.removeHandler(h)
            for h in before:
                root.addHandler(h)


class TestSavedConfig:
    @pytest.mark.parametrize(
        ("saved", "reason"),
        [
            (
                {"interfaces": [], "demo": True},
                "<root>: Additional properties are not allowed ('demo' was unexpected)",
            ),
            (
                {"interfaces": [{"name": "uplink"}]},
                "interfaces.0: 'interface' is a required property",
            ),
        ],
    )
    def test_settings_off_the_schema_exit_with_one_error_line(
        self, tmp_path, monkeypatch, caplog, saved, reason
    ):
        config = tmp_path / "config.json"
        config.write_text(json.dumps(saved))
        monkeypatch.setenv("ZELOS_CONFIG_PATH", str(config))
        monkeypatch.chdir(Path(__file__).parents[1])
        with pytest.raises(SystemExit) as exc:
            cli.run_app_mode()
        assert exc.value.code == 1
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
            f"Invalid configuration: {reason}"
        ]


class TestCaptureEnded:
    def test_the_last_capture_ending_stops_the_rest_and_raises(
        self, fake_packet, monkeypatch, caplog
    ):
        """`run_app_mode` and `capture` turn the RuntimeError into one ERROR and exit 1."""
        from zelos_extension_packet.capture import CaptureSession

        from .conftest import FakeCapture

        sessions = [CaptureSession(_iface(n), endpoint=ENDPOINT) for n in ("en0", "en1")]
        monkeypatch.setattr(cli, "_install_shutdown", lambda _stop: None)
        monkeypatch.setattr(FakeCapture, "is_active", False)
        monkeypatch.setattr(FakeCapture, "error", "helper killed")
        with pytest.raises(RuntimeError, match="en1 ended: helper killed. Capture has stopped on"):
            cli._run_sessions(sessions)
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
            "Capture on en0 ended: helper killed"
        ]
        assert all(c.stopped for c in FakeCapture.instances)


class TestActionsSurface:
    def test_actions_register_under_their_bare_names(self):
        from zelos_sdk.actions import ActionsRegistry

        from zelos_extension_packet import actions

        registered = actions.register_actions(ActionsRegistry())
        assert set(registered) == {
            "auto_config",
            "list_interfaces",
            "capture_stats",
            "check_permissions",
            "convert_pcap",
            "convert_defaults",
        }

    def test_every_action_flag_is_pinned(self):
        """Pins each action's flags, so a new action or a changed flag is a deliberate choice."""
        from zelos_sdk.actions import ActionsRegistry

        from zelos_extension_packet import actions

        flags = {
            name: (getattr(actions, name)._action.read_only, getattr(actions, name)._action.hidden)
            for name in actions.register_actions(ActionsRegistry())
        }
        assert flags == {
            "auto_config": (True, True),
            "list_interfaces": (True, True),
            "capture_stats": (True, True),
            "check_permissions": (True, False),
            "convert_pcap": (False, False),
            "convert_defaults": (True, True),
        }

    def test_capture_stats_reports_nothing_running(self):
        from zelos_extension_packet import actions

        actions.CAPTURES.clear()
        result = _run("capture_stats", {})
        assert result["status"] == "warning"
        assert result["captures"] == []

    def test_capture_stats_returns_per_interface_counters(self, fake_packet):
        from zelos_extension_packet import actions
        from zelos_extension_packet.capture import CaptureSession

        session = CaptureSession(_iface("en0"), endpoint=ENDPOINT)
        session.start()
        actions.CAPTURES.clear()
        actions.CAPTURES["en0"] = session
        try:
            # Nothing chosen: what the form sends when left empty, and what a caller omits.
            assert _run("capture_stats", {"name": None}) == _run("capture_stats", {})
            assert _run("capture_stats", {"name": "en0"})["captures"][0]["interface"] == "en0"
            result = _run("capture_stats", {})
            assert result["status"] == "success"
            [stats] = result["captures"]
            assert stats["interface"] == "en0"
            # The counters named in the action's description, as `zelos-packet`
            # spells them.
            assert {
                "packets_read",
                "bytes_read",
                "packets_truncated",
                "kernel_drops",
                "decode_stall_ms",
            } <= set(stats)
            assert {"packets_filtered", "emit_stall_ms"} <= set(stats["metrics"])
        finally:
            actions.CAPTURES.clear()
            session.stop()

    def test_capture_stats_rejects_an_unknown_name(self):
        from zelos_extension_packet import actions

        actions.CAPTURES.clear()
        assert actions.capture_stats("nope")["status"] == "error"

    def test_list_interfaces_offers_choices_up_first_with_a_detail(self, monkeypatch):
        """The app's action-choices contract: the extension ranks and describes,
        the widget only renders. Up non-loopback first, then loopback, then down."""
        from zelos_extension_packet import actions, capture

        monkeypatch.setattr(
            capture,
            "list_interfaces",
            lambda: [
                {"name": "lo0", "is_up": True, "is_loopback": True, "addresses": ["127.0.0.1"]},
                {"name": "en5", "is_up": False, "is_loopback": False, "addresses": []},
                {"name": "en0", "is_up": True, "is_loopback": False, "addresses": ["10.0.0.5"]},
            ],
        )
        result = actions.list_interfaces()
        assert result["status"] == "success"
        assert result["choices"] == [
            {"value": "en0", "detail": "up · 10.0.0.5"},
            {"value": "lo0", "detail": "up · loopback · 127.0.0.1"},
            {"value": "en5", "detail": "down"},
        ]

    def test_auto_config_picks_every_up_non_loopback_interface(self, monkeypatch):
        """The app's auto-configure contract: a config the form takes as is."""
        from zelos_extension_packet import actions, capture

        monkeypatch.setattr(
            capture,
            "list_interfaces",
            lambda: [
                {"name": "lo0", "is_up": True, "is_loopback": True, "addresses": ["127.0.0.1"]},
                {"name": "en5", "is_up": False, "is_loopback": False, "addresses": []},
                {"name": "en1", "is_up": True, "is_loopback": False, "addresses": []},
                {"name": "en0", "is_up": True, "is_loopback": False, "addresses": ["10.0.0.5"]},
            ],
        )
        assert actions.auto_config() == {
            "status": "success",
            "config": {"interfaces": [{"interface": "en0"}, {"interface": "en1"}]},
        }

    def test_auto_config_says_why_when_nothing_qualifies(self, monkeypatch):
        """An empty config would read as success and fail at Start; the hint says why instead."""
        from zelos_extension_packet import actions, capture

        monkeypatch.setattr(
            capture,
            "list_interfaces",
            lambda: [{"name": "lo0", "is_up": True, "is_loopback": True, "addresses": []}],
        )
        result = actions.auto_config()
        assert result["status"] == "error"
        assert "up and not loopback" in result["message"]

    def test_list_interfaces_action_reports_the_missing_package(self, monkeypatch):
        from zelos_extension_packet import actions, pkg

        monkeypatch.setattr(pkg, "available", lambda: False)
        monkeypatch.setattr(
            pkg, "module", lambda: (_ for _ in ()).throw(pkg.PacketPackageUnavailable("nope"))
        )
        result = actions.list_interfaces()
        assert result["status"] == "error"

    def test_check_permissions_always_returns_remediation_on_failure(self, monkeypatch):
        from zelos_extension_packet import actions, pkg

        monkeypatch.setattr(pkg, "available", lambda: False)
        result = actions.check_permissions()
        assert result["status"] == "error"
        assert result["remediation"]
        assert "Replay PCAP File" in result["remediation"]
        # Answers before the first Start, so it is served with the extension stopped.
        assert actions.check_permissions._action.standalone
