# Run from the project root: python -m unittest tests/test_parser.py -v
import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from http_parser import ForbiddenPath, ParseError, clean_path, parse_request
from server import MAX_HEADER_SIZE, handle_request, read_request


def build(request_line, *headers, host=True):
    lines = [request_line]
    if host:
        lines.append("Host: localhost")
    lines.extend(headers)
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def read_from_socket(raw):
    # body and header size are handled in server.read_request, so use a real socket
    client, conn = socket.socketpair()
    with client, conn:
        client.sendall(raw)
        client.shutdown(socket.SHUT_WR)
        buffer = bytearray()
        return read_request(conn, buffer), bytes(buffer)


class ValidRequestTests(unittest.TestCase):
    def test_get_root(self):
        request = parse_request(build("GET / HTTP/1.1"))
        self.assertEqual(request["method"], "GET")
        self.assertEqual(request["target"], "/")
        self.assertEqual(request["version"], "HTTP/1.1")
        self.assertEqual(request["content_length"], 0)
        self.assertEqual(clean_path(request["target"]), "/")

    def test_head_file(self):
        request = parse_request(build("HEAD /style.css HTTP/1.1"))
        self.assertEqual(request["method"], "HEAD")
        self.assertEqual(clean_path(request["target"]), "/style.css")

    def test_post_body(self):
        raw = build("POST /submit HTTP/1.1", "Content-Length: 13") + b"message=hello"
        request, left = read_from_socket(raw)
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["content_length"], 13)
        self.assertEqual(request["body"], b"message=hello")
        self.assertEqual(left, b"")

    def test_post_reads_only_content_length_bytes(self):
        raw = build("POST /submit HTTP/1.1", "Content-Length: 5") + b"helloEXTRA"
        request, left = read_from_socket(raw)
        self.assertEqual(request["body"], b"hello")
        self.assertEqual(left, b"EXTRA")

    def test_query_string_is_removed_from_path(self):
        request = parse_request(build("GET /index.html?a=1&b=2 HTTP/1.1"))
        self.assertEqual(request["target"], "/index.html?a=1&b=2")
        self.assertEqual(clean_path(request["target"]), "/index.html")

    def test_percent_encoded_path(self):
        self.assertEqual(clean_path("/my%20file.txt"), "/my file.txt")

    def test_http_1_0_without_host(self):
        request = parse_request(build("GET / HTTP/1.0", host=False))
        self.assertEqual(request["version"], "HTTP/1.0")


class HeaderTests(unittest.TestCase):
    def test_keys_are_case_insensitive(self):
        date = "Thu, 24 Dec 2026 09:00:00 GMT"
        raw = build(
            "POST / HTTP/1.1",
            "HOST: localhost:8081",
            "Connection: close",
            "iF-mOdIfIeD-sInCe: " + date,
            "CONTENT-length: 4",
            host=False,
        )
        request = parse_request(raw)
        self.assertEqual(request["headers"], {
            "host": "localhost:8081",
            "connection": "close",
            "if-modified-since": date,
            "content-length": "4",
        })
        self.assertEqual(request["content_length"], 4)

    def test_whitespace_around_values(self):
        raw = build("GET / HTTP/1.1", "Host:   localhost \t", "Connection:close", host=False)
        headers = parse_request(raw)["headers"]
        self.assertEqual(headers["host"], "localhost")
        self.assertEqual(headers["connection"], "close")

    def test_repeated_header_is_joined(self):
        raw = build("GET / HTTP/1.1", "Accept: text/html", "Accept: text/css")
        self.assertEqual(parse_request(raw)["headers"]["accept"], "text/html, text/css")


class MalformedRequestTests(unittest.TestCase):
    def assert_bad(self, raw):
        with self.assertRaises(ParseError):
            parse_request(raw)

    def test_empty_bytes(self):
        self.assert_bad(b"")

    def test_garbage_bytes(self):
        self.assert_bad(b"\x00\xff\xfe\x80garbage")
        self.assert_bad(b"\x00\xff \xfe\x80 garbage\r\n\r\n")

    def test_incomplete_request_line(self):
        for line in ("", "GET", "GET /"):
            with self.subTest(line=line):
                self.assert_bad(build(line))

    def test_empty_target(self):
        # parse_request keeps the target as is, clean_path rejects it
        request = parse_request(build("GET  HTTP/1.1"))
        with self.assertRaises(ParseError):
            clean_path(request["target"])
        self.assertEqual(handle_request(request)["status"], 400)

    def test_missing_end_of_headers(self):
        self.assert_bad(b"GET / HTTP/1.1\r\nHost: localhost\r\n")

    def test_bad_http_version(self):
        for version in ("HTTP/2.0", "HTTP/9", "http/1.1", "HTTP", "XYZ/1.1"):
            with self.subTest(version=version):
                self.assert_bad(build("GET / " + version))

    def test_missing_host(self):
        self.assert_bad(build("GET / HTTP/1.1", host=False))

    def test_duplicate_host(self):
        self.assert_bad(build("GET / HTTP/1.1", "Host: other"))

    def test_bad_header_line(self):
        for header in ("no colon here", ": no name", "Bad Name: x", "Name : x"):
            with self.subTest(header=header):
                self.assert_bad(build("GET / HTTP/1.1", header))

    def test_bad_content_length(self):
        for value in ("abc", "-5", "+5", "1.5", "", "5 5", "\xb2"):
            with self.subTest(value=value):
                self.assert_bad(build("POST / HTTP/1.1", "Content-Length: " + value))

    def test_duplicate_content_length(self):
        self.assert_bad(build("POST / HTTP/1.1", "Content-Length: 5", "Content-Length: 6"))

    def test_chunked_not_supported(self):
        self.assert_bad(build("POST / HTTP/1.1", "Transfer-Encoding: chunked"))

    def test_body_shorter_than_content_length(self):
        with self.assertRaises(ParseError):
            read_from_socket(build("POST / HTTP/1.1", "Content-Length: 50") + b"abc")

    def test_oversized_headers(self):
        raw = build("GET / HTTP/1.1", "X-Big: " + "a" * (MAX_HEADER_SIZE * 2))
        with self.assertRaisesRegex(ParseError, "headers too large"):
            read_from_socket(raw)

    def test_header_size_limit_is_exact(self):
        size = MAX_HEADER_SIZE - len(build("GET / HTTP/1.1", "X-Big: "))
        request, _ = read_from_socket(build("GET / HTTP/1.1", "X-Big: " + "a" * size))
        self.assertEqual(request["method"], "GET")
        with self.assertRaisesRegex(ParseError, "headers too large"):
            read_from_socket(build("GET / HTTP/1.1", "X-Big: " + "a" * (size + 1)))


class PathSecurityTests(unittest.TestCase):
    def test_path_without_leading_slash(self):
        with self.assertRaises(ParseError):
            clean_path("../server.py")

    def test_forbidden_paths(self):
        paths = (
            "/../server.py",
            "/a/../../server.py",
            "/%2e%2e/server.py",
            "/%2E%2E%2Fserver.py",
            "/%5c..%5cserver.py",
            "/..\\server.py",
            "/C:/Windows/win.ini",
            "/.env",
            "/%2eenv",
            "/.git/config",
            "/index.html%00.png",
        )
        for path in paths:
            with self.subTest(path=path):
                with self.assertRaises(ForbiddenPath):
                    clean_path(path)

    def test_double_encoding_is_decoded_once(self):
        self.assertEqual(clean_path("/%252e%252e/server.py"), "/%2e%2e/server.py")

    def test_bad_percent_encoding(self):
        for path in ("/%zz", "/%", "/%4", "/%ff"):
            with self.subTest(path=path):
                with self.assertRaises(ParseError):
                    clean_path(path)

    def test_dots_inside_root_are_normalized(self):
        self.assertEqual(clean_path("/a/./b/../index.html"), "/a/index.html")


if __name__ == "__main__":
    unittest.main()
