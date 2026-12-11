"""Startup script for the self-hosted PostgreSQL VM on GCP (no embedded secrets).

Settings come from instance metadata. The VM publishes the read-only login to Secret
Manager and runs an agent that executes scripts from the staging bucket, requested
through the sebs-command metadata key; it replaces AWS SSM Run Command.
"""

# Standard library only: runs with the system Python before the virtual environment exists.
HELPER = r"""
import base64
import json
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request

METADATA = "http://metadata.google.internal/computeMetadata/v1/"


def metadata(path, params=None, timeout=10):
    url = METADATA + path + ("?" + urllib.parse.urlencode(params) if params else "")
    request = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode(), response.headers.get("ETag")


def attribute(name):
    return metadata("instance/attributes/" + name)[0]


def token():
    return json.loads(metadata("instance/service-accounts/default/token")[0])["access_token"]


def request(method, url, data=None, headers=None, timeout=60):
    headers = {"Authorization": "Bearer " + token(), **(headers or {})}
    return urllib.request.urlopen(
        urllib.request.Request(url, data=data, method=method, headers=headers), timeout=timeout)


def object_url(bucket, name):
    return "https://storage.googleapis.com/storage/v1/b/%s/o/%s" % (
        bucket, urllib.parse.quote(name, safe=""))


def download(bucket, name, path):
    with request("GET", object_url(bucket, name) + "?alt=media", timeout=600) as response, \
            open(path, "wb") as output:
        shutil.copyfileobj(response, output)


def upload(bucket, name, data):
    url = "https://storage.googleapis.com/upload/storage/v1/b/%s/o?uploadType=media&name=%s" % (
        bucket, urllib.parse.quote(name, safe=""))
    request("POST", url, data, {"Content-Type": "application/octet-stream"}).close()


def add_secret_version(secret, value):
    body = json.dumps({"payload": {"data": base64.b64encode(value.encode()).decode()}}).encode()
    request("POST", "https://secretmanager.googleapis.com/v1/%s:addVersion" % secret, body,
            {"Content-Type": "application/json"}).close()


if __name__ == "__main__" and sys.argv[1:2] == ["status"]:
    upload(attribute("sebs-bucket"), "status/bootstrap.json",
           json.dumps({"state": sys.argv[2]}).encode())
if __name__ == "__main__" and sys.argv[1:2] == ["upload"]:
    with open(sys.argv[3], "rb") as source:
        upload(attribute("sebs-bucket"), sys.argv[2], source.read())
"""

AGENT = r"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.error

sys.path.insert(0, "/opt/sebs-postgres")
import gcs

FOLDER = Path("/opt/sebs-postgres/commands")
DONE = FOLDER / "done"


def run(command, bucket):
    script = FOLDER / (command["id"] + ".sh")
    gcs.download(bucket, command["object"], script)
    if hashlib.sha256(script.read_bytes()).hexdigest() != command["sha256"]:
        return {"status": "Failed", "stdout": "", "stderr": "script hash differs"}
    try:
        process = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                                 timeout=command.get("timeout", 3600))
    except subprocess.TimeoutExpired:
        return {"status": "TimedOut", "stdout": "", "stderr": ""}
    return {"status": "Success" if process.returncode == 0 else "Failed",
            "stdout": process.stdout[-65536:], "stderr": process.stderr[-65536:]}


def main():
    FOLDER.mkdir(exist_ok=True)
    etag = "0"
    while True:
        try:
            value, etag = gcs.metadata(
                "instance/attributes/sebs-command",
                {"wait_for_change": "true", "last_etag": etag, "timeout_sec": "300"}, timeout=320)
        except urllib.error.HTTPError:
            # no command requested yet
            time.sleep(5)
            continue
        except OSError:
            time.sleep(5)
            continue
        command = json.loads(value)
        done = set(DONE.read_text().split()) if DONE.exists() else set()
        if command["id"] in done:
            continue
        # at most once, like SSM: a command is never repeated after a restart
        with DONE.open("a") as output:
            output.write(command["id"] + "\n")
        bucket = gcs.attribute("sebs-bucket")
        result = run(command, bucket)
        gcs.upload(bucket, "commands/" + command["id"] + ".result.json",
                   json.dumps(result).encode())


main()
"""

SETUP = r"""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

import psycopg
from psycopg import sql

sys.path.insert(0, "/opt/sebs-postgres")
import gcs

folder = Path("/opt/sebs-postgres")
image = gcs.attribute("sebs-image")
cpus = gcs.attribute("sebs-cpus")
memory_mb = int(gcs.attribute("sebs-memory-mb"))
private_ip = gcs.metadata("instance/network-interfaces/0/ip")[0]
certs = folder / "certs"
certs.mkdir(exist_ok=True)
subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "30",
    "-keyout", str(certs / "server.key"), "-out", str(certs / "server.crt"),
    "-subj", "/CN=sebs-postgresql", "-addext", "subjectAltName=IP:" + private_ip],
    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
# postgres:16-bookworm runs as UID/GID 999.
for name in ["server.key", "server.crt"]:
    os.chown(certs / name, 999, 999)
    os.chmod(certs / name, 0o600 if name.endswith("key") else 0o644)
os.chown(certs, 999, 999)
os.chmod(certs, 0o755)
(certs / "pg_hba.conf").write_text("local all all trust\nhostssl all all 0.0.0.0/0 scram-sha-256\n")
os.chmod(certs / "pg_hba.conf", 0o644)
admin_password, reader_password = secrets.token_urlsafe(40), secrets.token_urlsafe(40)
(folder / "postgres.env").write_text(
    "POSTGRES_DB=sebs\nPOSTGRES_USER=postgres\nPOSTGRES_PASSWORD=" + admin_password + "\n")
os.chmod(folder / "postgres.env", 0o600)
subprocess.run(["docker", "run", "-d", "--name", "sebs-postgresql", "--restart", "unless-stopped",
    "--cpus", cpus, "--memory", str(memory_mb) + "m", "--shm-size", "256m",
    "--env-file", str(folder / "postgres.env"), "-p", private_ip + ":5432:5432",
    "-v", "sebs-postgresql-data:/var/lib/postgresql/data", "-v", str(certs) + ":/certs:ro",
    image, "-c", "ssl=on", "-c", "ssl_cert_file=/certs/server.crt",
    "-c", "ssl_key_file=/certs/server.key", "-c", "hba_file=/certs/pg_hba.conf",
    "-c", "shared_buffers=" + str(min(1024, memory_mb // 4)) + "MB", "-c", "work_mem=32MB",
    "-c", "max_connections=32", "-c", "max_parallel_workers_per_gather=1",
    "-c", "password_encryption=scram-sha-256"], check=True)
settings = dict(host=private_ip, port=5432, dbname="sebs", user="postgres", password=admin_password,
                sslmode="verify-full", sslrootcert=str(certs / "server.crt"), connect_timeout=5)
for attempt in range(60):
    try:
        con = psycopg.connect(**settings, autocommit=True)
        break
    except psycopg.OperationalError:
        if attempt == 59:
            raise RuntimeError("PostgreSQL did not become ready") from None
        time.sleep(2)
with con:
    # The benchmark function never gets the superuser login.
    con.execute(sql.SQL("CREATE ROLE sebs_reader LOGIN PASSWORD {}").format(
        sql.Literal(reader_password)))
    con.execute("ALTER ROLE sebs_reader SET default_transaction_read_only=on")
    con.execute("ALTER ROLE sebs_reader SET statement_timeout=240000")
(folder / "admin.json").write_text(json.dumps(settings))
os.chmod(folder / "admin.json", 0o600)
reader = {key: settings[key] for key in ("host", "port", "dbname")}
reader.update(user="sebs_reader", password=reader_password,
              ca_pem=(certs / "server.crt").read_text())
gcs.add_secret_version(gcs.attribute("sebs-secret"), json.dumps(reader))
container = json.loads(subprocess.check_output(["docker", "inspect", "sebs-postgresql"]))[0]
(folder / "bootstrap.complete").write_text(json.dumps({"image": container["Image"],
    "configured_image": image, "private_ip": private_ip, "sql_queries_submitted": 0}))
print("POSTGRES_READY; dataset not loaded; no benchmark query executed")
"""

UNIT = """[Unit]
Description=SeBS PostgreSQL command agent
After=network-online.target docker.service

[Service]
ExecStart=/usr/bin/python3 /opt/sebs-postgres/agent.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def startup_script():
    """Generate the GCP VM bootstrap and command agent for the PostgreSQL backend."""
    return f"""#!/bin/bash
set -euo pipefail
export HOME=/root
umask 077
mkdir -p /opt/sebs-postgres
exec >>/opt/sebs-postgres/bootstrap.log 2>&1
# the startup script runs on every boot; Docker and the agent restart by themselves
if test -f /opt/sebs-postgres/bootstrap.complete; then exit 0; fi
cat > /opt/sebs-postgres/gcs.py <<'SEBS_HELPER'
{HELPER}
SEBS_HELPER
bootstrap_failed() {{
  touch /opt/sebs-postgres/bootstrap.failed
  python3 /opt/sebs-postgres/gcs.py status failed || true
}}
trap bootstrap_failed ERR
apt-get update
apt-get install -y docker.io python3-venv openssl curl
systemctl enable --now docker
python3 -m venv /opt/sebs-postgres/venv
/opt/sebs-postgres/venv/bin/pip install 'psycopg[binary]==3.3.9' duckdb==2.0.0
/opt/sebs-postgres/venv/bin/python - <<'SEBS_SETUP'
{SETUP}
SEBS_SETUP
cat > /opt/sebs-postgres/agent.py <<'SEBS_AGENT'
{AGENT}
SEBS_AGENT
cat > /etc/systemd/system/sebs-agent.service <<'SEBS_UNIT'
{UNIT}
SEBS_UNIT
systemctl daemon-reload
systemctl enable --now sebs-agent
python3 /opt/sebs-postgres/gcs.py status ready
"""
