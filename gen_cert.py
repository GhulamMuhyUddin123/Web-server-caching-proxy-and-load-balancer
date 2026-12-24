# Makes a self-signed certificate for local testing: python gen_cert.py
import os
import shutil
import subprocess
import sys

CERT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs")

openssl = shutil.which("openssl")
if openssl is None:
    sys.exit("openssl not found (Git for Windows includes it, add it to PATH)")

os.makedirs(CERT_DIR, exist_ok=True)
result = subprocess.run([
    openssl, "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes",
    "-days", "365",
    "-subj", "/CN=localhost",
    "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
    "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
    "-keyout", os.path.join(CERT_DIR, "server.key"),
    "-out", os.path.join(CERT_DIR, "server.crt"),
], capture_output=True, text=True)
if result.returncode != 0:
    sys.exit(result.stderr)
print("Created certs/server.crt and certs/server.key")
