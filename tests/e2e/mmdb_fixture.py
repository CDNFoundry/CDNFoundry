"""A small MMDB writer for edge fixtures: IPv4 addresses mapped to records, without a third-party library."""

import ipaddress
import pathlib
import time


def mmdb_value(value: object) -> bytes:
    """Encodes the few MMDB data types the fixture needs: maps, strings, and unsigned integers."""
    def control(type_number: int, size: int) -> bytes:
        extra = b""
        if size >= 29:  # sizes 29 to 284 use one extra byte after the control byte
            assert size < 285
            size, extra = 29, bytes([size - 29])
        head = bytes([(type_number << 5) | size]) if type_number <= 7 else bytes([size, type_number - 7])
        return head + extra
    if isinstance(value, dict):
        out = control(7, len(value))
        for key, item in value.items():
            out += mmdb_value(str(key)) + mmdb_value(item)
        return out
    if isinstance(value, list):
        return control(11, len(value)) + b"".join(mmdb_value(item) for item in value)
    if isinstance(value, str):
        raw = value.encode()
        return control(2, len(raw)) + raw
    if isinstance(value, tuple):  # (type, integer)
        kind, number = value
        raw = number.to_bytes(max(1, (number.bit_length() + 7) // 8), "big") if number else b""
        return control(kind, len(raw)) + raw
    raise TypeError(value)


def write_mmdb(path: pathlib.Path, table: dict[str, dict], database_type: str) -> None:
    """A real MMDB with an IPv4 search tree of 24-bit records, built without any third-party library."""
    data = b""
    offsets: dict[str, int] = {}
    for address, record_value in table.items():
        offsets[address] = len(data)
        data += mmdb_value(record_value)
    nodes: list[list[object]] = [[None, None]]
    for address in table:
        node = 0
        bits = format(int(ipaddress.IPv4Address(address)), "032b")
        for position, bit in enumerate(bits):
            side = int(bit)
            if position == 31:
                nodes[node][side] = ("data", offsets[address])
            else:
                if not isinstance(nodes[node][side], int):
                    nodes.append([None, None])
                    nodes[node][side] = len(nodes) - 1
                node = nodes[node][side]
    count = len(nodes)

    def record(entry: object) -> bytes:
        if entry is None:
            number = count
        elif isinstance(entry, int):
            number = entry
        else:
            number = count + 16 + entry[1]
        return number.to_bytes(3, "big")

    tree = b"".join(record(a) + record(b) for a, b in nodes)
    metadata = {
        "binary_format_major_version": (5, 2), "binary_format_minor_version": (5, 0), "build_epoch": (9, int(time.time())),
        "database_type": database_type, "languages": ["en"], "description": {"en": "Test database"}, "ip_version": (5, 4), "node_count": (6, count), "record_size": (5, 24),
    }
    path.write_bytes(tree + b"\x00" * 16 + data + b"\xab\xcd\xefMaxMind.com" + mmdb_value(metadata))
