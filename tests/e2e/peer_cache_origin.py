"""The origin of the peer cache qualification: versioned objects and a log of every request it received.

It also stands in for the log collector's request count input, so counts of sampled domains can be added up.
"""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

LOG, VERSION, COUNTS, LOCK = [], [1], [], threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send(self, body, headers=(), status=200):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_POST(self):
        records = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        with LOCK:
            COUNTS.extend(records)
        self.send(b"ok")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        if parts.path == "/_log":
            with LOCK:
                return self.send(json.dumps(LOG).encode())
        if parts.path == "/_counts":
            with LOCK:
                return self.send(json.dumps(COUNTS).encode())
        if parts.path == "/_reset":
            with LOCK:
                LOG.clear()
                VERSION[0] = int(query.get("version", ["1"])[0])
            return self.send(b"ok")
        with LOCK:
            LOG.append({"path": self.path, "host": self.headers.get("Host"), "for": self.headers.get("X-Forwarded-For"),
                        "forwarded": self.headers.get("Forwarded"), "internal": sorted(k for k in self.headers if k.lower().startswith("x-cdnf"))})
            version = VERSION[0]
        body = f"v{version} {parts.path}\n".encode()
        size = int(query.get("size", ["0"])[0])
        body += b"x" * max(0, size - len(body))
        cache = "private" if parts.path.startswith("/private") else "public, max-age=3600"
        self.send(body, [("Cache-Control", cache), ("Content-Type", "application/octet-stream")])


class Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    request_queue_size = 512
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


threading.Thread(target=Server(("::", 8686), Handler).serve_forever, daemon=True).start()
Server(("::", 80), Handler).serve_forever()
