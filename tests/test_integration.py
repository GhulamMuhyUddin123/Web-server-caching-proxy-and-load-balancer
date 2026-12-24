# Usage: python tests/test_integration.py
# Client -> proxy (8080) -> load balancer (8090) -> servers (8081, 8082)
import http.client
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST = "127.0.0.1"
PROXY, BALANCER, SERVER_1, SERVER_2 = 8080, 8090, 8081, 8082
NAME_1, NAME_2 = f"{HOST}:{SERVER_1}", f"{HOST}:{SERVER_2}"


def wait_until(condition, timeout, message):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out: " + message)
        time.sleep(0.05)


class Chain:
    def __init__(self, log_dir):
        self.log_dir = log_dir
        self.processes = {}

    def log(self, port):
        with open(os.path.join(self.log_dir, f"{port}.log"), encoding="utf-8") as f:
            return f.read()

    def start(self, port, script, *args):
        # a process left over from another run would answer instead of ours
        with socket.socket() as probe:
            if os.name != "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((HOST, port))
            except OSError:
                raise RuntimeError(f"port {port} is already in use")

        with open(os.path.join(self.log_dir, f"{port}.log"), "w") as output:
            process = subprocess.Popen(
                [sys.executable, os.path.join(ROOT, script), HOST, str(port), *args],
                cwd=ROOT, stdout=output, stderr=subprocess.STDOUT)
        self.processes[port] = process

        def ready():
            if process.poll() is not None:
                raise RuntimeError(f"{script} exited early:\n{self.log(port)}")
            return "running on" in self.log(port)
        wait_until(ready, 10, f"{script} did not start on {port}")

    def start_server(self, port):
        self.start(port, "server.py")

    def stop(self, port):
        process = self.processes.pop(port)
        process.kill()
        process.wait()

    def stop_all(self):
        for port in list(self.processes):
            self.stop(port)


@contextmanager
def running_chain():
    with tempfile.TemporaryDirectory() as log_dir:
        chain = Chain(log_dir)
        try:
            chain.start_server(SERVER_1)
            chain.start_server(SERVER_2)
            chain.start(BALANCER, "load_balancer.py", f"{NAME_1},{NAME_2}", "rr")
            chain.start(PROXY, "proxy.py", HOST, str(BALANCER))
            yield chain
        finally:
            chain.stop_all()


def get(path):
    conn = http.client.HTTPConnection(HOST, PROXY, timeout=20)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        return (response.status, response.getheader("X-Cache"),
                response.getheader("X-Backend"), body)
    finally:
        conn.close()


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "www", "style.css"), "rb") as f:
            self.css = f.read()

    def test_1_cache_miss_then_hit(self):
        with running_chain() as chain:
            status, x_cache, backend, body = get("/style.css")
            self.assertEqual((status, x_cache, body), (200, "MISS", self.css))
            self.assertIn(backend, (NAME_1, NAME_2))

            status, x_cache, _, body = get("/style.css")
            self.assertEqual((status, x_cache, body), (200, "HIT", self.css))

            # logs are written after the response, so flush them with a later request
            _, _, marker, _ = get("/health")
            wait_until(lambda: f"GET '/health' 200 -> {marker}" in chain.log(BALANCER),
                       5, "balancer log")
            line = "GET '/style.css'"
            wait_until(lambda: line in chain.log(BALANCER), 5, "balancer log")
            self.assertEqual(chain.log(BALANCER).count(line), 1)
            servers = chain.log(SERVER_1) + chain.log(SERVER_2)
            self.assertEqual(servers.count(line), 1)

    def test_2_uncacheable_is_balanced(self):
        with running_chain():
            results = [get("/health") for _ in range(4)]
            for status, x_cache, _, body in results:
                self.assertEqual((status, x_cache, body), (200, "MISS", b"OK"))
            backends = [backend for _, _, backend, _ in results]
            self.assertEqual(backends, [NAME_1, NAME_2, NAME_1, NAME_2])

    def test_3_failover(self):
        with running_chain() as chain:
            chain.stop(SERVER_2)
            # two requests, so round-robin has to reach the dead backend
            for _ in range(2):
                self.assertEqual(get("/health"), (200, "MISS", NAME_1, b"OK"))

    def test_4_total_outage(self):
        with running_chain() as chain:
            chain.stop(SERVER_2)
            chain.stop(SERVER_1)
            status, _, backend, _ = get("/health")
            self.assertEqual((status, backend), (503, None))

    def test_5_recovery_and_concurrency(self):
        with running_chain() as chain:
            chain.stop(SERVER_2)
            chain.stop(SERVER_1)
            self.assertEqual(get("/health")[0], 503)

            chain.start_server(SERVER_1)
            wait_until(lambda: f"backend {NAME_1} UP" in chain.log(BALANCER),
                       15, "backend was not marked healthy again")

            barrier = threading.Barrier(10)

            def request(_):
                barrier.wait(10)
                return get("/style.css")

            with ThreadPoolExecutor(10) as executor:
                results = list(executor.map(request, range(10)))
            for status, _, backend, body in results:
                self.assertEqual((status, backend, body), (200, NAME_1, self.css))


if __name__ == "__main__":
    unittest.main(verbosity=2)
