# Casper Glow BLE Tools

Script for controlling Casper Glow lamps over BLE using protocol details extracted from an iOS PacketLogger capture.

Script for extracting the needed values from that capture.

## Files

- `extract_glow_pklg.py`: Parses an Apple `.pklg` file and writes a minimal protocol config JSON.
- `glow_control.py`: Scans for nearby Glow devices and sends `on`/`off` commands using that config.
- `glow_protocol.json`: Example/generated config file.

## Requirements

- macOS with Bluetooth enabled
- Python 3
- [uv](https://docs.astral.sh/uv/) (for `glow_control.py` dependencies; or just change the #! to python and make sure you have bleak installed)
- A PacketLogger capture from iOS that includes Glow control traffic (a single on/off from your Casper Glow app is enough) - see the toplevel readme in this repository for details. Note you do *not* need a *paid* developer account to get the needed profile!

## Quick Start

```zsh
# 1) Build protocol config from your packet capture
./extract_glow_pklg.py my_capture.pklg -o glow_protocol.json

# 2) Find nearby Glow devices
./glow_control.py scan --seconds 10

# 3) Control one device
./glow_control.py control --device <DEVICE_ID> --action on --config glow_protocol.json
./glow_control.py control --device <DEVICE_ID> --action off --config glow_protocol.json
```

## `extract_glow_pklg.py`

Usage:

```zsh
./extract_glow_pklg.py <my_capture.pklg> [-o glow_protocol.json]
```

Output: path to the written JSON config file.

The generated config contains only what `glow_control.py` needs:

- `service_uuid`
- `write_uuid`
- `read_uuid`
- `reconnect_packet` (hex)
- `ready_marker` (hex)
- `action_bodies.on` / `action_bodies.off` (hex)

## `glow_control.py`

Usage:

```zsh
./glow_control.py scan [--seconds 10] [--include-all]
./glow_control.py control --device <DEVICE_ID> --action {on,off} [--timeout 8.0] [--config glow_protocol.json]
```

Notes:

- `scan` looks for names matching `Jar*` or containing `glow` unless `--include-all` is set.
- `control` performs reconnect handshake, waits for a ready notification marker, extracts the session token, and sends the action packet.

## Troubleshooting

- If scan finds nothing, confirm Bluetooth is on and the lamp is advertising.
- If control times out, regenerate config from a capture where the official app successfully controls the same lamp.
- If permissions errors appear, grant Bluetooth access to your terminal app in macOS Privacy settings.
