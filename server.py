# Usage: python server.py [port] [host]
import mimetypes
import os
import socket
import sys
import time

from http_parser import ParseError, get_content_length, parse_request

HOST = "127.0.0.1"
PORT = 8081
WWW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "www")

BUFFER_SIZE = 4096
MAX_HEADER_SIZE = 16 * 1024
MAX_BODY_SIZE = 10 * 1024 * 1024
CLIENT_TIMEOUT = 5

REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    500: "Internal Server Error",
}


def read_request(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        if len(data) > MAX_HEADER_SIZE:
            raise ParseError("headers too large")
        chunk = conn.recv(BUFFER_SIZE)
        if not chunk:
            break
        data += chunk

    # client connected but sent nothing
    if not data:
        return None

    request = parse_request(data)
    length = get_content_length(request["headers"])
    if length > MAX_BODY_SIZE:
        raise ParseError("body too large")

    # recv may return only part of the body, so keep reading
    body = bytearray(request["body"])
    while len(body) < length:
        chunk = conn.recv(min(BUFFER_SIZE, length - len(body)))
        if not chunk:
            raise ParseError("incomplete body")
        body += chunk
    request["body"] = bytes(body)
    return request


def build_response(status, body, content_type, send_body=True, extra=None):
    headers = {
        "Date": time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime()),
        "Content-Type": content_type,
        "Content-Length": len(body),
        "Connection": "close",
    }
    if extra:
        headers.update(extra)

    lines = [f"HTTP/1.1 {status} {REASONS[status]}"]
    for name, value in headers.items():
        lines.append(f"{name}: {value}")
    head = "\r\n".join(lines) + "\r\n\r\n"

    if send_body:
        return head.encode("latin-1") + body
    return head.encode("latin-1")


def error_response(status, send_body=True, extra=None):
    body = f"<h1>{status} {REASONS[status]}</h1>\n".encode()
    return build_response(status, body, "text/html; charset=utf-8", send_body, extra)


def find_file(path):
    full_path = os.path.abspath(os.path.join(WWW_DIR, path.lstrip("/")))
    if os.path.isdir(full_path):
        full_path = os.path.join(full_path, "index.html")

    # second check in case the OS resolves the path differently
    if not full_path.startswith(WWW_DIR + os.sep):
        return None
    if not os.path.isfile(full_path):
        return None
    return full_path


def serve_file(request):
    send_body = request["method"] != "HEAD"
    file_path = find_file(request["path"])
    if file_path is None:
        return error_response(404, send_body)

    with open(file_path, "rb") as f:
        body = f.read()

    content_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    if content_type.startswith("text/"):
        content_type += "; charset=utf-8"
    return build_response(200, body, content_type, send_body)


def handle_request(request):
    method = request["method"]
    if method in ("GET", "HEAD"):
        return serve_file(request)
    if method == "POST":
        text = f"POST received: {len(request['body'])} bytes at {request['path']}\n"
        return build_response(200, text.encode(), "text/plain; charset=utf-8")
    return error_response(405, extra={"Allow": "GET, HEAD, POST"})


def handle_client(conn, addr):
    conn.settimeout(CLIENT_TIMEOUT)
    try:
        request = read_request(conn)
        if request is None:
            return
        label = request["method"] + " " + request["path"]
        try:
            response = handle_request(request)
        except OSError as e:
            print(f"file error: {e}")
            response = error_response(500, request["method"] != "HEAD")
    except ParseError as e:
        label = f"bad request ({e})"
        response = error_response(400)

    conn.sendall(response)
    status = response.split(b" ", 2)[1].decode()
    print(f"{addr[0]}:{addr[1]} {ascii(label)} {status}")


def run(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        # on Windows this option lets two servers share a port, so skip it there
        if os.name != "nt":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((host, port))
        server.listen(50)
        # wake up every second so Ctrl+C works on Windows
        server.settimeout(1)
        print(f"Origin server running on http://{host}:{port}")

        while True:
            try:
                conn, addr = server.accept()
            except socket.timeout:
                continue
            with conn:
                try:
                    handle_client(conn, addr)
                except OSError as e:
                    print(f"{addr[0]}:{addr[1]} connection error: {e}")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    host = sys.argv[2] if len(sys.argv) > 2 else HOST
    try:
        run(host, port)
    except KeyboardInterrupt:
        print("Server stopped")
