# Usage: python proxy.py [listen_host] [listen_port] [upstream_host] [upstream_port]
import argparse
import os
import socket
import threading
import time
from email.utils import formatdate, parsedate_to_datetime
from urllib.parse import urlsplit

from http_parser import ForbiddenPath, ParseError, clean_path
from server import IDLE_TIMEOUT, log, read_request, stopping, wants_keep_alive

UPSTREAM_TIMEOUT = 10
MAX_LINE = 16 * 1024
MAX_HEADERS = 100
MAX_ENTRIES = 256
MAX_ENTRY_SIZE = 10 * 1024 * 1024

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade",
}
CONDITIONAL = {
    "if-modified-since", "if-none-match", "if-match", "if-unmodified-since",
    "if-range", "range",
}
REASONS = {400: "Bad Request", 500: "Internal Server Error",
           502: "Bad Gateway", 504: "Gateway Timeout"}


class UpstreamError(Exception):
    pass


class Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = {}

    def get(self, key):
        with self.lock:
            return self.entries.get(key)

    def put(self, key, response, ttl):
        entry = {"response": response, "stored": time.monotonic(), "ttl": ttl}
        with self.lock:
            self.entries.pop(key, None)
            if len(self.entries) >= MAX_ENTRIES:
                # dicts keep insertion order, so this drops the oldest entry
                del self.entries[next(iter(self.entries))]
            self.entries[key] = entry

    def remove(self, key):
        with self.lock:
            self.entries.pop(key, None)


cache = Cache()


def get_header(headers, name):
    values = [v for n, v in headers if n.lower() == name]
    return ", ".join(values) if values else None


def parse_cache_control(value):
    directives = {}
    for item in (value or "").split(","):
        name, _, arg = item.strip().partition("=")
        if name:
            directives[name.lower()] = arg.strip().strip('"')
    return directives


def to_seconds(value):
    return int(value) if value.isascii() and value.isdigit() and len(value) < 12 else 0


def get_ttl(headers):
    """Freshness lifetime in seconds, or None if the response must not be stored."""
    control = parse_cache_control(get_header(headers, "cache-control"))
    if "no-store" in control or "private" in control:
        return None
    if get_header(headers, "set-cookie") or get_header(headers, "vary"):
        return None

    if "no-cache" in control:
        ttl = 0
    elif "max-age" in control:
        ttl = to_seconds(control["max-age"])
    else:
        expires = get_header(headers, "expires")
        if expires is None:
            return None
        try:
            date = get_header(headers, "date")
            start = parsedate_to_datetime(date).timestamp() if date else time.time()
            ttl = parsedate_to_datetime(expires).timestamp() - start
        except (TypeError, ValueError, IndexError, OverflowError):
            ttl = 0
    ttl = max(0, ttl - to_seconds(get_header(headers, "age") or "0"))

    # a stale entry is only useful if it can be revalidated
    if ttl == 0 and not get_header(headers, "last-modified"):
        return None
    return ttl


def store(key, response):
    ttl = get_ttl(response["headers"])
    if response["status"] != 200 or ttl is None or len(response["body"]) > MAX_ENTRY_SIZE:
        cache.remove(key)
    else:
        cache.put(key, response, ttl)


def read_line(stream):
    line = stream.readline(MAX_LINE)
    if not line.endswith(b"\n"):
        raise UpstreamError("bad or incomplete line")
    return line.rstrip(b"\r\n").decode("latin-1")


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise UpstreamError("incomplete body")
    return data


def read_head(stream):
    parts = read_line(stream).split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/1.") or not parts[1].isdigit():
        raise UpstreamError("bad status line")
    headers = []
    while line := read_line(stream):
        name, colon, value = line.partition(":")
        if not colon or not name.strip() or len(headers) >= MAX_HEADERS:
            raise UpstreamError("bad headers")
        headers.append((name.strip(), value.strip()))
    return int(parts[1]), parts[2] if len(parts) > 2 else "", headers


def read_chunked(stream):
    body = bytearray()
    while True:
        try:
            size = int(read_line(stream).split(";")[0], 16)
        except ValueError:
            raise UpstreamError("bad chunk size")
        if size < 0:
            raise UpstreamError("bad chunk size")
        if size == 0:
            while read_line(stream):
                pass
            return bytes(body)
        body += read_exact(stream, size)
        read_line(stream)


def read_response(stream, method):
    status, reason, headers = read_head(stream)
    while 100 <= status < 200:
        status, reason, headers = read_head(stream)

    length = get_header(headers, "content-length")
    if method == "HEAD" or status in (204, 304):
        body = b""
    elif "chunked" in (get_header(headers, "transfer-encoding") or "").lower():
        body = read_chunked(stream)
    elif length is not None:
        if not (length.isascii() and length.isdigit()):
            raise UpstreamError("bad content-length")
        body = read_exact(stream, int(length))
    else:
        body = stream.read()

    drop = HOP_BY_HOP | {"x-cache"} | connection_tokens(get_header(headers, "connection"))
    if method != "HEAD":
        drop.add("content-length")
    headers = [(n, v) for n, v in headers if n.lower() not in drop]
    return {"status": status, "reason": reason, "headers": headers, "body": body}


def connection_tokens(value):
    return {token.strip().lower() for token in (value or "").split(",")}


def fetch(upstream, request, headers):
    drop = HOP_BY_HOP | {"expect"} | connection_tokens(headers.get("connection"))
    lines = [f"{request['method']} {request['target']} HTTP/1.1"]
    lines += [f"{n.title()}: {v}" for n, v in headers.items() if n not in drop]
    if "host" not in headers:
        lines.append(f"Host: {upstream[0]}:{upstream[1]}")
    lines.append("Connection: close")
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + request["body"]

    with socket.create_connection(upstream, timeout=UPSTREAM_TIMEOUT) as sock:
        sock.sendall(data)
        with sock.makefile("rb") as stream:
            return read_response(stream, request["method"])


def normalize(request):
    """Turn absolute-form targets into origin-form and return the cache key."""
    values = [request["target"], *request["headers"].values()]
    if any("\r" in v or "\n" in v for v in values):
        raise ParseError("bare CR or LF")

    if request["target"].lower().startswith("http://"):
        try:
            url = urlsplit(request["target"])
        except ValueError:
            raise ParseError("bad url")
        request["target"] = (url.path or "/") + (f"?{url.query}" if url.query else "")
        request["headers"]["host"] = url.netloc.rpartition("@")[2]

    try:
        return clean_path(request["target"]), request["target"].partition("?")[2]
    except (ParseError, ForbiddenPath):
        return None


def handle_request(upstream, request):
    """Returns (response, X-Cache value, age)."""
    key = normalize(request)
    method, headers = request["method"], request["headers"]
    control = parse_cache_control(headers.get("cache-control"))

    if (method != "GET" or key is None or "no-store" in control
            or "authorization" in headers):
        response = fetch(upstream, request, headers)
        if method not in ("GET", "HEAD", "OPTIONS") and response["status"] < 400:
            cache.remove(key)
        return response, "MISS", None

    # the cache needs full responses, so the client's own conditions are dropped
    headers = {n: v for n, v in headers.items() if n not in CONDITIONAL}

    entry = cache.get(key)
    cached = entry and entry["response"]
    if entry:
        age = time.monotonic() - entry["stored"]
        force = "no-cache" in control or control.get("max-age") == "0"
        if age < entry["ttl"] and not force:
            return cached, "HIT", int(age)
        modified = get_header(cached["headers"], "last-modified")
        if modified:
            headers["if-modified-since"] = modified

    response = fetch(upstream, request, headers)
    if response["status"] == 304 and "if-modified-since" in headers:
        updated = {n.lower() for n, _ in response["headers"]}
        merged = [(n, v) for n, v in cached["headers"] if n.lower() not in updated]
        refreshed = {**cached, "headers": merged + response["headers"]}
        store(key, refreshed)
        return refreshed, "REVALIDATED", None

    # keep the old entry if the upstream is only failing temporarily
    if response["status"] < 500:
        store(key, response)
    return response, "MISS", None


def error_response(status):
    return {
        "status": status,
        "reason": REASONS[status],
        "headers": [("Date", formatdate(usegmt=True)),
                    ("Content-Type", "text/html; charset=utf-8"),
                    ("Cache-Control", "no-store")],
        "body": f"<h1>{status} {REASONS[status]}</h1>\n".encode(),
    }


def send_response(conn, response, x_cache, age, keep_alive, method="GET"):
    lines = [f"HTTP/1.1 {response['status']} {response['reason']}"]
    for name, value in response["headers"]:
        if age is None or name.lower() != "age":
            lines.append(f"{name}: {value}")
    if method != "HEAD" and response["status"] not in (204, 304):
        lines.append(f"Content-Length: {len(response['body'])}")
    if age is not None:
        upstream_age = to_seconds(get_header(response["headers"], "age") or "0")
        lines.append(f"Age: {upstream_age + age}")
    lines.append(f"X-Cache: {x_cache}")
    lines.append(f"Connection: {'keep-alive' if keep_alive else 'close'}")
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    if method != "HEAD":
        data += response["body"]

    # send in pieces so the timeout applies to each piece
    conn.settimeout(IDLE_TIMEOUT)
    for i in range(0, len(data), 65536):
        conn.sendall(data[i:i + 65536])


def handle_client(conn, addr, upstream):
    client = f"{addr[0]}:{addr[1]}"
    buffer = bytearray()
    while True:
        try:
            request = read_request(conn, buffer)
        except ParseError as e:
            log(f"{client} bad request ({e}) 400")
            send_response(conn, error_response(400), "MISS", None, False)
            return
        if request is None:
            return

        x_cache, age = "MISS", None
        try:
            response, x_cache, age = handle_request(upstream, request)
        except ParseError as e:
            log(f"{client} bad request ({e})")
            response = error_response(400)
        except socket.timeout:
            log(f"{client} upstream timeout")
            response = error_response(504)
        except (OSError, UpstreamError) as e:
            log(f"{client} upstream error: {e}")
            response = error_response(502)
        except Exception as e:
            log(f"{client} proxy error: {e!r}")
            response = error_response(500)

        keep_alive = wants_keep_alive(request) and not stopping.is_set()
        send_response(conn, response, x_cache, age, keep_alive, request["method"])
        log(f"{client} {request['method']} {ascii(request['target'])} "
            f"{response['status']} {x_cache}")
        if not keep_alive:
            return


def client_thread(conn, addr, upstream):
    with conn:
        try:
            handle_client(conn, addr, upstream)
        except Exception as e:
            log(f"{addr[0]}:{addr[1]} connection error: {e!r}")


def run(host, port, upstream):
    threads = []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        # on Windows this option lets two servers share a port, so skip it there
        if os.name != "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen(50)
        # wake up every second so Ctrl+C works on Windows
        listener.settimeout(1)
        log(f"Proxy running on http://{host}:{port} -> {upstream[0]}:{upstream[1]}")

        try:
            while True:
                try:
                    conn, addr = listener.accept()
                except socket.timeout:
                    continue
                threads = [t for t in threads if t.is_alive()]
                thread = threading.Thread(
                    target=client_thread, args=(conn, addr, upstream), daemon=True)
                thread.start()
                threads.append(thread)
        except KeyboardInterrupt:
            log("Stopping...")

    stopping.set()
    deadline = time.monotonic() + UPSTREAM_TIMEOUT
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    log("Proxy stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("listen_host", nargs="?", default="127.0.0.1")
    parser.add_argument("listen_port", nargs="?", type=int, default=8080)
    parser.add_argument("upstream_host", nargs="?", default="127.0.0.1")
    parser.add_argument("upstream_port", nargs="?", type=int, default=8081)
    args = parser.parse_args()
    run(args.listen_host, args.listen_port, (args.upstream_host, args.upstream_port))
