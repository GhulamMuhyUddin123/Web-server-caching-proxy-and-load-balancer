# Usage: python server.py [host] [port] [www_dir] [--tls] [--cert FILE] [--key FILE]
import argparse
import mimetypes
import os
import queue
import socket
import ssl
import sys
import threading
import time
from datetime import timezone
from email.utils import formatdate, parsedate_to_datetime

from http_parser import ForbiddenPath, ParseError, clean_path, parse_request

HOST = "127.0.0.1"
PORT = 8081
TLS_PORT = 8443
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WWW_DIR = os.path.join(BASE_DIR, "www")
CERT_FILE = os.path.join(BASE_DIR, "certs", "server.crt")
KEY_FILE = os.path.join(BASE_DIR, "certs", "server.key")

POOL_SIZE = 10
MAX_REQUESTS = 100
IDLE_TIMEOUT = 10
CACHE_MAX_AGE = 60

BUFFER_SIZE = 4096
SEND_SIZE = 64 * 1024
MAX_HEADER_SIZE = 16 * 1024
MAX_BODY_SIZE = 10 * 1024 * 1024

REDIRECTS = {"/old": "/"}
NO_STORE = {"Cache-Control": "no-store"}

REASONS = {
    200: "OK",
    301: "Moved Permanently",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    500: "Internal Server Error",
}

# the Windows registry can override these with wrong types
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/json", ".json")

stopping = threading.Event()


def log(message):
    print(message + "\n", end="", flush=True)


def receive(conn, buffer):
    """Add more data to buffer. Returns False on close, timeout or shutdown."""
    deadline = time.monotonic() + IDLE_TIMEOUT
    # short timeout so idle connections notice a shutdown quickly
    conn.settimeout(min(1, IDLE_TIMEOUT))
    while True:
        try:
            chunk = conn.recv(BUFFER_SIZE)
            buffer += chunk
            return bool(chunk)
        except socket.timeout:
            if time.monotonic() >= deadline:
                return False
            if stopping.is_set() and not buffer:
                return False


def read_request(conn, buffer):
    while b"\r\n\r\n" not in buffer:
        if len(buffer) > MAX_HEADER_SIZE:
            raise ParseError("headers too large")
        if not receive(conn, buffer):
            if not buffer:
                return None
            raise ParseError("incomplete headers")

    head_end = buffer.index(b"\r\n\r\n") + 4
    if head_end > MAX_HEADER_SIZE:
        raise ParseError("headers too large")
    request = parse_request(bytes(buffer[:head_end]))
    if request["content_length"] > MAX_BODY_SIZE:
        raise ParseError("body too large")

    total = head_end + request["content_length"]
    while len(buffer) < total:
        if not receive(conn, buffer):
            raise ParseError("incomplete body")
    request["body"] = bytes(buffer[head_end:total])

    # anything left in the buffer belongs to the next request
    del buffer[:total]
    return request


def make_response(status, body=None, content_type="text/html; charset=utf-8",
                  extra=None, mtime=None):
    if body is None:
        body = f"<h1>{status} {REASONS[status]}</h1>\n".encode()
    return {
        "status": status,
        "body": body,
        "type": content_type,
        "extra": extra or {},
        "mtime": mtime,
    }


def send_response(conn, response, keep_alive, send_body=True):
    status = response["status"]
    now = int(time.time())
    headers = {"Date": formatdate(now, usegmt=True)}
    if status != 304:
        headers["Content-Type"] = response["type"]
        headers["Content-Length"] = len(response["body"])
    # only static files have an mtime
    if response["mtime"] is not None:
        headers["Last-Modified"] = formatdate(response["mtime"], usegmt=True)
        headers["Cache-Control"] = f"public, max-age={CACHE_MAX_AGE}"
        headers["Expires"] = formatdate(now + CACHE_MAX_AGE, usegmt=True)
    headers["Connection"] = "keep-alive" if keep_alive else "close"
    headers.update(response["extra"])

    lines = [f"HTTP/1.1 {status} {REASONS[status]}"]
    for name, value in headers.items():
        lines.append(f"{name}: {value}")
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    if send_body:
        data += response["body"]

    # send in pieces so the timeout applies to each piece, not the whole file
    conn.settimeout(IDLE_TIMEOUT)
    for i in range(0, len(data), SEND_SIZE):
        conn.sendall(data[i:i + SEND_SIZE])


def not_modified(request, mtime):
    value = request["headers"].get("if-modified-since")
    if value is None:
        return False
    try:
        since = parsedate_to_datetime(value)
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        return mtime <= int(since.timestamp())
    except (TypeError, ValueError, IndexError, OverflowError):
        return False


def serve_file(request, path):
    root = os.path.realpath(WWW_DIR)
    full_path = os.path.realpath(os.path.join(root, path.lstrip("/")))
    if os.path.isdir(full_path):
        full_path = os.path.join(full_path, "index.html")

    # realpath follows symlinks, so check again that we are inside www
    if not full_path.startswith(root + os.sep):
        return make_response(403)
    if not os.path.isfile(full_path):
        return make_response(404)

    # HTTP dates have no fractions of a second
    mtime = int(os.path.getmtime(full_path))
    if not_modified(request, mtime):
        return make_response(304, b"", mtime=mtime)

    with open(full_path, "rb") as f:
        body = f.read()

    content_type, encoding = mimetypes.guess_type(os.path.basename(full_path))
    if content_type is None or encoding:
        content_type = "application/octet-stream"
    if content_type.startswith("text/"):
        content_type += "; charset=utf-8"
    return make_response(200, body, content_type, mtime=mtime)


def handle_request(request):
    method = request["method"]
    if method not in ("GET", "HEAD", "POST"):
        return make_response(405, extra={"Allow": "GET, HEAD, POST"})

    try:
        path = clean_path(request["target"])
    except ForbiddenPath:
        return make_response(403)
    except ParseError:
        return make_response(400)

    if path in REDIRECTS:
        return make_response(301, extra={"Location": REDIRECTS[path]})
    if method == "POST":
        text = f"POST received: {len(request['body'])} bytes at {path}\n"
        return make_response(200, text.encode(), "text/plain; charset=utf-8", NO_STORE)
    if path == "/health":
        return make_response(200, b"OK", "text/plain", NO_STORE)
    return serve_file(request, path)


def wants_keep_alive(request):
    tokens = request["headers"].get("connection", "").lower().split(",")
    tokens = [token.strip() for token in tokens]
    if "close" in tokens:
        return False
    return request["version"] == "HTTP/1.1" or "keep-alive" in tokens


def handle_client(conn, addr):
    buffer = bytearray()
    client = f"{addr[0]}:{addr[1]}"

    for count in range(1, MAX_REQUESTS + 1):
        try:
            request = read_request(conn, buffer)
        except ParseError as e:
            # we can't tell where the next request starts, so close
            log(f"{client} bad request ({e}) 400")
            send_response(conn, make_response(400), keep_alive=False)
            return
        if request is None:
            return

        try:
            response = handle_request(request)
        except Exception as e:
            log(f"{client} server error: {e!r}")
            response = make_response(500)

        keep_alive = (
            wants_keep_alive(request)
            and count < MAX_REQUESTS
            and not stopping.is_set()
        )
        send_response(conn, response, keep_alive, request["method"] != "HEAD")
        log(f"{client} {request['method']} {ascii(request['target'])} {response['status']}")
        if not keep_alive:
            return


def serve_tls(conn, addr, tls_context):
    conn.settimeout(IDLE_TIMEOUT)
    try:
        tls_conn = tls_context.wrap_socket(conn, server_side=True)
    except OSError as e:
        # ssl.SSLError is a subclass of OSError
        log(f"{addr[0]}:{addr[1]} TLS handshake failed: {e}")
        return
    with tls_conn:
        handle_client(tls_conn, addr)
        try:
            # tell the client we are closing, but don't wait long for its reply
            tls_conn.settimeout(1)
            tls_conn.unwrap()
        except OSError:
            pass


def worker(connections, tls_context):
    while True:
        item = connections.get()
        if item is None:
            return
        conn, addr = item
        with conn:
            try:
                if tls_context:
                    serve_tls(conn, addr, tls_context)
                else:
                    handle_client(conn, addr)
            except Exception as e:
                log(f"{addr[0]}:{addr[1]} connection error: {e!r}")


def run(host, port, tls_context=None):
    connections = queue.Queue()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        # on Windows this option lets two servers share a port, so skip it there
        if os.name != "nt":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((host, port))
        server.listen(50)
        # wake up every second so Ctrl+C works on Windows
        server.settimeout(1)

        threads = []
        for _ in range(POOL_SIZE):
            args = (connections, tls_context)
            thread = threading.Thread(target=worker, args=args, daemon=True)
            thread.start()
            threads.append(thread)
        scheme = "https" if tls_context else "http"
        log(f"Origin server running on {scheme}://{host}:{port} with {POOL_SIZE} workers")

        try:
            while True:
                try:
                    connections.put(server.accept())
                except socket.timeout:
                    continue
        except KeyboardInterrupt:
            log("Stopping...")

    # let workers finish what they have, then exit
    stopping.set()
    for _ in threads:
        connections.put(None)
    for thread in threads:
        thread.join()
    log("Server stopped")


def load_tls(cert_file, key_file):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert_file, key_file)
    except OSError as e:
        sys.exit(f"Cannot load certificate or key: {e}\nRun: python gen_cert.py")
    return context


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("host", nargs="?", default=HOST)
    parser.add_argument("port", nargs="?", type=int)
    parser.add_argument("www_dir", nargs="?", default=WWW_DIR)
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--cert", default=CERT_FILE)
    parser.add_argument("--key", default=KEY_FILE)
    # intermixed lets --tls appear anywhere on the command line
    args = parser.parse_intermixed_args()

    WWW_DIR = args.www_dir
    port = args.port
    if port is None:
        port = TLS_PORT if args.tls else PORT
    run(args.host, port, load_tls(args.cert, args.key) if args.tls else None)
