# Databricks notebook source
# MAGIC %md
# MAGIC # Aura Private Link without private DNS zones: `/etc/hosts` init script
# MAGIC
# MAGIC Builds a cluster-scoped init script that pins the Aura hostnames to the private endpoint
# MAGIC IP in `/etc/hosts` on every node, driver and workers. Use it in place of the private DNS
# MAGIC zones. It replaces Steps 5 and 6 and the routing-host records in
# MAGIC `docs/setup-private-link-manual.md`. Run it on a classic cluster in the VNet-injected
# MAGIC workspace.
# MAGIC
# MAGIC **Prerequisites**
# MAGIC - The private endpoint exists and is approved in the Aura console. You know its IP.
# MAGIC - The Databricks secret scope `neo4j` holds the keys `uri`, `username`, and `password`.
# MAGIC   An optional `database` key overrides the default database `neo4j`.
# MAGIC - Dedicated access mode can run an init script from workspace files. Standard access mode
# MAGIC   cannot: it needs a `/Volumes/...` path that an admin has added to the init script
# MAGIC   allowlist.
# MAGIC
# MAGIC **What it does**
# MAGIC 1. Pins the instance host to the endpoint IP inside this notebook's Python process only,
# MAGIC    connects over Bolt+TLS, and reads the routing table to find every routing host.
# MAGIC 2. Writes `aura-hosts.sh` with the instance host and the routing hosts.
# MAGIC 3. Checks whether this cluster already resolves every host to the endpoint IP, on the
# MAGIC    driver and on the workers.
# MAGIC
# MAGIC **First run:** the last cell reports `NOT ACTIVE YET`. Attach the script to the cluster,
# MAGIC restart it, and run this notebook again. The last cell then reports `OK`, and notebooks
# MAGIC `01` to `04` run with `use_resolver` set to `false`.
# MAGIC
# MAGIC **Widgets**
# MAGIC - `pe_ip`: Required. The private endpoint IP, from `private_link.py status` or the
# MAGIC   endpoint NIC in the Azure portal.
# MAGIC - `init_script_path`: Where to write the script. A `/Volumes/...` path works on both
# MAGIC   access modes. A `/Workspace/...` path works on dedicated access mode only. Blank means
# MAGIC   `/Workspace/Users/<you>/neo4j-privatelink-pl/aura-hosts.sh`, so standard access mode
# MAGIC   must set a volume path.
# MAGIC - `extra_hosts`: Optional. Comma-separated host names to add to the routing hosts found.

# COMMAND ----------

# MAGIC %pip install --quiet "neo4j==5.*" "databricks-sdk>=0.30"
# MAGIC dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %md ## 1. Load credentials and widgets

# COMMAND ----------

import ipaddress
import re
from urllib.parse import urlparse

dbutils.widgets.text("pe_ip", "")
dbutils.widgets.text("init_script_path", "")
dbutils.widgets.text("extra_hosts", "")

SECRET_SCOPE = "neo4j"
REQUIRED_SECRETS = ("uri", "username", "password")
HOST_NAME_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")

try:
    SECRET_KEYS = {s.key for s in dbutils.secrets.list(SECRET_SCOPE)}
except Exception as exc:
    raise RuntimeError(
        f"ERROR: secret scope '{SECRET_SCOPE}' does not exist or is not readable. "
        "Create it and add the keys uri, username and password (optional: database)."
    ) from exc

missing = [k for k in REQUIRED_SECRETS if k not in SECRET_KEYS]
if missing:
    raise RuntimeError(
        f"ERROR: missing secret(s) in scope '{SECRET_SCOPE}': {', '.join(missing)}. "
        "Add them with `databricks secrets put-secret`."
    )

NEO4J_URI = dbutils.secrets.get(scope=SECRET_SCOPE, key="uri")
NEO4J_USER = dbutils.secrets.get(scope=SECRET_SCOPE, key="username")
NEO4J_PASSWORD = dbutils.secrets.get(scope=SECRET_SCOPE, key="password")
NEO4J_DATABASE = (
    dbutils.secrets.get(scope=SECRET_SCOPE, key="database")
    if "database" in SECRET_KEYS
    else "neo4j"
)

parsed = urlparse(NEO4J_URI)
if not parsed.hostname:
    raise ValueError("ERROR: the secret 'uri' has no host. Expected neo4j+s://<host>.")
INSTANCE_HOST = parsed.hostname.lower()
PORT = parsed.port or 7687

PE_IP = dbutils.widgets.get("pe_ip").strip()
if not PE_IP:
    raise ValueError("ERROR: set the pe_ip widget to the private endpoint IP.")
try:
    pe_ip_parsed = ipaddress.ip_address(PE_IP)
except ValueError as exc:
    raise ValueError(f"ERROR: pe_ip '{PE_IP}' is not an IP address.") from exc
if not pe_ip_parsed.is_private:
    raise ValueError(f"ERROR: pe_ip {PE_IP} is not a private address.")

EXTRA_HOSTS = [
    h.strip().lower() for h in dbutils.widgets.get("extra_hosts").split(",") if h.strip()
]
bad_hosts = [h for h in [INSTANCE_HOST, *EXTRA_HOSTS] if not HOST_NAME_PATTERN.match(h)]
if bad_hosts:
    raise ValueError(f"ERROR: not valid host names: {', '.join(bad_hosts)}")

print(f"Instance host : {INSTANCE_HOST}:{PORT}")
print(f"Database      : {NEO4J_DATABASE}")
print(f"Endpoint IP   : {PE_IP}")
print(f"Extra hosts   : {', '.join(EXTRA_HOSTS) or '(none)'}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Find the routing hosts through the endpoint IP
# MAGIC
# MAGIC Without a DNS record, the instance host resolves to the public address or not at all. This
# MAGIC cell pins it to the endpoint IP inside this Python process only, by wrapping
# MAGIC `socket.getaddrinfo`. The driver still sends the real host name for TLS, so the
# MAGIC certificate check passes. A driver `resolver` that returns the IP would not work, because
# MAGIC the driver then sends the IP for TLS.

# COMMAND ----------

import socket
from collections.abc import Iterator
from contextlib import contextmanager

from neo4j import GraphDatabase
from neo4j.exceptions import ServiceUnavailable


@contextmanager
def pinned_hosts(names: set[str], ip: str) -> Iterator[None]:
    """Resolve the given host names to ip in this process until the block exits."""
    original = socket.getaddrinfo

    def patched(host, *args, **kwargs):
        if isinstance(host, str) and host.lower() in names:
            host = ip
        return original(host, *args, **kwargs)

    socket.getaddrinfo = patched
    try:
        yield
    finally:
        socket.getaddrinfo = original


try:
    with socket.create_connection((PE_IP, PORT), timeout=10):
        print(f"TCP connect to {PE_IP}:{PORT} succeeded.")
except OSError as exc:
    raise RuntimeError(
        f"ERROR: cannot reach {PE_IP}:{PORT}. Check that the endpoint is approved in the Aura "
        "console, that pe_ip is the endpoint NIC IP, and that no NSG rule blocks port 7687."
    ) from exc

try:
    with pinned_hosts({INSTANCE_HOST}, PE_IP):
        with (
            GraphDatabase.driver(
                f"bolt+s://{INSTANCE_HOST}:{PORT}",
                auth=(NEO4J_USER, NEO4J_PASSWORD),
                connection_timeout=10,
            ) as direct,
            direct.session(database=NEO4J_DATABASE) as session,
        ):
            routing = session.run(
                "CALL dbms.routing.getRoutingTable({}, $db) YIELD servers",
                db=NEO4J_DATABASE,
            ).single()
except ServiceUnavailable as exc:
    raise RuntimeError(
        f"ERROR: Bolt+TLS through {PE_IP} failed. Check that the secret 'uri' uses the Aura "
        "Private URI host and that the endpoint connects to this Aura instance."
    ) from exc

routing_hosts = {
    addr.rsplit(":", 1)[0].lower() for server in routing["servers"] for addr in server["addresses"]
}
bad_routing = [h for h in routing_hosts if not HOST_NAME_PATTERN.match(h)]
if bad_routing:
    raise ValueError(f"ERROR: unexpected routing host names: {', '.join(bad_routing)}")

ALL_HOSTS = sorted({INSTANCE_HOST, *routing_hosts, *EXTRA_HOSTS})
print("Hosts to pin:")
for name in ALL_HOSTS:
    print(f"  {PE_IP}  {name}")

# COMMAND ----------

# MAGIC %md ## 3. Write the init script

# COMMAND ----------

import io
import posixpath

from databricks.sdk import WorkspaceClient
from databricks.sdk.errors import DatabricksError
from databricks.sdk.service.workspace import ImportFormat

STANDARD_ACCESS_MODES = {"USER_ISOLATION", "DATA_SECURITY_MODE_STANDARD"}


def build_init_script(pe_ip: str, hosts: list[str]) -> str:
    """Return a bash init script that maps each host to pe_ip in /etc/hosts."""
    lines = [
        "#!/bin/bash",
        "# Generated by pl-notebooks/00_hosts_init_script. Pins the Aura hostnames to the",
        "# Private Link endpoint IP on every cluster node. Run the notebook again to regenerate.",
        "set -euo pipefail",
        "",
        f'PE_IP="{pe_ip}"',
        "HOSTS=(",
        *(f'  "{h}"' for h in hosts),
        ")",
        "",
        'for h in "${HOSTS[@]}"; do',
        "  # Drop any earlier entry for this host. Rewrite in place with cat, because",
        "  # /etc/hosts can be a bind mount that sed -i and mv cannot replace.",
        "  awk -v h=\"$h\" '{for (i = 2; i <= NF; i++) if ($i == h) next} {print}' \\",
        "    /etc/hosts > /tmp/aura-hosts.tmp",
        "  cat /tmp/aura-hosts.tmp > /etc/hosts",
        '  echo "$PE_IP $h" >> /etc/hosts',
        "done",
        "rm -f /tmp/aura-hosts.tmp",
        "",
    ]
    return "\n".join(lines)


def upload_init_script(client: WorkspaceClient, path: str, content: str) -> None:
    """Write content to a /Workspace/... or /Volumes/... path, replacing any old copy."""
    data = io.BytesIO(content.encode())
    if path.startswith("/Volumes/"):
        client.files.create_directory(posixpath.dirname(path))
        client.files.upload(path, data, overwrite=True)
    elif path.startswith("/Workspace/"):
        api_path = path.removeprefix("/Workspace")
        client.workspace.mkdirs(posixpath.dirname(api_path))
        client.workspace.upload(api_path, data, format=ImportFormat.AUTO, overwrite=True)
    else:
        raise ValueError(
            f"ERROR: init_script_path '{path}' must start with /Workspace/ or /Volumes/."
        )


def cluster_access_mode(client: WorkspaceClient) -> str | None:
    """Return this cluster's access mode, or None when it cannot be read."""
    cluster_id = spark.conf.get("spark.databricks.clusterUsageTags.clusterId", None)
    if not cluster_id:
        print("WARN: cannot read this cluster's ID, so the access mode check is skipped.")
        return None
    try:
        mode = client.clusters.get(cluster_id).data_security_mode
    except DatabricksError as exc:
        print(f"WARN: cannot read this cluster's access mode, so the check is skipped: {exc}")
        return None
    return mode.value if mode else None


w = WorkspaceClient()
ACCESS_MODE = cluster_access_mode(w)
IS_STANDARD = ACCESS_MODE in STANDARD_ACCESS_MODES
INIT_SCRIPT_PATH = dbutils.widgets.get("init_script_path").strip() or (
    f"/Workspace/Users/{w.current_user.me().user_name}/neo4j-privatelink-pl/aura-hosts.sh"
)
print(f"Access mode   : {ACCESS_MODE or '(unknown)'}")
if IS_STANDARD and INIT_SCRIPT_PATH.startswith("/Workspace/"):
    raise ValueError(
        "ERROR: this cluster uses standard access mode, which cannot run init scripts from "
        "workspace files. Set init_script_path to a /Volumes/<catalog>/<schema>/<volume>/... "
        "path, and ask an admin to add that path to the init script allowlist."
    )

init_script = build_init_script(PE_IP, ALL_HOSTS)
upload_init_script(w, INIT_SCRIPT_PATH, init_script)

print(f"Wrote {INIT_SCRIPT_PATH}:\n")
print(init_script)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. Check this cluster on the driver and the workers
# MAGIC
# MAGIC Runs a small Spark job so the check also covers the worker nodes, where
# MAGIC `foreachPartition` writes in notebook `02` open their own connections.

# COMMAND ----------

from pyspark.sql import functions as F
from pyspark.sql import types as T

CHECK_HOSTS = list(ALL_HOSTS)
CHECK_PORT = PORT


def resolve_all(hosts: list[str], port: int) -> list[tuple[str, str]]:
    """Return (host, comma-joined IPv4 answers) for each host. Empty means no answer."""
    results = []
    for name in hosts:
        try:
            infos = socket.getaddrinfo(name, port, socket.AF_INET, socket.SOCK_STREAM)
            results.append((name, ",".join(sorted({i[4][0] for i in infos}))))
        except socket.gaierror:
            results.append((name, ""))
    return results


@F.udf(T.ArrayType(T.StringType()))
def resolve_on_worker(_row_id):
    import socket as worker_socket

    node = worker_socket.gethostname()
    return [f"{node}\t{name}\t{ips}" for name, ips in resolve_all(CHECK_HOSTS, CHECK_PORT)]


answers = {
    (f"{socket.gethostname()} (driver)", name, ips)
    for name, ips in resolve_all(CHECK_HOSTS, CHECK_PORT)
}
worker_rows = (
    spark.range(0, 64, numPartitions=64)
    .select(F.explode(resolve_on_worker("id")).alias("r"))
    .distinct()
    .collect()
)
answers |= {tuple(row.r.split("\t")) for row in worker_rows}
worker_nodes = sorted({row.r.split("\t")[0] for row in worker_rows})
print(f"The check job ran on {len(worker_nodes)} worker node(s): {', '.join(worker_nodes)}\n")

wrong = []
for node, name, ips in sorted(answers):
    status = "PASS" if ips == PE_IP else "FAIL"
    if status == "FAIL":
        wrong.append((node, name))
    print(f"{status}  {node:<40} {name}  {ips or 'does not resolve'}")

if wrong:
    source = "Volume" if INIT_SCRIPT_PATH.startswith("/Volumes/") else "Workspace"
    steps = [
        f"NOT ACTIVE YET: {len(wrong)} answer(s) are not {PE_IP}. To turn the script on:",
        "  1. Open Compute, select this cluster, and click Edit.",
        f"  2. Under Advanced, open Init scripts. Add this path as a {source} script:",
        f"       {INIT_SCRIPT_PATH}",
        "  3. Confirm and restart the cluster, then run this notebook again.",
    ]
    if IS_STANDARD:
        steps.append(
            "On standard access mode, an admin must first add the path to the init script "
            "allowlist."
        )
    steps.append(
        "If the cluster already has the script, it predates a routing host found above. "
        "Restart the cluster so it runs the new version."
    )
    print("\n" + "\n".join(steps))
else:
    print(
        f"\nOK: every node resolves every Aura host to {PE_IP}. Run notebooks 01 to 04 with "
        "use_resolver set to false."
    )
