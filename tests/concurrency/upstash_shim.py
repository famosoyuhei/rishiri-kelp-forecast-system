"""Upstash REST API (`/pipeline`, `/get/<key>`) in front of a local redis-server.

Only what start.py uses. Commands go to the real server unchanged, so Lua scripts
really run in Redis. Never point this at a shared Redis.
"""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Redis:
    """One connection speaking RESP2."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port))
        self.buf = self.sock.makefile("rb")

    def __call__(self, *command):
        args = [a if isinstance(a, bytes) else str(a).encode() for a in command]
        self.sock.sendall(b"*%d\r\n" % len(args) + b"".join(b"$%d\r\n%s\r\n" % (len(a), a) for a in args))
        return self._reply()

    def _reply(self):
        line = self.buf.readline()[:-2]
        kind, rest = line[:1], line[1:]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RuntimeError(rest.decode())
        if kind == b":":
            return int(rest)
        n = int(rest)
        if n < 0:
            return None
        if kind == b"$":
            return self.buf.read(n + 2)[:-2].decode()
        return [self._reply() for _ in range(n)]


def serve(redis_port):
    """Starts the shim on a free port. Returns (server, url)."""
    local = threading.local()

    def run(command):
        if not hasattr(local, "redis"):
            local.redis = Redis(redis_port)
        try:
            return {"result": local.redis(*command)}
        except RuntimeError as e:
            return {"error": str(e)}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send(run(["GET", self.path.split("/get/")[1]]))

        def do_POST(self):
            commands = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self._send([run(c) for c in commands])

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"
