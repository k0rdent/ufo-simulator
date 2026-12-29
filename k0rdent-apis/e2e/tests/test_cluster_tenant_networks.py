"""A standalone cluster on tenant networks, naming its control-plane VIP subnet.

k0rdent-apis KNF-692 (``docs/specs/2026-12-24-knf-692-clusters-on-tenant-networks-design.md``):
a cluster's node pools link a project network attachment, as an instance group's
can (KNF-690), and the create names the tenant subnet that holds the
control-plane VIP (``vipSubnetRef: {subnet}``, the subnet's link), since such a
cluster carves no subnet.
On the lab, through the API:

  * a VPC of the project's own with two ``l3vpn`` networks: ``node``, with a
    subnet from the address pool the lab's ClusterType uses for the NIC and the
    project network attachment that puts the pool's NIC on it, and ``vip``,
    which no attachment connects to, with a subnet created without a gateway.
    A VIP subnet must sit on a network no attachment uses (an interface on a
    network can take an address from any of its subnets), reserve no gateway,
    and be in a VPC the control-plane pool connects to;
  * creates refused before anything is written, each leaving no cluster:
    ``vipSubnetRef`` left out while the ClusterType defines one (422),
    ``vipSubnetRef`` with pools on the ClusterType's own networking (422), a
    ``vipSubnetRef`` the project does not have (422), and the node subnet as
    ``vipSubnetRef`` (422 for its gateway when it has one, else 409
    ``CONFLICT_IN_USE`` naming the attachment, whose network it is on);
  * a cluster on ``nico-standalone`` whose pools link the attachment, with no
    ``networkSchemaRef``, naming the VIP subnet: the create shows
    ``vipSubnetRef`` as ``{subnet}`` and each pool's link;
  * while it lives, each refused with 409 and the guard's own message: a PATCH
    carrying ``vipSubnetRef`` (``CONFLICT_IMMUTABLE``); a second cluster naming
    the VIP subnet, an attachment connecting to the VIP network, and deleting
    the VIP subnet, the attachment, the node subnet, either network and the
    VPC (``CONFLICT_IN_USE``). They need only the cluster's rows, so they run
    before the cluster is up;
  * the worker takes the VIP from the named subnet: the ClusterDeployment's
    ``controlPlane.standalone.endpoint.vip`` is the subnet's first usable
    address, and each pool's NetworkBundle connects its NIC to the tenant
    network's UFO Network only;
  * the cluster is ``active`` and its ClusterDeployment Ready; the GET shows
    ``vipSubnetRef`` and the links, it owns no VPC and no network, and its
    effective security groups are the tenant VPC's, with no group of its own;
  * deleting it removes its bundles and leaves the tenant objects ``active``;
    the attachment, the subnets, the networks and the VPC then delete one at a
    time.

What the lab provides is discovered, not hard-coded:

  * ClusterType: ``nico-standalone`` (``global/cluster-type-nico-standalone.yaml``,
    created by ``ensure_standalone_prereqs``), pools ``control-plane`` and
    ``workers``, one node each, on the ``nico`` templates. Only a type that
    defines ``k8s.controlPlane.vipSubnet`` takes ``vipSubnetRef``; a hosted control
    plane defines none.
  * Machine type and NIC layout: the pools as GET resolves them from their
    attachment template (``nico-lab``: ``enp1s0``, DHCP, on ``net-nico``), moved
    onto the tenant node network as ``test_instance_group_tenant_networks``
    moves it.
  * Address pool: the ClusterType schema's subnet on that network
    (``sub-nico``: ``global-default``, /27, gateway as the lab's); the VIP
    subnet takes the pool's smallest block (``maxPrefixLength``).

Skips: no API_BASE; the deployment serves no project network attachments,
creates no tenant VPCs, or cannot link a project attachment from a cluster;
the layout cannot be mapped onto one tenant network; no usable address pool;
fewer free servers of the pools' machine type than the cluster's nodes.

LAB: the CMP must run its tenant BGP speaker (ansible/tenant-bgp.yml), the peer
the control-plane node announces its VIP to; without it the cluster never
leaves `creating`.

MOCK BOUNDARY: the wiring assertions read the ClusterDeployment and UFO objects
and the cluster must come up on the fabric, so MOCK_MODE must be off.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any

import pytest

from conftest import auth_configured, ensure_global_prereqs, ensure_standalone_prereqs, load_scenario_template
from helpers import api, k8s, secgroups, wait
from helpers import tenant_networks as tn
from helpers.names import resource_id, stamp_id
from helpers.steps import Steps

pytestmark = [
    pytest.mark.tenantvpc,
    # 90 minutes, overriding pytest.ini's 1800s: the cluster's create and delete
    # are each allowed 1800s, as in test_hcp_cluster, and the tenant objects'
    # creates and deletes come on top.
    pytest.mark.timeout(5400),
    pytest.mark.skipif(not auth_configured(), reason="API_BASE required"),
]

_SCENARIO = "cluster_tenant_networks"
# The node network and subnet ids are written into the attachment layout, where
# the grammar caps a local id at 26 characters, so the four tenant network and
# subnet ids take this short stem rather than the test name: cltn-vipnet-<run_id>
# is at most 28 characters, and it is never written into a layout.
_SHORT_STEM = "test_cltn"
_ALL = {"limit": 500}
# As test_hcp_cluster.
_CLUSTER_TIMEOUT = 1800
_CLUSTER_INTERVAL = 15
# The ClusterDeployment and the bundles appear early in the create workflow:
# on kof2 both within about a minute of the create.
_RENDER_TIMEOUT = 300


def _last_segment(link: str) -> str:
    return link.rstrip("/").rsplit("/", 1)[-1]


def _ids(items: list[dict[str, Any]]) -> list[str]:
    return [item.get("id") for item in items]


def _cluster_bundles(kube, ns: str, rid: str) -> list[dict[str, Any]]:
    """The UFO NetworkBundles of a cluster: nb-<rid>-<pool>, where rid is the
    compressed cluster uid its ClusterDeployment is named after (cd-<rid>)."""
    items = k8s.list_custom(kube, group=tn.UFO_GROUP, version=tn.UFO_VERSION, plural="networkbundles", namespace=ns)
    return [b for b in items.get("items", []) if b["metadata"]["name"].startswith(f"nb-{rid}-")]


def _first_usable(cidr: str) -> str:
    net = ipaddress.ip_network(cidr)
    return str(net.network_address) if net.prefixlen >= net.max_prefixlen - 1 else str(net.network_address + 1)


def _assert_refused(resp, what: str, status: int, reason: str, message: str) -> None:
    """A refusal: the status, the reason, and the guard's own message, read
    decoded (an id quoted in it is escaped in resp.text)."""
    assert resp.status_code == status, f"{what}: want {status}, got {resp.status_code}: {resp.text[:500]}"
    assert tn.error_reason(resp) == reason, f"{what}: want reason {reason}: {resp.text[:500]}"
    assert message in tn.error_message(resp), f"{what}: want {message!r} in the message: {resp.text[:500]}"


def _cancel_in_flight(session, url: str, log: Steps) -> None:
    """A cluster is deleted only from a settled state (``active`` or
    ``failed``): cancel a create or update still running, so the teardown's
    delete, retried while refused ``CONFLICT_STATE``, goes through once the
    cancel settles. Best effort: never masks the test's own failure."""
    try:
        resp = api.get(session, url)
        if resp.status_code != 200:
            return
        cluster = resp.json()
        execution = (cluster.get("operation") or {}).get("executionId")
        if cluster.get("state") not in ("creating", "updating") or not execution:
            return
        cancelled = session.post(f"{url}/cancel", json={"executionId": execution}, timeout=60)
        log.info(f"teardown: cancel {_last_segment(url)} ({cluster.get('state')}): {cancelled.status_code}")
    except Exception as exc:  # noqa: BLE001 -- never mask the test's failure
        print(f"cleanup: cancel {url}: {exc!r}")


def _assert_delete_in_use(session, url: str, what: str, message: str) -> None:
    resp = tn.assert_delete_refused_in_use(session, url, what)
    assert message in tn.error_message(resp), (
        f"DELETE {what}: want {message!r} in the message: {resp.text[:500]}"
    )


def test_cluster_on_tenant_network(session, api_base, region, project, run_id, request):
    """VPC -> node and VIP networks and subnets -> project attachment -> a
    standalone cluster on it naming the VIP subnet; refusals; teardown."""
    log = Steps("Standalone cluster on tenant networks, naming its VIP subnet")
    log.info(f"run_id={run_id} project={project}")

    vpc_id = resource_id(request.node.name, "vpc", run_id=run_id)
    att_id = resource_id(request.node.name, "att", run_id=run_id)
    vip_att_id = resource_id(request.node.name, "vipatt", run_id=run_id)
    cluster_id = resource_id(request.node.name, "cluster", run_id=run_id)
    second_id = resource_id(request.node.name, "cluster2", run_id=run_id)
    net_id = resource_id(_SHORT_STEM, "net", run_id=run_id)
    sn_id = resource_id(_SHORT_STEM, "sn", run_id=run_id)
    vip_net_id = resource_id(_SHORT_STEM, "vipnet", run_id=run_id)
    vip_sn_id = resource_id(_SHORT_STEM, "vipsn", run_id=run_id)
    missing_sn_id = resource_id(_SHORT_STEM, "nosn", run_id=run_id)

    vpcs = api.region_url(api_base, region, tn.VPCS, project)
    networks = api.region_url(api_base, region, tn.NETWORKS, project)
    attachments = api.region_url(api_base, region, tn.NETWORK_ATTACHMENTS, project)
    clusters = api.region_url(api_base, region, "compute/clusters", project)
    vpc_url = f"{vpcs}/{vpc_id}"
    net_url = f"{networks}/{net_id}"
    sn_url = f"{net_url}/subnets/{sn_id}"
    vip_net_url = f"{networks}/{vip_net_id}"
    vip_sn_url = f"{vip_net_url}/subnets/{vip_sn_id}"
    att_url = f"{attachments}/{att_id}"
    vip_att_url = f"{attachments}/{vip_att_id}"
    cluster_url = f"{clusters}/{cluster_id}"
    second_url = f"{clusters}/{second_id}"

    log.step("ensure global prereqs and the nico-standalone ClusterType (never deleted)")
    ensure_global_prereqs(session, api_base, region)
    ensure_standalone_prereqs(session, api_base, region)
    log.ok()

    log.step(f"probe GET {tn.NETWORK_ATTACHMENTS} (project network attachments)")
    served, resp = tn.route_served(session, attachments)
    if not served:
        pytest.skip(
            f"the deployed k0rdent-apis does not serve project network attachments "
            f"(GET {tn.NETWORK_ATTACHMENTS}: {resp.status_code}); KNF-690 has not reached it"
        )
    api.raise_for_status(resp)
    log.ok("served")

    # --------------------------------------------------------- lab discovery
    cluster_yaml = load_scenario_template(_SCENARIO, "cluster.yaml")
    ct_link = cluster_yaml["clusterType"]
    log.step(f"read ClusterType {ct_link}: pools, machine type, NIC layout, subnet")
    ct = api.get_json(session, f"{api_base}{ct_link}")
    assert (ct.get("k8s") or {}).get("controlPlane", {}).get("vipSubnet"), (
        f"ClusterType {ct.get('id')} defines no k8s.controlPlane.vipSubnet; a cluster on project "
        f"attachments takes vipSubnetRef only from a type that does"
    )
    pools = {p.get("id"): p for p in ct.get("nodePools") or []}
    wanted = [entry["id"] for entry in cluster_yaml["nodePools"]]
    assert set(wanted) <= set(pools), f"ClusterType {ct.get('id')} pools {sorted(pools)}, the body lists {wanted}"
    layouts, machine_types = [], []
    for pool_id in wanted:
        node_pool = pools[pool_id]
        assert node_pool.get("machineType") and node_pool.get("networkAttachment"), (
            f"pool {pool_id} resolves machineType={node_pool.get('machineType')!r}, "
            f"networkAttachment={node_pool.get('networkAttachment')!r}"
        )
        layouts.append(node_pool["networkAttachment"])
        if node_pool["machineType"] not in machine_types:
            machine_types.append(node_pool["machineType"])
    if any(layout != layouts[0] for layout in layouts):
        pytest.skip(f"the pools of {ct.get('id')} use different NIC layouts; one attachment stands in for one")
    try:
        layout, schema_nets, schema_subs = tn.retarget_attachment(layouts[0], network_id=net_id, subnet_id=sn_id)
    except ValueError as exc:
        pytest.skip(f"the pools' layout cannot move onto a tenant subnet: {exc}")
    if len(schema_nets) != 1 or len(schema_subs) > 1:
        pytest.skip(
            f"the pools' layout connects networks {sorted(schema_nets)} and subnets {sorted(schema_subs)}; "
            f"one tenant network and subnet can stand in for one of each"
        )
    schema = ct.get("networkSchema") or {}
    schema_net_id = next(iter(schema_nets))
    schema_net = next((n for n in schema.get("networks") or [] if n.get("id") == schema_net_id), {})
    if (schema_net.get("type"), (schema_net.get("evpn") or {}).get("type")) != ("evpn", "l3vpn"):
        pytest.skip(f"the layout's network {schema_net_id} is not evpn/l3vpn, the only kind a tenant VPC takes")
    want_sub = next(iter(schema_subs), None)
    schema_sub = next(
        (
            s
            for s in schema.get("subnets") or []
            if (s.get("id") == want_sub if want_sub else s.get("network") == schema_net_id)
        ),
        None,
    )
    if not schema_sub or not schema_sub.get("addressPool") or not schema_sub.get("prefixLength"):
        pytest.skip(f"ClusterType {ct.get('id')} declares no pool-allocated subnet on {schema_net_id}")
    pool_link = schema_sub["addressPool"]
    node_prefix = int(schema_sub["prefixLength"])
    # A schema subnet has its gateway unless it turns it off; the tenant subnet's
    # is opt-in, so mirror the lab's for the nodes.
    node_gateway = schema_sub.get("gateway") is not False
    log.ok(f"machineTypes={machine_types}; {schema_net_id}/{schema_sub['id']} -> {net_id}/{sn_id}; /{node_prefix} from {pool_link}")

    log.step(f"address pool {pool_link} is active, with room for the node and VIP subnets")
    resp = api.get(session, f"{api_base}{pool_link}")
    if resp.status_code != 200 or resp.json().get("state") != "active":
        pytest.skip(f"no address pool usable for the tenant subnets: GET {pool_link}: {resp.status_code} {resp.text[:200]}")
    addr_pool = resp.json()
    vip_prefix = int(addr_pool.get("maxPrefixLength") or 28)
    for length in sorted({node_prefix, vip_prefix}):
        free = tn.pool_capacity_left(session, api_base, region, addr_pool["id"], length)
        if free == 0:
            pytest.skip(f"no address pool usable for the tenant subnets: {addr_pool['id']} has no free /{length}")
    log.ok(f"{addr_pool['id']} {addr_pool.get('prefixes')}; node /{node_prefix}, VIP /{vip_prefix}")

    size = sum(int(entry.get("nodeCount") or 1) for entry in cluster_yaml["nodePools"])
    mt_names = sorted({_last_segment(mt) for mt in machine_types})
    log.step(f"free {', '.join(mt_names)} servers for {size} node(s)")
    if len(mt_names) == 1:
        available = tn.available_servers(session, api_base, region, mt_names[0])
        if available is not None and available < size:
            pytest.skip(f"not enough free {mt_names[0]} servers: {available} available, the cluster needs {size}")
        log.ok("inventory not readable; going ahead" if available is None else f"{available} available")
    else:
        log.ok("pools on several machine types; going ahead")

    log.step("ensure clean slate (leftovers of a run that reused E2E_RUN_ID)")
    leftovers = tn.Teardown(session)
    for url, what, timeout in (
        (vpc_url, f"vpc {vpc_id}", tn.GONE_TIMEOUT),
        (net_url, f"network {net_id}", tn.GONE_TIMEOUT),
        (vip_net_url, f"network {vip_net_id}", tn.GONE_TIMEOUT),
        (sn_url, f"subnet {sn_id}", tn.GONE_TIMEOUT),
        (vip_sn_url, f"subnet {vip_sn_id}", tn.GONE_TIMEOUT),
        (att_url, f"network attachment {att_id}", tn.GONE_TIMEOUT),
        (vip_att_url, f"network attachment {vip_att_id}", tn.GONE_TIMEOUT),
        (second_url, f"cluster {second_id}", _CLUSTER_TIMEOUT),
        (cluster_url, f"cluster {cluster_id}", _CLUSTER_TIMEOUT),
    ):
        leftovers.add(url, what, timeout=timeout)
    left = leftovers.run(log)
    assert not left, f"leftovers of an earlier run could not be removed: {left}"
    log.ok()

    teardown = tn.Teardown(session)
    try:
        # ----------------------------------------- VPC, networks and subnets
        log.step(f"POST VPC {vpc_id}, wait active")
        resp = session.post(vpcs, json={"id": vpc_id, "displayName": f"e2e {vpc_id}"}, timeout=60)
        if resp.status_code in tn.NOT_SERVED:
            pytest.skip(
                f"the deployed k0rdent-apis does not create tenant VPCs (POST {tn.VPCS}: "
                f"{resp.status_code}); it predates KNF-690"
            )
        if resp.status_code in (200, 201):
            teardown.add(vpc_url, f"vpc {vpc_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        tn.await_active(session, vpc_url, f"vpc {vpc_id}", steps=log)

        created_networks = {}
        for nid, nurl in ((net_id, net_url), (vip_net_id, vip_net_url)):
            log.step(f"POST network {nid} (l3vpn in {vpc_id}), wait active")
            resp = session.post(networks, json=tn.network_body(vpc_id, nid), timeout=60)
            if resp.status_code in (200, 201):
                teardown.add(nurl, f"network {nid}")
            assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
            created_networks[nid] = tn.await_active(session, nurl, f"network {nid}", steps=log)

        subnets = {}
        for sid, nurl, surl, length, gateway in (
            (sn_id, net_url, sn_url, node_prefix, node_gateway),
            (vip_sn_id, vip_net_url, vip_sn_url, vip_prefix, False),
        ):
            log.step(f"POST subnet {sid}: /{length} from {addr_pool['id']}, allocateGateway={gateway}, wait active")
            resp = session.post(
                f"{nurl}/subnets",
                json={"id": sid, "addressPool": pool_link, "prefixLength": length, "allocateGateway": gateway},
                timeout=60,
            )
            if resp.status_code in (200, 201):
                teardown.add(surl, f"subnet {sid}")
            assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
            subnet = tn.await_active(session, surl, f"subnet {sid}", steps=log)
            cidr = ipaddress.ip_network(subnet.get("cidr") or "")
            assert cidr.prefixlen == length and any(
                cidr.subnet_of(ipaddress.ip_network(p)) for p in addr_pool.get("prefixes") or []
            ), f"subnet {sid}: cidr {cidr} is not a /{length} of {addr_pool['id']} {addr_pool.get('prefixes')}"
            subnets[sid] = subnet
            log.ok(f"cidr={cidr} gateway={subnet.get('gateway')}")
        vip_cidr = subnets[vip_sn_id]["cidr"]
        assert not subnets[vip_sn_id].get("gateway"), f"the VIP subnet reserves a gateway: {subnets[vip_sn_id]}"

        # ----------------------------------------------------------- attachment
        log.step(f"POST network attachment {att_id}: {', '.join(mt_names)}, pool layout on {net_id}")
        resp = session.post(
            attachments,
            json={"id": att_id, "displayName": f"e2e {att_id}", "machineTypes": machine_types, "networkAttachment": layout},
            timeout=60,
        )
        if resp.status_code in (200, 201):
            teardown.add(att_url, f"network attachment {att_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        att_link = resp.json().get("selfLink") or f"/v1/regions/{region}/projects/{project}/{tn.NETWORK_ATTACHMENTS}/{att_id}"
        log.ok(att_link)

        def sublink(network: str, subnet: str) -> str:
            return f"/v1/regions/{region}/projects/{project}/{tn.NETWORKS}/{network}/subnets/{subnet}"

        vip_link = sublink(vip_net_id, vip_sn_id)
        want_vip = {"subnet": vip_link}
        want_links = {pool_id: {"attachment": att_link} for pool_id in wanted}

        def body(cid: str, vip: str | None, linked: bool = True) -> dict[str, Any]:
            """A cluster create; vip is the link vipSubnetRef names, or None to leave it out."""
            out = stamp_id(cluster_yaml, cid)
            out["nodePools"] = [
                {**entry, "networkAttachmentRef": {"attachment": att_link}} if linked else dict(entry)
                for entry in cluster_yaml["nodePools"]
            ]
            if vip is not None:
                out["vipSubnetRef"] = {"subnet": vip}
            return out

        def refused_create(what: str, cid: str, payload: dict[str, Any], status: int, reason: str, message: str):
            resp = session.post(clusters, json=payload, timeout=60)
            if resp.status_code in (200, 201):
                teardown.add(f"{clusters}/{cid}", f"cluster {cid} (wrongly accepted)", timeout=_CLUSTER_TIMEOUT)
            _assert_refused(resp, what, status, reason, message)
            left = api.get(session, f"{clusters}/{cid}")
            assert left.status_code == 404, f"{what}: a refused create left cluster {cid}: {left.status_code}"
            return resp

        # ------------------------------------------------ refused creates
        log.step("creates refused before anything is written")
        resp = session.post(clusters, json=body(cluster_id, None), timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(cluster_url, f"cluster {cluster_id} (wrongly accepted)", timeout=_CLUSTER_TIMEOUT)
        if resp.status_code == 422 and "cannot link" in tn.error_message(resp):
            pytest.skip(
                "the deployed k0rdent-apis cannot link a project network attachment from a cluster yet: "
                f"{tn.error_message(resp)[:300]}"
            )
        _assert_refused(resp, "vipSubnetRef left out", 422, "INVALID_ARGUMENT", "vipSubnetRef is required")
        assert api.get(session, cluster_url).status_code == 404, "vipSubnetRef left out: a refused create left a cluster"
        refused_create(
            "vipSubnetRef with pools on the ClusterType's networking", cluster_id, body(cluster_id, vip_link, linked=False),
            422, "INVALID_ARGUMENT", "vipSubnetRef is accepted only when the node pools link project network attachments",
        )
        refused_create(
            "a vipSubnetRef the project does not have", cluster_id, body(cluster_id, sublink(vip_net_id, missing_sn_id)),
            422, "INVALID_ARGUMENT", f'vipSubnetRef.subnet: the project has no subnet "{missing_sn_id}"',
        )
        if subnets[sn_id].get("gateway"):
            refused_create(
                "the node subnet, which reserves a gateway, as vipSubnetRef", cluster_id, body(cluster_id, sublink(net_id, sn_id)),
                422, "INVALID_ARGUMENT", f'vipSubnetRef: subnet "{sn_id}" reserves gateway address',
            )
        else:
            refused_create(
                "the node subnet as vipSubnetRef", cluster_id, body(cluster_id, sublink(net_id, sn_id)),
                409, "CONFLICT_IN_USE",
                f'vipSubnetRef: subnet "{sn_id}" sits on network "{net_id}", which network attachment(s) "{att_id}" use',
            )
        log.ok()

        # ------------------------------------------------------------ cluster
        log.step(f"POST cluster {cluster_id} on {ct_link}: pools linking {att_id}, vipSubnetRef {vip_sn_id}")
        resp = session.post(clusters, json=body(cluster_id, vip_link), timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(cluster_url, f"cluster {cluster_id}", timeout=_CLUSTER_TIMEOUT)
        assert resp.status_code in (200, 201), f"{resp.status_code}: {resp.text[:500]}"
        created = resp.json()
        cluster_uid = created["uid"]
        assert created.get("vipSubnetRef") == want_vip, f"create: vipSubnetRef={created.get('vipSubnetRef')!r}, want {want_vip}"
        assert not created.get("networkSchemaRef"), created.get("networkSchemaRef")
        got_links = {p.get("id"): p.get("networkAttachmentRef") for p in created.get("nodePools") or []}
        assert got_links == want_links, f"create: networkAttachmentRef per pool {got_links}, want {want_links}"
        log.ok(f"accepted ({resp.status_code}), uid={cluster_uid}")

        # ------------------------------------- refused while the cluster lives
        log.step("PATCH vipSubnetRef refused (409 CONFLICT_IMMUTABLE)")
        resp = session.patch(cluster_url, json={"vipSubnetRef": {"subnet": sublink(net_id, sn_id)}}, timeout=60)
        _assert_refused(resp, "PATCH vipSubnetRef", 409, "CONFLICT_IMMUTABLE", "vipSubnetRef is immutable")
        assert api.get_json(session, cluster_url).get("vipSubnetRef") == want_vip, "a refused PATCH changed vipSubnetRef"
        log.ok()

        log.step("a second cluster on the VIP subnet, and an attachment on its network, refused (409 CONFLICT_IN_USE)")
        refused_create(
            "a second cluster naming the VIP subnet", second_id, body(second_id, vip_link),
            409, "CONFLICT_IN_USE", f'vipSubnetRef: subnet "{vip_sn_id}" is in use by cluster(s) "{cluster_id}"',
        )
        vip_layout, _, _ = tn.retarget_attachment(layouts[0], network_id=vip_net_id, subnet_id=vip_sn_id)
        resp = session.post(
            attachments,
            json={"id": vip_att_id, "machineTypes": machine_types, "networkAttachment": vip_layout},
            timeout=60,
        )
        if resp.status_code in (200, 201):
            teardown.add(vip_att_url, f"network attachment {vip_att_id} (wrongly accepted)")
        _assert_refused(
            resp, "an attachment connecting to the VIP subnet's network", 409, "CONFLICT_IN_USE",
            f'networkAttachment names a network that holds a subnet cluster(s) "{cluster_id}" use for their control-plane VIP',
        )
        assert api.get(session, vip_att_url).status_code == 404, "a refused attachment create left an attachment"
        log.ok()

        log.step("deletes refused while the cluster holds them (409 CONFLICT_IN_USE)")
        _assert_delete_in_use(session, vip_sn_url, f"subnet {vip_sn_id}",
                              f'subnet "{vip_sn_id}" is in use: cluster(s) "{cluster_id}" use it for their control-plane VIP')
        _assert_delete_in_use(session, att_url, f"network attachment {att_id}",
                              f'network attachment "{att_id}" is in use: cluster(s) "{cluster_id}" link it')
        _assert_delete_in_use(session, sn_url, f"subnet {sn_id}",
                              f'subnet "{sn_id}" is in use: cluster(s) "{cluster_id}" link a network attachment on its network')
        _assert_delete_in_use(session, net_url, f"network {net_id}", f'network "{net_id}" has 1 dependent subnet(s)')
        _assert_delete_in_use(session, vip_net_url, f"network {vip_net_id}", f'network "{vip_net_id}" has 1 dependent subnet(s)')
        _assert_delete_in_use(session, vpc_url, f"vpc {vpc_id}", f'vpc "{vpc_id}" still has 2 network(s)')
        log.ok("VIP subnet, attachment, node subnet, both networks and the VPC all refused")

        # --------------------------------------- what the worker rendered
        kube = k8s.api_client(os.environ.get("KUBECONFIG"))
        ns = k8s.project_namespace(project)
        vip = _first_usable(vip_cidr)
        log.step(f"the ClusterDeployment's control-plane endpoint is {vip}, the first usable address of {vip_cidr}")
        cd = wait.await_predicate(
            lambda: k8s.find_cluster_deployment(kube, ns, slug=cluster_id, uid=cluster_uid),
            timeout=_RENDER_TIMEOUT,
            interval=_CLUSTER_INTERVAL,
            desc=f"ClusterDeployment of {cluster_id}",
            steps=log,
            log_every=2,
        )
        endpoint = ((((cd.get("spec") or {}).get("config") or {}).get("controlPlane") or {}).get("standalone") or {}).get("endpoint") or {}
        assert endpoint.get("vip") == vip, (
            f"ClusterDeployment {cd['metadata']['name']} controlPlane.standalone.endpoint={endpoint!r}, want vip {vip}"
        )
        log.ok(cd["metadata"]["name"])
        rid = cd["metadata"]["name"].removeprefix("cd-")

        net_cr = tn.ufo_network_name(created_networks[net_id]["uid"])
        log.step(f"each pool's NetworkBundle connects its NIC to {net_cr} ({net_id}) only")
        bundles = wait.await_predicate(
            lambda: (lambda found: found if len(found) == len(wanted) else None)(_cluster_bundles(kube, ns, rid)),
            timeout=_RENDER_TIMEOUT,
            interval=_CLUSTER_INTERVAL,
            desc=f"{len(wanted)} NetworkBundle(s) nb-{rid}-*",
            steps=log,
            log_every=2,
        )
        for bundle in bundles:
            ethernets = ((bundle.get("spec") or {}).get("networkv2") or {}).get("ethernets") or {}
            nets = {(e.get("connectToNetwork") or {}).get("name") for e in ethernets.values() if e.get("connectToNetwork")}
            assert nets == {net_cr}, (
                f"NetworkBundle {bundle['metadata']['name']} connects {sorted(n for n in nets if n)}, want only {net_cr}"
            )
        log.ok(", ".join(b["metadata"]["name"] for b in bundles))

        # ------------------------------------------------------------- active
        log.step("wait for cluster API state=active")
        try:
            cluster_obj = wait.await_api_state(
                lambda: api.get_json(session, cluster_url),
                "active",
                what=f"cluster {cluster_id}",
                timeout=_CLUSTER_TIMEOUT,
                interval=_CLUSTER_INTERVAL,
                steps=log,
                log_every=2,
            )
        except AssertionError as exc:
            raise AssertionError(
                f"{exc}\nThe management cluster reaches a standalone control plane only at its VIP {vip}, which "
                f"the node announces over BGP to its default gateway: on a bridge lab that is the CMP, which "
                f"needs ansible/tenant-bgp.yml (vtysh -c 'show ip route bgp' should list {vip}/32)"
            ) from None

        log.step(f"wait for ClusterDeployment Ready in {ns}")

        def _cd_ready():
            found = k8s.find_cluster_deployment(kube, ns, slug=cluster_id, uid=cluster_uid)
            return found if found and k8s.cluster_deployment_ready(found) else None

        wait.await_predicate(
            _cd_ready, timeout=_CLUSTER_TIMEOUT, interval=_CLUSTER_INTERVAL,
            desc="ClusterDeployment Ready", steps=log, log_every=2,
        )

        log.step("the GET shows vipSubnetRef and the links; the cluster owns no VPC or network")
        assert cluster_obj.get("vipSubnetRef") == want_vip, f"GET: vipSubnetRef={cluster_obj.get('vipSubnetRef')!r}, want {want_vip}"
        assert not cluster_obj.get("networkSchemaRef"), cluster_obj.get("networkSchemaRef")
        got_links = {p.get("id"): p.get("networkAttachmentRef") for p in cluster_obj.get("nodePools") or []}
        assert got_links == want_links, f"GET: networkAttachmentRef per pool {got_links}, want {want_links}"
        owned = secgroups.owner_vpcs(
            session, api_base, region, project, owner_kind="cluster", owner_uid=cluster_uid, backend=None,
        )
        assert owned == [], f"a cluster on a project attachment creates no VPC, but owns {_ids(owned)}"
        owned_nets = [
            n for n in api.list_items(session, networks, params=_ALL)
            if n.get("ownerKind") == "cluster" and n.get("ownerId") == cluster_uid
        ]
        assert owned_nets == [], f"a cluster on a project attachment creates no network, but owns {_ids(owned_nets)}"
        vip_subnet = api.get_json(session, f"{api_base}{vip_link}")
        assert (vip_subnet.get("state"), vip_subnet.get("cidr")) == ("active", vip_cidr), f"the VIP subnet: {vip_subnet}"
        log.ok()

        log.step("its effective security groups are the tenant VPC's, with no group of its own")
        eff = api.get_json(
            session,
            f"{api.region_url(api_base, region, 'networking/security-groups-effective', project)}"
            f"?objectKind=cluster&objectId={cluster_id}",
        )
        assert [b.get("id") for b in eff.get("vpcs") or []] == [vpc_id], f"effective blocks: {eff}"
        block = eff["vpcs"][0].get("securityGroups") or []
        assert not [g for g in block if g.get("source") == "cluster"], f"the cluster has a group of its own: {block}"
        vpc_groups = api.get_json(session, vpc_url).get("securityGroups") or []
        assert [g.get("id") for g in block if g.get("source") == "vpc"] == vpc_groups, f"the VPC's block: {block}"
        log.ok(f"{vpc_id}: {vpc_groups}")

        # ------------------------------------------------------------ teardown
        log.step(f"DELETE cluster {cluster_id}")
        deleted = api.delete(session, cluster_url)
        assert deleted.status_code in (202, 204), deleted.text
        wait.await_api_absent(
            lambda: None if api.get(session, cluster_url).status_code == 404 else True,
            timeout=_CLUSTER_TIMEOUT,
            interval=_CLUSTER_INTERVAL,
            desc=f"cluster {cluster_id} deleted",
            steps=log,
            log_every=2,
        )
        log.step("its NetworkBundles are gone; the tenant objects stay active")
        wait.await_predicate(
            lambda: True if not _cluster_bundles(kube, ns, rid) else None,
            timeout=tn.GONE_TIMEOUT, interval=10, desc=f"bundles nb-{rid}-* gone", steps=log,
        )
        for url, what in ((vpc_url, f"vpc {vpc_id}"), (net_url, f"network {net_id}"), (vip_net_url, f"network {vip_net_id}"),
                          (sn_url, f"subnet {sn_id}"), (vip_sn_url, f"subnet {vip_sn_id}")):
            state = api.get_json(session, url).get("state")
            assert state == "active", f"the cluster's delete moved {what} to {state!r}"
        assert api.get(session, att_url).status_code == 200, f"the cluster's delete removed network attachment {att_id}"
        log.ok()

        for url, what in (
            (att_url, f"network attachment {att_id}"),
            (vip_sn_url, f"subnet {vip_sn_id}"),
            (sn_url, f"subnet {sn_id}"),
            (vip_net_url, f"network {vip_net_id}"),
            (net_url, f"network {net_id}"),
            (vpc_url, f"vpc {vpc_id}"),
        ):
            log.step(f"DELETE {what}")
            status = tn.delete_and_await_gone(session, url, what, steps=log)
            assert status in (202, 204), f"DELETE {what}: {status}"
            log.ok()
        log.done()
    finally:
        for url in (cluster_url, second_url):
            _cancel_in_flight(session, url, log)
        left = teardown.run(log)
        if left:
            print(f"cleanup: left behind: {left}")
