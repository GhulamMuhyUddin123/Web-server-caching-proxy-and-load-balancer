# Usage: python load_balancer.py [listen_host] [listen_port] [host:port,host:port,...] [rr|lc]
import argparse
import os
import socket
import threading
import time
from email.utils import formatdate

from http_parser import ParseError
from proxy import HOP_BY_HOP, UpstreamError, connection_tokens, normalize, read_response
from server import IDLE_TIMEOUT, log, read_request, stopping, wants_keep_alive

BACKENDS = "127.0.0.1:8081,127.0.0.1:8082,127.0.0.1:8083"
CONNECT_TIMEOUT = 2
BACKEND_TIMEOUT = 10
HEALTH_INTERVAL = 5
HEALTH_TIMEOUT = 2
IDEMPOTENT = {"GET", "HEAD", "OPTIONS", "TRACE", "PUT", "DELETE"}

REASONS = {400: "Bad Request", 500: "Internal Server Error", 502: "Bad Gateway",
           503: "Service Unavailable", 504: "Gateway Timeout"}


class ConnectError(Exception):
    pass


class Backend:
    def __init__(self, host, port):
        self.address = (host, port)
        self.name = f"{host}:{port}"
        self.healthy = True
        self.active = 0


class Pool:
    def __init__(self, backends, algo):
        self.lock = threading.Lock()
        self.backends = backends
        self.algo = algo
        self.next = 0

    def acquire(self, tried):
        """Pick a healthy backend that was not tried yet, or None."""
        with self.lock:
            count = len(self.backends)
            order = [(self.next + i) % count for i in range(count)]
            order = [i for i in order
                     if self.backends[i].healthy and self.backends[i] not in tried]
            if not order:
                return None
            index = order[0]
            if self.algo == "lc":
                # min keeps the first match, so ties are rotated like rr
                index = min(order, key=lambda i: self.backends[i].active)
            self.next = (index + 1) % count
            self.backends[index].active += 1
            return self.backends[index]

    def release(self, backend):
        with self.lock:
            backend.active -= 1

    def mark(self, backend, healthy, reason):
        with self.lock:
            changed = backend.healthy != healthy
            backend.healthy = healthy
        if changed:
            log(f"backend {backend.name} {'UP' if healthy else 'DOWN'} ({reason})")


def forward(backend, request, timeout=BACKEND_TIMEOUT):
    headers = request["headers"]
    drop = HOP_BY_HOP | {"expect"} | connection_tokens(headers.get("connection"))
    lines = [f"{request['method']} {request['target']} HTTP/1.1"]
    lines += [f"{n.title()}: {v}" for n, v in headers.items() if n not in drop]
    if "host" not in headers:
        lines.append(f"Host: {backend.name}")
    lines.append("Connection: close")
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + request["body"]

    try:
        sock = socket.create_connection(backend.address, timeout=CONNECT_TIMEOUT)
    except OSError as e:
        raise ConnectError(f"connect failed: {e}")
    with sock:
        sock.settimeout(timeout)
        sock.sendall(data)
        with sock.makefile("rb") as stream:
            return read_response(stream, request["method"])


def health_loop(pool, backend):
    request = {"method": "GET", "target": "/health", "headers": {}, "body": b""}
    while not stopping.is_set():
        try:
            status = forward(backend, request, HEALTH_TIMEOUT)["status"]
            pool.mark(backend, status == 200, f"health check {status}")
        except Exception as e:
            pool.mark(backend, False, f"health check: {e}")
        stopping.wait(HEALTH_INTERVAL)


def error_response(status):
    return {
        "status": status,
        "reason": REASONS[status],
        "headers": [("Date", formatdate(usegmt=True)),
                    ("Content-Type", "text/html; charset=utf-8"),
                    ("Cache-Control", "no-store")],
        "body": f"<h1>{status} {REASONS[status]}</h1>\n".encode(),
    }


def balance(pool, request):
    """Returns (response, backend name or None)."""
    normalize(request)
    tried = []
    while backend := pool.acquire(tried):
        tried.append(backend)
        try:
            return forward(backend, request), backend.name
        except (ConnectError, UpstreamError, OSError) as e:
            pool.mark(backend, False, str(e))
            # the backend may already have processed it, so repeating is unsafe
            if not isinstance(e, ConnectError) and request["method"] not in IDEMPOTENT:
                status = 504 if isinstance(e, socket.timeout) else 502
                return error_response(status), backend.name
        finally:
            pool.release(backend)
    return error_response(503), None


def send_response(conn, response, backend, keep_alive, method="GET"):
    lines = [f"HTTP/1.1 {response['status']} {response['reason']}"]
    lines += [f"{n}: {v}" for n, v in response["headers"] if n.lower() != "x-backend"]
    if method != "HEAD" and response["status"] not in (204, 304):
        lines.append(f"Content-Length: {len(response['body'])}")
    if backend:
        lines.append(f"X-Backend: {backend}")
    lines.append(f"Connection: {'keep-alive' if keep_alive else 'close'}")
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    if method != "HEAD":
        data += response["body"]

    # send in pieces so the timeout applies to each piece
    conn.settimeout(IDLE_TIMEOUT)
    for i in range(0, len(data), 65536):
        conn.sendall(data[i:i + 65536])


def handle_client(conn, addr, pool):
    client = f"{addr[0]}:{addr[1]}"
    buffer = bytearray()
    while True:
        try:
            request = read_request(conn, buffer)
        except ParseError as e:
            log(f"{client} bad request ({e}) 400")
            send_response(conn, error_response(400), None, False)
            return
        if request is None:
            return

        backend = None
        try:
            response, backend = balance(pool, request)
        except ParseError as e:
            log(f"{client} bad request ({e})")
            response = error_response(400)
        except Exception as e:
            log(f"{client} balancer error: {e!r}")
            response = error_response(500)

        keep_alive = wants_keep_alive(request) and not stopping.is_set()
        send_response(conn, response, backend, keep_alive, request["method"])
        log(f"{client} {request['method']} {ascii(request['target'])} "
            f"{response['status']} -> {backend or 'none'}")
        if not keep_alive:
            return


def client_thread(conn, addr, pool):
    with conn:
        try:
            handle_client(conn, addr, pool)
        except Exception as e:
            log(f"{addr[0]}:{addr[1]} connection error: {e!r}")


def run(host, port, pool):
    threads = []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        # on Windows this option lets two servers share a port, so skip it there
        if os.name != "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen(50)
        # wake up every second so Ctrl+C works on Windows
        listener.settimeout(1)

        # one thread per backend, so a hanging one can't delay the others
        for backend in pool.backends:
            threading.Thread(target=health_loop, args=(pool, backend), daemon=True).start()
        names = ", ".join(b.name for b in pool.backends)
        log(f"Load balancer ({pool.algo}) running on http://{host}:{port} -> {names}")

        try:
            while True:
                try:
                    conn, addr = listener.accept()
                except socket.timeout:
                    continue
                threads = [t for t in threads if t.is_alive()]
                thread = threading.Thread(
                    target=client_thread, args=(conn, addr, pool), daemon=True)
                thread.start()
                threads.append(thread)
        except KeyboardInterrupt:
            log("Stopping...")

    stopping.set()
    deadline = time.monotonic() + BACKEND_TIMEOUT
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    log("Load balancer stopped")


def parse_backends(text):
    backends = []
    for item in text.split(","):
        host, _, port = item.strip().rpartition(":")
        if not host or not (port.isascii() and port.isdigit()) or not 0 < int(port) < 65536:
            raise argparse.ArgumentTypeError(f"bad backend {item!r}, expected host:port")
        backends.append(Backend(host, int(port)))
    return backends


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("listen_host", nargs="?", default="127.0.0.1")
    parser.add_argument("listen_port", nargs="?", type=int, default=8090)
    parser.add_argument("backends", nargs="?", type=parse_backends, default=BACKENDS)
    parser.add_argument("algo", nargs="?", choices=("rr", "lc"), default="rr")
    args = parser.parse_args()
    run(args.listen_host, args.listen_port, Pool(args.backends, args.algo))
