"""Tenant VPC, network and subnet CRUD on the lab (k0rdent-apis KNF-690).

Creates no machine. Builds a VPC of the project's own, an ``l3vpn`` network in
it and a subnet carved from a shared address pool, exercises every write the API
has for them and the refusals that keep a body the ``nico`` fabric does not
apply from being written, then tears them down child first. Upstream's MOCK_MODE
suite (``k0rdent-apis/tests/e2e/compute/tests/test_tenant_vpcs.py``,
``test_networks_crud.py``, ``test_subnets.py``) pins the refusals against kind;
this file checks what only a lab can:

  * each object settles ``active`` through the real workflows and fabric, and
    each delete reaches ``404``;
  * the subnet's CIDR is carved from the pool at the requested prefix length,
    with the pool's last usable address as its gateway;
  * the VPC's default security group follows its subnets: created with the
    first, seeded from the prefix the UFO Subnet reports (which must be the
    API's CIDR), rewritten when a second subnet comes and goes, and gone with
    the last, which is what lets the VPC be deleted;
  * every API object has its UFO objects behind it, created with it and gone
    with it: the Vpc, the Network in it, the SubnetAllocation, Subnet and
    SubnetPoolAllocation of each subnet, and the default SecurityGroup. A
    metadata PATCH leaves them untouched (their generation does not move).

Ids are unique per run (``{test}-{kind}-{run_id}``). Teardown runs in a
``finally``, child first and tolerant of 404, so a failed step still cleans up.
Skips whole where the deployed k0rdent-apis does not create tenant VPCs.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any

import pytest

from conftest import GLOBAL_PREREQS, auth_configured, ensure_global_prereqs, load_template
from helpers import api, k8s, secgroups, wait
from helpers import tenant_networks as tn
from helpers.names import resource_id
from helpers.steps import Steps

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.tenantvpc,
    pytest.mark.skipif(not auth_configured(), reason="API_BASE required"),
]

# The collection GLOBAL_PREREQS creates the address pools in.
_ADDRESS_POOLS = "compute/address-pools"
# As test_network_templates: one page holds everything of the project.
_ALL = {"limit": 500}
_TAGS = {"suite": "ufo-e2e"}


def _routable_pool_yaml() -> dict[str, Any] | None:
    """The first routable address pool the suite ensures (``global-public``).

    A subnet's ``gateway`` is populated only from a routable pool with
    ``allocateGateway`` set, so the gateway assertion needs one.
    """
    for name, resource in GLOBAL_PREREQS:
        if resource == _ADDRESS_POOLS:
            body = load_template(name)
            if body.get("routable"):
                return body
    return None


def _ids(items: list[dict[str, Any]]) -> list[str]:
    return [item.get("id") for item in items]


def ufo_get_vpc_networks(kube, ns: str, vpc_cr: str) -> list[str]:
    """Names of the UFO Networks in ``ns`` whose spec.vpc is ``vpc_cr``."""
    items = k8s.list_custom(kube, group=tn.UFO_GROUP, version=tn.UFO_VERSION, plural="networks", namespace=ns)
    return sorted(
        item["metadata"]["name"] for item in items.get("items", []) if (item.get("spec") or {}).get("vpc") == vpc_cr
    )


def assert_ufo_subnet_objects(kube, ns: str, subnet: dict[str, Any], cidr, vpc_cr: str, net_cr: str, log: Steps) -> None:
    """The UFO objects of an active tenant subnet: its SubnetAllocation and the
    Subnet it created (both naming the VPC and Network), and the
    SubnetPoolAllocation that carved the CIDR from the address pool."""
    uid = subnet["uid"]
    sna = tn.await_ufo_ready(kube, "subnetallocations", ns, tn.ufo_subnet_allocation_name(uid), steps=log)
    sna_spec = sna.get("spec") or {}
    assert sna_spec.get("vpc") == vpc_cr and sna_spec.get("network") == net_cr, sna_spec
    assert sna_spec.get("subnet") == tn.ufo_subnet_name(uid), sna_spec
    assert int(sna_spec.get("prefix_length") or 0) == cidr.prefixlen, sna_spec

    sn = tn.await_ufo_ready(kube, "subnets", ns, tn.ufo_subnet_name(uid), steps=log)
    sn_spec = sn.get("spec") or {}
    assert sn_spec.get("cidr") == str(cidr), f"UFO Subnet cidr {sn_spec.get('cidr')!r}, want the API's {cidr}"
    assert sn_spec.get("vpc") == vpc_cr and sn_spec.get("network") == net_cr, sn_spec

    snpa = wait.await_predicate(
        lambda: tn.ufo_find_by_name(kube, "subnetpoolallocations", tn.ufo_subnet_pool_allocation_name(uid)),
        timeout=120, interval=5, desc=f"UFO SubnetPoolAllocation of {subnet['id']}", steps=log,
    )
    allocated = (snpa.get("status") or {}).get("allocatedCIDR")
    assert allocated and cidr.subnet_of(ipaddress.ip_network(allocated)), (
        f"SubnetPoolAllocation {snpa['metadata']['name']} allocated {allocated!r}, which does not hold {cidr}"
    )
    log.info(
        f"{sna['metadata']['name']} → {sn['metadata']['name']} cidr={sn_spec.get('cidr')}; "
        f"{snpa['metadata']['namespace']}/{snpa['metadata']['name']} allocated={allocated}"
    )


def await_ufo_subnet_objects_gone(kube, ns: str, subnet_uid: str, log: Steps) -> None:
    tn.await_ufo_gone(kube, "subnets", tn.ufo_subnet_name(subnet_uid), namespace=ns, steps=log)
    tn.await_ufo_gone(kube, "subnetallocations", tn.ufo_subnet_allocation_name(subnet_uid), namespace=ns, steps=log)
    tn.await_ufo_gone(kube, "subnetpoolallocations", tn.ufo_subnet_pool_allocation_name(subnet_uid), steps=log)


def await_default_sg_cr_matches(
    session, sg_collection: str, kube, ns: str, sg_id: str, log: Steps, *, want_prefixes: list[str] | None = None
) -> None:
    """Wait until the default group's UFO SecurityGroup carries exactly the
    group's API rules — and, with ``want_prefixes``, until those rules are the
    mesh over exactly these prefixes."""

    def _matches():
        sg = secgroups.await_sg_active(session, sg_collection, sg_id)
        api_fps = secgroups.api_rule_fingerprints(sg)
        if want_prefixes is not None:
            want = secgroups.expected_default_vpc_rules(want_prefixes)
            want_fps = {secgroups.rule_fingerprint(r, direction=d) for d in ("ingress", "egress") for r in want[d]}
            if api_fps != want_fps:
                return None
        cr = tn.ufo_get(kube, "securitygroups", ns, k8s.ufo_security_group_name(sg["uid"]))
        if cr is None or secgroups.ufo_cr_rule_fingerprints(cr) != api_fps:
            return None
        return True

    wait.await_predicate(
        _matches, timeout=tn.SETTLE_TIMEOUT, interval=5,
        desc=f"UFO SecurityGroup of {sg_id} carries exactly its rules", steps=log, log_every=4,
    )


def test_tenant_vpc_network_subnet_crud(session, api_base, region, project, run_id, request):
    """VPC -> l3vpn network -> pooled subnet: create, read, list, update, the
    refusals, delete refused while a child exists, then teardown to 404."""
    log = Steps("Tenant VPC → network → subnet CRUD")
    log.info(f"run_id={run_id} project={project}")

    def rid(kind: str) -> str:
        return resource_id(request.node.name, kind, run_id=run_id)

    vpc_id, net_id, net2_id, sn_id, sn2_id = rid("vpc"), rid("net"), rid("net2"), rid("sn"), rid("sn2")
    vpcs = api.region_url(api_base, region, tn.VPCS, project)
    networks = api.region_url(api_base, region, tn.NETWORKS, project)
    sg_collection = api.region_url(api_base, region, tn.SECURITY_GROUPS, project)
    vpc_url = f"{vpcs}/{vpc_id}"
    net_url = f"{networks}/{net_id}"
    net2_url = f"{networks}/{net2_id}"
    subnets = f"{net_url}/subnets"
    sn_url = f"{subnets}/{sn_id}"
    sn2_url = f"{subnets}/{sn2_id}"
    kube = k8s.api_client(os.environ.get("KUBECONFIG"))
    ns = k8s.project_namespace(project)

    log.step("ensure global prereqs (address pools; never deleted) and pick the routable pool")
    ensure_global_prereqs(session, api_base, region)
    pool_yaml = _routable_pool_yaml()
    if pool_yaml is None:
        pytest.skip("no routable address pool among the suite's global prereqs; the gateway check needs one")
    pool = api.get_json(session, f"{api.region_url(api_base, region, _ADDRESS_POOLS)}/{pool_yaml['id']}")
    assert pool.get("state") == "active", f"address pool {pool_yaml['id']} is not active: {pool}"
    # The smallest block the pool hands out; a subnet in a VPC takes /8 to /31.
    prefix_length = min(int(pool["maxPrefixLength"]), 31)
    assert max(8, int(pool["minPrefixLength"])) <= prefix_length, pool
    pool_link = pool.get("selfLink") or f"/v1/regions/{region}/{tn.ADDRESS_POOLS}/{pool['id']}"
    free = tn.pool_capacity_left(session, api_base, region, pool["id"], prefix_length)
    if free == 0:
        pytest.skip(f"address pool {pool['id']} has no free /{prefix_length} left")
    log.ok(f"pool {pool['id']} {pool.get('prefixes')} routable; subnet /{prefix_length}; free={free}")

    log.step("ensure clean slate (leftovers of a run that reused E2E_RUN_ID)")
    leftovers = tn.Teardown(session)
    for url, what in (
        (vpc_url, f"vpc {vpc_id}"),
        (net_url, f"network {net_id}"),
        (sn_url, f"subnet {sn_id}"),
        (sn2_url, f"subnet {sn2_id}"),
        (net2_url, f"network {net2_id}"),
    ):
        leftovers.add(url, what)
    left = leftovers.run(log)
    assert not left, f"leftovers of an earlier run could not be removed: {left}"
    log.ok()

    teardown = tn.Teardown(session)
    try:
        # ------------------------------------------------------------------ VPC
        log.step(f"POST VPC {vpc_id}: creating, no owner, backend nico, no groups yet")
        resp = session.post(
            vpcs,
            json={
                "id": vpc_id,
                "displayName": f"e2e {vpc_id}",
                "description": "created by the ufo-simulator e2e suite",
                "tags": _TAGS,
            },
            timeout=60,
        )
        if resp.status_code in tn.NOT_SERVED:
            pytest.skip(
                f"the deployed k0rdent-apis does not create tenant VPCs (POST {tn.VPCS}: "
                f"{resp.status_code}); it predates KNF-690"
            )
        if resp.status_code in (200, 201):
            teardown.add(vpc_url, f"vpc {vpc_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        created = resp.json()
        assert created.get("id") == vpc_id and created.get("uid"), created
        assert created.get("state") == "creating", f"a create returns the VPC creating: {created}"
        assert not created.get("ownerKind") and not created.get("ownerId"), (
            f"a tenant VPC has no owner: {created.get('ownerKind')!r}/{created.get('ownerId')!r}"
        )
        assert created.get("backend") == "nico", f"an omitted backend defaults to nico: {created}"
        assert created.get("ufoCrName") == f"vpc-{created['uid']}", created.get("ufoCrName")
        assert list(created.get("securityGroups") or []) == [], "a VPC with no subnets has no default group"
        assert created.get("tags") == _TAGS, created.get("tags")
        log.ok(f"uid={created['uid']} ufoCrName={created['ufoCrName']}")

        log.step(f"wait for VPC {vpc_id} active")
        vpc = tn.await_active(session, vpc_url, f"vpc {vpc_id}", steps=log)
        assert vpc.get("uid") == created["uid"] and not vpc.get("stateReason"), vpc

        log.step(f"UFO Vpc {created['ufoCrName']} in {ns}: ReconcileReady, backend nico")
        ufo_vpc = tn.await_ufo_ready(kube, "vpcs", ns, created["ufoCrName"], steps=log)
        assert (ufo_vpc.get("spec") or {}).get("backend") == "nico", ufo_vpc.get("spec")
        vpc_generation = tn.ufo_generation(ufo_vpc)
        log.ok(f"generation={vpc_generation}")

        log.step(f"GET VPC {vpc_id}; listed under {tn.VPCS}")
        got = api.get_json(session, vpc_url)
        assert got.get("state") == "active" and not got.get("ownerKind"), got
        assert vpc_id in _ids(api.list_items(session, vpcs, params=_ALL)), f"{vpc_id} missing from listVPCs"
        assert vpc_id in _ids(api.list_items(session, vpcs, params={**_ALL, "owner": "tenant"})), (
            f"{vpc_id} missing from listVPCs?owner=tenant"
        )
        log.ok()

        log.step(f"PATCH VPC {vpc_id}: displayName + description, then an empty description clears it")
        resp = session.patch(
            vpc_url, json={"displayName": f"e2e {vpc_id} renamed", "description": "patched"}, timeout=60
        )
        assert resp.status_code == 200, f"{resp.status_code}: {resp.text[:500]}"
        patched = resp.json()
        assert patched.get("displayName") == f"e2e {vpc_id} renamed", patched
        assert patched.get("description") == "patched", patched
        assert patched.get("backend") == "nico" and patched.get("uid") == created["uid"], patched
        resp = session.patch(vpc_url, json={"description": ""}, timeout=60)
        assert resp.status_code == 200, f"{resp.status_code}: {resp.text[:500]}"
        cleared = resp.json()
        assert not cleared.get("description"), f"an empty description must clear it: {cleared.get('description')!r}"
        assert cleared.get("displayName") == f"e2e {vpc_id} renamed", "a field left out keeps its value"
        ufo_vpc = tn.ufo_get(kube, "vpcs", ns, created["ufoCrName"])
        assert ufo_vpc is not None and tn.ufo_generation(ufo_vpc) == vpc_generation, (
            f"a metadata PATCH must not touch the UFO Vpc: generation {tn.ufo_generation(ufo_vpc or {})}, "
            f"want {vpc_generation}"
        )
        log.ok()

        # -------------------------------------------------------------- network
        log.step(f"POST network {net_id}: l3vpn in {vpc_id}")
        resp = session.post(networks, json=tn.network_body(vpc_id, net_id), timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(net_url, f"network {net_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        net = resp.json()
        assert net.get("vpcId") == vpc_id, f"network vpcId={net.get('vpcId')!r}, want {vpc_id!r}"
        assert net.get("vpc") == created["ufoCrName"], (
            f"network vpc={net.get('vpc')!r}, want the VPC's fabric name {created['ufoCrName']!r}"
        )
        tn.await_active(session, net_url, f"network {net_id}", steps=log)
        ufo_net_name = tn.ufo_network_name(net["uid"])

        log.step(f"UFO Network {ufo_net_name}: ReconcileReady, l3vpn in {created['ufoCrName']}")
        ufo_net = tn.await_ufo_ready(kube, "networks", ns, ufo_net_name, steps=log)
        ufo_net_spec = ufo_net.get("spec") or {}
        assert ufo_net_spec.get("vpc") == created["ufoCrName"], ufo_net_spec
        assert ufo_net_spec.get("type") == "l3vpn", ufo_net_spec
        assert ufo_get_vpc_networks(kube, ns, created["ufoCrName"]) == [ufo_net_name], (
            "the network create applies exactly one UFO Network in the VPC, and no Vpc of its own"
        )
        assert tn.ufo_get(kube, "vpcs", ns, f"vpc-{net['uid']}") is None, (
            "a network in a tenant VPC must not apply a Vpc of its own"
        )
        net_generation = tn.ufo_generation(ufo_net)
        log.ok(f"generation={net_generation}")

        log.step(f"GET {tn.NETWORKS}?vpcId={vpc_id}, and ?vpc= its fabric name, list exactly {net_id}")
        for params in ({"vpcId": vpc_id}, {"vpc": created["ufoCrName"]}):
            listed = api.list_items(session, networks, params={**_ALL, **params})
            assert _ids(listed) == [net_id], f"{params} listed {[(n.get('id'), n.get('vpcId')) for n in listed]}"
        log.ok()

        log.step(f"PATCH network {net_id} displayName")
        resp = session.patch(net_url, json={"displayName": f"e2e {net_id} renamed"}, timeout=60)
        assert resp.status_code == 200, f"{resp.status_code}: {resp.text[:500]}"
        assert resp.json().get("displayName") == f"e2e {net_id} renamed", resp.json()
        ufo_net = tn.ufo_get(kube, "networks", ns, ufo_net_name)
        assert ufo_net is not None and tn.ufo_generation(ufo_net) == net_generation, (
            "a metadata PATCH must not touch the UFO Network"
        )
        log.ok()

        log.step("network creates the nico fabric does not apply are refused and write nothing")
        refusals = (
            ("no vpcId", {"id": rid("novpc"), **tn.NICO_L3VPN}),
            ("evpn.type l2vpn", tn.network_body(vpc_id, rid("l2vpn"), evpn={"type": "l2vpn"})),
            ("mtu", tn.network_body(vpc_id, rid("mtu"), mtu=9000)),
            ("a vpcId naming no VPC", tn.network_body(rid("ghost"), rid("ghostnet"))),
        )
        for what, body in refusals:
            resp = tn.assert_create_refused(session, networks, body, f"network with {what}", teardown=teardown)
            log.info(f"{what}: {resp.status_code} {tn.error_reason(resp)}")
        assert ufo_get_vpc_networks(kube, ns, created["ufoCrName"]) == [ufo_net_name], (
            "a refused network create must apply no UFO Network"
        )
        log.ok()

        log.step(f"DELETE VPC {vpc_id} refused while {net_id} is in it (409 CONFLICT_IN_USE)")
        resp = tn.assert_delete_refused_in_use(session, vpc_url, f"vpc {vpc_id}")
        assert "network" in tn.error_message(resp), f"the refusal names what holds the VPC: {resp.text[:500]}"
        log.ok()

        # --------------------------------------------------------------- subnet
        sn_body = {
            "id": sn_id,
            "addressPool": pool_link,
            "prefixLength": prefix_length,
            "allocateGateway": True,
        }
        log.step(f"POST subnet {sn_id} on {net_id}: /{prefix_length} from {pool['id']}, allocateGateway")
        resp = session.post(subnets, json=sn_body, timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(sn_url, f"subnet {sn_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        assert resp.json().get("state") == "creating", resp.json()
        assert not resp.json().get("cidr"), f"the CIDR is allocated after the create: {resp.json()}"
        log.ok()

        log.step(f"wait for subnet {sn_id} active (allocated, admitted by the VPC's default group)")
        subnet = tn.await_active(session, sn_url, f"subnet {sn_id}", steps=log)
        cidr = ipaddress.ip_network(subnet.get("cidr") or "")
        assert cidr.prefixlen == prefix_length, f"cidr {cidr} is not a /{prefix_length}"
        assert any(cidr.subnet_of(ipaddress.ip_network(p)) for p in pool.get("prefixes") or []), (
            f"cidr {cidr} lies outside pool {pool['id']} {pool.get('prefixes')}"
        )
        gateway = subnet.get("gateway")
        assert gateway, f"allocateGateway from a routable pool must set the gateway: {subnet}"
        assert ipaddress.ip_address(gateway) == cidr.broadcast_address - 1, (
            f"gateway {gateway} is not the last usable address of {cidr}"
        )
        log.ok(f"cidr={cidr} gateway={gateway}")

        log.step(f"UFO objects of subnet {sn_id}: SubnetAllocation, Subnet with {cidr}, SubnetPoolAllocation")
        assert_ufo_subnet_objects(kube, ns, subnet, cidr, created["ufoCrName"], ufo_net_name, log)
        log.ok()

        log.step(f"GET subnet {sn_id}; listed under {net_id}")
        assert api.get_json(session, sn_url).get("cidr") == str(cidr)
        assert sn_id in _ids(api.list_items(session, subnets, params=_ALL)), f"{sn_id} missing under {net_id}"
        log.ok()

        log.step(f"VPC {vpc_id}: bound to its default security group, which admits {cidr}")
        kube = k8s.api_client(os.environ.get("KUBECONFIG"))
        ns = k8s.project_namespace(project)
        vpc = api.get_json(session, vpc_url)
        prefixes = secgroups.vpc_subnet_prefixes(kube, ns, vpc)
        assert prefixes == [str(cidr)], (
            f"UFO Subnets in {vpc.get('ufoCrName')} report {prefixes}, want the API's {cidr}"
        )
        default_sg = secgroups.assert_vpc_default_security_group(session, sg_collection, kube, ns, vpc, log=log)
        assert default_sg is not None, f"vpc {vpc_id} has a subnet but no default group"
        sg_cr_name = k8s.ufo_security_group_name(default_sg["uid"])
        await_default_sg_cr_matches(session, sg_collection, kube, ns, default_sg["id"], log)
        log.ok(f"default group {default_sg['id']} (UFO SecurityGroup {sg_cr_name})")

        log.step(f"a second subnet {sn2_id} on {net_id}: its UFO objects, and the default group's CR admits both prefixes")
        resp = session.post(subnets, json={**sn_body, "id": sn2_id}, timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(sn2_url, f"subnet {sn2_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        subnet2 = tn.await_active(session, sn2_url, f"subnet {sn2_id}", steps=log)
        cidr2 = ipaddress.ip_network(subnet2.get("cidr") or "")
        assert cidr2 != cidr and not cidr2.overlaps(cidr), f"{cidr2} overlaps {cidr}"
        assert_ufo_subnet_objects(kube, ns, subnet2, cidr2, created["ufoCrName"], ufo_net_name, log)
        vpc = api.get_json(session, vpc_url)
        assert secgroups.vpc_subnet_prefixes(kube, ns, vpc) == sorted([str(cidr), str(cidr2)])
        assert list(vpc.get("securityGroups") or []) == [default_sg["id"]], "the same default group, rewritten"
        secgroups.assert_vpc_default_security_group(session, sg_collection, kube, ns, vpc, log=log)
        await_default_sg_cr_matches(session, sg_collection, kube, ns, default_sg["id"], log)
        log.ok(f"cidr={cidr2}; {sg_cr_name} admits both")

        log.step(f"DELETE subnet {sn2_id}: its UFO objects go, and the default group's CR shrinks back to {cidr}")
        status = tn.delete_and_await_gone(session, sn2_url, f"subnet {sn2_id}", steps=log)
        assert status == 204, status
        await_ufo_subnet_objects_gone(kube, ns, subnet2["uid"], log)
        await_default_sg_cr_matches(session, sg_collection, kube, ns, default_sg["id"], log, want_prefixes=[str(cidr)])
        assert tn.ufo_get(kube, "subnets", ns, tn.ufo_subnet_name(subnet["uid"])) is not None, (
            f"deleting {sn2_id} must leave {sn_id}'s UFO Subnet"
        )
        log.ok()

        log.step("a subnet create that carries a cidr is refused and writes nothing")
        resp = tn.assert_create_refused(
            session, subnets, {**sn_body, "id": rid("sn-cidr"), "cidr": str(cidr)},
            "subnet with a cidr", teardown=teardown,
        )
        log.ok(f"{resp.status_code} {tn.error_reason(resp)}")

        log.step(f"DELETE network {net_id} refused while {sn_id} is on it (409 CONFLICT_IN_USE)")
        tn.assert_delete_refused_in_use(session, net_url, f"network {net_id}")
        log.ok()

        log.step(f"subnet id {sn_id} on a second network {net2_id} is taken in the project (409 CONFLICT_DUPLICATE)")
        resp = session.post(networks, json=tn.network_body(vpc_id, net2_id), timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(net2_url, f"network {net2_id}")
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        ufo_net2_name = tn.ufo_network_name(resp.json()["uid"])
        tn.await_active(session, net2_url, f"network {net2_id}", steps=log)
        dup_url = f"{net2_url}/subnets/{sn_id}"
        resp = session.post(f"{net2_url}/subnets", json=sn_body, timeout=60)
        if resp.status_code in (200, 201):
            teardown.add(dup_url, f"subnet {sn_id} on {net2_id} (wrongly accepted)")
        assert resp.status_code == 409 and tn.error_reason(resp) == "CONFLICT_DUPLICATE", (
            f"{resp.status_code}: {resp.text[:500]}"
        )
        assert net_id in tn.error_message(resp), f"the refusal names the network holding the id: {resp.text[:500]}"
        assert api.get(session, dup_url).status_code == 404, "a refused create must leave no subnet"
        status = tn.delete_and_await_gone(session, net2_url, f"network {net2_id}", steps=log)
        assert status == 204, status
        tn.await_ufo_gone(kube, "networks", ufo_net2_name, namespace=ns, steps=log)
        log.ok()

        # ------------------------------------------------------------- teardown
        log.step(f"DELETE subnet {sn_id}; its UFO objects go")
        status = tn.delete_and_await_gone(session, sn_url, f"subnet {sn_id}", steps=log)
        assert status == 204, status
        await_ufo_subnet_objects_gone(kube, ns, subnet["uid"], log)
        log.ok()

        log.step(f"the default group {default_sg['id']} goes with the VPC's last subnet")
        wait.await_predicate(
            lambda: True if api.get_json(session, vpc_url).get("securityGroups") == [] else None,
            timeout=tn.GONE_TIMEOUT,
            interval=5,
            desc=f"vpc {vpc_id} binding empty",
            steps=log,
            log_every=2,
        )
        tn.await_gone(
            session, f"{sg_collection}/{default_sg['id']}",
            f"default security group {default_sg['id']}", steps=log,
        )
        tn.await_ufo_gone(kube, "securitygroups", sg_cr_name, namespace=ns, steps=log)
        assert tn.ufo_get(kube, "vpcs", ns, created["ufoCrName"]) is not None, (
            "the VPC's last subnet takes the default group, not the VPC"
        )

        log.step(f"DELETE network {net_id}; its UFO Network goes, the Vpc stays")
        status = tn.delete_and_await_gone(session, net_url, f"network {net_id}", steps=log)
        assert status == 204, status
        tn.await_ufo_gone(kube, "networks", ufo_net_name, namespace=ns, steps=log)
        assert tn.ufo_get(kube, "vpcs", ns, created["ufoCrName"]) is not None, (
            "deleting the VPC's last network must not delete the VPC"
        )
        log.ok()

        log.step(f"DELETE VPC {vpc_id}, then 404; its UFO Vpc goes")
        status = tn.delete_and_await_gone(session, vpc_url, f"vpc {vpc_id}", steps=log)
        assert status == 204, status
        tn.await_ufo_gone(kube, "vpcs", created["ufoCrName"], namespace=ns, steps=log)
        log.ok()
        log.done()
    finally:
        left = teardown.run(log)
        if left:
            print(f"cleanup: left behind: {left}")
