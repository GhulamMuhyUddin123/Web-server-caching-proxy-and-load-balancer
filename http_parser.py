class ParseError(Exception):
    pass


class ForbiddenPath(Exception):
    pass


def percent_decode(text):
    raw = text.encode("latin-1")
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i] == ord("%"):
            code = raw[i + 1:i + 3]
            try:
                out += bytes.fromhex(code.decode("ascii"))
            except ValueError:
                raise ParseError("bad percent encoding")
            if len(code) != 2:
                raise ParseError("bad percent encoding")
            i += 3
        else:
            out.append(raw[i])
            i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        raise ParseError("path is not valid utf-8")


def clean_path(target):
    if not target.startswith("/"):
        raise ParseError("path must start with /")

    # decode before checking for "..", otherwise %2e%2e gets through
    path = percent_decode(target.split("?", 1)[0])

    # backslash and colon have special meaning in Windows paths
    if "\\" in path or ":" in path or "\0" in path:
        raise ForbiddenPath("illegal character in path")

    parts = []
    for part in path.split("/"):
        if part == "" or part == ".":
            continue
        if part == "..":
            if not parts:
                raise ForbiddenPath("path goes outside the root")
            parts.pop()
        elif part.startswith("."):
            raise ForbiddenPath("hidden file")
        else:
            parts.append(part)
    return "/" + "/".join(parts)


def parse_headers(lines):
    headers = {}
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon or not name or " " in name or "\t" in name:
            raise ParseError("bad header line")
        name = name.lower()
        value = value.strip()
        if name in headers:
            if name in ("host", "content-length"):
                raise ParseError("duplicate " + name)
            value = headers[name] + ", " + value
        headers[name] = value
    return headers


def get_content_length(headers):
    value = headers.get("content-length", "0")
    if not (value.isascii() and value.isdigit()) or len(value) > 15:
        raise ParseError("bad content-length")
    return int(value)


def parse_request(raw):
    """Parse the request line and headers. The server reads the body itself."""
    head, separator, _ = raw.partition(b"\r\n\r\n")
    if not separator:
        raise ParseError("incomplete headers")

    lines = head.decode("latin-1").split("\r\n")

    request_line = lines[0].split(" ")
    if len(request_line) != 3:
        raise ParseError("bad request line")
    method, target, version = request_line

    if not (method.isascii() and method.replace("-", "").isalnum()):
        raise ParseError("bad method")
    if version not in ("HTTP/1.0", "HTTP/1.1"):
        raise ParseError("unsupported version")

    headers = parse_headers(lines[1:])
    if version == "HTTP/1.1" and "host" not in headers:
        raise ParseError("missing host header")
    if "transfer-encoding" in headers:
        raise ParseError("transfer-encoding is not supported")

    return {
        "method": method,
        "target": target,
        "version": version,
        "headers": headers,
        "content_length": get_content_length(headers),
        "body": b"",
    }
