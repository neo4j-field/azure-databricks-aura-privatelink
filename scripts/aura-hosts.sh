#!/bin/bash
# Databricks cluster-scoped init script: pins the Aura hostnames to the Private Link
# endpoint IP in /etc/hosts on every cluster node. Use it in place of the private DNS zones.
#
# The script has no values of its own. It reads two cluster environment variables, set under
# Compute > Edit > Advanced > Spark > Environment variables:
#
#   AURA_PE_IP=10.0.1.4
#   AURA_HOSTS=<aura-instance-id>.databases.neo4j.io,p-<aura-instance-id>-<suffix>.<orch>.neo4j.io
#
# AURA_HOSTS is a comma-separated list of the instance host and every routing host.
# Notebook pl-notebooks/00_hosts_init_script prints both lines with the real values.
#
# Upload this file once to a Unity Catalog volume, then add it under Advanced > Init scripts
# as a Volume script. Use dedicated access mode. On standard access mode with DBR 19 and
# above, init scripts do not see custom environment variables.
#
# See "Use /etc/hosts instead of private DNS zones" in docs/setup-private-link-manual.md.
set -euo pipefail

HOST_NAME='^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'
# Each octet is 0 to 255 with no leading zero. The resolver can read a leading zero as octal.
OCTET='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
IPV4="^($OCTET\.){3}$OCTET\$"

# Stop on a missing or bad value. A failed init script stops the cluster from starting,
# which is safer than a cluster that silently resolves the public address.
fail() {
  echo "aura-hosts.sh: $1" >&2
  exit 1
}

PE_IP="${AURA_PE_IP:-}"
[[ -n "$PE_IP" ]] || fail "set AURA_PE_IP in the cluster's environment variables"
[[ "$PE_IP" =~ $IPV4 ]] || fail "AURA_PE_IP '$PE_IP' is not an IPv4 address"

[[ -n "${AURA_HOSTS:-}" ]] || fail "set AURA_HOSTS in the cluster's environment variables"
HOSTS=()
IFS=',' read -r -a entries <<< "$AURA_HOSTS"
for entry in "${entries[@]}"; do
  h="$(printf '%s' "${entry//[[:space:]]/}" | tr '[:upper:]' '[:lower:]')"
  [[ -z "$h" ]] && continue
  [[ "$h" =~ $HOST_NAME ]] || fail "AURA_HOSTS entry '$h' is not a host name"
  HOSTS+=("$h")
done
[[ ${#HOSTS[@]} -gt 0 ]] || fail "AURA_HOSTS lists no host names"

for h in "${HOSTS[@]}"; do
  # Drop any earlier entry for this host. Rewrite in place with cat, because
  # /etc/hosts can be a bind mount that sed -i and mv cannot replace.
  awk -v h="$h" '{for (i = 2; i <= NF; i++) if ($i == h) next} {print}' \
    /etc/hosts > /tmp/aura-hosts.tmp
  cat /tmp/aura-hosts.tmp > /etc/hosts
  echo "$PE_IP $h" >> /etc/hosts
done
rm -f /tmp/aura-hosts.tmp
echo "aura-hosts.sh: pinned ${#HOSTS[@]} host(s) to $PE_IP"
