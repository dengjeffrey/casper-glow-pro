#!/usr/bin/env -S uv run --script
# /// script
# dependencies = [
#   "bleak>=1.0.1",
# ]
# ///

import argparse
import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path

from bleak import BleakClient, BleakScanner


@dataclass(frozen=True)
class DeviceRow:
    name: str
    device_id: str
    rssi: int


@dataclass(frozen=True)
class ProtocolConfig:
    service_uuid: str
    write_uuid: str
    read_uuid: str
    reconnect_packet: bytes
    ready_marker: bytes
    action_bodies: dict[str, bytes]


def parse_varint(data: bytes, start: int = 0) -> tuple[int, int]:
    value = 0
    shift = 0
    i = start
    while i < len(data):
        b = data[i]
        value |= (b & 0x7F) << shift
        i += 1
        if (b & 0x80) == 0:
            return value, i
        shift += 7
        if shift > 63:
            break
    raise ValueError("invalid varint")


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("varint cannot encode negative values")
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def decode_hex_field(cfg: dict, key: str) -> bytes:
    value = cfg.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"missing or invalid '{key}' in config")
    try:
        return bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError(f"'{key}' is not valid hex") from exc


def load_protocol_config(path: str) -> ProtocolConfig:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))

    for key in ("service_uuid", "write_uuid", "read_uuid"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise ValueError(f"missing or invalid '{key}' in config")

    actions = cfg.get("action_bodies")
    if not isinstance(actions, dict):
        raise ValueError("missing or invalid 'action_bodies' in config")

    on_body_hex = actions.get("on")
    off_body_hex = actions.get("off")
    if not isinstance(on_body_hex, str) or not isinstance(off_body_hex, str):
        raise ValueError("config action_bodies must include hex strings for 'on' and 'off'")

    try:
        on_body = bytes.fromhex(on_body_hex)
        off_body = bytes.fromhex(off_body_hex)
    except ValueError as exc:
        raise ValueError("'action_bodies' contains invalid hex") from exc

    return ProtocolConfig(
        service_uuid=cfg["service_uuid"].lower(),
        write_uuid=cfg["write_uuid"].lower(),
        read_uuid=cfg["read_uuid"].lower(),
        reconnect_packet=decode_hex_field(cfg, "reconnect_packet"),
        ready_marker=decode_hex_field(cfg, "ready_marker"),
        action_bodies={"on": on_body, "off": off_body},
    )


def fmt_name(name: str | None) -> str:
    if not name:
        return "(no-name)"
    x = name.replace("\n", " ").strip()
    return x if x else "(no-name)"


def looks_like_jar(name: str) -> bool:
    lower = name.lower()
    return lower.startswith("jar") or "glow" in lower


def build_action_packet(token: int, action_body: bytes) -> bytes:
    token_bytes = encode_varint(token)
    return b"\x08\x01\x10" + token_bytes + b"\x22" + bytes([len(action_body)]) + action_body


def extract_token_from_notify(payload: bytes) -> int | None:
    if len(payload) < 2 or payload[0] != 0x08:
        return None
    try:
        token, _ = parse_varint(payload, 1)
        return token
    except ValueError:
        return None


async def scan(seconds: float, include_all: bool) -> int:
    print(f"Scanning BLE advertisements for {seconds:.1f}s...")
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)

    rows: list[DeviceRow] = []
    for _key, (dev, adv) in found.items():
        name = fmt_name(adv.local_name or dev.name)
        if not include_all and not looks_like_jar(name):
            continue
        rows.append(DeviceRow(name=name, device_id=dev.address, rssi=int(adv.rssi)))

    if not rows:
        print("No matching devices found.")
        return 1

    rows.sort(key=lambda x: x.rssi, reverse=True)
    print("Candidates:")
    for r in rows:
        print(f"- {r.name:20}  {r.device_id}  RSSI {r.rssi}")
    return 0


async def control(device_id: str, action: str, timeout: float, protocol: ProtocolConfig) -> int:
    notif_q: asyncio.Queue[bytes] = asyncio.Queue()

    def on_notify(_char, data: bytearray) -> None:
        notif_q.put_nowait(bytes(data))

    print(f"Connecting to {device_id} ...")
    async with BleakClient(device_id, timeout=timeout) as client:
        services = list(client.services)
        svc_ok = any(s.uuid.lower() == protocol.service_uuid for s in services)
        if not svc_ok:
            print("Warning: configured Glow service UUID not found; continuing anyway.")

        await client.start_notify(protocol.read_uuid, on_notify)
        print("Notify subscribed; sending reconnect handshake.")
        await client.write_gatt_char(protocol.write_uuid, protocol.reconnect_packet, response=True)

        token: int | None = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remain = deadline - time.monotonic()
            try:
                payload = await asyncio.wait_for(notif_q.get(), timeout=max(0.1, remain))
            except asyncio.TimeoutError:
                break

            maybe = extract_token_from_notify(payload)
            if maybe is None:
                continue

            if protocol.ready_marker in payload:
                token = maybe
                break

            if token is None:
                token = maybe

        if token is None:
            await client.stop_notify(protocol.read_uuid)
            print("Did not receive token from notifications after reconnect.")
            return 2

        action_body = protocol.action_bodies[action]
        packet = build_action_packet(token, action_body)
        print(f"Using token {token}; sending '{action}' packet: {packet.hex()}")
        await client.write_gatt_char(protocol.write_uuid, packet, response=True)

        await asyncio.sleep(0.2)
        await client.stop_notify(protocol.read_uuid)

    print("Command sent.")
    return 0


async def main() -> int:
    ap = argparse.ArgumentParser(description="Control Casper Glow over BLE")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s_scan = sub.add_parser("scan", help="scan nearby BLE devices")
    s_scan.add_argument("--seconds", type=float, default=10.0)
    s_scan.add_argument("--include-all", action="store_true")

    s_ctl = sub.add_parser("control", help="send on/off to one Glow device")
    s_ctl.add_argument("--device", required=True, help="Device ID from scan output")
    s_ctl.add_argument("--action", required=True, choices=["on", "off"])
    s_ctl.add_argument("--timeout", type=float, default=8.0)
    s_ctl.add_argument(
        "--config",
        default="glow_protocol.json",
        help="Path to protocol JSON generated by extract_glow_pklg.py",
    )

    args = ap.parse_args()
    if args.cmd == "scan":
        return await scan(args.seconds, args.include_all)

    protocol = load_protocol_config(args.config)
    return await control(args.device, args.action, args.timeout, protocol)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
