"""One tenant network for the node pools of a cluster.

A cluster's node pools can link a project network attachment (k0rdent-apis
KNF-692). This builds what such an attachment stands on, for any ClusterType on
the lab: a VPC of the project's own, an ``l3vpn`` network in it, a subnet from
the address pool the type's own schema uses, and the attachment that puts the
pools' NIC on them.

What the lab provides is discovered, not hard-coded: :func:`discover` reads the
machine type and the NIC layout as the ClusterType's pools resolve them, and the
pool, length and gateway of the schema subnet that layout sits on. It skips the
test when the layout cannot be moved onto one tenant network and subnet.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from helpers import api
from helpers import tenant_networks as tn
from helpers.names import resource_id

if TYPE_CHECKING:
    from helpers.steps import Steps


@dataclass(frozen=True)
class Plan:
    """What the ClusterType's pools need of a tenant network."""

    #: The pools' NIC layout, on the ClusterType's own networking.
    layout: dict[str, Any]
    #: Links of the pools' machine types.
    machine_types: list[str]
    #: The address pool: its link, and the object as GET returns it.
    pool_link: str
    pool: dict[str, Any]
    prefix_length: int
    gateway: bool

    @property
    def machine_type_ids(self) -> list[str]:
        return sorted({mt.rstrip("/").rsplit("/", 1)[-1] for mt in self.machine_types})


def require_attachments_served(session, api_base: str, region: str, project: str) -> None:
    """Skip when the deployed k0rdent-apis predates project network attachments."""
    served, resp = tn.route_served(session, api.region_url(api_base, region, tn.NETWORK_ATTACHMENTS, project))
    if not served:
        pytest.skip(
            f"the deployed k0rdent-apis does not serve project network attachments "
            f"(GET {tn.NETWORK_ATTACHMENTS}: {resp.status_code}); KNF-690 has not reached it"
        )
    api.raise_for_status(resp)


def discover(session, api_base: str, ct: dict[str, Any], pool_ids: list[str]) -> Plan:
    """Read what ``pool_ids`` of the ClusterType need of a tenant network."""
    pools = {p.get("id"): p for p in ct.get("nodePools") or []}
    assert set(pool_ids) <= set(pools), f"ClusterType {ct.get('id')} pools {sorted(pools)}, the body lists {pool_ids}"
    layouts, machine_types = [], []
    for pool_id in pool_ids:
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
        _, schema_nets, schema_subs = tn.retarget_attachment(layouts[0], network_id="net", subnet_id="sn")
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
    resp = api.get(session, f"{api_base}{pool_link}")
    if resp.status_code != 200 or resp.json().get("state") != "active":
        pytest.skip(f"no address pool usable for the tenant subnets: GET {pool_link}: {resp.status_code} {resp.text[:200]}")
    return Plan(
        layout=layouts[0],
        machine_types=machine_types,
        pool_link=pool_link,
        pool=resp.json(),
        prefix_length=int(schema_sub["prefixLength"]),
        # A schema subnet has its gateway unless it turns it off; the tenant
        # subnet's is opt-in, so mirror the lab's for the nodes.
        gateway=schema_sub.get("gateway") is not False,
    )


def require_free_prefixes(session, api_base: str, region: str, plan: Plan, lengths: set[int]) -> None:
    """Skip when the address pool is known to have no block of one of ``lengths``."""
    for length in sorted(lengths):
        if tn.pool_capacity_left(session, api_base, region, plan.pool["id"], length) == 0:
            pytest.skip(f"no address pool usable for the tenant subnets: {plan.pool['id']} has no free /{length}")


def require_free_servers(session, api_base: str, region: str, plan: Plan, nodes: int, *, steps: "Steps | None" = None) -> None:
    """Skip when fewer than ``nodes`` servers of the pools' machine type are free."""
    ids = plan.machine_type_ids
    available = tn.available_servers(session, api_base, region, ids[0]) if len(ids) == 1 else None
    if available is not None and available < nodes:
        pytest.skip(f"not enough free {ids[0]} servers: {available} available, the test needs {nodes}")
    if steps:
        steps.ok("cannot tell; going ahead" if available is None else f"{available} {ids[0]} available, {nodes} needed")


class NodeNetwork:
    """The VPC, network, subnet and attachment of one test, by the ids it gives them.

    The network and subnet ids are written into the attachment's layout, where
    the grammar caps a local id at 26 characters, so they take ``short_stem``
    rather than the test's name.
    """

    def __init__(self, session, api_base: str, region: str, project: str, *, test_name: str, short_stem: str, run_id: str) -> None:
        self._session = session
        self.vpc_id = resource_id(test_name, "vpc", run_id=run_id)
        self.att_id = resource_id(test_name, "att", run_id=run_id)
        self.net_id = resource_id(short_stem, "net", run_id=run_id)
        self.sn_id = resource_id(short_stem, "sn", run_id=run_id)
        self.vpcs = api.region_url(api_base, region, tn.VPCS, project)
        self.networks = api.region_url(api_base, region, tn.NETWORKS, project)
        self.attachments = api.region_url(api_base, region, tn.NETWORK_ATTACHMENTS, project)
        self.vpc_url = f"{self.vpcs}/{self.vpc_id}"
        self.net_url = f"{self.networks}/{self.net_id}"
        self.sn_url = f"{self.net_url}/subnets/{self.sn_id}"
        self.att_url = f"{self.attachments}/{self.att_id}"
        #: Set by create().
        self.network: dict[str, Any] = {}
        self.subnet: dict[str, Any] = {}
        self.att_link = f"/v1/regions/{region}/projects/{project}/{tn.NETWORK_ATTACHMENTS}/{self.att_id}"

    def objects(self) -> list[tuple[str, str]]:
        """(url, what) of each object, parent first: the order Teardown takes."""
        return [
            (self.vpc_url, f"vpc {self.vpc_id}"),
            (self.net_url, f"network {self.net_id}"),
            (self.sn_url, f"subnet {self.sn_id}"),
            (self.att_url, f"network attachment {self.att_id}"),
        ]

    def create(self, plan: Plan, teardown: tn.Teardown, steps: "Steps") -> None:
        """Create the four, each waited ``active`` and registered with ``teardown``."""
        self.create_vpc(teardown, steps)
        self.network = self.create_network(self.net_id, teardown, steps)
        self.subnet = self.create_subnet(plan, self.net_id, self.sn_id, plan.prefix_length, plan.gateway, teardown, steps)
        self.create_attachment(plan, teardown, steps)

    def create_vpc(self, teardown: tn.Teardown, steps: "Steps") -> None:
        steps.step(f"POST VPC {self.vpc_id}, wait active")
        body = {"id": self.vpc_id, "displayName": f"e2e {self.vpc_id}"}
        resp = tn.create(self._session, self.vpcs, body, f"vpc {self.vpc_id}", teardown)
        if resp.status_code in tn.NOT_SERVED:
            pytest.skip(
                f"the deployed k0rdent-apis does not create tenant VPCs (POST {tn.VPCS}: "
                f"{resp.status_code}); it predates KNF-690"
            )
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        tn.await_active(self._session, self.vpc_url, f"vpc {self.vpc_id}", steps=steps)

    def create_network(self, net_id: str, teardown: tn.Teardown, steps: "Steps") -> dict[str, Any]:
        steps.step(f"POST network {net_id} (l3vpn in {self.vpc_id}), wait active")
        what = f"network {net_id}"
        resp = tn.create(self._session, self.networks, tn.network_body(self.vpc_id, net_id), what, teardown)
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        return tn.await_active(self._session, f"{self.networks}/{net_id}", what, steps=steps)

    def create_subnet(
        self, plan: Plan, net_id: str, sn_id: str, length: int, gateway: bool, teardown: tn.Teardown, steps: "Steps"
    ) -> dict[str, Any]:
        steps.step(f"POST subnet {sn_id}: /{length} from {plan.pool['id']}, allocateGateway={gateway}, wait active")
        what, collection = f"subnet {sn_id}", f"{self.networks}/{net_id}/subnets"
        body = {"id": sn_id, "addressPool": plan.pool_link, "prefixLength": length, "allocateGateway": gateway}
        resp = tn.create(self._session, collection, body, what, teardown)
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        subnet = tn.await_active(self._session, f"{collection}/{sn_id}", what, steps=steps)
        cidr = ipaddress.ip_network(subnet.get("cidr") or "")
        prefixes = plan.pool.get("prefixes") or []
        assert cidr.prefixlen == length and any(cidr.subnet_of(ipaddress.ip_network(p)) for p in prefixes), (
            f"{what}: cidr {cidr} is not a /{length} of {plan.pool['id']} {prefixes}"
        )
        steps.ok(f"cidr={cidr} gateway={subnet.get('gateway')}")
        return subnet

    def create_attachment(self, plan: Plan, teardown: tn.Teardown, steps: "Steps") -> None:
        steps.step(f"POST network attachment {self.att_id}: {', '.join(plan.machine_type_ids)}, pool layout on {self.net_id}")
        layout, _, _ = tn.retarget_attachment(plan.layout, network_id=self.net_id, subnet_id=self.sn_id)
        body = {
            "id": self.att_id,
            "displayName": f"e2e {self.att_id}",
            "machineTypes": plan.machine_types,
            "networkAttachment": layout,
        }
        resp = tn.create(self._session, self.attachments, body, f"network attachment {self.att_id}", teardown)
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        self.att_link = resp.json().get("selfLink") or self.att_link
        steps.ok(self.att_link)

    def link_pools(self, body: dict[str, Any]) -> dict[str, Any]:
        """A copy of a cluster create body with every node pool on the attachment."""
        pools = [{**entry, "networkAttachmentRef": {"attachment": self.att_link}} for entry in body["nodePools"]]
        return {**body, "nodePools": pools}

    def assert_intact(self) -> None:
        """What the cluster stood on outlives it: all four there, each ``active``
        (an attachment has no state)."""
        for url, what in self.objects():
            resp = api.get(self._session, url)
            assert resp.status_code == 200, f"the cluster's delete removed {what}: {resp.status_code}"
            state = resp.json().get("state")
            assert state in (None, "active"), f"the cluster's delete moved {what} to {state!r}"

    def delete(self, steps: "Steps") -> None:
        """Delete the four child first, each accepted and then gone."""
        for url, what in reversed(self.objects()):
            steps.step(f"DELETE {what}")
            status = tn.delete_and_await_gone(self._session, url, what, steps=steps)
            assert status in (202, 204), f"DELETE {what}: {status}"
            steps.ok()
