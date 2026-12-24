# Web Server, Caching Proxy and Load Balancer

CSC-332 P1. An HTTP/1.1 origin server, caching proxy and load balancer built on raw
`socket` and `threading`. Python standard library only, nothing to install.

## Architecture

```
Client --> proxy.py (8080) --> load_balancer.py (8090) --+--> server.py (8081)
           cache               rr / lc, health checks    +--> server.py (8082)
                                                         +--> ...
```

A cache hit is answered by the proxy and never reaches the load balancer.

## Features

**Origin server (`server.py`)**
- Serves static files from `www/` using a thread pool, with keep-alive connections
- Sends `Last-Modified`, `Cache-Control` and `Expires`; answers `304 Not Modified`
- `GET /health` returns `200 OK` with `Cache-Control: no-store`
- Optional TLS, with a self-signed certificate made by `gen_cert.py`

**Caching proxy (`proxy.py`)**
- In-memory cache for `GET`, keyed by normalized path and query
- TTL from `Cache-Control: max-age`, falling back to `Expires`
- Stale and `no-cache` entries are revalidated with `If-Modified-Since`
- `no-store` responses and non-`GET` requests are never cached
- Upstream errors return `502`, timeouts return `504`

| `X-Cache` | Meaning |
|---|---|
| `MISS` | Fetched from upstream, or not cacheable |
| `HIT` | Served from memory |
| `REVALIDATED` | Upstream answered `304`, cached body reused |

**Load balancer (`load_balancer.py`)**
- `rr` (round-robin) or `lc` (least-connections)
- Active checks: `GET /health` to every backend every 5 seconds
- Passive failover: a failing backend is marked down and the next one is tried
- `X-Backend: <host>:<port>` shows which backend served the request
- `503 Service Unavailable` when no healthy backend is left

## Running the full stack

Run each command in its own terminal from the project root, in this order:

```
python server.py 127.0.0.1 8081
```
```
python server.py 127.0.0.1 8082
```
```
python load_balancer.py 127.0.0.1 8090 "127.0.0.1:8081,127.0.0.1:8082" rr
```
```
python proxy.py 127.0.0.1 8080 127.0.0.1 8090
```

Stop each one with `Ctrl+C`.

The last argument of `proxy.py` matters: its default upstream port is 8081, which skips
the load balancer.

### Usage

```
python server.py [host] [port] [www_dir] [--tls] [--cert FILE] [--key FILE]
python load_balancer.py [listen_host] [listen_port] [host:port,host:port,...] [rr|lc]
python proxy.py [listen_host] [listen_port] [upstream_host] [upstream_port]
```

### TLS (origin server only)

```
python gen_cert.py
python server.py 127.0.0.1 8443 --tls
curl -k -i https://127.0.0.1:8443/
```

`gen_cert.py` needs `openssl` on the PATH. The proxy and load balancer use plain HTTP,
so a TLS server cannot be used as one of their backends.

## Verifying with curl

In Windows PowerShell use `curl.exe`, because `curl` is an alias there.

```
curl -i http://127.0.0.1:8080/style.css
curl -i http://127.0.0.1:8080/style.css
curl -i http://127.0.0.1:8080/health
curl -i http://127.0.0.1:8080/health
```

| Request | Expected |
|---|---|
| 1st `/style.css` | `200`, `X-Cache: MISS` |
| 2nd `/style.css` | `200`, `X-Cache: HIT` |
| `/health`, repeated | `200`, `X-Cache: MISS`, `X-Backend` alternates |
| `/health`, one server stopped | `200` from the other server |
| `/health`, both servers stopped | `503` |

On a `HIT`, `X-Backend` names the backend that served the original response.

## Tests

```
python tests/test_parser.py
python tests/test_integration.py
```

The integration tests start and stop the whole chain themselves, so ports 8080, 8081,
8082 and 8090 must be free. They take about 20 seconds.

## Design notes

**POST failover.** A request is always retried on another backend if the connection could
not be made. If a backend fails after the request was sent, only idempotent methods such
as `GET` are retried. A `POST` returns `502` (or `504` on timeout), because the backend
may already have processed it and a retry could run it twice.

**Why the proxy is in front of the load balancer.**
- Hits skip the load balancer and backends completely
- One shared cache serves all backends, instead of a separate cache for each
- Cached files stay available until their TTL ends, even if every backend is down
- Health checks reach the real servers, not a cache in between
