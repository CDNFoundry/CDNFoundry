"""Runs inside the disposable lab of tests/e2e/packet_filter.py: `serve` in the host side's namespace, the other
commands in the client namespace. Every address is a documentation address and no packet leaves the two namespaces."""
import json
import socket
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

SERVER = {4: "192.0.2.1", 6: "2001:db8:a::ffff"}
# Three sources per family, each in its own IPv6 /64. "neighbour" shares the /64 of "flooder".
SOURCES = {
    4: {"flooder": "192.0.2.10", "other": "192.0.2.20", "management": "192.0.2.99"},
    6: {"flooder": "2001:db8:a::10", "neighbour": "2001:db8:a::11", "other": "2001:db8:b::20", "management": "2001:db8:c::99"},
}
TARGET = {("other", 6): "2001:db8:b::ffff", ("management", 6): "2001:db8:c::ffff"}


def server_of(name, family):
    return TARGET.get((name, family), SERVER[family])


def serve():
    def http(connection):
        with connection:
            connection.settimeout(60)
            try:
                while connection.recv(4096):
                    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            except OSError:
                pass

    def tcp():
        listener = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("::", 80))
        listener.listen(512)
        while True:
            threading.Thread(target=http, args=(listener.accept()[0],), daemon=True).start()

    def dns(family, address):
        server = socket.socket(family, socket.SOCK_DGRAM)
        server.bind((address, 53))
        while True:
            query, peer = server.recvfrom(512)
            # The same question with one A record.
            answer = query[:2] + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + query[12:] + b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04\xc0\x00\x02\x05"
            server.sendto(answer, peer)

    for address in ("192.0.2.1", "2001:db8:a::ffff", "2001:db8:b::ffff", "2001:db8:c::ffff"):
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        threading.Thread(target=dns, args=(family, address), daemon=True).start()
    tcp()


def family_of(address):
    return socket.AF_INET6 if ":" in address else socket.AF_INET


def connect(name, family, timeout=1.5):
    source = SOURCES[family][name]
    connection = socket.socket(family_of(source), socket.SOCK_STREAM)
    connection.settimeout(timeout)
    connection.bind((source, 0))
    connection.connect((server_of(name, family), 80))
    return connection


def request(connection):
    connection.sendall(b"GET / HTTP/1.1\r\nHost: example.com\r\n\r\n")
    return connection.recv(4096).endswith(b"ok")


def http(name, family):
    try:
        with connect(name, family) as connection:
            return request(connection)
    except OSError:
        return False


def opened(name, family, attempts=20):
    """How many of `attempts` simultaneous connections open. Each sends one SYN: the first retransmission is a second later."""
    def attempt(_):
        try:
            connect(name, family, timeout=0.8).close()
            return True
        except OSError:
            return False

    with ThreadPoolExecutor(attempts) as pool:
        return sum(pool.map(attempt, range(attempts)))


def query(number):
    return struct.pack(">HHHHHH", number, 0x0100, 1, 0, 0, 0) + b"\x07example\x03com\x00\x00\x01\x00\x01"


def dns(name, family, count):
    """Send `count` queries as fast as possible and count the answers."""
    source = SOURCES[family][name]
    client = socket.socket(family_of(source), socket.SOCK_DGRAM)
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    client.bind((source, 0))
    client.settimeout(0.001)
    answered = set()

    def drain():
        try:
            while True:
                answered.add(client.recv(512)[:2])
        except OSError:
            pass

    for number in range(count):
        client.sendto(query(number), (server_of(name, family), 53))
        if number % 20 == 19:
            drain()
    client.settimeout(0.3)
    drain()
    return len(answered)


def ethernet(destination_mac, ethertype, payload):
    with open("/sys/class/net/cli0/address") as handle:
        own = bytes.fromhex(handle.read().strip().replace(":", ""))
    frame = bytes.fromhex(destination_mac.replace(":", "")) + own + struct.pack(">H", ethertype) + payload
    return frame.ljust(60, b"\0")


def checksum(data):
    data += b"\0" * (len(data) % 2)
    total = sum(struct.unpack(f">{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    return ~total & 0xffff


def ip_frame(mac, source, destination, protocol, l4, *, claimed=None, extensions=0):
    if ":" in source:
        body = b""
        for index in range(extensions):
            following = 60 if index < extensions - 1 else protocol
            body += struct.pack(">BB6x", following, 0)
        length = len(body + l4) if claimed is None else claimed
        header = struct.pack(">IHBB", 6 << 28, length, 60 if extensions else protocol, 64)
        return ethernet(mac, 0x86dd, header + socket.inet_pton(socket.AF_INET6, source) + socket.inet_pton(socket.AF_INET6, destination) + body + l4)
    total = 20 + len(l4) if claimed is None else claimed
    header = struct.pack(">BBHHHBBH4s4s", 0x45, 0, total, 0, 0, 64, protocol, 0, socket.inet_aton(source), socket.inet_aton(destination))
    header = header[:10] + struct.pack(">H", checksum(header)) + header[12:]
    return ethernet(mac, 0x0800, header + l4)


def tcp_header(port, flags, offset=5):
    return struct.pack(">HHIIBBHHH", port, 80, 1, 0, offset << 4, flags, 64240, 0, 0)


def udp_header(length=8, port=40000):
    return struct.pack(">HHHH", port, 53, length, 0)


def raw():
    sender = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
    sender.bind(("cli0", 0))
    return sender


def malformed(mac):
    """One frame per way of being malformed, each from the "other" source. Returns how many of each family were sent."""
    sent = {4: 0, 6: 0}
    with raw() as sender:
        for family in (4, 6):
            source, destination = SOURCES[family]["other"], server_of("other", family)
            frames = [
                ip_frame(mac, source, destination, 6, tcp_header(40001, 0x00)),            # no flag
                ip_frame(mac, source, destination, 6, tcp_header(40002, 0x03)),            # SYN and FIN
                ip_frame(mac, source, destination, 6, tcp_header(40003, 0x06)),            # SYN and RST
                ip_frame(mac, source, destination, 6, tcp_header(40004, 0x02, offset=3)),  # header shorter than TCP allows
                ip_frame(mac, source, destination, 6, tcp_header(40005, 0x02, offset=15)), # options beyond the packet
                ip_frame(mac, source, destination, 6, tcp_header(40006, 0x02)[:12]),       # truncated TCP
                ip_frame(mac, source, destination, 17, udp_header(length=4)),              # UDP length below its header
                ip_frame(mac, source, destination, 17, udp_header(length=900)),            # UDP length beyond the packet
                ip_frame(mac, source, destination, 17, udp_header(), claimed=1400),        # IP length beyond the frame
            ]
            if family == 4:
                frames.append(ip_frame(mac, "224.0.0.5", destination, 17, udp_header()))
                frames.append(ethernet(mac, 0x0800, b"\x45\x00\x00\x08"))
            else:
                frames.append(ip_frame(mac, "ff02::5", destination, 17, udp_header()))
                frames.append(ip_frame(mac, source, destination, 17, udp_header(), extensions=8))
            for frame in frames:
                sender.send(frame)
                sent[family] += 1
                time.sleep(0.005)
    return sent


def syn_flood(mac, name, family, count):
    with raw() as sender:
        source, destination = SOURCES[family][name], server_of(name, family)
        frames = [ip_frame(mac, source, destination, 6, tcp_header(20000 + n % 30000, 0x02)) for n in range(count)]
        for number, frame in enumerate(frames):
            sender.send(frame)
            if number % 100 == 99:
                time.sleep(0.002)
    return count


def flooding(mac, name, family):
    """Keep the source's SYNs well above its limit in the background, for at most 15 seconds. A busy machine sends more
    slowly, so it also sends at least 1,500 frames: the caller checks that more than 1,000 of them were dropped."""
    stop = threading.Event()

    def send():
        deadline = time.monotonic() + 15
        source, destination = SOURCES[family][name], server_of(name, family)
        frame = ip_frame(mac, source, destination, 6, tcp_header(19999, 0x02))
        sent = 0
        with raw() as sender:
            while (not stop.is_set() or sent < 1500) and time.monotonic() < deadline:
                sender.send(frame)
                sent += 1
                time.sleep(0.001)  # about 1,000 a second against a limit of 50: no allowance ever builds up

    worker = threading.Thread(target=send, daemon=True)
    worker.start()
    time.sleep(0.5)  # the burst allowance is used up
    return stop, worker


def established(mac):
    """A connection opened before the flood keeps working while the same source can hardly open another one."""
    result = {}
    for family in (4, 6):
        held = connect("flooder", family, timeout=3)
        first = request(held)
        stop, worker = flooding(mac, "flooder", family)
        result[str(family)] = {
            "before": first, "after": request(held), "opened_by_flooder": opened("flooder", family),
            "opened_by_neighbour": opened("neighbour", family) if family == 6 else None,
            "new_from_other": http("other", family), "new_from_management": http("management", family),
        }
        stop.set()
        worker.join()
        held.close()
    return result


if __name__ == "__main__":
    command, arguments = sys.argv[1], sys.argv[2:]
    if command == "serve":
        serve()
    elif command == "http":
        print(json.dumps(http(arguments[0], int(arguments[1]))))
    elif command == "dns":
        print(json.dumps(dns(arguments[0], int(arguments[1]), int(arguments[2]))))
    elif command == "malformed":
        print(json.dumps(malformed(arguments[0])))
    elif command == "flood":
        print(json.dumps(syn_flood(arguments[0], arguments[1], int(arguments[2]), int(arguments[3]))))
    elif command == "established":
        print(json.dumps(established(arguments[0])))
    else:
        raise SystemExit(f"unknown command {command}")
