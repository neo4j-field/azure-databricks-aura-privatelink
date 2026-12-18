# Private Network Gateway setup (alternative to the NCC private endpoint rule)

> **Status: design guide, not yet validated in this repo.** Private Network Gateway is in **Public Preview** on Azure. The steps below come from the Databricks and Microsoft docs listed in [Sources](#sources), mapped onto this repo's Aura setup. Nobody has run them end to end against Aura yet. Test in a non-production workspace first, and update this page with what you find.

Databricks Serverless can reach Aura a second way. A **Private Network Gateway** gives serverless compute one managed path into a VNet you own. From there, serverless uses the same private endpoint and private DNS that classic clusters use on the [Private Link path](setup-private-link-manual.md). The NCC still exists, because the gateway lives inside it. What goes away is the **NCC private endpoint rule** that points at the Aura Private Link service.

This guide uses **PNG** as short for Private Network Gateway.

## Contents

- [How it works](#how-it-works)
- [NCC rule or PNG: which to use](#ncc-rule-or-png-which-to-use)
- [Before you start](#before-you-start)
- [Step 1: Build the private endpoint and DNS in your VNet](#step-1-build-the-private-endpoint-and-dns-in-your-vnet)
- [Step 2: Create and delegate the gateway subnet](#step-2-create-and-delegate-the-gateway-subnet)
- [Step 3: Make the Aura zones visible to the gateway](#step-3-make-the-aura-zones-visible-to-the-gateway)
- [Step 4: Create or reuse the NCC](#step-4-create-or-reuse-the-ncc)
- [Step 5: Create the gateway](#step-5-create-the-gateway)
- [Step 6: Remove the NCC private endpoint rule](#step-6-remove-the-ncc-private-endpoint-rule)
- [Step 7: Validate](#step-7-validate)
- [Step 8: Clean up the Aura allow-list and close public access](#step-8-clean-up-the-aura-allow-list-and-close-public-access)
- [Terraform](#terraform)
- [Manage and tear down](#manage-and-tear-down)
- [Troubleshooting](#troubleshooting)
- [Open questions to test](#open-questions-to-test)
- [Sources](#sources)

## How it works

```mermaid
flowchart LR
  subgraph DBX["Databricks-managed serverless plane"]
    SL["Serverless notebook / job / SQL"]
  end
  subgraph VNET["Your VNet (workspace region)"]
    GW["PNG subnet /28<br/>delegated to Microsoft.Databricks/workspaces"]
    PE["Private endpoint subnet<br/>PE to Aura PLS"]
    DNS["Private DNS zones<br/>databases.neo4j.io<br/>&lt;orch&gt;.neo4j.io"]
  end
  AURA["Neo4j Aura<br/>Private Link Service"]
  SL -- "managed gateway<br/>(encrypted)" --> GW
  GW -- "Azure-provided DNS<br/>reads linked zones" --> DNS
  GW -- "TCP 7687" --> PE
  PE -- "Azure backbone" --> AURA
```

1. You delegate a small subnet in your VNet to Databricks. Databricks injects the gateway into it. You run no VMs or load balancers.
2. You create the gateway inside an NCC and attach the NCC to the workspace.
3. In `SPECIFIC_DESTINATIONS` mode you list the Aura hostnames. Serverless sends only traffic for those names through the gateway. Everything else keeps its normal path.
4. The gateway resolves those names with your VNet's DNS. Your private DNS zones answer with the private endpoint IP.
5. Traffic leaves the gateway subnet, reaches the private endpoint, and crosses to Aura over Private Link. TLS SNI is still the instance host, so the Aura ingress routes it as it does on the other paths.

Databricks evaluates serverless egress in this order, and the first match wins:

| Priority | Path | Effect on Aura |
|---|---|---|
| 1 | NCC private endpoint rules | An existing Aura rule wins over the gateway. Remove it to switch paths. |
| 2 | Azure service endpoints | Does not apply to Aura. |
| 3 | Private Network Gateway | Carries the Aura hostnames you list. |
| 4 | Default serverless egress | Public internet. Aura names land here if neither rule nor gateway covers them. |

## NCC rule or PNG: which to use

| Topic | NCC private endpoint rule (today) | PNG |
|---|---|---|
| Who owns the private endpoint | Databricks, in a Databricks-managed subscription | You, in your VNet |
| Aura allow-list | Databricks-managed subscription GUIDs, learned from a failed create call | Only your own subscription |
| Who answers DNS | NCC managed DNS, from the rule's `domain_names` | Your private DNS zones, or your own resolver |
| Routing hosts `p-<id>-*.<orch>.neo4j.io` | Add each host to `domain_names`, or use the driver resolver in `ncc-notebooks/` | One A record per host in the `<orch>.neo4j.io` zone. The same records serve classic clusters, VMs, and serverless. |
| Shared with classic Databricks, AKS, ADF, VMs | No. Serverless only. | Yes. One endpoint and one set of records for every consumer. |
| VNet needed | None | A VNet in the workspace region, in the same Entra tenant. The workspace does not need to be VNet-injected. |
| Rule lifecycle gotchas | Rule expires after 14 days in `PENDING`. Updates replace the whole `domain_names` list. | Standard Azure private endpoint lifecycle. Gateway destinations update in place. |
| Visibility and control | Traffic is invisible to your network tools | Your NSGs, route tables, firewall, and flow logs see the traffic |
| Regions | Any region with NCC | [A subset of regions](#before-you-start) |
| Status and cost | GA. Databricks bills serverless private-link egress. | Public Preview. Billed since December 1, 2026, by provisioned bandwidth tier. See [PNG billing](https://learn.microsoft.com/en-us/azure/databricks/release-notes/whats-coming#private-network-gateway-billing). |

**Pick PNG when** you already run the Private Link path for classic compute, your platform team owns DNS centrally, you want serverless traffic to show up in your own network logs, or the Databricks-managed subscription allow-list is a problem for your security review.

**Keep the NCC rule when** you have no VNet in the workspace region, the region lacks PNG, you need a GA feature, or Aura is the only private resource serverless needs. For a single third-party Private Link service, the NCC rule is fewer moving parts and has no fixed gateway charge.

## Before you start

| Item | Requirement |
|---|---|
| Databricks plan | **Premium** account and workspace, with serverless compute enabled |
| Databricks role | **Account admin** |
| Azure role | Can create subnets, set subnet delegation, create private endpoints, and manage private DNS zones in the target VNet |
| VNet | In the **workspace region**, in the same Entra tenant as the workspace subscription |
| Gateway subnet | A free `/28` or larger, used by nothing else |
| Region | One of `australiaeast`, `australiasoutheast`, `brazilsouth`, `canadacentral`, `canadaeast`, `centralindia`, `centralus`, `eastasia`, `eastus`, `eastus2`, `francecentral`, `germanywestcentral`, `japaneast`, `jioindiawest`, `koreacentral`, `mexicocentral`, `northcentralus`, `northeurope`, `norwayeast`, `southafricanorth`, `southcentralus`, `southeastasia`, `swedencentral`, `switzerlandnorth`, `uaenorth`, `uksouth`, `ukwest`, `westcentralus`, `westeurope`, `westus`, `westus2`, `westus3` |
| Aura | AuraDB VDC or AuraDS Enterprise on Azure, with Private Link enabled as in [Aura console Steps 1 and 2](shared/aura-console-steps.md) |

The Aura instance can sit in another region. Only the NCC, the gateway subnet, and the workspace must share a region.

Fill in `.env` for **both** the NCC values and the Azure network values, as in [Which values your path needs](env-setup.md#which-values-your-path-needs). Add these values for this guide. `load-env.sh` does not know them, so export them in your shell:

```bash
source scripts/load-env.sh
export PNG_SUBNET="snet-databricks-png"
export PNG_SUBNET_PREFIX="10.20.30.0/28"     # a free /28 in $VNET
export PNG_NAME="png-aura"
export PNG_BANDWIDTH=10                      # Gbps tier: 10, 30, 50 or 100
```

The Databricks CLI (v1.27 at the time of writing) has no gateway commands, so the gateway steps use the REST API.

## Step 1: Build the private endpoint and DNS in your VNet

This is the Private Link path, unchanged. Follow [Private Link manual setup](setup-private-link-manual.md) Steps 1 to 6, or the [Private Link Terraform setup](setup-private-link-terraform.md). Skip the warning about a VNet-injected workspace. PNG only needs a VNet, and that guide's check applies to classic clusters.

At the end you have:

- Your own subscription on the Aura allow-list.
- A private endpoint in `$PE_SUBNET`, approved in Aura, with its IP in `$PE_IP`.
- A `databases.neo4j.io` private DNS zone with an A record for the instance ID.

Then add the routing-host records, as in [Add routing-host records](setup-private-link-manual.md#add-routing-host-records). On the NCC path, the `ncc-notebooks/` resolver hid this step. Here, serverless reads your DNS, so your own jobs and apps fail on `Cannot resolve address p-...` until each routing host has a record.

The private endpoint can live in the same VNet as the gateway subnet or in a peered VNet. A hub-and-spoke layout works as long as the gateway subnet can route to the endpoint IP.

## Step 2: Create and delegate the gateway subnet

Create a dedicated subnet and delegate it to `Microsoft.Databricks/workspaces`:

```bash
az network vnet subnet create \
  --resource-group "$VNET_RG" \
  --vnet-name "$VNET" \
  --name "$PNG_SUBNET" \
  --address-prefixes "$PNG_SUBNET_PREFIX" \
  --delegations Microsoft.Databricks/workspaces

export PNG_SUBNET_ID="$(az network vnet subnet show --resource-group "$VNET_RG" \
  --vnet-name "$VNET" --name "$PNG_SUBNET" --query id -o tsv)"
echo "$PNG_SUBNET_ID"
```

Do not reuse a classic workspace's host or container subnet. Databricks asks for a subnet that no other resource uses.

**NSGs.** If you attach an NSG to the gateway subnet, allow outbound TCP 7687 to the private endpoint subnet. Aura's HTTP API and Query API use 443, so allow that port too if your workloads use it. If the endpoint subnet has private endpoint network policies enabled, its NSG must allow inbound 7687 from `$PNG_SUBNET_PREFIX`.

## Step 3: Make the Aura zones visible to the gateway

The gateway resolves names with Azure-provided DNS for its VNet by default. Azure-provided DNS answers from the private DNS zones linked to that VNet.

- **Endpoint and zones in the same VNet as the gateway subnet:** The zones from Step 1 are already linked. Nothing to do.
- **Zones in a hub, gateway in a spoke:** Link the `databases.neo4j.io` zone and each `<orch>.neo4j.io` zone to the gateway VNet, as in [Link the zone to every consuming VNet](shared/private-dns-central.md#step-2-link-the-zone-to-every-consuming-vnet).
- **Overlapping zone names, or a custom DNS server:** Set the gateway's `private_dns_resolvers` to your resolver's IP in Step 5. An Azure DNS Private Resolver inbound endpoint is a typical choice. The gateway subnet must reach that IP. A gateway takes at most two resolvers.

Keep **Enable fallback to internet** off on these links, as [Architecture](architecture.md#dns-ownership-who-answers-for-the-aura-hostname) explains. With it on, a missing record sends traffic to the public Aura IP.

## Step 4: Create or reuse the NCC

If the workspace already has the NCC from the [NCC manual setup](setup-ncc-manual.md), reuse it and keep its ID in `$NCC_ID`. Otherwise follow [NCC Step 1](setup-ncc-manual.md#step-1-create-the-ncc) and [NCC Step 2](setup-ncc-manual.md#step-2-attach-the-ncc-to-the-workspace). Skip NCC Steps 3 to 5. PNG replaces the private endpoint rule.

## Step 5: Create the gateway

Get an account token. This repo's other REST calls use the Entra token from `az login`. Microsoft's PNG guide uses a service principal OAuth token with scope `networking provisioning` instead. Try the Entra token first and fall back to the service principal if the networking v1 API rejects it.

```bash
export DATABRICKS_TOKEN="$(az account get-access-token \
  --resource 2ff814a6-3304-4ab8-85cb-cd0e6f879c1d --query accessToken -o tsv)"
NET="https://accounts.azuredatabricks.net/api/networking/v1"
PARENT="accounts/${DATABRICKS_ACCOUNT_ID}/network-connectivity-configs/${NCC_ID}"
```

Service principal alternative:

```bash
export DATABRICKS_TOKEN="$(curl -s \
  "https://accounts.azuredatabricks.net/oidc/accounts/${DATABRICKS_ACCOUNT_ID}/v1/token" \
  -u "<sp-client-id>:<sp-client-secret>" \
  --data-urlencode grant_type=client_credentials \
  --data-urlencode 'scope=networking provisioning' | jq -r .access_token)"
```

### Choose the destinations

List these names in `destinations`:

| Destination | Why |
|---|---|
| `$AURA_PRIVATE_HOSTNAME` | The instance host, for example `<aura-instance-id>.databases.neo4j.io` |
| `$ORCH_ZONE` | The `<orch>.neo4j.io` domain of the routing hosts. Suffix matching sends every `p-<id>-*.<orch>.neo4j.io` host through the gateway. |

Listing the orch domain fails closed. A routing host with no record returns NXDOMAIN from your zone. Without that entry, the host falls through to default serverless egress, resolves to the public Aura IP, and connects over the internet while public access is still on. That failure is silent.

If you prefer exact names, list each routing host instead. A gateway takes at most 100 destinations. Do not list `neo4j.io` or `databases.neo4j.io` alone. That would also pull other Aura instances and the Aura console into your private zones, where they have no records.

### Create it

```bash
export PNG_REQUEST_ID="${PNG_REQUEST_ID:-$(uuidgen)}"   # keep it to retry the same request
OP="$(curl -s -X POST "${NET}/${PARENT}/private-network-gateways?request_id=${PNG_REQUEST_ID}" \
  -H "Authorization: Bearer ${DATABRICKS_TOKEN}" -H "Content-Type: application/json" \
  --data @- <<EOF
{
  "display_name": "${PNG_NAME}",
  "bandwidth_tier_gigabits_per_second": ${PNG_BANDWIDTH},
  "traffic_mode": "SPECIFIC_DESTINATIONS",
  "azure_cloud_connection": { "gateway_subnet": { "resource_id": "${PNG_SUBNET_ID}" } },
  "private_dns_resolvers": [],
  "destinations": [
    { "destination_type": "DNS_NAME", "value": "${AURA_PRIVATE_HOSTNAME}" },
    { "destination_type": "DNS_NAME", "value": "${ORCH_ZONE}" }
  ]
}
EOF
)"
echo "$OP" | jq .
export PNG_OP="$(echo "$OP" | jq -r '.name // empty')"
: "${PNG_OP:?Gateway create failed. See the response above.}"
```

`ORCH_ZONE` comes from `ROUTING_HOST` in `.env`, as in [Add routing-host records](setup-private-link-manual.md#with-manual-commands). For a custom resolver, replace `[]` with `[{ "resolver_type": "IP_ADDRESS", "value": "<resolver-ip>" }]`.

To retry, run the block again in the same shell so `PNG_REQUEST_ID` stays the same. A new ID creates a second gateway. An NCC holds at most two.

### Wait for ESTABLISHED

```bash
until curl -s "${NET}/${PNG_OP}" -H "Authorization: Bearer ${DATABRICKS_TOKEN}" \
  | tee /dev/stderr | jq -e '.done == true' >/dev/null; do sleep 30; done

export PNG_GATEWAY="$(curl -s "${NET}/${PNG_OP}" -H "Authorization: Bearer ${DATABRICKS_TOKEN}" \
  | jq -r '.response.name // empty')"
curl -s "${NET}/${PNG_GATEWAY}" -H "Authorization: Bearer ${DATABRICKS_TOKEN}" \
  | jq '{name, state, traffic_mode, destinations, error_message}'
```

A done operation with `error` instead of `response` failed. So does a gateway in `FAILED`, which is terminal. Delete it, fix the cause, and create a new one. A gateway stuck in `CREATING` for more than 10 minutes usually means the subnet is not delegated or is smaller than `/28`.

**Console alternative.** Account Console, **Security**, **Network connectivity configurations**, select the NCC, **Private network gateway** tab, **Add private network gateway**. The console preselects 30 Gbps. Pick the tier you want.

## Step 6: Remove the NCC private endpoint rule

Skip this step for a new setup with no Aura rule in the NCC.

An NCC private endpoint rule for the Aura hostname takes precedence over the gateway. While it exists, serverless keeps using the Databricks-managed endpoint. Delete it to move traffic to PNG:

```bash
databricks --profile "$ACCOUNT_PROFILE" account network-connectivity \
  list-private-endpoint-rules "$NCC_ID" -o json | jq '.[] | {rule_id, resource_id, domain_names, connection_state}'

databricks --profile "$ACCOUNT_PROFILE" account network-connectivity \
  delete-private-endpoint-rule "$NCC_ID" "$RULE_ID"
```

An established rule is deactivated at once and removed after a day. NCC changes reach serverless within about 10 minutes and can take up to 24 hours. Restart SQL warehouses and serverless jobs afterward.

For a lower-risk cutover, test PNG first from a second workspace attached to a separate NCC that has the gateway and no rule. Then repeat in the main NCC.

If you manage the rule with the [NCC Terraform stack](setup-ncc-terraform.md), remove `databricks_mws_ncc_private_endpoint_rule.aura` from the configuration and apply, instead of deleting it by hand.

## Step 7: Validate

Upload the notebooks and create the `neo4j` secret scope as in [NCC: Validate connectivity](setup-ncc-manual.md#validate-connectivity), then run on **serverless**:

1. **`ncc-notebooks/01_validate_connectivity`.** The instance host must resolve to `$PE_IP`, the endpoint in **your** VNet. If it resolves to a different private IP, the old NCC rule still wins. If it resolves to a public IP, the hostname is missing from `destinations` or the zone link is missing.
2. **Routing hosts without the resolver.** The `ncc-notebooks/` resolver maps routing hosts back to the instance host, so notebook 01 passes even with missing records. To prove the records work, run `pl-notebooks/01_validate_connectivity` on serverless with `use_resolver` at `false` and `expected_pe_ip` set to `$PE_IP`. It lists every advertised routing host and prints the record command for each one that fails. This repo has run that notebook only on classic clusters so far.
3. **`ncc-notebooks/04_smoke_test`.** Write and read back over the new path.

A quick DNS check from any serverless notebook:

```python
import socket
for h in ["<aura-instance-id>.databases.neo4j.io", "p-<aura-instance-id>-<suffix>.<orch>.neo4j.io"]:
    print(h, socket.gethostbyname(h))
```

Both names should print `$PE_IP`.

## Step 8: Clean up the Aura allow-list and close public access

If you migrated from the NCC rule, the Aura allow-list still holds the Databricks-managed subscription GUIDs from [Aura console Step 3](shared/aura-console-steps.md#ncc-if-the-first-create-call-fails). Once no NCC rule points at Aura, remove those GUIDs and keep only your own subscription. Check the Aura console's endpoint list first: remove a GUID only after its endpoint is gone.

Then disable public access as in [Aura console Step 5](shared/aura-console-steps.md#step-5-disable-public-access-on-aura).

## Terraform

The provider has a `databricks_private_network_gateway` resource. The registry marks it **Private Preview** and Azure only. It polls the create operation for you. Add it next to the [NCC stack](../infra/terraform/databricks-ncc/) and drop the `databricks_mws_ncc_private_endpoint_rule.aura` resource:

```hcl
resource "azurerm_subnet" "png" {
  name                 = "snet-databricks-png"
  resource_group_name  = var.vnet_resource_group
  virtual_network_name = var.vnet_name
  address_prefixes     = [var.png_subnet_prefix]   # /28 or larger

  delegation {
    name = "databricks-png"
    service_delegation {
      name = "Microsoft.Databricks/workspaces"
    }
  }
}

resource "databricks_private_network_gateway" "aura" {
  provider = databricks.account

  parent                             = "accounts/${var.databricks_account_id}/network-connectivity-configs/${databricks_mws_network_connectivity_config.ncc.network_connectivity_config_id}"
  display_name                       = "png-aura"
  bandwidth_tier_gigabits_per_second = 10
  traffic_mode                       = "SPECIFIC_DESTINATIONS"

  azure_cloud_connection = {
    gateway_subnet = {
      resource_id = azurerm_subnet.png.id
    }
  }

  destinations = [
    { destination_type = "DNS_NAME", value = var.aura_private_hostname },
    { destination_type = "DNS_NAME", value = var.aura_orch_zone },
  ]
}
```

The private endpoint, the zones, and the records come from the [Private Endpoint stack](../infra/terraform/azure-private-endpoint/). Point it at the same VNet. The subnet delegation needs the `azurerm` provider, which the NCC stack does not configure today. Changing the subnet forces a new gateway. If Terraform is interrupted during create, the gateway may still appear on the server. Import it by its full `name` before you apply again.

## Manage and tear down

All gateway management goes through `${NET}/${PNG_GATEWAY}`.

**Add a routing host or change destinations.** PATCH with `update_mask=destinations`. Send the full list.

```bash
curl -s -X PATCH "${NET}/${PNG_GATEWAY}?update_mask=destinations" \
  -H "Authorization: Bearer ${DATABRICKS_TOKEN}" -H "Content-Type: application/json" \
  --data "{\"destinations\": [
    {\"destination_type\": \"DNS_NAME\", \"value\": \"${AURA_PRIVATE_HOSTNAME}\"},
    {\"destination_type\": \"DNS_NAME\", \"value\": \"${ORCH_ZONE}\"}]}" | jq .
```

With the orch domain in the list, a new routing host needs only its DNS record, not a gateway change.

**Change bandwidth.** PATCH with `update_mask=bandwidth_tier_gigabits_per_second`. The change applies asynchronously, and the API gives no signal when the new capacity is live.

**Delete the gateway.** This cuts serverless off from Aura at once. Stop dependent jobs first.

```bash
curl -s -X DELETE "${NET}/${PNG_GATEWAY}" -H "Authorization: Bearer ${DATABRICKS_TOKEN}"
```

The response is empty, and there is no operation to poll. Wait for cleanup to finish before you remove the subnet delegation or the subnet. Then tear down the private endpoint and zones as in [Teardown](operations/teardown.md), unless classic compute still uses them.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Instance host resolves to a private IP that is not `$PE_IP` | The NCC private endpoint rule still exists, or the change has not propagated | [Step 6](#step-6-remove-the-ncc-private-endpoint-rule). Restart serverless and wait. |
| Instance host resolves to a public IP | Host missing from `destinations`, NCC not attached to the workspace, or zone not linked to the gateway VNet | Check the gateway, the workspace NCC, and the zone links |
| `SERVFAIL` or `NXDOMAIN` | Zone not linked to the gateway VNet, custom resolver unreachable, or record missing | [Step 3](#step-3-make-the-aura-zones-visible-to-the-gateway). Add the record. |
| `Cannot resolve address p-...neo4j.io:7687` | Routing host has no record in its `<orch>.neo4j.io` zone | [Add routing-host records](setup-private-link-manual.md#add-routing-host-records) |
| DNS resolves to `$PE_IP` but the connection times out | NSG on the gateway subnet or endpoint subnet blocks 7687, or no route from the gateway VNet to the endpoint | [Step 2](#step-2-create-and-delegate-the-gateway-subnet) NSG notes. Check peering. |
| Gateway is `ESTABLISHED` but traffic is dropped | A serverless egress policy denies the destination. It is evaluated before the gateway. | Check the egress policy allow lists for the workspace |
| Gateway stuck in `CREATING` | Subnet not delegated, too small, or used by something else | Delegate a dedicated `/28` or larger |

## Open questions to test

Record the answers here once someone runs this against a real Aura instance:

1. Does the Entra token from `az account get-access-token` work against `/api/networking/v1/`, or does it need a service principal token?
2. Does suffix matching on `<orch>.neo4j.io` route the `p-` routing hosts as the docs suggest?
3. Does `pl-notebooks/01_validate_connectivity` run on serverless as written?
4. How long does traffic take to move from the NCC rule to the gateway after the rule is deleted?
5. What is the latency over the gateway compared with the NCC rule, for the same workspace and Aura region?
6. What does the 10 Gbps tier cost per month in the target region, compared with NCC private-link egress for the expected sync volume?

## Sources

- [Introducing Private Network Gateway](https://www.databricks.com/blog/introducing-private-network-gateway), Databricks blog, October 2026
- [Private network gateway](https://learn.microsoft.com/en-us/azure/databricks/security/network/serverless-network-security/private-network-gateway), Microsoft Learn
- [Configure a private network gateway](https://learn.microsoft.com/en-us/azure/databricks/security/network/serverless-network-security/private-network-gateway/configure-private-network-gateway), Microsoft Learn
- [databricks_private_network_gateway](https://registry.terraform.io/providers/databricks/databricks/latest/docs/resources/private_network_gateway), Terraform Registry
- [Serverless egress control](https://learn.microsoft.com/en-us/azure/databricks/security/network/serverless-network-security/network-policies), Microsoft Learn
