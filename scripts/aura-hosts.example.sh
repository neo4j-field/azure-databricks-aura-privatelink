#!/bin/bash
# Example Databricks cluster-scoped init script: pins the Aura hostnames to the Private Link
# endpoint IP in /etc/hosts on every cluster node. Use it in place of the private DNS zones.
#
# Notebook pl-notebooks/00_hosts_init_script generates this script with the real values.
# To write it by hand instead:
#   1. Copy this file to aura-hosts.sh.
#   2. Set PE_IP to the private endpoint IP.
#   3. List the instance host and every routing host in HOSTS. Notebook 00 prints them
#      under "Hosts to pin".
#   4. Upload the file to a Unity Catalog volume, or to workspace files on dedicated access
#      mode, and add it under Advanced > Init scripts on the cluster. Restart the cluster.
#
# See "Use /etc/hosts instead of private DNS zones" in docs/setup-private-link-manual.md.
set -euo pipefail

PE_IP="<private-endpoint-ip>"
HOSTS=(
  "<aura-instance-id>.databases.neo4j.io"
  "p-<aura-instance-id>-<suffix>.<orch>.neo4j.io"
)

# Stop if a placeholder is left. A failed init script stops the cluster from starting,
# which is safer than a cluster that silently resolves the public address.
for value in "$PE_IP" "${HOSTS[@]}"; do
  if [[ "$value" == *"<"* ]]; then
    echo "aura-hosts: replace the placeholder '$value' before using this script" >&2
    exit 1
  fi
done

for h in "${HOSTS[@]}"; do
  # Drop any earlier entry for this host. Rewrite in place with cat, because
  # /etc/hosts can be a bind mount that sed -i and mv cannot replace.
  awk -v h="$h" '{for (i = 2; i <= NF; i++) if ($i == h) next} {print}' \
    /etc/hosts > /tmp/aura-hosts.tmp
  cat /tmp/aura-hosts.tmp > /etc/hosts
  echo "$PE_IP $h" >> /etc/hosts
done
rm -f /tmp/aura-hosts.tmp
