# Packet

Live network capture and pcap decode, in your Zelos workspace.

- 📡 **Capture any NIC** — Linux, Apple silicon Macs and Windows, several interfaces at once
- 🔍 **Every packet as a row** — addresses, ports, protocol, flags, and the raw bytes
- 🧭 **Drag into a Packet List** — Wireshark-style list, filter as you type
- 📈 **Plot the capture itself** — packet and byte rates, kernel drops
- 📁 **Open a pcap** — decode `.pcap`/`.pcapng`, plain or gzip/zstd compressed, with no privileges and no NIC
- 🚗 **Automotive Ethernet** — SOME/IP, SOME/IP-SD and DoIP, with SOME/IP payloads decoded by ARXML
- ⏱️ **One timeline** — packets line up with your CAN and sensor data

## Granting capture rights

Capturing reads raw frames, which needs one grant per machine. Decoding a file does not.

```bash
uv run zelos-extension-packet check        # when denied, prints the exact command for this machine
sudo /path/to/python -m zelos_packet install-helper
```

- 🔐 **Linux** installs a small privileged helper (`cap_net_raw` only) and a `zelos-packet` group; **macOS** installs a boot-time daemon that puts `/dev/bpf*` in the `access_bpf` group
- 🛡️ **Linux** group members can capture on the machine, nothing more — the helper drops every capability before it reads a byte and streams decoded packets, so it never hands out a socket anyone could send with
- ⚠️ **macOS** `access_bpf` members can also **send** arbitrary frames: a bpf device is opened read-write and capture needs the write side
- 🔁 **Linux**: log out and back in, then restart the agent — a session's groups are fixed at login; **macOS**: quit and reopen Zelos — a running app keeps the groups it started with
- ✅ `python -m zelos_packet status` says whether capture would work right now
- 🪟 **Windows** needs [Npcap](https://npcap.com) (free; default install options; 1.82 or later keeps VLAN tags) instead of `install-helper`; interfaces are named by their Windows connection name (`Ethernet 5`)
- Intel Macs have no capture agent this release — see [Platforms](#platforms)

## Platforms

| | Linux x86_64 | Linux aarch64 | macOS Apple silicon | macOS Intel | Windows |
| --- | --- | --- | --- | --- | --- |
| Packet List panel (recorded traces) | ✅ | ✅ | ✅ | ✅ | ✅ |
| Capture agent (live capture, pcap replay, `convert_pcap`) | ✅ | ✅ | ✅ | – | ✅ |

The agent runs on the platforms `zelos-packet` ships native wheels for. Everywhere else the panel still
opens any trace that holds packets.

## Quick start

```bash
zelos extensions install zeloscloud/zelos-extension-packet
zelos extensions start zeloscloud.zelos-extension-packet --config '{"interfaces": [{"interface": "en0"}]}'
```

If the rights above are missing, the extension stops on start and logs the exact command to fix it.

Decoding a file needs no privileges and no NIC:

```bash
zelos extensions start zeloscloud.zelos-extension-packet --config '{"advanced": {"replay_pcap": "capture.pcapng"}}'
```

To capture on a remote Linux host over SSH, add it under **Advanced > Remote Devices**, alone or beside local interfaces:

```bash
zelos extensions start zeloscloud.zelos-extension-packet --config '{"advanced": {"remote_devices": [{"remote_host": "edge-1", "sudo": true, "interfaces": [{"interface": "eth0"}]}]}}'
```

- the host needs only its own `tcpdump`, and the machine running the agent only an `ssh` client
- authentication is by key or ssh agent
- the SSH user must be able to capture: either directly, or with **Use sudo** and passwordless sudo
- rows carry the remote kernel's timestamps; the SSH session itself is excluded from the capture
- a lost link reconnects on its own and the capture resumes from there; `capture_stats` warns while it is down

Captures appear in the tree under **Packet → your interface → packets**. Drag that node into
the workspace for a Packet List; drag **stats** for a plot.

On Linux without `CAP_NET_RAW` the capture runs in the privileged helper process and streams
to the agent directly, so rows reach the tree the same way — `Packet/check_permissions`
reports which backend a Start would use.

## Packet List panel

The extension ships its own panel, the **Packet List** (Zelos 26.0.10 or later). Drag a capture's
node from the tree onto a layout and the panel opens with it bound; its `stats` ride along.

- 📋 **Wireshark's packet list** — No., Time, Source, Destination, Protocol, Length, Info; Interface, VLAN
  and Fragment Offset are opt-in, and Interface turns on by itself when two captures share the panel
- 🔎 **Two filters that compose** — the search box matches text (`*retry?of*` globs work), and the
  display filter takes `tcp.port == 443 && ip.addr == 10.0.0.5`, `udp or arp`, `info contains dns`
- 🧬 **Click a row for its frame** — the dissection tree and the hex dump, selection linked both ways,
  fetched for that one packet
- 📍 **Right-click a cell** — Set cursor here, Copy value, Copy row as JSON (all 31 fields), View frame bytes
- 📊 **Status strip** — captured, dropped and truncated counts from the capture's own counters, plus rates while live
- ⬇️ **Follows the live tail** — scroll back and the list holds still; **Jump to latest** resumes

Its options (the opt-in columns, font size, auto-scroll, buffer size) are in the panel settings.

## Automotive Ethernet

On by default, on every capture, replay and conversion:

| Protocol | Dissected on | Rows | One row per |
| --- | --- | --- | --- |
| SOME/IP-SD | UDP 30490 | `Packet/<capture>/someip_sd` | entry, with its endpoint and multicast options |
| SOME/IP | ports SD offers, the ARXML names, or `advanced.someip.ports`; TP reassembled | `Packet/<capture>/someip` | message |
| DoIP | UDP and TCP 13400 | `Packet/<capture>/doip` | message, with addresses and the UDS service id |
| SoAd PDUs | sockets the ARXML names | `Packet/<capture>/pdu` | PDU, with its ARXML name |

With `advanced.arxml`, SOME/IP payloads decode into the **SOMEIP** source and SoAd PDUs into the **PDU** source:

- `SOMEIP/<Service>/<Event|Method|Field>`, one column per value, compu methods and units applied
- one event per method and per field, requests and responses as rows; every row carries `message_type`, `session_id`, `client_id`, `return_code`, `instance_id` (from SD); fields add `method_id`
- nested members join with `_` (`pos_x`); fixed arrays up to 16 flatten to `name_<i>`; longer and dynamic arrays are one bytes column plus `name_count`
- SoAd PDUs: `PDU/<PDU>` by short-name (`PDU/DemoPdu`), contained and dynamic PDUs as `PDU/<PDU>/<PDU>`; columns `header_id`, `src_ip`, `src_port`, `dst_ip`, `dst_port`, then one per signal; an E2E-protected PDU adds `e2e_status` (`ok`, `wrong_crc`, `wrong_sequence`, `repeated`, `not_checked`), a secured one `secoc`; two SoAd PDUs with one short-name fail the load
- reads SOME/IP service interface deployments, R4.2 and R19-11 onward
- load the ECU extract for the ECUs on the tapped link, not a whole-vehicle file
- with `advanced.arxml` or `advanced.someip.ports` and no `advanced.snaplen`, 1518 bytes are captured per packet, so SOME/IP payloads arrive whole

## CAN

CAN frames in a capture, from a SocketCAN interface (`can0`) or a pcap of one, land in the **CAN** source on every capture, replay and conversion:

| Rows | One row per |
| --- | --- |
| `CAN/<interface>/Frame` | frame: `arbitration_id`, `data`, `dlc` and its flags |
| `CAN/<interface>/<Message>` | message decoded by `advanced.can.database_files`, one column per signal |

- `<interface>` is the capture interface's name (`can0`). A remote device's is its capture name (`edge-1-can0`), as under **Packet**, so `can0` on two hosts is two branches. A capture of every interface (`tcpdump -i any`) gives one branch per interface number (`if4`), and a pcap, which names no interface, takes the file's name (`drive.pcap` gives `drive`)
- `advanced.can.database_files` takes DBC and ARXML files in precedence order: a later file wins a message an earlier one defines differently
- `advanced.can.cluster` names the CAN cluster when the ARXML describes several
- `advanced.can.prefix` names the source, `CAN` by default
- raw CAN frames moved: they were `Packet/<capture>/can/<interface>` and are now `CAN/<interface>/Frame`

## Settings

| Setting | Default | |
| --- | --- | --- |
| `interfaces[].interface` | – | NIC to capture, on the machine running the agent |
| `interfaces[].name` | interface name | Names this capture's branch in the tree |
| `advanced.remote_devices[].remote_host` | – | Linux host to capture on: hostname, IPv4 address or `~/.ssh/config` alias |
| `advanced.remote_devices[].interfaces[].interface` | – | NIC to capture on that host |
| `advanced.remote_devices[].interfaces[].name` | `<host>-<interface>` | Names this capture's branch in the tree |
| `advanced.remote_devices[].interfaces[].filter` | – | pcap filter applied on the host, so only matching packets cross the link |
| `advanced.remote_devices[].sudo` | `false` | Run the host's captures under sudo (passwordless) |
| `advanced.remote_devices[].ssh_user`, `ssh_port`, `ssh_key_path` | ssh's own; `22` | How to log in |
| `advanced.remote_devices[].ssh_host_key_policy` | `auto` | `auto` accepts the host's key and records nothing; `strict` uses `~/.ssh/known_hosts` |
| `advanced.remote_devices[].ssh_extra_opts` | – | Extra `ssh` options, e.g. `-J bastion` |
| `advanced.snaplen` | `512`; `1518` with `arxml` or `someip.ports` | Bytes captured per packet, on every interface; raise for full payloads |
| `advanced.promiscuous` | `false` | Enable for a mirror/SPAN port or tap. This machine's interfaces only |
| `advanced.buffer_size` | `8388608` | This machine's interfaces only. Raise if `packets_dropped_kernel` climbs in `Packet/<capture>/stats`, which the Packet List shows as Dropped N kernel / M agent |
| `advanced.replay_pcap` | – | Replay a file instead of capturing (original pace, stamped from now) |
| `advanced.log_frames` | `true` | Store raw bytes in the `frame` column |
| `advanced.stored_frame_bytes` | `null` | Bytes stored per packet; `null` stores everything captured |
| `advanced.arxml` | `[]` | Ethernet ARXML files for SOME/IP payload decode, one system |
| `advanced.someip.sd_port` | `30490` | SOME/IP-SD port; `null` turns SD off |
| `advanced.someip.ports` | `[]` | More SOME/IP ports, UDP or TCP |
| `advanced.doip.port` | `13400` | DoIP port; `null` turns DoIP off |
| `advanced.can.database_files` | `[]` | DBC and ARXML files CAN frames decode by; a later file wins |
| `advanced.can.cluster` | – | CAN cluster of the CAN ARXML, when it describes several |
| `advanced.can.prefix` | `CAN` | Source the CAN rows land under |
| `advanced.log_level` | `INFO` | |

## Actions

| Action | |
| --- | --- |
| `Packet/list_interfaces` | NICs on the machine running the agent |
| `Packet/check_permissions` | Can we capture, and through which backend? If not, the exact fix. Runs without the extension started |
| `Packet/capture_stats` | Per-interface counters and drop accounting; `error` once a capture has ended. When the last one ends, the extension logs the reason and exits with an error |
| `Packet/convert_pcap` | Convert a pcap to `.trz`, optionally with ARXML and CAN databases. The form opens with the saved settings; without CAN databases given, the saved ones apply. Runs without the extension started |

## CLI

```bash
uv run zelos-extension-packet interfaces               # list NICs
uv run zelos-extension-packet check                    # probe permissions
uv run zelos-extension-packet capture en0 en1          # capture, no app config
uv run zelos-extension-packet replay capture.pcap      # stream a file to the agent, paced, stamped from now
uv run zelos-extension-packet convert capture.pcap.gz  # write capture.trz, no agent needed (.gz/.zst read directly)
uv run zelos-extension-packet convert tap.pcapng --arxml ecu.arxml  # with SOME/IP payloads
uv run zelos-extension-packet convert can0.pcapng --can-database vehicle.dbc  # with CAN signals
```

`capture`, `replay` and `convert` take `--arxml` (repeatable), `--someip-port` (repeatable), `--no-someip-sd` and `--no-doip`, and `--can-database` (repeatable), `--can-cluster` and `--can-prefix`.

## Links

- [Documentation](https://docs.zeloscloud.io)
- [Issues](https://github.com/zeloscloud/zelos-extension-packet/issues)

MIT. See [LICENSE](LICENSE).
