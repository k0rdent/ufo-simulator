"""An instance group on a tenant network, through a project network attachment.

k0rdent-apis KNF-690, the design's example end to end on the lab
(``docs/specs/2026-12-24-knf-690-tenant-vpc-networks-design.md``, steps 1-8): a
VPC of the project's own, an ``l3vpn`` network in it, a subnet from the address
pool the lab's ClusterType already uses for that NIC, a project network
attachment that puts the pool's NIC on the tenant network, and an instance group
on the lab's ClusterType whose node pool links that attachment instead of the
ClusterType's own layout. Then:

  * the group is ``active``, its pool echoes the link, and it owns no VPC of its
    own (its nodes sit in the tenant VPC);
  * each instance runs, and the fabric puts its NIC on the tenant objects: the
    group's NetworkBundle connects the NIC to the tenant network's UFO Network,
    and each machine's NicoNetworkConfig names the NICo VPC behind the tenant
    VPC and the NICo VPC prefix behind the tenant subnet (whose prefix is the
    subnet's CIDR); the bundles and configs go with the group;
  * the subnet, the network, the attachment and the VPC each refuse deletion
    while the group holds them (``409 CONFLICT_IN_USE``);
  * teardown, one object at a time: instance group, attachment, subnet,
    network, VPC.

What the lab provides is discovered, not hard-coded:

  * ClusterType, node pool and size: the ``instance_group/instance-group.yaml``
    body ``test_instance_group`` uses (``nico-hcp``, pool ``default``, size 1).
  * Machine type and NIC layout: that pool as GET resolves it from its
    attachment template (``nico-lab``: ``enp1s0``, DHCP, on ``net-nico``). The
    layout is copied with ``connectToNetwork.name`` set to the tenant network id
    and any subnet reference set to the tenant subnet id.
  * Address pool, prefix length and gateway: the ClusterType schema's subnet on
    the network the layout connects (``sub-nico``: ``global-default``, /27).

Skips: no API_BASE; the deployment serves no project network attachments,
creates no tenant VPCs, or cannot yet link an attachment from an instance group;
the pool's layout cannot be mapped onto one tenant network; no usable address
pool; no free server of the pool's machine type.

MOCK BOUNDARY: the wiring assertions read UFO and NICo objects, so MOCK_MODE
must be off (``lab-inject.sh mock off``). The address NICo reports for an
instance is logged, not asserted: a simulated NICo hands out addresses from a
range of its own rather than from the VPC prefix.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any

import pytest

from conftest import auth_configured, ensure_global_prereqs, load_scenario_template
from helpers import api, k8s, secgroups, wait
from helpers import tenant_networks as tn
from helpers.names import resource_id, stamp_id
from helpers.steps import Steps

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.bmaas,
    pytest.mark.tenantvpc,
    # One hour, overriding pytest.ini's 1800s: the instance group's create and
    # delete are each allowed 1800s, as in test_instance_group, and the tenant
    # objects' creates and deletes come on top.
    pytest.mark.timeout(3600),
    pytest.mark.skipif(not auth_configured(), reason="API_BASE required"),
]

_SCENARIO = "instance_group"
# The network and subnet ids are written into the attachment layout, where the
# grammar caps a local id at 26 characters, so they take this short stem rather
# than the test name: igtn-net-<run_id>, at most 25 characters.
_SHORT_STEM = "test_igtn"
_ALL = {"limit": 500}
# As test_instance_group.
_IG_TIMEOUT = 1800
_IG_INTERVAL = 15
# An active group's hosts are provisioned already; this covers NICo reporting
# their interfaces.
_INSTANCE_TIMEOUT = 900


def _last_segment(link: str) -> str:
    return link.rstrip("/").rsplit("/", 1)[-1]


def _ids(items: list[dict[str, Any]]) -> list[str]:
    return [item.get("id") for item in items]


def _ethernet_addresses(instance: dict[str, Any]) -> list[str]:
    return [
        addr
        for iface in instance.get("networkConfiguration") or []
        if iface.get("type") == "ethernet"
        for addr in iface.get("ipAddresses") or []
    ]


_NICO_GROUP = "nico.mirantis.com"
_NICO_VERSION = "v1alpha1"


def _group_bundles(kube, ns: str, ig_uid: str) -> list[dict[str, Any]]:
    """The UFO NetworkBundles of an instance group: nb-<group uid>-<pool>."""
    items = k8s.list_custom(kube, group=tn.UFO_GROUP, version=tn.UFO_VERSION, plural="networkbundles", namespace=ns)
    return [b for b in items.get("items", []) if b["metadata"]["name"].startswith(f"nb-{ig_uid}-")]


def _nico_vpc_id(kube, ns: str, vpc_cr: str) -> str | None:
    """The NICo id of the VPC behind a UFO Vpc: the NICo VPC CR <ns>-<vpc>."""
    cr = k8s.get_custom(kube, group=_NICO_GROUP, version=_NICO_VERSION, plural="vpcs", namespace=ns, name=f"{ns}-{vpc_cr}")
    return ((cr or {}).get("status") or {}).get("id")


def _nico_vpc_prefix(kube, ns: str, subnet_cr: str) -> dict[str, Any] | None:
    """The NICo VPC prefix a UFO Subnet owns."""
    items = k8s.list_custom(kube, group=_NICO_GROUP, version=_NICO_VERSION, plural="vpcprefixes", namespace=ns)
    for item in items.get("items", []):
        for ref in (item.get("metadata") or {}).get("ownerReferences") or []:
            if ref.get("kind") == "Subnet" and ref.get("name") == subnet_cr:
                return item
    return None


def test_instance_group_on_tenant_network(session, api_base, region, project, run_id, request):
    """VPC -> network -> subnet -> project attachment -> instance group on it;
    addresses from the subnet; in-use deletes refused; teardown."""
    log = Steps("Instance group on a tenant network via a project attachment")
    log.info(f"run_id={run_id} project={project}")

    vpc_id = resource_id(request.node.name, "vpc", run_id=run_id)
    att_id = resource_id(request.node.name, "att", run_id=run_id)
    ig_id = resource_id(request.node.name, "ig", run_id=run_id)
    net_id = resource_id(_SHORT_STEM, "net", run_id=run_id)
    sn_id = resource_id(_SHORT_STEM, "sn", run_id=run_id)

    vpcs = api.region_url(api_base, region, tn.VPCS, project)
    networks = api.region_url(api_base, region, tn.NETWORKS, project)
    attachments = api.region_url(api_base, region, tn.NETWORK_ATTACHMENTS, project)
    groups = api.region_url(api_base, region, tn.INSTANCE_GROUPS, project)
    instances_url = api.region_url(api_base, region, tn.INSTANCES, project)
    vpc_url = f"{vpcs}/{vpc_id}"
    net_url = f"{networks}/{net_id}"
    sn_url = f"{net_url}/subnets/{sn_id}"
    att_url = f"{attachments}/{att_id}"
    ig_url = f"{groups}/{ig_id}"

    log.step("ensure global prereqs (address-pools + cluster-types; never deleted)")
    ensure_global_prereqs(session, api_base, region)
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
    ig_yaml = load_scenario_template(_SCENARIO, "instance-group.yaml")
    ct_link = ig_yaml["clusterType"]
    pool_entry = ig_yaml["nodePools"][0]
    size = int(pool_entry.get("size") or 1)

    log.step(f"read ClusterType {ct_link}, pool {pool_entry['nodePool']!r}: machine type, NIC layout, subnet")
    ct = api.get_json(session, f"{api_base}{ct_link}")
    node_pool = next(
        (p for p in ct.get("nodePools") or [] if p.get("id") == pool_entry["nodePool"]), None
    )
    assert node_pool is not None, f"ClusterType {ct.get('id')} has no node pool {pool_entry['nodePool']!r}"
    machine_type = node_pool.get("machineType")
    source_layout = node_pool.get("networkAttachment")
    assert machine_type and source_layout, (
        f"pool {node_pool['id']} resolves machineType={machine_type!r}, "
        f"networkAttachment={source_layout!r}"
    )
    try:
        layout, schema_nets, schema_subs = tn.retarget_attachment(
            source_layout, network_id=net_id, subnet_id=sn_id
        )
    except ValueError as exc:
        pytest.skip(f"pool {node_pool['id']}'s layout cannot move onto a tenant subnet: {exc}")
    if len(schema_nets) != 1 or len(schema_subs) > 1:
        pytest.skip(
            f"pool {node_pool['id']}'s layout connects networks {sorted(schema_nets)} and subnets "
            f"{sorted(schema_subs)}; one tenant network and subnet can stand in for one of each"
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
        pytest.skip(
            f"no address pool usable for the tenant subnet: ClusterType {ct.get('id')} declares no "
            f"pool-allocated subnet on {schema_net_id}"
        )
    pool_link = schema_sub["addressPool"]
    prefix_length = int(schema_sub["prefixLength"])
    # A schema subnet has its gateway unless it turns it off; the tenant
    # subnet's is opt-in, so mirror the lab's.
    allocate_gateway = schema_sub.get("gateway") is not False
    log.ok(
        f"machineType={machine_type}; {schema_net_id}/{schema_sub['id']} -> {net_id}/{sn_id}; "
        f"/{prefix_length} from {pool_link}"
    )

    log.step(f"address pool {pool_link} is active with a free /{prefix_length}")
    resp = api.get(session, f"{api_base}{pool_link}")
    if resp.status_code != 200 or resp.json().get("state") != "active":
        pytest.skip(f"no address pool usable for the tenant subnet: GET {pool_link}: {resp.status_code} {resp.text[:200]}")
    addr_pool = resp.json()
    free = tn.pool_capacity_left(session, api_base, region, addr_pool["id"], prefix_length)
    if free == 0:
        pytest.skip(f"no address pool usable for the tenant subnet: {addr_pool['id']} has no free /{prefix_length}")
    log.ok(f"{addr_pool['id']} {addr_pool.get('prefixes')} free={free}")

    mt_name = _last_segment(machine_type)
    log.step(f"a free {mt_name} server for {size} node(s)")
    available = tn.available_servers(session, api_base, region, mt_name)
    if available is not None and available < size:
        pytest.skip(f"no free {mt_name} server: {available} available, the group needs {size}")
    log.ok("inventory not readable; going ahead" if available is None else f"{available} available")

    log.step("ensure clean slate (leftovers of a run that reused E2E_RUN_ID)")
    leftovers = tn.Teardown(session)
    for url, what, timeout in (
        (vpc_url, f"vpc {vpc_id}", tn.GONE_TIMEOUT),
        (net_url, f"network {net_id}", tn.GONE_TIMEOUT),
        (sn_url, f"subnet {sn_id}", tn.GONE_TIMEOUT),
        (att_url, f"network attachment {att_id}", tn.GONE_TIMEOUT),
        (ig_url, f"instance group {ig_id}", _IG_TIMEOUT),
    ):
        leftovers.add(url, what, timeout=timeout)
    left = leftovers.run(log)
    assert not left, f"leftovers of an earlier run could not be removed: {left}"
    log.ok()

    teardown = tn.Teardown(session)
    try:
        # ------------------------------------------------ VPC, network, subnet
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

        log.step(f"POST network {net_id} (l3vpn in {vpc_id}), wait active")
        resp = session.post(networks, json=tn.network_body(vpc_id, net_id), timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(net_url, f"network {net_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        network = tn.await_active(session, net_url, f"network {net_id}", steps=log)

        log.step(f"POST subnet {sn_id}: /{prefix_length} from {addr_pool['id']}, wait active")
        resp = session.post(
            f"{net_url}/subnets",
            json={
                "id": sn_id,
                "addressPool": pool_link,
                "prefixLength": prefix_length,
                "allocateGateway": allocate_gateway,
            },
            timeout=60,
        )
        if resp.status_code in (200, 201):
            teardown.add(sn_url, f"subnet {sn_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        subnet = tn.await_active(session, sn_url, f"subnet {sn_id}", steps=log)
        cidr = ipaddress.ip_network(subnet.get("cidr") or "")
        assert any(cidr.subnet_of(ipaddress.ip_network(p)) for p in addr_pool.get("prefixes") or []), (
            f"cidr {cidr} lies outside pool {addr_pool['id']} {addr_pool.get('prefixes')}"
        )
        gateway = ipaddress.ip_address(subnet["gateway"]) if subnet.get("gateway") else None
        log.ok(f"cidr={cidr} gateway={gateway}")

        # ----------------------------------------------------------- attachment
        log.step(f"POST network attachment {att_id}: {mt_name}, pool layout on {net_id}")
        att_body = {
            "id": att_id,
            "displayName": f"e2e {att_id}",
            "machineTypes": [machine_type],
            "networkAttachment": layout,
        }
        resp = session.post(attachments, json=att_body, timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(att_url, f"network attachment {att_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        att = resp.json()
        assert att.get("id") == att_id, att
        assert att.get("machineTypes") == [machine_type], att
        assert att.get("networkAttachment") == layout, (
            f"the attachment must keep the layout as written: {att.get('networkAttachment')!r}"
        )
        att_link = att.get("selfLink") or f"/v1/regions/{region}/projects/{project}/{tn.NETWORK_ATTACHMENTS}/{att_id}"
        assert att_link.endswith(f"/projects/{project}/{tn.NETWORK_ATTACHMENTS}/{att_id}"), att_link
        assert api.get_json(session, att_url).get("id") == att_id
        assert att_id in _ids(api.list_items(session, attachments, params=_ALL)), f"{att_id} not listed"
        log.ok(att_link)

        # ------------------------------------------------------- instance group
        ig = stamp_id(ig_yaml, ig_id)
        ig["nodePools"] = [
            {**p, "networkAttachmentRef": {"attachment": att_link}} for p in ig["nodePools"]
        ]
        log.step(f"POST instance group {ig_id} on {ct_link}, pool linking {att_id}")
        resp = session.post(groups, json=ig, timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(ig_url, f"instance group {ig_id}", timeout=_IG_TIMEOUT)
        if resp.status_code == 422 and "networkSchemaRef" in tn.error_message(resp):
            pytest.skip(
                "the deployed k0rdent-apis cannot link a project network attachment from an "
                f"instance group yet: {tn.error_message(resp)[:300]}"
            )
        assert resp.status_code in (200, 201), f"{resp.status_code}: {resp.text[:500]}"
        log.ok(f"create accepted ({resp.status_code})")

        log.step("wait for instance group API state=active")
        ig_obj = wait.await_api_state(
            lambda: api.get_json(session, ig_url),
            "active",
            what=f"instance group {ig_id}",
            timeout=_IG_TIMEOUT,
            interval=_IG_INTERVAL,
            steps=log,
            log_every=2,
        )
        ig_uid = ig_obj["uid"]
        log.info(f"instance group uid={ig_uid}")

        log.step("the pool links the attachment; the group owns no VPC of its own")
        assert not ig_obj.get("networkSchemaRef"), ig_obj.get("networkSchemaRef")
        pools = {p.get("nodePool"): p for p in ig_obj.get("nodePools") or []}
        for entry in ig["nodePools"]:
            got = (pools.get(entry["nodePool"]) or {}).get("networkAttachmentRef")
            assert got == {"attachment": att_link}, f"pool {entry['nodePool']}: networkAttachmentRef={got!r}"
        owned = secgroups.owner_vpcs(
            session, api_base, region, project,
            owner_kind="instance_group", owner_uid=ig_uid, backend=None,
        )
        assert owned == [], (
            f"a group on a project attachment creates no VPC, but owns {_ids(owned)}"
        )
        log.ok()

        log.step(f"each of {size} instance(s) runs")
        seen: list[dict[str, Any]] = []

        def _instances_running():
            items = api.list_items(
                session, instances_url, params={"instanceGroupUuid": ig_uid, "limit": 200}
            )
            seen[:] = items
            if len(items) != size or any(inst.get("state") != "running" for inst in items):
                return None
            return items

        try:
            running = wait.await_predicate(
                _instances_running,
                timeout=_INSTANCE_TIMEOUT,
                interval=_IG_INTERVAL,
                desc=f"{size} instance(s) running",
                steps=log,
                log_every=2,
            )
        except AssertionError:
            report = "; ".join(f"{i.get('id')} state={i.get('state')!r}" for i in seen)
            raise AssertionError(
                f"instances of {ig_id} did not all run within {_INSTANCE_TIMEOUT}s: {report or 'none listed'}"
            ) from None
        for inst in running:
            log.info(
                f"instance {inst.get('id')} on {inst.get('serverSlug')}: NICo reports {_ethernet_addresses(inst)} "
                f"(logged only; a simulated NICo uses a range of its own)"
            )
        log.ok()

        log.step(f"the fabric puts each NIC on {net_id} in {vpc_id}, on the VPC prefix of {sn_id} ({cidr})")
        kube = k8s.api_client(os.environ.get("KUBECONFIG"))
        ns = k8s.project_namespace(project)
        vpc_cr = api.get_json(session, vpc_url).get("ufoCrName")
        net_cr = tn.ufo_network_name(network["uid"])
        subnet_cr = tn.ufo_subnet_name(subnet["uid"])

        bundles = _group_bundles(kube, ns, ig_uid)
        assert bundles, f"no NetworkBundle nb-{ig_uid}-* in {ns}"
        for bundle in bundles:
            ethernets = ((bundle.get("spec") or {}).get("networkv2") or {}).get("ethernets") or {}
            nets = {(e.get("connectToNetwork") or {}).get("name") for e in ethernets.values() if e.get("connectToNetwork")}
            assert nets == {net_cr}, (
                f"NetworkBundle {bundle['metadata']['name']} connects {sorted(n for n in nets if n)}, want only {net_cr}"
            )
        nico_vpc_id = _nico_vpc_id(kube, ns, vpc_cr)
        assert nico_vpc_id, f"the NICo VPC {ns}-{vpc_cr} behind {vpc_id} has no id"
        prefix = _nico_vpc_prefix(kube, ns, subnet_cr)
        assert prefix is not None, f"no NICo VPC prefix owned by {subnet_cr}"
        prefix_status = prefix.get("status") or {}
        assert prefix_status.get("prefix") == str(cidr), (
            f"NICo VPC prefix {prefix['metadata']['name']} is {prefix_status.get('prefix')!r}, want {cidr}"
        )
        configs = [
            cfg
            for bundle in bundles
            for cfg in k8s.list_ufo_nico_network_configs(
                kube, ns, label_selector=f"{k8s.LABEL_NETWORK_BUNDLE}={bundle['metadata']['name']}"
            )
        ]
        assert len(configs) == size, f"{len(configs)} NicoNetworkConfig(s) for {ig_id}, want {size}"
        for cfg in configs:
            spec = cfg.get("spec") or {}
            assert spec.get("vpcId") == nico_vpc_id, (
                f"NicoNetworkConfig {cfg['metadata']['name']} vpcId={spec.get('vpcId')!r}, want {nico_vpc_id} ({vpc_id})"
            )
            physical = [i for i in spec.get("interfaces") or [] if i.get("isPhysical")]
            assert physical, f"NicoNetworkConfig {cfg['metadata']['name']} has no physical interface"
            for iface in physical:
                assert iface.get("vpcPrefixId") == prefix_status.get("id"), (
                    f"NicoNetworkConfig {cfg['metadata']['name']} interface vpcPrefixId={iface.get('vpcPrefixId')!r}, "
                    f"want {prefix_status.get('id')} ({sn_id} {cidr})"
                )
        log.ok(
            f"{len(bundles)} bundle(s) on {net_cr}; {len(configs)} config(s) on NICo VPC {nico_vpc_id}, "
            f"VPC prefix {prefix_status.get('id')} {cidr}"
        )

        log.step("deletes refused while the group holds them (409 CONFLICT_IN_USE)")
        tn.assert_delete_refused_in_use(session, sn_url, f"subnet {sn_id}")
        tn.assert_delete_refused_in_use(session, net_url, f"network {net_id}")
        tn.assert_delete_refused_in_use(session, att_url, f"network attachment {att_id}")
        tn.assert_delete_refused_in_use(session, vpc_url, f"vpc {vpc_id}")
        log.ok("subnet, network, attachment and VPC all refused; all still present")

        # ------------------------------------------------------------ teardown
        log.step(f"DELETE instance group {ig_id}")
        deleted = api.delete(session, ig_url)
        assert deleted.status_code in (202, 204), deleted.text
        log.ok(f"delete accepted ({deleted.status_code})")

        log.step("wait for instance group gone")
        wait.await_api_absent(
            lambda: None if api.get(session, ig_url).status_code == 404 else True,
            timeout=_IG_TIMEOUT,
            interval=_IG_INTERVAL,
            desc=f"instance group {ig_id} deleted",
            steps=log,
            log_every=2,
        )
        log.step("the group's NetworkBundles and NicoNetworkConfigs are gone")
        bundle_names = [b["metadata"]["name"] for b in bundles]
        wait.await_predicate(
            lambda: True
            if not _group_bundles(kube, ns, ig_uid)
            and not any(
                k8s.list_ufo_nico_network_configs(kube, ns, label_selector=f"{k8s.LABEL_NETWORK_BUNDLE}={name}")
                for name in bundle_names
            )
            else None,
            timeout=tn.GONE_TIMEOUT,
            interval=10,
            desc=f"bundles {bundle_names} and their NicoNetworkConfigs gone",
            steps=log,
        )
        log.ok()

        for url, what in (
            (att_url, f"network attachment {att_id}"),
            (sn_url, f"subnet {sn_id}"),
            (net_url, f"network {net_id}"),
            (vpc_url, f"vpc {vpc_id}"),
        ):
            log.step(f"DELETE {what}")
            status = tn.delete_and_await_gone(session, url, what, steps=log)
            assert status == 204, f"DELETE {what}: {status}"
            log.ok()
        log.done()
    finally:
        left = teardown.run(log)
        if left:
            print(f"cleanup: left behind: {left}")
