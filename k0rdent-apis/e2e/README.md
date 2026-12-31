# Lab e2e for k0rdent-apis

Scenario tests against a live UFO lab (CMP + k0rdent-apis + Kubernetes). They
POST YAML from [`../scenarios/templates`](../scenarios/templates), wait for API
`state`, and assert materialized CRs in `prj-<project>`.

This is **not** the upstream `MOCK_MODE` harness in the k0rdent-apis repo.

---

## How to run

All steps are on the **CMP** (needs `kubectl` to the lab cluster, Kong at
`API_BASE`, and NICo/UFO already installed).

### 1. One-time prepare (venv + env file)

```bash
cd /opt/ufo_lab/ufo-simulator/ansible
ansible-playbook prepare-e2e-tests.yml
```

This creates:

| Path / object | Purpose |
|---|---|
| `/opt/ufo_simulator/venvs/e2e` | Python venv with pytest + deps |
| `/opt/ufo_simulator/venvs/e2e/env` | Sourceable env (activates venv, sets API/KUBECONFIG/login vars) |
| `kcm-system/host-cluster-a-kubeconfig` Secret | Management-cluster kubeconfig (`value` key) for HCP |
| `kcm-system/hcp-host-clusters` ConfigMap | Maps every id in `e2e_hcp_cluster_type_ids` → that Secret |

Re-run the playbook after `requirements.txt` changes to refresh packages, or
whenever HCP creates fail with `no host cluster registered for ClusterType …`.

### 2. Source env and run

```bash
source /opt/ufo_simulator/venvs/e2e/env
cd "$E2E_DIR"
```

`source` activates the venv and exports `API_BASE`, `PROJECT`, `KUBECONFIG`,
and login settings. The operator JWT is minted in Python on first API call
(`helpers/auth.py` — same auth + mock-oauth2 flow as bash `k0r_login`).

```bash
# All smoke tests (HCP + BMaaS create + security-group scenarios)
# -s is required to see live STEP progress on stderr
pytest -m smoke -s

# Single files
pytest tests/test_network_templates.py -s           # seconds; creates no clusters
pytest tests/test_security_groups_effective.py -s   # seconds; creates nothing
pytest tests/test_hcp_cluster.py -s
pytest tests/test_cluster_type_host_network_config.py -s   # host_agent + networkOperatorProfile
pytest tests/test_hcp_cluster_ew.py -s              # netris labs
pytest tests/test_instance_group_ew.py -s           # netris labs
pytest tests/test_hcp_cluster_ew_verity.py -s       # verity labs
pytest tests/test_hcp_cluster_security_groups.py -s
pytest tests/test_instance_group.py -s
pytest tests/test_instance_group_security_groups.py -s
pytest tests/test_vpc_peering_intra_project.py -s
pytest tests/test_vpc_peering_inter_project.py -s
pytest tests/test_tenant_vpc_networks.py -s             # minutes; creates no machine
pytest tests/test_instance_group_tenant_networks.py -s  # one nico-lab server
pytest tests/test_cluster_tenant_networks.py -s        # standalone cluster, two nico-lab servers
pytest tests/test_hcp_cluster_tenant_networks.py -s    # hosted cluster, one nico-lab server
pytest tests/test_cluster_metallb_scale.py -s          # hosted cluster, then a worker added: two nico-lab servers
pytest tests/test_vsna_nvlink.py -s                 # about 50 min; not in -m smoke

# By marker
pytest -m hcp -s
pytest -m bmaas -s
pytest -m templates -s                    # network schema / attachment templates
pytest -m hostcfg -s                       # ClusterType host_agent + networkOperatorProfile
pytest -m tenantvpc -s                     # tenant VPCs, networks, subnets, project attachments

# VPC peering — needs MOCK_MODE off and two free nico-lab servers.
# Both tests carry `peering`; only the same-project one carries `smoke`.
pytest -m "peering and not crossorg" -s   # same-project handshake alone
pytest -m peering -s                      # both, incl. the extra IG in E2E_PEER_PROJECT
pytest -m crossorg -s                     # cross-org only
```

`-s` shows print/log output; default per-test timeout is 1800s (`pytest.ini`),
raised to 3600s by a `timeout` marker on the peering, verity EW and
tenant-network instance-group tests, to 5400s on the tenant-network
cluster tests and to 7200s on the MetalLB scale test. It is
wall-clock, so `E2E_DEMO_MODE` confirmation pauses count against it — add
`--timeout=0` for a demo run.

### 3. Token refresh

Every API call goes through `AuthedSession`:

1. **Proactive** — `get_token()` before the request; remints if the cached JWT
   is within `TOKEN_SLACK_SEC` (60s) of expiry (same rule as bash `k0r_token`).
2. **On demand** — if the API returns `401`, invalidate the cache, mint a new
   JWT, and retry the same request once.

Cache file: `/tmp/k0r-token` (`K0R_TOKEN_FILE`). Force a remint:

```bash
rm -f /tmp/k0r-token
```

---

## Prerequisites

- k0rdent-apis playbook has been applied (`ansible-playbook k0rdent-apis.yml`)
  from a checkout carrying **KNF-460** (9b19d635f, network schema / attachment
  templates). Without it the first template create is a 404 from Kong
- Project namespace exists (default `prj-kind-main`)
- CMP can reach Kong (`http://10.200.0.254:30080`) and in-cluster
  `auth` / `mock-oauth2-server` Services (for token minting)
- `prepare-e2e-tests.yml` has registered the HCP host-cluster Secret + ConfigMap
  (required by `ResolveHCPHostCluster` for `nico-hcp` / `netris-hcp-ew`)

Tests **create** missing region-scoped prerequisites (address pools, network
templates, cluster types) and leave them in place. They delete the clusters /
instance groups they create. A lab set up before the move to network templates
needs a one-time manual step first — see [Network templates](#network-templates).

The `security-groups-effective` assertions need a k0rdent-apis build carrying
**KNF-469**. The lab builds from the `/opt/ufo_lab/k0rdent-apis` checkout on the
CMP (see `ansible/k0rdent-apis.yml`), so that checkout decides whether the
endpoint exists. Each SG scenario probes the route once and skips only its
effective steps when it is absent; `test_security_groups_effective.py` skips
whole.

---

## Environment variables

Set automatically by `source …/env`:

| Variable | Default | Meaning |
|---|---|---|
| `API_BASE` / `BASE` | `http://10.200.0.254:30080` | k0rdent-apis Kong URL |
| `E2E_REGION` / `REGION` | `local` | Region path segment |
| `PROJECT` | `kind-main` | Tenant project id |
| `E2E_PEER_PROJECT` | `acme-main` | Second project, in a **different org**, for the cross-org peering test |
| `E2E_ORG` | `kind` | Organization of `PROJECT`, whose quota assignments the network quota tests read and write |
| `KUBECONFIG` | `/root/.kube/config` | Cluster for CR asserts + token mint |
| `K0R_TOKEN_FILE` | `/tmp/k0r-token` | JWT cache (mode 0600) |
| `TOKEN_SLACK_SEC` | `60` | Re-mint if expiring within N seconds |
| `K0R_NAMESPACE` | `k0rdent-apis` | Namespace of `auth` / `mock-oauth2-server` |
| `K0R_LOGIN_EMAIL` | `admin@kind.test` | Login initiate email |
| `K0R_LOGIN_CLIENT_ID` | `operator-portal` | OAuth client id |
| `K0R_LOGIN_REDIRECT_URI` | `$API_BASE/…/auth/callback` | OAuth redirect |
| `E2E_DIR` | `…/k0rdent-apis/e2e` | Suite root |
| `E2E_RUN_ID` | random 8-hex | Short run id stamped into every test-created resource `id` |
| `E2E_FABRIC_BACKEND` | lab's `sdn_provider` | `netris` or `verity`; gates the east-west tests. Unset skips all of them |
| `E2E_VERITY_BACKEND` | `verity-ewf` | The UFO backend *instance* carrying the Spectrum-X config — a key under `backends.fabric` in `ufo_conf.yaml`, not a driver name |

Override before `source` or after, e.g. `export PROJECT=my-project`.

Resource ids for clusters, instance groups, and security groups are
`{test-name-without-test_}-{kind}-{run_id}` (≤63 chars), e.g.
`hcp-cluster-vpc-security-groups-cluster-a1b2c3d4`. Shared globals
(address pools, cluster types) keep stable names and are never deleted.

---

## What each test does

| Test | Marker | Summary |
|---|---|---|
| `test_hcp_cluster.py` | `smoke`, `hcp` | Ensure address pools, cluster types and the single-replica HCPConfig; create HCP cluster naming it; wait API `active` + ClusterDeployment Ready; delete |
| `test_hcp_cluster_ew.py` | `smoke`, `hcp` | **netris labs only.** HCP cluster on `netris-hcp-ew`; asserts the cluster owns a netris VPC, that every machine's `NicoNetworkConfig` has resolved `eth-ew*` addresses/routes, and that the netris `LinkAttachment`s reach `Applied` |
| `test_instance_group_ew.py` | `smoke`, `bmaas` | **netris labs only.** Same east-west assertions as above, reached through the instance-group path on the same cluster type |
| `test_hcp_cluster_ew_verity.py` | `smoke`, `hcp` | **verity labs only.** Two-node HCP cluster on `nico-verity-hcp-ew` (Spectrum-X); asserts resolved `eth-ew*` netplan, one `HGXTenantAssignment` per host at `ReconcileReady=True`, and that each `P2P` records the two halves of one /31 matching the rendered addresses |
| `test_hcp_cluster_security_groups.py` | `smoke`, `hcp` | Create cluster; VPC default SG (rules = intra-VPC mesh of the VPC's UFO Subnet CIDRs, no allow-all egress; UFO CR present) + custom SG; cluster SG; UFO CRs; NICo NSG merge + precedence; effective read at every binding stage (`objectKind=cluster`: merge order, attribution, agreement with the NICo NSG); detach and assert rules leave both the NSG and the effective block; teardown |
| `test_instance_group.py` | `smoke`, `bmaas` | Ensure address pools + cluster types; create BMaaS instance group; wait API `active`; delete |
| `test_instance_group_security_groups.py` | `smoke`, `bmaas` | Create IG; VPC default SG (same check as the cluster: seeded from the VPC's subnet CIDRs, KNF-564) + custom SG; IG SG; UFO CRs; NICo NSG merge + precedence; effective read at every binding stage (`objectKind=instance_group`: merge order, attribution, agreement with the NICo NSG); detach and assert rules leave both the NSG and the effective block; teardown |
| `test_cluster_type_host_network_config.py::test_cluster_type_with_host_agent_and_network_operator_profile` | `smoke`, `hostcfg`, `templates` | **verity labs only.** Creates no cluster; seconds. Makes sure the shared ClusterType `nico-verity-hcp-ew-hostcfg` exists, creating it from `cluster-type-nico-verity-hcp-ew-hostcfg.yaml` if the lab lacks it (Verity E/W with `k8s.networkOperatorProfile`; the pool's attachment template sets `host_agent`), reads both back through Kong (`host_agent` resolved from the template) and checks it is listed. Never deletes it |
| `test_cluster_type_host_network_config.py::test_hcp_cluster_hostcfg_create_ready_terminate` | `smoke`, `hostcfg`, `hcp` | **verity labs only; `MOCK_MODE` off.** HCP cluster on the shared `nico-verity-hcp-ew-hostcfg` type; asserts, in order: the NetworkOperatorConfig **is created** as soon as the ClusterDeployment exists (named like it, `spec.clusterName` equal, the type's `spec.profile`; fails fast if the cluster goes `failed` first), then once Ready every pool NetworkBundle carries `spec.host_config` covering the pool's `host_agent` and the NetworkOperatorConfig is still there, then that terminate removes both. The cluster is deleted however the test ends (`try/finally`, like `test_hcp_cluster_ew_verity`), and leftover HGXTenantAssignments from an earlier run are reported before the create |
| `test_network_templates.py` | `smoke`, `templates` | Creates no clusters. Each global ClusterType references its network schema / attachment templates and GET resolves them through Kong (available, content equals the YAML, pool `machineType` in the template's `machineTypes`); the lifecycle on per-run templates built from the lab's `global-default` pool and `nico-lab` MachineType (draft refused as a reference, 409 `CONFLICT_IN_USE` while referenced, deprecation keeps the existing type resolving, hides from lists, is forward only and refuses new references); create-time refusals that read lab objects (pool prefix window, unknown MachineType). Network quotas (KNF-637), skipped where the deployed k0rdent-apis lacks them: copies the `nico` template into a project network schema and checks that `PROJECT`'s `vpc_count`, `network_count` and `subnet_count` counters go up, then down again after the delete (direction only; enforcement is not needed or checked). To read the counters it gives `PROJECT` roomy limits of its own for the test, so it skips a project that already holds limits of its own. CRUD and the rest are upstream's `test_network_templates_crud.py` |
| `test_security_groups_effective.py` | `smoke` | `security-groups-effective` negatives (422 on missing/unknown `objectKind`/`objectId`, 404 on an unknown or cross-kind id) and the `vpc` arm against a materialized VPC. Creates nothing, needs no cluster — run it first to confirm Kong routes the path |
| `test_vpc_peering_intra_project.py` | `smoke`, `peering` | Cluster + IG in one project (provisioned concurrently); peer their nico VPCs both ways; assert the UFO `VpcPeering` CRs, that one side alone programs nothing, and that the mutual pair collapses onto exactly one NICo `VPCPeering`. Then both teardown rounds (below) |
| `test_vpc_peering_inter_project.py` | `peering`, `crossorg` | The same scenario across two orgs — cluster in `kind-main` (org `kind`) ↔ IG in `acme-main` (org `acme`); additionally asserts `spec.remote.namespace` and that neither side is listed under the other's VPC |
| `test_tenant_vpc_networks.py` | `smoke`, `tenantvpc` | **KNF-690; creates no machine; minutes.** A VPC of the project's own (`creating` → `active`, no `ownerKind`, backend `nico`), get/list (and `owner=tenant`), PATCH (empty description clears); an `l3vpn` network in it (`vpcId`, the `?vpcId=` and `?vpc=` filters, PATCH) and the network refusals (no `vpcId`, `l2vpn`, `mtu`, unknown `vpcId`: 400/422, nothing written); a subnet from the routable `global-public` pool with `allocateGateway` (CIDR inside the pool, gateway = last usable address), get/list, a body with `cidr` refused, the same subnet id on a second network refused (409 `CONFLICT_DUPLICATE`); the VPC's default security group seeded from the UFO Subnet's CIDR, and gone with the last subnet; VPC delete refused while it has a network and network delete while it has a subnet (409 `CONFLICT_IN_USE`); teardown subnet → network → VPC to 404. See [Tenant VPCs](#tenant-vpcs-networks-and-project-attachments) |
| `test_instance_group_tenant_networks.py` | `smoke`, `bmaas`, `tenantvpc` | **KNF-690.** VPC → `l3vpn` network → subnet → project network attachment (the lab pool's NIC layout moved onto the tenant network) → instance group on `nico-hcp` whose pool links the attachment; asserts the group is `active`, echoes the link and owns no VPC, each instance runs with an address from the subnet, and subnet, network, attachment and VPC deletes are refused while in use (409 `CONFLICT_IN_USE`); teardown IG → attachment → subnet → network → VPC. Skips until the deployment serves project attachments |
| `test_cluster_tenant_networks.py` | `tenantvpc` | **KNF-692; `MOCK_MODE` off; two nico-lab servers.** VPC → `node` network + subnet with the project attachment, and `vip` network + subnet without a gateway, which no attachment uses → standalone cluster on `nico-standalone` whose pools link the attachment and whose `vipSubnetRef` names the VIP subnet by its link. Asserts the create refusals (`vipSubnetRef` left out, without project attachments, unknown, or the node subnet), the create and GET's `vipSubnetRef` `{subnet}` and pool links; while it lives a PATCH of `vipSubnetRef` (409 `CONFLICT_IMMUTABLE`), a second cluster on the VIP subnet, an attachment on the VIP network and the deletes of both subnets, both networks, the attachment and the VPC (409 `CONFLICT_IN_USE`, each by its message); the ClusterDeployment's endpoint VIP is the subnet's first usable address and the bundles sit on the tenant network; `active` + ClusterDeployment Ready, no VPC or network of its own, the tenant VPC's effective security groups; deleting it removes its bundles and leaves the tenant objects. See [Tenant VPCs](#tenant-vpcs-networks-and-project-attachments) |
| `test_hcp_cluster_tenant_networks.py` | `hcp`, `tenantvpc` | **KNF-692; `MOCK_MODE` off; one nico-lab server.** VPC → `l3vpn` network → subnet → project attachment → hosted cluster on `nico-hcp` whose pool links it. Asserts the link in the create and the GET, a bundle on the tenant network only, `active` + ClusterDeployment Ready, no VPC or network of its own, a Ready worker on an API outside the subnet, and a pod's logs and exec, which need the konnectivity port (8132) and fail on their own when it is closed; deleting it leaves the tenant objects. See [Tenant VPCs](#tenant-vpcs-networks-and-project-attachments) |
| `test_cluster_metallb_scale.py` | `hcp`, `tenantvpc` | **`MOCK_MODE` off; two nico-lab servers. Expected to fail (strict xfail) until k0rdent-apis is fixed.** Hosted cluster on `nico-hcp-metallb` (metallb on) whose pool links a project attachment, so it has no LoadBalancer subnet: neither `metallb-static-<rid>` nor `metallb-bgppeers-<rid>` after the create, after a worker is added, or after the delete, and the tenant objects stay. Today the scale applies the second one. Skips when the worker could not have made it for any cluster (no MetalLB template name, FRR-K8s off, no BGP AS number, no gateway reported). See [Tenant VPCs](#tenant-vpcs-networks-and-project-attachments) |
| `test_vsna_nvlink.py` | `nvlink` | A VM takes 2 of a host's 4 GPUs through a `VirtServerNicAttachment` and keeps them over a restart, another VM takes them over, then they go back to the host; checked in UFO, CAPN and the NICo REST API. See [below](#vms-gpus-over-nvlink) |

**Every test that deletes a cluster or instance group also asserts its
materialized networking went with it** (`helpers/materialized_networking.py`):
the VPC rows it owns and, in the project namespace, the UFO `Vpc`, `Network`,
`Subnet` and `NetworkBundle` objects behind them, recorded while it was active.
Terminate derives what to delete from the ClusterType's resolved networking, so
a templated type that resolved as `{}` would leave all of it behind while the
owner's own 404 still came back. Only CRs that existed at the snapshot are
asserted, so it holds under `MOCK_MODE` too.

Do not run these against the same project in parallel — they share address
pools / network templates / cluster types. Per-run resource ids (test name + `E2E_RUN_ID`) avoid
collisions across sequential runs; use a distinct `PROJECT` for true parallel
suites.

The peering tests have two extra requirements:

- **`MOCK_MODE` must be off** (`lab-inject.sh mock off`). Under mock,
  `VPCPeeringCreate` returns before applying anything, so no UFO `VpcPeering`
  CR exists and every CR assertion fails. Closing exactly that gap is the point
  of these tests.
- **Two available `nico-lab` servers.** A cluster and an instance group are
  alive simultaneously (they are POSTed together so provisioning overlaps, then
  awaited together; teardown is batched the same way). Every other scenario
  needs only one.

`crossorg` is a *narrowing* marker, not an exclusion: both peering tests carry
`peering`, so `-m peering` runs both. Use `-m "peering and not crossorg"` to skip
the cross-org one. Only the same-project test carries `smoke`, so the default
`-m smoke` run never provisions in the peer project.

**Both teardown paths run in every peering test.** A peering can only be torn
down once, so the two paths need two pairs — and both run against one cluster +
IG, since the owners are what cost a provision:

1. **Delete the peerings.** The tenant path where a peering is withdrawn
   directly; the only place the NICo `VPCPeering`'s removal is observable.
2. **Delete the owners**, with a second pair declared and never deleted by hand.
   Deleting the IG must take only its own side (row tombstoned + UFO CR removed)
   and leave the counterpart's row and CR dangling at a VPC that no longer
   exists; deleting the cluster must then take the survivor **with it**. Covers
   both terminate implementations — the IG path waits for its `Vpc`s, the
   cluster path does not.

The two tests are identical in flow and differ only in which project the
instance group goes in.

### Host agent and network operator profile

`test_cluster_type_host_network_config.py` covers two ClusterType settings that
end up in UFO objects of their own, on a Verity east-west type (helpers in
`helpers/host_network_config.py`; the values live in the YAML under
`scenarios/templates/global/`, not in Python):

- `host_agent` (`enabled`, `template`) in a pool's network attachment becomes the
  pool's NetworkBundle `spec.host_config`: the hosts provisioned from it get the
  ufo-host-agent and a HostConfig seeded from the cluster-scoped
  `HostConfigTemplate` named by `template` (`default-vm-v1` ships with UFO). A
  ClusterType is all-inline or all-templated, so with the lab's templated types
  it is set in the attachment template; `nico-verity-hcp-ew-hostcfg` reuses
  `nico-lab-verity-ew`, which already sets it. The API and the CRD default what a
  template leaves out (`enabled` is true), so the tests check the value *covers*
  the template's, not that it equals it.
- `k8s.networkOperatorProfile` makes the create workflow apply a UFO
  `NetworkOperatorConfig` named like the cluster's ClusterDeployment (same
  `spec.clusterName`), which terminate deletes. The workflow applies it right after
  the ClusterDeployment and rolls it back if the cluster then fails, so the test
  checks it is created as soon as the ClusterDeployment exists, not only after the
  wait for `active`. The API does not check that the
  profile exists and UFO reports an unresolved one in the config's status, so the
  test names `e2e-network-operator-profile`: the lab has none, and no Network
  Operator is delivered into a lab VM.

Both tests skip unless `E2E_FABRIC_BACKEND` is `verity` (see below). The cluster
test additionally needs:

- **`MOCK_MODE` off** (`lab-inject.sh mock off`). Under mock the workflow applies
  neither the NetworkBundle's `host_config` nor the NetworkOperatorConfig, so
  those assertions fail rather than pass. The ClusterType test needs no cluster
  and works either way.
- **One available `nico-lab` server** (one node, unlike the two-node verity test:
  there is no cross-node path to prove here).
- A **single-replica HCPConfig**. The API requires a cluster on an hcp type
  without `opConfig.hcp` to name one, and the seeded `small` / `medium` / `large`
  run 3 replicas, which a single-node management cluster cannot place (422
  `INSUFFICIENT_CAPACITY`, `TOO_FEW_NODES`). `ensure_hostcfg_prereqs` creates
  `e2e-single-replica` (`global/hcp-config-single-replica.yaml`).
- **A Control Platform open to the project's organization.** The management
  platform admits no organization until an operator sets its
  `allowedOrganizations` (422 `ORGANIZATION_NOT_PERMITTED`), and its single
  LoadBalancer address lets only one HCP cluster exist at a time (422
  `INSUFFICIENT_CAPACITY`, `loadBalancerAddresses`) — do not overlap HCP runs.
- A `nico-verity-hcp-ew-hostcfg` entry in `kcm-system/hcp-host-clusters`, which
  `prepare-e2e-tests.yml` creates from `e2e_hcp_cluster_type_ids`.

The ClusterType and HCPConfig are shared and never deleted, by either test. To
change either, delete the type (no cluster may use it) and rerun: `ensure_exists`
never replaces an existing object. The ClusterType test therefore creates the
type only on a lab that lacks it; on any later run it reads the existing one
back.

### VMs' GPUs over NVLink

`test_vsna_nvlink.py` starts no VM: it writes the `VirtServerNicAttachment` a VM
provider would. It skips unless UFO has that CRD and every NICo machine has 4
GPUs. The simulator's mock gives each server `nico_core_mock_gpus_per_machine`
(4 by default). A lab deployed with an older inventory has 1 per server, kept in
the mock's state file even after the inventory is rendered again: raise the GPU
count there with the mock stopped, or the test skips.
It also needs a CAPN and a nico-core-mock that report NVLink status, one
available `nico-lab` server, `MOCK_MODE` off, and a Control Platform open to the
project's organization with `settings.loadBalancerAddresses` above its default of
1, which Traefik's Service already uses. It also needs a `nico-hcp-nvlink` entry
in `kcm-system/hcp-host-clusters`, which `prepare-e2e-tests.yml` creates from
`e2e_hcp_cluster_type_ids`.

For the takeover it serves a temporary webhook on 127.0.0.1 that holds one UFO
write open (`helpers/held_update.py`): UFO must not call the second VM `Attached`
while it is taking the GPUs away. Without that the two overlap for milliseconds.

### East-west tests are per-backend

The three east-west tests assert on CRs only one fabric backend produces —
netris `LinkAttachment`s, or verity `HGXTenantAssignment`s — so each skips
unless `E2E_FABRIC_BACKEND` matches. The env file sets it from the lab's own
`sdn_provider`, so `-m smoke` runs the right one with no flags; unset skips all
three rather than guessing. If you see an east-west test skip on a lab you
expected it to run on, check that value first — `grep E2E_FABRIC_BACKEND
/opt/ufo_simulator/venvs/e2e/env`.

The verity test additionally needs:

- **`MOCK_MODE` off.** It asserts real UFO and verity CRs; under mock the
  workflow synthesizes outcomes and neither the `HGXTenantAssignment` nor the
  `P2P` exists.
- **Two available `nico-lab` servers**, since it runs `nodeCount: 2` to give
  itself a cross-node path. Same caveat as the peering tests.
- A `nico-verity-hcp-ew` entry in `kcm-system/hcp-host-clusters`, which
  `prepare-e2e-tests.yml` creates from `e2e_hcp_cluster_type_ids`.

Note `ensure_*_prereqs` only *creates*. After editing a cluster-type or
network-template YAML, delete the object from the API by hand or the run
silently uses the old one — see below.

### Network templates

The global ClusterTypes reference network schema / attachment templates
(k0rdent-apis KNF-460) instead of declaring networking inline; the files and
their dependency order are in
[`../scenarios/templates/global/README.md`](../scenarios/templates/global/README.md).

**One-time step on a lab set up before this change.** It still holds
`nico-hcp`, `netris-hcp-ew` (and on verity labs `nico-verity-hcp-ew`) with
inline networking under the same ids, and `ensure_exists` never replaces them.
`test_network_templates.py` fails on exactly this, naming the type. Delete them
once (no cluster or instance group may still use them) and the next run
recreates them on templates:

```bash
cd /opt/ufo_lab/ufo-simulator/ansible
source ./k0r.sh                       # k0r_token (README-k0rdent-apis.md §1)
export API_BASE=$BASE TOKEN=$(k0r_token)
K0R=../k0rdent-apis/scripts/k0r.sh
PROJECT= $K0R delete compute/cluster-types nico-hcp
PROJECT= $K0R delete compute/cluster-types netris-hcp-ew
PROJECT= $K0R delete compute/cluster-types nico-verity-hcp-ew   # verity labs
```

**Changing a template.** Templates cannot change after create — only their
`status` moves, forward — and cannot be deleted while referenced. Delete in
reverse order (same shell setup as above), then rerun:

```bash
PROJECT= $K0R delete compute/cluster-types netris-hcp-ew
PROJECT= $K0R delete networking/network-schema-templates/nico-netris-ew/network-attachment-templates nico-lab-netris-ew
PROJECT= $K0R delete networking/network-schema-templates nico-netris-ew
```

A `409 CONFLICT_IN_USE` means something still references it: a live cluster or
instance group on the type, or another ClusterType or attachment template on
the template.

### Tenant VPCs, networks and project attachments

The `tenantvpc` tests cover k0rdent-apis **KNF-690** and **KNF-692**: a tenant creates a VPC
of the project's own, `l3vpn` networks in it and subnets carved from a shared
address pool, one object at a time, and attaches an instance group's nodes to
them through a project-level network attachment, and then a cluster's. Each object has its own
lifecycle: a create returns `201` `creating` and settles `active`, a delete is
refused with `409 CONFLICT_IN_USE` while something holds the object, and
nothing cascades. The tests therefore tear down child first, each delete
waiting for the `404` before the next, in a `finally` that tolerates `404` (a
failed step still cleans up). Shared code is in `helpers/tenant_networks.py`,
and for the clusters in `helpers/node_network.py` and `helpers/clusters.py`.

All need:

- A k0rdent-apis build with tenant VPC create. On an older build `POST
  …/networking/vpcs` is a 404/405 and the test **skips**.
- **`MOCK_MODE` off.** The CRUD test reads the UFO Subnet behind the subnet to
  check the VPC's default security group (as the security-group tests do); the
  instance-group test reads the addresses NICo reports for each instance.

`test_tenant_vpc_networks.py` creates no machine and takes minutes. Its subnet
comes from `global-public`, the routable pool the suite ensures, because
`gateway` is set only from a routable pool; it takes the pool's smallest block
(`maxPrefixLength`, /28).

`test_instance_group_tenant_networks.py` additionally needs:

- **Project network attachments** served by the deployment (`GET
  …/networking/network-attachments`), and instance groups that can link one
  without `networkSchemaRef`. Until then it **skips**: before creating anything
  when the route is a 404/405, or after the VPC, network, subnet and attachment
  (which its teardown removes) when the instance-group create is refused with a
  422 naming `networkSchemaRef`.
- **One available `nico-lab` server.** It reads
  `…/infrastructure/servers?machineTypeName=nico-lab&status=available` and
  skips when fewer are free than the group's size; when the inventory cannot be
  read it goes ahead.
- As long as `test_instance_group.py`, plus a few minutes for the tenant
  objects; its `timeout` marker allows 3600s.

What it takes from the lab is discovered, not configured. The ClusterType, node
pool and size come from `instance_group/instance-group.yaml` (`nico-hcp`, pool
`default`, size 1). GET on that ClusterType gives the pool's machine type and its
resolved NIC layout (from the `nico-lab` attachment template: `enp1s0`, DHCP, on
`net-nico`); the project attachment is that layout with `connectToNetwork.name`
set to the tenant network's id and any subnet reference set to the tenant
subnet's id. The subnet copies the address pool and prefix length of the
schema's subnet on that network (`sub-nico`: `global-default`, /27). It skips
when the layout spans more than one network, the network is not `evpn`/`l3vpn`,
or the pool is not `active` or has no free block of that length.

The attachment names the tenant network and subnet by id, and the layout
grammar caps such an id at 26 characters, so those two ids are
`igtn-net-<run_id>` and `igtn-sn-<run_id>` rather than the usual
`{test}-{kind}-{run_id}`.

`test_hcp_cluster_tenant_networks.py` (KNF-692) puts a hosted cluster on them. It
needs one available `nico-lab` server and a Control Platform with a free
LoadBalancer address, and no VIP subnet or BGP speaker: the API is on the Control
Platform. The workers leave the VPC for it, on 6443 and 8132. Where security
groups are enforced, both ports have to be open in UFO's NICo backend config
(`securityGroups.defaultRules`); a lab on the NICo mock enforces none.

`test_cluster_metallb_scale.py` needs two available servers, and a workflow worker
that would make MetalLB peers for a cluster that has MetalLB:
`k0rdent_apis_metallb_catalog_service_template` in `ansible/k0rdent-apis.yml`
gives it the template name it wants, a placeholder. An `xpassed` (reported as a
failure, the marker is strict) means the scale is fixed: remove the marker.

`test_cluster_tenant_networks.py` (KNF-692) puts a standalone cluster on the
same kind of objects and names its control-plane VIP subnet. It additionally
needs:

- **Clusters that link project network attachments** (a k0rdent-apis build
  carrying KNF-692). On an older build the first create is refused with a 422
  saying a cluster cannot link a project attachment, and the test **skips**
  after its tenant objects, which its teardown removes.
- **The `nico-standalone` ClusterType**, which `ensure_standalone_prereqs`
  creates from `global/cluster-type-nico-standalone.yaml` and never deletes. Only
  a type that defines `k8s.controlPlane.vipSubnet` takes `vipSubnetRef`, and a hosted
  control plane defines none. It uses the `nico` templates, pools
  `control-plane` and `workers` on `nico-lab`, and the lab's
  `cluster-nico-0-0-0-main` ClusterTemplate. A standalone control plane on NICo
  announces its VIP over BGP, so the worker needs `DEFAULT_NICO_BGP_LOCAL_ASN`.
- **Two available `nico-lab` servers**, one per pool, checked as for the
  instance-group test.
- **The CMP's tenant BGP speaker** (`ansible/tenant-bgp.yml`, see the root
  README). The management cluster reaches a standalone control plane only at its
  VIP, which the node announces over BGP to its default gateway, on a bridge lab
  the CMP. Without it the cluster stays `creating` and the test fails at the
  wait for `active`, after every other check.

It builds two networks in the VPC: `node`, whose subnet copies the pool and
length of the schema's subnet as above and which the attachment connects to,
and `vip`, which no attachment uses, whose subnet takes the pool's smallest
block (`maxPrefixLength`) without a gateway. A VIP subnet must sit on a network
no attachment uses, since an interface on a network can take an address from
any of its subnets; reserve no gateway; and be in a VPC the control-plane pool
connects to. Naming the node subnet as `vipSubnetRef` is refused for its gateway
when it has one, and otherwise because the attachment uses its network.

The refusals that only need the cluster's rows (the PATCH, a second cluster,
the attachment on the VIP network, the in-use deletes) run right after the
create, before the cluster comes up; so do the ClusterDeployment's endpoint VIP
and the bundles, which the create workflow writes early. The tenant ids take
the stem `cltn` (`cltn-net-<run_id>`, `cltn-vipsn-<run_id>`, …) for the same
reason as above.

---

## Layout

```
e2e/
  conftest.py          # fixtures; RefreshingBearerAuth
  pytest.ini
  requirements.txt
  helpers/
    api.py             # REST create/get/delete / VPC+cluster/IG SG bind
    auth.py            # Python k0r_login/k0r_token (mint + cache)
    names.py           # per-run resource ids ({test}-{kind}-{run_id})
    k8s.py             # list/get CRs; find UFO/NICo peering objects by label + owner
    materialized_networking.py  # snapshot an owner's VPCs + UFO objects; assert gone after delete
    host_network_config.py      # ClusterType host_agent / networkOperatorProfile: expectations from the YAML, NetworkBundle + NetworkOperatorConfig reads
    held_update.py     # hold one update of a CR open with a temporary webhook, to test a race
    nico.py            # read-only NICo REST: GPUs per machine, an instance's NVLink interfaces
    secgroups.py       # SG lifecycle, one rule vocabulary, effective-read asserts
    tenant_networks.py # tenant VPC / network / subnet / project attachment lifecycle, child-first teardown
    node_network.py    # one tenant VPC, network, subnet and attachment for a cluster's node pools
    clusters.py        # cluster lifecycle waits, worker scale, the NetworkBundles behind one
    workload.py        # the workload cluster itself: nodes, a pod's logs and exec
    vpc_peering.py     # shared peering handshake (provision, CR/backend asserts)
    vsna.py            # VirtServerNicAttachments and the host's GPU -> partition list in UFO, CAPN and NICo
    steps.py           # numbered runtime STEP progress (pytest -s)
    wait.py            # await_predicate / await_api_state(s) / await_api_absent(s)
  tests/
    test_cluster_type_host_network_config.py
    test_hcp_cluster.py
    test_hcp_cluster_security_groups.py
    test_instance_group.py
    test_instance_group_security_groups.py
    test_instance_group_tenant_networks.py
    test_network_templates.py
    test_security_groups_effective.py
    test_tenant_vpc_networks.py
    test_vpc_peering_intra_project.py
    test_vpc_peering_inter_project.py
    test_vsna_nvlink.py
```

`helpers/secgroups.py` holds everything both SG scenarios share. Its
`rule_fingerprint` is the one vocabulary the four surfaces are compared in — the
API security group, the UFO `SecurityGroup` CR, the NICo `NetworkSecurityGroup`
CR, and `security-groups-effective` each spell a rule differently, so a second
copy that drifted would silently compare nothing.

`helpers/vpc_peering.py` holds the handshake shared by the intra- and
inter-project peering tests — provision cluster + IG, declare both halves,
assert UFO/NICo objects, tear down. `_declare_both_sides` is the shared
declaration; `run_handshake` (round 1, delete the peerings) and
`run_owner_teardown` (round 2, delete the owners) each wrap it with one teardown
path, and `peer_cluster_with_instance_group` runs both in turn. Round 2 passes
`suffix="2"` so its pair does not reuse round 1's now-tombstoned ids.

Templates live under [`../scenarios/templates`](../scenarios/templates):

```
scenarios/templates/
  global/                              # shared; ensure, never tear down
    address-pool-global-*.yaml
    network-schema-template-*.yaml     # networking the cluster types reference
    network-attachment-template-*.yaml #   (nested under a schema template)
    cluster-type-*.yaml
  hcp_cluster/                         # test_hcp_cluster.py + vpc peering tests
    cluster.yaml
  hcp_cluster_security_groups/         # test_hcp_cluster_security_groups.py
    cluster.yaml
    security-group-*.yaml
    vpc-security-groups.yaml
  instance_group/                      # test_instance_group.py + vpc peering tests
    instance-group.yaml
  instance_group_security_groups/      # test_instance_group_security_groups.py
    instance-group.yaml
    security-group-*.yaml
  vpc_peering/                         # test_vpc_peering_{intra,inter}_project.py
    peering.yaml
  vsna_nvlink/                         # test_vsna_nvlink.py
    cluster.yaml
```

The peering tests deliberately reuse the `hcp_cluster` and `instance_group`
bodies rather than keeping their own copies, so those two are no longer
single-consumer — edit them with that in mind.

---

## Troubleshooting

| Symptom | Check |
|---|---|
| `k0r_login: …` / mint failure | `kubectl -n k0rdent-apis get svc auth mock-oauth2-server`; `KUBECONFIG` reaches the CMP cluster |
| Tests skipped (`API_BASE required`) | `source` the env file; confirm `echo $API_BASE` |
| `401` mid-run | Should auto-remint once; if it persists, check kube access for `k0r_login` |
| Cluster stuck `creating` / timeout | Lab capacity, NICo inventory, UFO/NetworkBundle events in `prj-$PROJECT` |
| `no host cluster registered for ClusterType "nico-hcp"` | Re-run `ansible-playbook prepare-e2e-tests.yml`; check `kubectl -n kcm-system get cm hcp-host-clusters -o yaml` |
| `ClusterType … has networkSchemaRef=None` | The lab still holds the pre-template ClusterType — [Network templates](#network-templates), one-time step |
| Template create `404` (Kong "no Route matched") | The lab's k0rdent-apis predates KNF-460; rebuild from main |
| `materialized networking of … not torn down` | Terminate left the listed objects behind; check the owner's terminate workflow (`scripts/temporal-workflow-logs.py`) and UFO controller logs |
| SG attach `409 CONFLICT_IN_USE` | Wait for VPC/cluster `active` before the next binding write (tests already poll) |
| Peering DELETE `409 CONFLICT_IN_USE` | DELETE is a CAS over `state IN ('active','failed')`; against a row still `creating` it refuses and the row keeps its direction. Settle first (the tests already do) |
| Peering create `409` "already peered" | The previous run's row is not tombstoned yet — `uq_vpc_peering_direction` is partial on `deleted_at IS NULL`, so a direction frees only at tombstone, not at the 204 |
| UFO `VpcPeering` CR never appears | `MOCK_MODE` is on — the workflow returns before `ApplyUFOVpcPeering`. `lab-inject.sh mock off` |
| Backend `VPCPeering` never appears | Only one side is declared. A one-sided peering programs no fabric by design; both mutual CRs must exist |
| `tenantvpc` test skipped: "does not create tenant VPCs" / "does not serve project network attachments" | The lab's k0rdent-apis checkout predates that part of KNF-690; rebuild from a checkout carrying it |
| Tenant VPC DELETE `409 CONFLICT_IN_USE` naming its default security group | The default group goes with the VPC's last subnet, asynchronously; the tests retry the delete until it is gone. If it stays, check the group's delete workflow |

Optional wipe of leftovers in the project namespace:

```bash
../scripts/force-wipe-ns.sh prj-kind-main
```

---

## Design notes

| Piece | Choice |
|---|---|
| Runner | pytest + pytest-timeout |
| HTTP | requests + PyYAML |
| Auth | Python `helpers/auth.py` (port of k0r_login/k0r_token) |
| K8s | kubernetes Python client |

Not used here: Chainsaw/KUTTL (weak REST create path), bats, upstream Go Ginkgo.
