# Databricks notebook source
# MAGIC %md
# MAGIC # Aura Private Link without private DNS zones: `/etc/hosts` init script
# MAGIC
# MAGIC Prepares a classic cluster to run `scripts/aura-hosts.sh`, a cluster-scoped init script that
# MAGIC pins the Aura hostnames to the private endpoint IP in `/etc/hosts` on every node, driver
# MAGIC and workers. Use it in place of the private DNS zones. It replaces Steps 5 and 6 and the
# MAGIC routing-host records in `docs/setup-private-link-manual.md`. Run it on a classic cluster
# MAGIC in the VNet-injected workspace.
# MAGIC
# MAGIC The script has no values of its own. It reads the endpoint IP from the cluster environment
# MAGIC variable `AURA_PE_IP` and the host names from `AURA_HOSTS`. This notebook works out both
# MAGIC values and prints them.
# MAGIC
# MAGIC **Prerequisites**
# MAGIC - The private endpoint exists and is approved in the Aura console. You know its IP.
# MAGIC - The Databricks secret scope `neo4j` holds the keys `uri`, `username`, and `password`.
# MAGIC   An optional `database` key overrides the default database `neo4j`.
# MAGIC - The cluster uses dedicated access mode. Standard access mode blocks port 7687 to an
# MAGIC   endpoint inside the workspace VNet. On DBR 19 and above, it also hides custom
# MAGIC   environment variables from init scripts.
# MAGIC - `scripts/aura-hosts.sh` is uploaded to a Unity Catalog volume.
# MAGIC
# MAGIC **What it does**
# MAGIC 1. Pins the instance host to the endpoint IP inside this notebook's Python process only,
# MAGIC    connects over Bolt+TLS, and reads the routing table to find every routing host.
# MAGIC 2. Prints the `AURA_PE_IP` and `AURA_HOSTS` lines to add to the cluster, and says whether
# MAGIC    the cluster already has them.
# MAGIC 3. Checks whether this cluster already resolves every host to the endpoint IP, on the
# MAGIC    driver and on the workers.
# MAGIC
# MAGIC **First run:** The last cell reports `NOT ACTIVE YET`. Add the environment variables and
# MAGIC the init script to the cluster, restart it, and run this notebook again. The last cell then
# MAGIC reports `OK`, and notebooks `01` to `04` run with `use_resolver` set to `false`.
# MAGIC
# MAGIC **Widgets**
# MAGIC - `pe_ip`: Required. The private endpoint IP, from `private_link.py status` or the
# MAGIC   endpoint NIC in the Azure portal.
# MAGIC - `extra_hosts`: Optional. Comma-separated host names to add to the routing hosts found.

# COMMAND ----------

# MAGIC %pip install --quiet "neo4j==5.*"
# MAGIC dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %md ## 1. Load credentials and widgets

# COMMAND ----------

import ipaddress
import re
from urllib.parse import urlparse

dbutils.widgets.text("pe_ip", "")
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
        "console, that pe_ip is the endpoint NIC IP, and that no NSG rule blocks port 7687. "
        "Standard access mode also blocks this port to an endpoint inside the workspace VNet, "
        "so use dedicated access mode."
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

# MAGIC %md
# MAGIC ## 3. Cluster environment variables for the init script
# MAGIC
# MAGIC `scripts/aura-hosts.sh` reads these two values at every cluster start. The cell also reads
# MAGIC the values this cluster has now, so the last cell can say what to change.

# COMMAND ----------

import os

ENV_LINES = [f"AURA_PE_IP={PE_IP}", f"AURA_HOSTS={','.join(ALL_HOSTS)}"]

current_ip = os.environ.get("AURA_PE_IP", "").strip()
current_hosts = {
    h.strip().lower() for h in os.environ.get("AURA_HOSTS", "").split(",") if h.strip()
}
if not current_ip and not current_hosts:
    ENV_STATE = "This cluster has no AURA_PE_IP or AURA_HOSTS variables yet."
elif current_ip != PE_IP or not current_hosts >= set(ALL_HOSTS):
    ENV_STATE = (
        "This cluster's AURA_PE_IP or AURA_HOSTS differ from the lines above. "
        "Aura may have added a routing host, or the endpoint IP changed."
    )
else:
    ENV_STATE = ""

print("Environment variables for the cluster:\n")
print("\n".join(f"  {line}" for line in ENV_LINES))
print(f"\n{ENV_STATE or 'This cluster already has these values.'}")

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
    reason = ENV_STATE or (
        "The environment variables are current, so the init script did not run. "
        "Check that it is attached under Init scripts."
    )
    steps = [
        f"NOT ACTIVE YET: {len(wrong)} answer(s) are not {PE_IP}. {reason}",
        "To turn the script on:",
        "  1. Upload scripts/aura-hosts.sh to a Unity Catalog volume, if you have not.",
        "  2. Open Compute, select this cluster, and click Edit.",
        "  3. Under Advanced, open Spark. Add these lines to Environment variables:",
        *(f"       {line}" for line in ENV_LINES),
        "  4. Under Advanced, open Init scripts. Add the script as a Volume script, such as:",
        "       /Volumes/<catalog>/<schema>/<volume>/aura-hosts.sh",
        "  5. Confirm and restart the cluster, then run this notebook again.",
    ]
    print("\n" + "\n".join(steps))
else:
    print(
        f"\nOK: every node resolves every Aura host to {PE_IP}. Run notebooks 01 to 04 with "
        "use_resolver set to false."
    )
