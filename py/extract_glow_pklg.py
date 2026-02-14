#!/usr/bin/env python3

import argparse
import json
import struct
from collections import Counter, defaultdict
from pathlib import Path

ATT_CID = 0x0004
BASE_SUFFIX = "fee9-4c24-8361-443b5b7c88f6"
CONNECT_PACKET = bytes.fromhex("080122026200")
RECONNECT_PACKET = bytes.fromhex("080122026a00")
READY_MARKER = bytes.fromhex("72020800")
DEFAULT_ON_BODY = bytes.fromhex("1a020802")
DEFAULT_OFF_BODY = bytes.fromhex("1a020804")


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


def uuid128_from_att_le(data: bytes) -> str:
    if len(data) != 16:
        raise ValueError("uuid128 requires 16 bytes")
    x = data[::-1].hex()
    return f"{x[0:8]}-{x[8:12]}-{x[12:16]}-{x[16:20]}-{x[20:32]}"


def parse_acl_frames(raw: bytes):
    streams = {}
    frames = []

    def feed(record_index: int, rec_type: int, payload: bytes) -> None:
        if len(payload) < 4:
            return
        hpb = int.from_bytes(payload[0:2], "little")
        handle = hpb & 0x0FFF
        pb = (hpb >> 12) & 0x3
        dlen = int.from_bytes(payload[2:4], "little")
        data = payload[4 : 4 + dlen]
        key = (rec_type, handle)

        if pb in (0, 2):
            if len(data) < 4:
                return
            l2len = int.from_bytes(data[0:2], "little")
            cid = int.from_bytes(data[2:4], "little")
            body = data[4:]
            if len(body) >= l2len:
                frames.append((record_index, rec_type, handle, cid, body[:l2len]))
                streams.pop(key, None)
            else:
                streams[key] = [l2len, cid, bytearray(body), record_index]
        elif pb == 1:
            state = streams.get(key)
            if state is None:
                return
            state[2].extend(data)
            if len(state[2]) >= state[0]:
                frames.append((state[3], rec_type, handle, state[1], bytes(state[2][: state[0]])))
                streams.pop(key, None)

    offset = 0
    rec_idx = 0
    while offset + 4 <= len(raw):
        (rec_len,) = struct.unpack_from("<I", raw, offset)
        offset += 4
        if offset + rec_len > len(raw) or rec_len < 9:
            break

        rec_type = raw[offset + 8]
        payload = raw[offset + 9 : offset + rec_len]
        rec_idx += 1
        offset += rec_len

        if rec_type in (2, 3):
            feed(rec_idx, rec_type, payload)

    return frames


def extract_body(value: bytes) -> bytes | None:
    if not value.startswith(bytes.fromhex("080110")):
        return None
    try:
        _, pos = parse_varint(value, 3)
    except ValueError:
        return None

    if pos + 2 > len(value) or value[pos] != 0x22:
        return None

    body_len = value[pos + 1]
    start = pos + 2
    end = start + body_len
    if end > len(value):
        return None
    return value[start:end]


def build_protocol_config(frames) -> dict:
    services_by_handle: dict[int, set[str]] = defaultdict(set)
    chars_by_handle: dict[int, list[dict]] = defaultdict(list)
    writes_by_handle: dict[int, list[tuple[int, bytes]]] = defaultdict(list)
    notifies_by_handle: dict[int, list[tuple[int, bytes]]] = defaultdict(list)

    for _idx, rec_type, handle, cid, att in frames:
        if cid != ATT_CID or not att:
            continue

        op = att[0]

        if rec_type == 3 and op == 0x11 and len(att) >= 2:
            item_len = att[1]
            if item_len <= 0:
                continue
            payload = att[2:]
            for i in range(0, len(payload), item_len):
                item = payload[i : i + item_len]
                if len(item) != item_len or item_len < 6:
                    continue
                uuid_len = item_len - 4
                uuid_bytes = item[4:]
                if uuid_len == 16:
                    services_by_handle[handle].add(uuid128_from_att_le(uuid_bytes))

        if rec_type == 3 and op == 0x09 and len(att) >= 2:
            item_len = att[1]
            if item_len <= 0:
                continue
            payload = att[2:]
            for i in range(0, len(payload), item_len):
                item = payload[i : i + item_len]
                if len(item) != item_len or item_len < 7:
                    continue

                decl_handle = int.from_bytes(item[0:2], "little")
                properties = item[2]
                value_handle = int.from_bytes(item[3:5], "little")
                uuid_len = item_len - 5
                uuid = None
                if uuid_len == 16:
                    uuid = uuid128_from_att_le(item[5:])
                if uuid is None:
                    continue
                chars_by_handle[handle].append(
                    {
                        "decl_handle": decl_handle,
                        "value_handle": value_handle,
                        "properties": properties,
                        "uuid": uuid,
                    }
                )

        if rec_type == 2 and op == 0x12 and len(att) >= 3:
            attr = int.from_bytes(att[1:3], "little")
            writes_by_handle[handle].append((attr, att[3:]))

        if rec_type == 3 and op == 0x1B and len(att) >= 3:
            attr = int.from_bytes(att[1:3], "little")
            notifies_by_handle[handle].append((attr, att[3:]))

    glow_handles = set()
    for handle, chars in chars_by_handle.items():
        if any(c["uuid"].endswith(BASE_SUFFIX) for c in chars):
            glow_handles.add(handle)

    if not glow_handles:
        for handle, writes in writes_by_handle.items():
            if any(v in (RECONNECT_PACKET, CONNECT_PACKET) for _attr, v in writes):
                glow_handles.add(handle)

    if not glow_handles:
        raise ValueError("No Casper Glow BLE session found in capture")

    service_candidates = []
    write_uuid_candidates = []
    read_uuid_candidates = []
    reconnect_candidates = []
    on_body = None
    off_body = None
    ready_marker = None

    for handle in sorted(glow_handles):
        for svc_uuid in services_by_handle.get(handle, set()):
            if svc_uuid.endswith(BASE_SUFFIX):
                service_candidates.append(svc_uuid)

        for c in chars_by_handle.get(handle, []):
            if not c["uuid"].endswith(BASE_SUFFIX):
                continue
            if c["properties"] & 0x0C:
                write_uuid_candidates.append(c["uuid"])
            if c["properties"] & 0x10:
                read_uuid_candidates.append(c["uuid"])

        for _attr, value in writes_by_handle.get(handle, []):
            if value in (RECONNECT_PACKET, CONNECT_PACKET):
                reconnect_candidates.append(value)
            body = extract_body(value)
            if body == DEFAULT_ON_BODY:
                on_body = body
            elif body == DEFAULT_OFF_BODY:
                off_body = body

        for _attr, value in notifies_by_handle.get(handle, []):
            marker_pos = value.find(READY_MARKER)
            if marker_pos >= 0:
                ready_marker = value[marker_pos : marker_pos + len(READY_MARKER)]
                break

    if not service_candidates:
        raise ValueError("Could not extract Glow service UUID")
    if not write_uuid_candidates:
        raise ValueError("Could not extract Glow write characteristic UUID")
    if not read_uuid_candidates:
        raise ValueError("Could not extract Glow notify characteristic UUID")
    if not reconnect_candidates:
        raise ValueError("Could not extract connect/reconnect packet")

    if ready_marker is None:
        ready_marker = READY_MARKER
    if on_body is None:
        on_body = DEFAULT_ON_BODY
    if off_body is None:
        off_body = DEFAULT_OFF_BODY

    reconnect_packet = RECONNECT_PACKET
    if RECONNECT_PACKET not in reconnect_candidates:
        reconnect_packet = reconnect_candidates[0]

    return {
        "service_uuid": Counter(service_candidates).most_common(1)[0][0],
        "write_uuid": Counter(write_uuid_candidates).most_common(1)[0][0],
        "read_uuid": Counter(read_uuid_candidates).most_common(1)[0][0],
        "reconnect_packet": reconnect_packet.hex(),
        "ready_marker": ready_marker.hex(),
        "action_bodies": {
            "on": on_body.hex(),
            "off": off_body.hex(),
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Extract Glow protocol config from Apple PacketLogger .pklg")
    ap.add_argument("pklg", help="Path to PacketLogger .pklg file")
    ap.add_argument("-o", "--output", default="glow_protocol.json", help="Output JSON config path")
    args = ap.parse_args()

    raw = Path(args.pklg).read_bytes()
    frames = parse_acl_frames(raw)
    config = build_protocol_config(frames)

    output_path = Path(args.output)
    output_path.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
