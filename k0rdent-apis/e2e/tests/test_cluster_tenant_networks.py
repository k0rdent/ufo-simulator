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
from helpers import api, clusters, k8s, node_network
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


def _first_usable(cidr: str) -> str:
    net = ipaddress.ip_network(cidr)
    return str(net.network_address) if net.prefixlen >= net.max_prefixlen - 1 else str(net.network_address + 1)


def _assert_refused(resp, what: str, status: int, reason: str, message: str) -> None:
    """A refusal: the status, the reason, and the guard's own message, read
    decoded (an id quoted in it is escaped in resp.text)."""
    assert resp.status_code == status, f"{what}: want {status}, got {resp.status_code}: {resp.text[:500]}"
    assert tn.error_reason(resp) == reason, f"{what}: want reason {reason}: {resp.text[:500]}"
    assert message in tn.error_message(resp), f"{what}: want {message!r} in the message: {resp.text[:500]}"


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

    net = node_network.NodeNetwork(
        session, api_base, region, project, test_name=request.node.name, short_stem=_SHORT_STEM, run_id=run_id,
    )
    vip_att_id = resource_id(request.node.name, "vipatt", run_id=run_id)
    cluster_id = resource_id(request.node.name, "cluster", run_id=run_id)
    second_id = resource_id(request.node.name, "cluster2", run_id=run_id)
    vip_net_id = resource_id(_SHORT_STEM, "vipnet", run_id=run_id)
    vip_sn_id = resource_id(_SHORT_STEM, "vipsn", run_id=run_id)
    missing_sn_id = resource_id(_SHORT_STEM, "nosn", run_id=run_id)

    clusters_url = api.region_url(api_base, region, clusters.CLUSTERS, project)
    vip_net_url = f"{net.networks}/{vip_net_id}"
    vip_sn_url = f"{vip_net_url}/subnets/{vip_sn_id}"
    vip_att_url = f"{net.attachments}/{vip_att_id}"
    cluster_url = f"{clusters_url}/{cluster_id}"
    second_url = f"{clusters_url}/{second_id}"

    log.step("ensure global prereqs and the nico-standalone ClusterType (never deleted)")
    ensure_global_prereqs(session, api_base, region)
    ensure_standalone_prereqs(session, api_base, region)
    log.ok()

    log.step(f"probe GET {tn.NETWORK_ATTACHMENTS} (project network attachments)")
    node_network.require_attachments_served(session, api_base, region, project)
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
    wanted = [entry["id"] for entry in cluster_yaml["nodePools"]]
    plan = node_network.discover(session, api_base, ct, wanted)
    log.ok(f"machineTypes={plan.machine_types}; /{plan.prefix_length} from {plan.pool_link}")

    log.step(f"address pool {plan.pool_link} has room for the node and VIP subnets")
    vip_prefix = int(plan.pool.get("maxPrefixLength") or 28)
    node_network.require_free_prefixes(session, api_base, region, plan, {plan.prefix_length, vip_prefix})
    log.ok(f"{plan.pool['id']} {plan.pool.get('prefixes')}; node /{plan.prefix_length}, VIP /{vip_prefix}")

    size = sum(int(entry.get("nodeCount") or 1) for entry in cluster_yaml["nodePools"])
    log.step(f"free {', '.join(plan.machine_type_ids)} servers for {size} node(s)")
    node_network.require_free_servers(session, api_base, region, plan, size, steps=log)

    log.step("ensure clean slate (leftovers of a run that reused E2E_RUN_ID)")
    leftovers = tn.Teardown(session)
    for url, what, timeout in (
        *((url, what, tn.GONE_TIMEOUT) for url, what in net.objects()[:2]),
        (vip_net_url, f"network {vip_net_id}", tn.GONE_TIMEOUT),
        *((url, what, tn.GONE_TIMEOUT) for url, what in net.objects()[2:]),
        (vip_sn_url, f"subnet {vip_sn_id}", tn.GONE_TIMEOUT),
        (vip_att_url, f"network attachment {vip_att_id}", tn.GONE_TIMEOUT),
        (second_url, f"cluster {second_id}", clusters.TIMEOUT),
        (cluster_url, f"cluster {cluster_id}", clusters.TIMEOUT),
    ):
        leftovers.add(url, what, timeout=timeout)
    left = leftovers.run(log)
    assert not left, f"leftovers of an earlier run could not be removed: {left}"
    log.ok()

    teardown = tn.Teardown(session)
    try:
        # ----------------------------------------- VPC, networks and subnets
        net.create(plan, teardown, log)
        net.create_network(vip_net_id, teardown, log)
        vip_subnet = net.create_subnet(plan, vip_net_id, vip_sn_id, vip_prefix, False, teardown, log)
        vip_cidr = vip_subnet["cidr"]
        assert not vip_subnet.get("gateway"), f"the VIP subnet reserves a gateway: {vip_subnet}"

        def sublink(network: str, subnet: str) -> str:
            return f"/v1/regions/{region}/projects/{project}/{tn.NETWORKS}/{network}/subnets/{subnet}"

        vip_link = sublink(vip_net_id, vip_sn_id)
        want_vip = {"subnet": vip_link}
        want_links = {pool_id: {"attachment": net.att_link} for pool_id in wanted}

        def body(cid: str, vip: str | None, linked: bool = True) -> dict[str, Any]:
            """A cluster create; vip is the link vipSubnetRef names, or None to leave it out."""
            out = stamp_id(cluster_yaml, cid)
            if linked:
                out = net.link_pools(out)
            if vip is not None:
                out["vipSubnetRef"] = {"subnet": vip}
            return out

        def refused_create(what: str, cid: str, payload: dict[str, Any], status: int, reason: str, message: str):
            resp = tn.create(session, clusters_url, payload, f"cluster {cid} (wrongly accepted)", teardown, timeout=clusters.TIMEOUT)
            _assert_refused(resp, what, status, reason, message)
            left = api.get(session, f"{clusters_url}/{cid}")
            assert left.status_code == 404, f"{what}: a refused create left cluster {cid}: {left.status_code}"
            return resp

        # ------------------------------------------------ refused creates
        log.step("creates refused before anything is written")
        resp = tn.create(
            session, clusters_url, body(cluster_id, None), f"cluster {cluster_id} (wrongly accepted)", teardown,
            timeout=clusters.TIMEOUT,
        )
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
        if net.subnet.get("gateway"):
            refused_create(
                "the node subnet, which reserves a gateway, as vipSubnetRef", cluster_id, body(cluster_id, sublink(net.net_id, net.sn_id)),
                422, "INVALID_ARGUMENT", f'vipSubnetRef: subnet "{net.sn_id}" reserves gateway address',
            )
        else:
            refused_create(
                "the node subnet as vipSubnetRef", cluster_id, body(cluster_id, sublink(net.net_id, net.sn_id)),
                409, "CONFLICT_IN_USE",
                f'vipSubnetRef: subnet "{net.sn_id}" sits on network "{net.net_id}", which network attachment(s) "{net.att_id}" use',
            )
        log.ok()

        # ------------------------------------------------------------ cluster
        log.step(f"POST cluster {cluster_id} on {ct_link}: pools linking {net.att_id}, vipSubnetRef {vip_sn_id}")
        resp = tn.create(
            session, clusters_url, body(cluster_id, vip_link), f"cluster {cluster_id}", teardown, timeout=clusters.TIMEOUT,
        )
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
        resp = session.patch(cluster_url, json={"vipSubnetRef": {"subnet": sublink(net.net_id, net.sn_id)}}, timeout=60)
        _assert_refused(resp, "PATCH vipSubnetRef", 409, "CONFLICT_IMMUTABLE", "vipSubnetRef is immutable")
        assert api.get_json(session, cluster_url).get("vipSubnetRef") == want_vip, "a refused PATCH changed vipSubnetRef"
        log.ok()

        log.step("a second cluster on the VIP subnet, and an attachment on its network, refused (409 CONFLICT_IN_USE)")
        refused_create(
            "a second cluster naming the VIP subnet", second_id, body(second_id, vip_link),
            409, "CONFLICT_IN_USE", f'vipSubnetRef: subnet "{vip_sn_id}" is in use by cluster(s) "{cluster_id}"',
        )
        vip_layout, _, _ = tn.retarget_attachment(plan.layout, network_id=vip_net_id, subnet_id=vip_sn_id)
        resp = tn.create(
            session, net.attachments,
            {"id": vip_att_id, "machineTypes": plan.machine_types, "networkAttachment": vip_layout},
            f"network attachment {vip_att_id} (wrongly accepted)", teardown,
        )
        _assert_refused(
            resp, "an attachment connecting to the VIP subnet's network", 409, "CONFLICT_IN_USE",
            f'networkAttachment names a network that holds a subnet cluster(s) "{cluster_id}" use for their control-plane VIP',
        )
        assert api.get(session, vip_att_url).status_code == 404, "a refused attachment create left an attachment"
        log.ok()

        log.step("deletes refused while the cluster holds them (409 CONFLICT_IN_USE)")
        _assert_delete_in_use(session, vip_sn_url, f"subnet {vip_sn_id}",
                              f'subnet "{vip_sn_id}" is in use: cluster(s) "{cluster_id}" use it for their control-plane VIP')
        _assert_delete_in_use(session, net.att_url, f"network attachment {net.att_id}",
                              f'network attachment "{net.att_id}" is in use: cluster(s) "{cluster_id}" link it')
        _assert_delete_in_use(session, net.sn_url, f"subnet {net.sn_id}",
                              f'subnet "{net.sn_id}" is in use: cluster(s) "{cluster_id}" link a network attachment on its network')
        _assert_delete_in_use(session, net.net_url, f"network {net.net_id}", f'network "{net.net_id}" has 1 dependent subnet(s)')
        _assert_delete_in_use(session, vip_net_url, f"network {vip_net_id}", f'network "{vip_net_id}" has 1 dependent subnet(s)')
        _assert_delete_in_use(session, net.vpc_url, f"vpc {net.vpc_id}", f'vpc "{net.vpc_id}" still has 2 network(s)')
        log.ok("VIP subnet, attachment, node subnet, both networks and the VPC all refused")

        # --------------------------------------- what the worker rendered
        kube = k8s.api_client(os.environ.get("KUBECONFIG"))
        ns = k8s.project_namespace(project)
        vip = _first_usable(vip_cidr)
        log.step(f"the ClusterDeployment's control-plane endpoint is {vip}, the first usable address of {vip_cidr}")
        cd = clusters.await_deployment(kube, ns, cluster_id, cluster_uid, steps=log)
        endpoint = ((((cd.get("spec") or {}).get("config") or {}).get("controlPlane") or {}).get("standalone") or {}).get("endpoint") or {}
        assert endpoint.get("vip") == vip, (
            f"ClusterDeployment {cd['metadata']['name']} controlPlane.standalone.endpoint={endpoint!r}, want vip {vip}"
        )
        log.ok(cd["metadata"]["name"])
        rid = clusters.rid_of(cd)

        net_cr = tn.ufo_network_name(net.network["uid"])
        log.step(f"each pool's NetworkBundle connects its NIC to {net_cr} ({net.net_id}) only")
        log.ok(", ".join(clusters.await_bundles_on(kube, ns, rid, len(wanted), net_cr, steps=log)))

        # ------------------------------------------------------------- active
        log.step("wait for cluster API state=active")
        try:
            cluster_obj = clusters.await_active(session, cluster_url, f"cluster {cluster_id}", steps=log)
        except AssertionError as exc:
            raise AssertionError(
                f"{exc}\nThe management cluster reaches a standalone control plane only at its VIP {vip}, which "
                f"the node announces over BGP to its default gateway: on a bridge lab that is the CMP, which "
                f"needs ansible/tenant-bgp.yml (vtysh -c 'show ip route bgp' should list {vip}/32)"
            ) from None

        log.step(f"wait for ClusterDeployment Ready in {ns}")
        clusters.await_deployment_ready(kube, ns, cluster_id, cluster_uid, steps=log)

        log.step("the GET shows vipSubnetRef and the links; the cluster owns no VPC or network")
        assert cluster_obj.get("vipSubnetRef") == want_vip, f"GET: vipSubnetRef={cluster_obj.get('vipSubnetRef')!r}, want {want_vip}"
        assert not cluster_obj.get("networkSchemaRef"), cluster_obj.get("networkSchemaRef")
        got_links = {p.get("id"): p.get("networkAttachmentRef") for p in cluster_obj.get("nodePools") or []}
        assert got_links == want_links, f"GET: networkAttachmentRef per pool {got_links}, want {want_links}"
        clusters.assert_owns_no_network(session, api_base, region, project, cluster_uid)
        vip_subnet = api.get_json(session, f"{api_base}{vip_link}")
        assert (vip_subnet.get("state"), vip_subnet.get("cidr")) == ("active", vip_cidr), f"the VIP subnet: {vip_subnet}"
        log.ok()

        log.step("its effective security groups are the tenant VPC's, with no group of its own")
        eff = api.get_json(
            session,
            f"{api.region_url(api_base, region, 'networking/security-groups-effective', project)}"
            f"?objectKind=cluster&objectId={cluster_id}",
        )
        assert [b.get("id") for b in eff.get("vpcs") or []] == [net.vpc_id], f"effective blocks: {eff}"
        block = eff["vpcs"][0].get("securityGroups") or []
        assert not [g for g in block if g.get("source") == "cluster"], f"the cluster has a group of its own: {block}"
        vpc_groups = api.get_json(session, net.vpc_url).get("securityGroups") or []
        assert [g.get("id") for g in block if g.get("source") == "vpc"] == vpc_groups, f"the VPC's block: {block}"
        log.ok(f"{net.vpc_id}: {vpc_groups}")

        # ------------------------------------------------------------ teardown
        log.step(f"DELETE cluster {cluster_id}")
        clusters.delete_and_await_gone(session, cluster_url, f"cluster {cluster_id}", steps=log)
        log.step("its NetworkBundles are gone; the tenant objects stay active")
        clusters.await_bundles_gone(kube, ns, rid, steps=log)
        net.assert_intact()
        for url, what in ((vip_net_url, f"network {vip_net_id}"), (vip_sn_url, f"subnet {vip_sn_id}")):
            state = api.get_json(session, url).get("state")
            assert state == "active", f"the cluster's delete moved {what} to {state!r}"
        log.ok()

        for url, what in ((vip_sn_url, f"subnet {vip_sn_id}"), (vip_net_url, f"network {vip_net_id}")):
            log.step(f"DELETE {what}")
            status = tn.delete_and_await_gone(session, url, what, steps=log)
            assert status in (202, 204), f"DELETE {what}: {status}"
            log.ok()
        net.delete(log)
        log.done()
    finally:
        for url in (cluster_url, second_url):
            clusters.cancel_in_flight(session, url, log)
        left = teardown.run(log)
        if left:
            print(f"cleanup: left behind: {left}")
