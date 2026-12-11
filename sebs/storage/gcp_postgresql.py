# Copyright 2020-2026 ETH Zurich and the SeBS authors. All rights reserved.
"""GCP resources for the PostgreSQL storage backend, independent of any workload.

One Compute Engine VM runs PostgreSQL in Docker with a private address. Gen2 functions
reach it through Direct VPC egress; a firewall rule admits only their network tag.
The read-only login is in Secret Manager, readable only by the function service account.
"""
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import time
from urllib.parse import quote as url_quote
import uuid

import google.auth
from google.auth.transport.requests import AuthorizedSession

from sebs.storage.gcp_postgresql_bootstrap import startup_script

COMPUTE = "https://compute.googleapis.com/compute/v1"
IAM = "https://iam.googleapis.com/v1"
SECRETS = "https://secretmanager.googleapis.com/v1"
FUNCTIONS = "https://cloudfunctions.googleapis.com/v2"
STORAGE = "https://storage.googleapis.com/storage/v1"
UPLOAD = "https://storage.googleapis.com/upload/storage/v1"
IMAGE = "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64"
DISK_GB = 64
LABELS = {"sebs-experiment": "sql-postgresql"}


def write_json(path, value):
    """Write a JSON checkpoint, creating the local parent directory if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def quote(name):
    """Escape one complete object name for use as a URL path component."""
    return url_quote(name, safe="")


class GCPPostgreSQL:
    """Manage private PostgreSQL compute, staged datasets and scoped service identities on GCP."""

    def __init__(self, config, session=None):
        """Initialize local state and provider handles without provisioning resources."""
        self.config = config
        self.folder = Path(config.state_dir)
        if session is None:
            credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            session = AuthorizedSession(credentials)
        self.session = session

    # Names derive from the storage ID, so a state directory owns exactly one set.
    @property
    def names(self):
        """Derive deterministic names for resources owned by this storage deployment."""
        sid = self.config.storage_id
        project = self.config.project
        return {
            "vm": "sebs-pg-" + sid,
            "db_tag": "sebs-pg-db-" + sid,
            "client_tag": "sebs-pg-client-" + sid,
            "firewall": "sebs-pg-" + sid + "-postgres",
            "secret": "sebs-pg-" + sid,
            "bucket": "sebs-pg-staging-" + sid,
            "db_account": f"sebs-pg-db-{sid[:8]}@{project}.iam.gserviceaccount.com",
            "fn_account": f"sebs-pg-fn-{sid[:8]}@{project}.iam.gserviceaccount.com",
        }

    @property
    def zone_url(self):
        """Return the Compute API prefix for the configured project and zone."""
        return f"{COMPUTE}/projects/{self.config.project}/zones/{self.config.zone}"

    @property
    def secret_name(self):
        """Return the Secret Manager resource name for the read-only database login."""
        return f"projects/{self.config.project}/secrets/{self.names['secret']}"

    def request(self, method, url, allowed=(), **kwargs):
        """Send an authenticated provider request and enforce its allowed response statuses."""
        response = self.session.request(method, url, timeout=60, **kwargs)
        if response.status_code in allowed:
            return None
        if not response.ok:
            raise RuntimeError(
                f"GCP request failed ({response.status_code}) {method} "
                f"{url.split('?')[0]}: {response.text[:400]}"
            )
        return response.json() if response.content else {}

    def wait(self, operation, timeout=600):
        """Wait for a Compute Engine operation."""
        if operation is None:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            operation = self.request("GET", operation["selfLink"])
            if operation["status"] == "DONE":
                if "error" in operation:
                    raise RuntimeError(
                        "GCP operation failed: " + json.dumps(operation["error"])[:400]
                    )
                return
            time.sleep(2)
        raise TimeoutError("GCP operation still running: " + operation["selfLink"])

    def retry_iam(self, action, attempts=30):
        # new service accounts take a while to become usable in IAM policies
        """Retry transient IAM propagation failures within the bounded control-plane policy."""
        for attempt in range(attempts):
            try:
                return action()
            except RuntimeError as error:
                if attempt == attempts - 1 or "does not exist" not in str(error):
                    raise
                time.sleep(5)

    def instance(self):
        """Look up the deterministically named database VM without creating it."""
        return self.request("GET", f"{self.zone_url}/instances/{self.names['vm']}", allowed=(404,))

    def object_exists(self, name):
        """Check whether a named staging object exists."""
        url = f"{STORAGE}/b/{self.names['bucket']}/o/{quote(name)}"
        return self.request("GET", url, allowed=(404,)) is not None

    def download(self, name):
        """Read one object from the owned staging bucket."""
        url = f"{STORAGE}/b/{self.names['bucket']}/o/{quote(name)}?alt=media"
        response = self.session.request("GET", url, timeout=600)
        if not response.ok:
            raise RuntimeError(f"Download of {name} failed ({response.status_code})")
        return response.content

    def upload(self, name, data):
        """Upload one object to the owned staging bucket."""
        url = f"{UPLOAD}/b/{self.names['bucket']}/o?uploadType=media&name={quote(name)}"
        response = self.session.request(
            "POST",
            url,
            data=data,
            timeout=600,
            headers={"Content-Type": "application/octet-stream"},
        )
        if not response.ok:
            raise RuntimeError(
                f"Upload of {name} failed ({response.status_code}): {response.text[:300]}"
            )

    def add_binding(self, get_url, set_url, role, member, version=1):
        """Add a scoped IAM member while preserving the current policy and concurrency token."""

        def update():
            """Merge the requested IAM member into the latest provider policy."""
            policy = self.request("GET", get_url) or {}
            bindings = policy.setdefault("bindings", [])
            for binding in bindings:
                if binding["role"] == role:
                    if member not in binding["members"]:
                        binding["members"].append(member)
                    break
            else:
                bindings.append({"role": role, "members": [member]})
            if version == 1:
                self.request("POST", set_url, json={"policy": policy})
            else:
                self.request("PUT", set_url, json=policy)

        self.retry_iam(update)

    def check_machine(self):
        """Verify that the selected machine has the required CPU and host memory headroom."""
        machine = self.request("GET", f"{self.zone_url}/machineTypes/{self.config.machine_type}")
        if (
            machine["memoryMb"] < self.config.memory_mb + 1024
            or machine["guestCpus"] < self.config.cpus
        ):
            raise ValueError(
                "Choose a machine type with more memory than the container plus 1 GiB, "
                "and at least its CPUs (e.g. e2-standard-2 with cpus=2, memory_mb=6144)"
            )

    def provision(self):
        """Create resources idempotently; a saved request ID makes VM creation safe to retry."""
        names, project = self.names, self.config.project
        plan_path = self.folder / "gcp.json"
        if plan_path.exists():
            plan = json.loads(plan_path.read_text())
        else:
            plan = {"names": names, "request_id": str(uuid.uuid4())}
            write_json(plan_path, plan)
        if self.instance() is not None:
            return
        self.check_machine()
        print(
            "Creating one VM, 64 GB disk, firewall rule, bucket, secret and service accounts; "
            "GCP usage charges apply.",
            flush=True,
        )
        for key, description in (
            ("db_account", "SeBS PostgreSQL VM"),
            ("fn_account", "SeBS SQL functions"),
        ):
            self.request(
                "POST",
                f"{IAM}/projects/{project}/serviceAccounts",
                allowed=(409,),
                json={
                    "accountId": names[key].split("@")[0],
                    "serviceAccount": {"displayName": description},
                },
            )
        self.request(
            "POST",
            f"{STORAGE}/b?project={project}",
            allowed=(409,),
            json={
                "name": names["bucket"],
                "location": self.config.region,
                "labels": LABELS,
                "iamConfiguration": {
                    "uniformBucketLevelAccess": {"enabled": True},
                    "publicAccessPrevention": "enforced",
                },
            },
        )
        bucket_iam = f"{STORAGE}/b/{names['bucket']}/iam"
        self.add_binding(
            bucket_iam,
            bucket_iam,
            "roles/storage.objectAdmin",
            "serviceAccount:" + names["db_account"],
            version=3,
        )
        self.request(
            "POST",
            f"{SECRETS}/projects/{project}/secrets?secretId={names['secret']}",
            allowed=(409,),
            json={"replication": {"automatic": {}}, "labels": LABELS},
        )
        self.add_binding(
            f"{SECRETS}/{self.secret_name}:getIamPolicy",
            f"{SECRETS}/{self.secret_name}:setIamPolicy",
            "roles/secretmanager.secretVersionAdder",
            "serviceAccount:" + names["db_account"],
        )
        self.add_binding(
            f"{SECRETS}/{self.secret_name}:getIamPolicy",
            f"{SECRETS}/{self.secret_name}:setIamPolicy",
            "roles/secretmanager.secretAccessor",
            "serviceAccount:" + names["fn_account"],
        )
        self.wait(
            self.request(
                "POST",
                f"{COMPUTE}/projects/{project}/global/firewalls",
                allowed=(409,),
                json={
                    "name": names["firewall"],
                    "network": f"projects/{project}/global/networks/{self.config.network}",
                    "direction": "INGRESS",
                    "description": "PostgreSQL from SeBS SQL functions only",
                    "allowed": [{"IPProtocol": "tcp", "ports": ["5432"]}],
                    "sourceTags": [names["client_tag"]],
                    "targetTags": [names["db_tag"]],
                },
            )
        )
        metadata = {
            "startup-script": startup_script(),
            "sebs-bucket": names["bucket"],
            "sebs-secret": self.secret_name,
            "sebs-image": self.config.image,
            "sebs-cpus": str(self.config.cpus),
            "sebs-memory-mb": str(self.config.memory_mb),
            "block-project-ssh-keys": "TRUE",
        }
        body = {
            "name": names["vm"],
            "machineType": f"zones/{self.config.zone}/machineTypes/{self.config.machine_type}",
            "labels": {**LABELS, "sebs-storage": self.config.storage_id},
            "tags": {"items": [names["db_tag"]]},
            "disks": [
                {
                    "boot": True,
                    "autoDelete": True,
                    "initializeParams": {
                        "sourceImage": IMAGE,
                        "diskSizeGb": str(DISK_GB),
                        "diskType": f"zones/{self.config.zone}/diskTypes/pd-balanced",
                    },
                }
            ],
            # The external address permits outbound traffic only.
            # The firewall admits no inbound PostgreSQL connections.
            "networkInterfaces": [
                {
                    "subnetwork": (
                        f"regions/{self.config.region}/subnetworks/{self.config.subnetwork}"
                    ),
                    "accessConfigs": [{"type": "ONE_TO_ONE_NAT", "name": "External NAT"}],
                }
            ],
            "serviceAccounts": [
                {
                    "email": names["db_account"],
                    "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
                }
            ],
            "metadata": {"items": [{"key": k, "value": v} for k, v in metadata.items()]},
        }

        def insert():
            """Submit the recorded compute insert request with its stable idempotency identifier."""
            return self.request(
                "POST", f"{self.zone_url}/instances?requestId={plan['request_id']}", json=body
            )

        self.wait(self.retry_iam(insert))
        if self.instance() is None:
            # A repeated request ID returns the earlier, finished request without creating a VM.
            plan["request_id"] = str(uuid.uuid4())
            write_json(plan_path, plan)
            self.wait(self.retry_iam(insert))

    def command(self, operation, script, timeout=3600):
        """Checkpoint before sending: an ambiguous send must never be auto-resubmitted."""
        path = self.folder / "commands" / (operation + ".json")
        if path.exists():
            state = json.loads(path.read_text())
            if not state.get("sent"):
                raise RuntimeError(
                    "Command submission outcome unknown; inspect the storage commands before"
                    " retrying: " + str(path)
                )
        else:
            raw = script.encode()
            state = {
                "id": operation,
                "object": "commands/" + operation + ".sh",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "timeout": timeout,
                "sent": False,
            }
            write_json(path, state)
            self.upload(state["object"], raw)
            instance = self.instance()
            items = [
                item
                for item in instance["metadata"].get("items", [])
                if item["key"] != "sebs-command"
            ]
            items.append(
                {
                    "key": "sebs-command",
                    "value": json.dumps(
                        {key: state[key] for key in ("id", "object", "sha256", "timeout")}
                    ),
                }
            )
            self.wait(
                self.request(
                    "POST",
                    f"{self.zone_url}/instances/{self.names['vm']}/setMetadata",
                    json={"fingerprint": instance["metadata"]["fingerprint"], "items": items},
                )
            )
            state["sent"] = True
            write_json(path, state)
        result_name = "commands/" + operation + ".result.json"
        deadline = time.monotonic() + timeout + 60
        while time.monotonic() < deadline:
            if self.object_exists(result_name):
                result = json.loads(self.download(result_name))
                write_json(path.with_suffix(".result.json"), result)
                if result["status"] == "Success":
                    return result["stdout"]
                raise RuntimeError(
                    "SQL storage command "
                    + result["status"]
                    + "; inspect "
                    + str(path.with_suffix(".result.json"))
                )
            time.sleep(3)
        raise TimeoutError(
            "Command is still running. Keep the same configuration/state; its ID is in " + str(path)
        )

    def start(self):
        """Create or resume the owned PostgreSQL service and wait for bootstrap readiness."""
        self.provision()
        deadline = time.monotonic() + self.config.startup_timeout
        last = None
        while time.monotonic() < deadline:
            instance = self.instance()
            state = instance["status"] if instance else "CREATING"
            if state != last:
                print("PostgreSQL VM:", state, flush=True)
                last = state
            if state in ("TERMINATED", "STOPPED"):
                self.wait(
                    self.request("POST", f"{self.zone_url}/instances/{self.names['vm']}/start")
                )
            elif state == "RUNNING" and self.object_exists("status/bootstrap.json"):
                status = json.loads(self.download("status/bootstrap.json"))
                if status["state"] == "failed":
                    raise RuntimeError(
                        "PostgreSQL bootstrap failed; see /opt/sebs-postgres/bootstrap.log "
                        "in the VM's serial console output"
                    )
                self.config.instance_id = self.names["vm"]
                self.config.host = instance["networkInterfaces"][0]["networkIP"]
                # waits on the VM; readiness is not an analytical query
                script = """set -eu
for attempt in $(seq 1 180); do
  if docker exec sebs-postgresql pg_isready -U postgres -d sebs >/dev/null 2>&1; then
    echo POSTGRES_READY
    exit 0
  fi
  sleep 5
done
exit 1
"""
                self.command("readiness-" + uuid.uuid4().hex, script, timeout=960)
                return
            time.sleep(5)
        raise TimeoutError(
            "SQL storage provisioning continues; rerun start with the same state/configuration"
        )

    def status(self):
        """Inspect provider lifecycle and readiness without executing benchmark queries."""
        if not (self.folder / "gcp.json").exists():
            return {"provider": "gcp", "state": "not-created"}
        instance = self.instance()
        if instance is None:
            return {"provider": "gcp", "state": "not-created"}
        return {
            "provider": "gcp",
            "state": instance["status"],
            "instance_id": self.names["vm"],
            "zone": self.config.zone,
            "host": instance["networkInterfaces"][0]["networkIP"],
        }

    def envs(self, external=True):
        """Return public runtime settings containing connection or secret-identity references."""
        if not self.config.instance_id:
            raise RuntimeError("PostgreSQL storage is not ready; run sebs storage start sql")
        return {
            "SEBS_SQL_CONFIG": json.dumps(
                {"type": "postgresql", "gcp_secret": self.secret_name + "/versions/latest"}
            )
        }

    def function_options(self):
        """Service account and Direct VPC egress settings for gen2 functions."""
        project = self.config.project
        return {
            "service_account": self.names["fn_account"],
            "network": f"projects/{project}/global/networks/{self.config.network}",
            "subnetwork": (
                f"projects/{project}/regions/{self.config.region}/subnetworks/"
                f"{self.config.subnetwork}"
            ),
            "tags": [self.names["client_tag"]],
            "region": self.config.region,
        }

    def prepare_dataset(self, dataset, replace=False):
        """The benchmark supplies files; this backend handles Cloud Storage and VM transport."""
        import sebs.storage.postgresql_loader as loader

        if not self.config.instance_id:
            raise RuntimeError("Start PostgreSQL storage before invoking a benchmark")
        cached_report = self.folder / "datasets" / (dataset["namespace"] + ".json")
        if cached_report.exists() and not replace:
            previous = json.loads(cached_report.read_text())
            if previous.get("fingerprint") == dataset["fingerprint"]:
                return previous
        bucket = self.names["bucket"]
        remote = copy.deepcopy(dataset)
        remote["bucket"] = bucket
        for table, value in remote["tables"].items():
            for item in value["files"]:
                source = item.pop("path")
                key = f"datasets/{dataset['fingerprint']}/{table}/{item['sha256']}.parquet"
                self.upload(key, Path(source).read_bytes())
                item["key"] = key
        # A single self-contained generic loader; no evaluation or benchmark module is shipped.
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name, value in [
                ("loader.py", Path(loader.__file__).read_bytes()),
                ("dataset.json", json.dumps(remote).encode()),
            ]:
                entry = tarfile.TarInfo(name)
                entry.size = len(value)
                archive.addfile(entry, io.BytesIO(value))
        raw = stream.getvalue()
        digest = hashlib.sha256(raw).hexdigest()
        key = "loaders/" + digest + ".tar.gz"
        self.upload(key, raw)
        report_key = "reports/" + dataset["namespace"] + "/" + dataset["fingerprint"] + ".json"
        operation = (
            "load-" + dataset["namespace"].replace("_", "-") + "-" + dataset["fingerprint"][:16]
        )
        if replace:
            operation += "-" + uuid.uuid4().hex
        script = f"""set -eu
export HOME=/root
test -f /opt/sebs-postgres/bootstrap.complete
/opt/sebs-postgres/venv/bin/python - <<'REMOTE'
import hashlib
from pathlib import Path
import subprocess
import sys
import tarfile
sys.path.insert(0, '/opt/sebs-postgres')
import gcs
root = Path('/opt/sebs-postgres/datasets') / {dataset['namespace']!r}
root.mkdir(parents=True, exist_ok=True)
p = root / 'loader.tar.gz'
gcs.download({bucket!r}, {key!r}, str(p))
if hashlib.sha256(p.read_bytes()).hexdigest() != {digest!r}:
    raise RuntimeError('Loader bundle hash differs')
with tarfile.open(p) as bundle:
    if any(
        not m.isfile() or m.name not in ('loader.py', 'dataset.json') for m in bundle.getmembers()
    ):
        raise RuntimeError('Unexpected loader bundle member')
    bundle.extractall(root, filter='data')
report = root / 'report.json'
subprocess.run(['/opt/sebs-postgres/venv/bin/python', str(root / 'loader.py'),
                '--dataset', str(root / 'dataset.json'),
    '--gcs', '--report', str(report)] + {(['--replace'] if replace else [])!r}, check=True)
gcs.upload({bucket!r}, {report_key!r}, report.read_bytes())
REMOTE
"""
        self.command(operation, script)
        cached_report.parent.mkdir(parents=True, exist_ok=True)
        cached_report.write_bytes(self.download(report_key))
        return json.loads(cached_report.read_text())

    def stop(self):
        """Stop database compute while retaining the owned data and deployment state."""
        if self.instance() is not None:
            self.wait(self.request("POST", f"{self.zone_url}/instances/{self.names['vm']}/stop"))
        return {
            "state": "stopped",
            "note": (
                "The disk, bucket and secret remain billable; storage remove --delete-data deletes"
                " them"
            ),
        }

    def remove(self, delete_data=False, dry_run=False):
        """Remove owned resources, requiring explicit permission to delete the database data."""
        if not delete_data and not dry_run:
            raise ValueError(
                "Removing GCP PostgreSQL destroys its database. Pass --delete-data explicitly."
            )
        names, project = self.names, self.config.project
        if dry_run:
            return {
                "action": "delete VM, disk, firewall rule, bucket, secret and service accounts",
                **{
                    key: names[key]
                    for key in ("vm", "firewall", "bucket", "secret", "db_account", "fn_account")
                },
            }
        functions = (
            self.request("GET", f"{FUNCTIONS}/projects/{project}/locations/-/functions") or {}
        )
        owned = [
            f["name"].split("/")[-1]
            for f in functions.get("functions", [])
            if f.get("serviceConfig", {}).get("serviceAccountEmail") == names["fn_account"]
        ]
        if owned:
            raise RuntimeError("Remove SQL functions through SeBS first: " + ", ".join(owned))
        self.wait(
            self.request("DELETE", f"{self.zone_url}/instances/{names['vm']}", allowed=(404,))
        )
        self.wait(
            self.request(
                "DELETE",
                f"{COMPUTE}/projects/{project}/global/firewalls/{names['firewall']}",
                allowed=(404,),
            )
        )
        self.request("DELETE", f"{SECRETS}/{self.secret_name}", allowed=(404,))
        while True:
            listing = self.request("GET", f"{STORAGE}/b/{names['bucket']}/o", allowed=(404,))
            if not listing or not listing.get("items"):
                break
            for item in listing["items"]:
                self.request(
                    "DELETE",
                    f"{STORAGE}/b/{names['bucket']}/o/{quote(item['name'])}",
                    allowed=(404,),
                )
        self.request("DELETE", f"{STORAGE}/b/{names['bucket']}", allowed=(404,))
        for key in ("db_account", "fn_account"):
            self.request(
                "DELETE", f"{IAM}/projects/{project}/serviceAccounts/{names[key]}", allowed=(404,)
            )
        # Local state describes the removed resources: the creation request and loaded datasets.
        (self.folder / "gcp.json").unlink(missing_ok=True)
        for name in ("datasets", "commands"):
            shutil.rmtree(self.folder / name, ignore_errors=True)
        self.config.instance_id = ""
        return {"state": "removed", "data_retained": False}
