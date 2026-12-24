# Wireshark Verification: Origin Server

- Date: 24 Dec 2026
- Tool: TShark 4.6.9 with Npcap
- Interface: `\Device\NPF_Loopback` (Adapter for loopback traffic capture)
- Client: `curl.exe`

| File | Server | Port | Packets |
|---|---|---|---|
| `captures/http_verification.pcapng` | `python server.py` | 8081 | 37 |
| `captures/tls_verification.pcapng` | `python server.py --tls` | 8443 | 22 |

## Results

| # | Scenario | Stream | Frames | What the capture shows |
|---|---|---|---|---|
| 1 | `GET /style.css` | HTTP 0 | 4, 6 | `200 OK`, `text/css`, 56 bytes, `Last-Modified`, `Cache-Control: public, max-age=60` |
| 2 | `GET /style.css` with `If-Modified-Since` | HTTP 1 | 15, 17 | `304 Not Modified`, no `Content-Length`, no body |
| 3 | Keep-alive: `GET /`, then `GET /style.css` | HTTP 2 | 26, 28, 30, 32 | Two `200 OK` responses after a single handshake (frames 23-25) |
| 4 | HTTPS `GET /` | TLS 0 | 4, 6, 8-20 | TLS 1.3 handshake, then only encrypted Application Data |

### Conditional GET (frames 15 and 17)

```
GET /style.css HTTP/1.1
Host: 127.0.0.1:8081
User-Agent: curl/8.23.0
Accept: */*
If-Modified-Since: Thu, 24 Dec 2026 09:58:51 GMT

HTTP/1.1 304 Not Modified
Date: Thu, 24 Dec 2026 13:03:35 GMT
Last-Modified: Thu, 24 Dec 2026 09:58:51 GMT
Cache-Control: public, max-age=60
Expires: Thu, 24 Dec 2026 13:04:35 GMT
Connection: keep-alive
```

### TLS

| Frame | Message |
|---|---|
| 4 | Client Hello |
| 6 | Server Hello: TLS 1.3, `TLS_AES_256_GCM_SHA384` |
| 8-20 | Application Data (encrypted) |

In TLS 1.3 the certificate is encrypted too, so it shows as Application Data in frame 6.
The `200 OK` can't be read from the capture. It was confirmed by curl's output.
Searching the TLS file for `GET /` or `HTTP/1.1` finds nothing.

## Display filters

`http_verification.pcapng`

| Purpose | Filter | Frames |
|---|---|---|
| All HTTP messages | `http` | 4 6 15 17 26 28 30 32 |
| 200 responses | `http.response.code == 200` | 6 28 32 |
| 304 response | `http.response.code == 304` | 17 |
| Conditional request | `http.request.line contains "If-Modified-Since"` | 15 |
| Caching headers | `http.cache_control == "public, max-age=60"` | 6 17 28 32 |
| 304 has no length header | `http.response.code == 304 && http.content_length_header` | none |
| Keep-alive messages | `tcp.stream == 2 && http` | 26 28 30 32 |
| Keep-alive handshake (one SYN, one SYN-ACK) | `tcp.stream == 2 && tcp.flags.syn == 1` | 23 24 |
| New connections | `tcp.flags.syn == 1 && tcp.flags.ack == 0` | 1 12 23 |

`tls_verification.pcapng`

| Purpose | Filter | Frames |
|---|---|---|
| All TLS | `tls` | 4 6 8 10 12 14 16 18 20 |
| Client Hello | `tls.handshake.type == 1` | 4 |
| Server Hello | `tls.handshake.type == 2` | 6 |
| Encrypted records | `tls.record.opaque_type == 23` | 6 8 10 12 14 16 18 20 |
| Readable HTTP | `frame contains "HTTP/1.1"` | none |

## Repeat the capture

Run from the project root in PowerShell, with the server running in another terminal.
The interface number can change, so check it with `-D` first.

```powershell
& "C:\Program Files\Wireshark\tshark.exe" -D
& "C:\Program Files\Wireshark\tshark.exe" -i "\Device\NPF_Loopback" -f "tcp port 8081" -a duration:20 -w docs/captures/http_verification.pcapng
& "C:\Program Files\Wireshark\tshark.exe" -r docs/captures/http_verification.pcapng -Y "http"
```

For TLS, start the server with `--tls`, use port 8443 and save to `tls_verification.pcapng`.
Client commands, run while the capture is active:

```powershell
curl.exe -i http://127.0.0.1:8081/style.css
curl.exe -i -H "If-Modified-Since: <Last-Modified value>" http://127.0.0.1:8081/style.css
curl.exe -i http://127.0.0.1:8081/ http://127.0.0.1:8081/style.css
curl.exe -k -i https://127.0.0.1:8443/
```
