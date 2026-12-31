"""Tenant VPCs, networks in them, pooled subnets and project network attachments.

k0rdent-apis KNF-690 lets a tenant build the networking an instance group
attaches to one object at a time, rather than through the ``networkSchema`` of a
ClusterType or a project network schema:

  * a VPC of the project's own (``POST .../networking/vpcs``): no ``ownerKind``,
    backend ``nico``;
  * ``evpn``/``l3vpn`` networks in it (``POST .../networking/networks`` with a
    required ``vpcId``);
  * subnets on those, each carved from a shared address pool by prefix length
    (``POST .../networks/{id}/subnets``; a ``cidr`` is refused). Their ids are
    unique in the project, not only in the network;
  * a project network attachment (``POST .../networking/network-attachments``):
    a NIC layout whose ``connectToNetwork.name`` is a project network id and
    whose subnet references are subnet ids, linked by an instance group's node
    pool as ``networkAttachmentRef.attachment``.

Every create returns ``201`` with the object ``creating`` (an attachment has no
state) and a workflow settles it ``active``. The lifecycles are independent: a
delete is refused with ``409 CONFLICT_IN_USE`` while something holds the object,
and nothing cascades. Teardown therefore runs child first and waits for each
``404`` before the next delete: instance group, attachment, subnets, networks,
VPC. :class:`Teardown` does that for a ``finally``.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

import requests

from helpers import api, k8s, wait

if TYPE_CHECKING:
    from helpers.steps import Steps

VPCS = "networking/vpcs"
NETWORKS = "networking/networks"
NETWORK_ATTACHMENTS = "networking/network-attachments"
ADDRESS_POOLS = "networking/address-pools"
SECURITY_GROUPS = "networking/security-groups"
INSTANCE_GROUPS = "compute/instance-groups"
INSTANCES = "compute/instances"

#: The fabric selector a network in a tenant VPC takes on ``nico``, the only
#: backend a tenant VPC has: ``l2vpn`` is refused.
NICO_L3VPN: dict[str, Any] = {"type": "evpn", "evpn": {"type": "l3vpn"}}

#: Status of a network or subnet create refused for its body. Compute writes
#: these refusals as ``422 INVALID_ARGUMENT`` (``model.ErrValidation``), which the
#: upstream kind suite pins; the contract also documents ``400`` for a body its
#: schema refuses, which a validating gateway would answer before compute sees
#: it. Either way nothing is written, which the callers check.
REFUSED_BODY = (400, 422)

#: Status of a route the deployed k0rdent-apis does not serve: the gateway's
#: "no Route matched" 404, or compute's 405 for a method it lacks on the path.
NOT_SERVED = (404, 405)

#: What a delete is retried on while what holds the object is still going away:
#: a child whose own delete is still running, a VPC's default security group
#: that goes with its last subnet (``CONFLICT_IN_USE``), or a create, default
#: group update or instance-group unlink still settling (``CONFLICT_STATE``).
_RETRIED_DELETE_REASONS = frozenset({"CONFLICT_IN_USE", "CONFLICT_STATE"})

#: A tenant VPC, network or subnet settles in seconds to minutes on a lab; a
#: subnet also waits for its VPC's default security group to admit its prefix.
SETTLE_TIMEOUT = 900
GONE_TIMEOUT = 900

# Fields of a NIC layout that name a network of the layout's schema, and those
# that name a subnet. A project attachment names a project network id and a
# subnet id in the same places, so moving a ClusterType pool's layout onto tenant
# objects rewrites exactly these. Each is a bare id or an object ``{name: id}``.
_NETWORK_REF_KEYS = frozenset({"connectToNetwork", "dnsFromNetwork", "vlanIdFromNetwork"})
_SUBNET_REF_KEYS = frozenset({"ipFromSubnet", "gatewayFromSubnet", "cidrFromSubnet"})
# A rail subnet is allocated per rail by the P2P allocator; a tenant subnet
# cannot stand in for one.
_UNSUPPORTED_REF_KEYS = frozenset({"cidrFromRailsubnet"})


# ---------------------------------------------------------------------------
# responses
# ---------------------------------------------------------------------------


def _error(resp: requests.Response) -> dict[str, Any]:
    try:
        return (resp.json() or {}).get("error") or {}
    except ValueError:
        return {}


def error_reason(resp: requests.Response) -> str | None:
    """The top-level ``error.reason`` of a response, or None when it has none."""
    return _error(resp).get("reason")


def error_message(resp: requests.Response) -> str:
    return _error(resp).get("message") or resp.text


def route_served(session, url: str) -> tuple[bool, requests.Response]:
    """GET ``url``; False when the deployment does not serve the route at all."""
    resp = api.get(session, url)
    return resp.status_code not in NOT_SERVED, resp


# ---------------------------------------------------------------------------
# bodies
# ---------------------------------------------------------------------------


def network_body(vpc_id: str, network_id: str, **fields: Any) -> dict[str, Any]:
    """A network create body a tenant VPC accepts: ``l3vpn``, in ``vpc_id``."""
    return {"id": network_id, "vpcId": vpc_id, **copy.deepcopy(NICO_L3VPN), **fields}


def retarget_attachment(
    layout: dict[str, Any], *, network_id: str, subnet_id: str
) -> tuple[dict[str, Any], set[str], set[str]]:
    """Copy a pool's ``networkAttachment`` onto one tenant network and subnet.

    Every network reference becomes ``network_id`` and every subnet reference
    ``subnet_id``; everything else (interface keys, ``match``, ``dhcp4``) is kept.
    Returns the copy and the schema-local network and subnet ids it replaced, so
    the caller can refuse a layout spanning several networks: one tenant network
    cannot stand in for more than one. Raises ValueError on a reference a tenant
    subnet cannot stand in for (a rail subnet).
    """
    networks: set[str] = set()
    subnets: set[str] = set()

    def ref(value: Any, new: str, seen: set[str]) -> Any:
        if isinstance(value, dict) and "name" in value:
            seen.add(value["name"])
            return {**value, "name": new}
        if isinstance(value, str):
            seen.add(value)
            return new
        return value

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for key, value in node.items():
                if key in _UNSUPPORTED_REF_KEYS:
                    raise ValueError(f"the layout uses {key!r}, which no tenant subnet can stand in for")
                if key in _NETWORK_REF_KEYS:
                    out[key] = ref(value, network_id, networks)
                elif key in _SUBNET_REF_KEYS:
                    out[key] = ref(value, subnet_id, subnets)
                else:
                    out[key] = walk(value)
            return out
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(layout), networks, subnets


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------


def await_active(
    session,
    url: str,
    what: str,
    *,
    steps: "Steps | None" = None,
    timeout: float = SETTLE_TIMEOUT,
    interval: float = 5,
) -> dict[str, Any]:
    """Poll until the object is ``active``; ``failed`` fails at once."""
    return wait.await_api_state(
        lambda: api.get_json(session, url),
        "active",
        what=what,
        timeout=timeout,
        interval=interval,
        steps=steps,
        log_every=2,
    )


def await_gone(
    session,
    url: str,
    what: str,
    *,
    steps: "Steps | None" = None,
    timeout: float = GONE_TIMEOUT,
    interval: float = 5,
) -> None:
    wait.await_api_absent(
        lambda: None if api.get(session, url).status_code == 404 else True,
        timeout=timeout,
        interval=interval,
        desc=f"{what} gone",
        steps=steps,
        log_every=2,
    )


class _DeleteRefused(AssertionError):
    """A DELETE refused for a reason waiting does not clear."""


def delete_accepted(
    session,
    url: str,
    what: str,
    *,
    steps: "Steps | None" = None,
    timeout: float = GONE_TIMEOUT,
    interval: float = 5,
) -> requests.Response:
    """DELETE until it is accepted, and return the accepting response.

    Accepted is ``202``/``204``, or the object already gone (``404``) or already
    being deleted (``409 CONFLICT_ALREADY_DONE``). Retried while refused for
    something still going away (``_RETRIED_DELETE_REASONS``), so a parent can be
    deleted straight after its last child's delete settles. Any other refusal,
    or one that outlasts ``timeout``, raises AssertionError with its body.
    """
    last: list[requests.Response] = []

    def _attempt() -> requests.Response | None:
        resp = api.delete(session, url)
        last[:] = [resp]
        if resp.status_code in (202, 204, 404):
            return resp
        reason = error_reason(resp)
        if resp.status_code == 409 and reason == "CONFLICT_ALREADY_DONE":
            return resp
        if resp.status_code == 409 and reason in _RETRIED_DELETE_REASONS:
            return None
        raise _DeleteRefused(f"DELETE {what}: {resp.status_code}: {resp.text[:500]}")

    try:
        return wait.await_predicate(
            _attempt,
            timeout=timeout,
            interval=interval,
            desc=f"DELETE {what} accepted",
            steps=steps,
            log_every=2,
        )
    except _DeleteRefused:
        raise
    except AssertionError as exc:
        # The wait ran out; name the refusal that kept it waiting.
        if not last:
            raise
        raise AssertionError(
            f"DELETE {what} still refused after {timeout:.0f}s: "
            f"{last[0].status_code}: {last[0].text[:500]}"
        ) from exc


def delete_and_await_gone(
    session,
    url: str,
    what: str,
    *,
    steps: "Steps | None" = None,
    timeout: float = GONE_TIMEOUT,
    interval: float = 5,
) -> int:
    """:func:`delete_accepted`, then wait for the 404. Returns the DELETE's status."""
    resp = delete_accepted(session, url, what, steps=steps, timeout=timeout, interval=interval)
    await_gone(session, url, what, steps=steps, timeout=timeout, interval=interval)
    return resp.status_code


def assert_delete_refused_in_use(session, url: str, what: str) -> requests.Response:
    """A DELETE of an object something still holds is ``409 CONFLICT_IN_USE`` and
    leaves it in place, in the state it was in."""
    before = api.get_json(session, url).get("state")
    resp = api.delete(session, url)
    assert resp.status_code == 409 and error_reason(resp) == "CONFLICT_IN_USE", (
        f"DELETE {what} while in use: want 409 CONFLICT_IN_USE, got "
        f"{resp.status_code}: {resp.text[:500]}"
    )
    still = api.get(session, url)
    assert still.status_code == 200, (
        f"{what} must still exist after a refused delete, got {still.status_code}: {still.text[:300]}"
    )
    assert still.json().get("state") == before, (
        f"{what} moved {before!r} -> {still.json().get('state')!r} on a refused delete"
    )
    return resp


def assert_create_refused(
    session,
    collection_url: str,
    body: dict[str, Any],
    what: str,
    *,
    teardown: "Teardown | None" = None,
) -> requests.Response:
    """A create refused for its body (:data:`REFUSED_BODY`) writes nothing.

    A create that is wrongly accepted is handed to ``teardown`` before the
    assertion fails, so it does not leak.
    """
    resp = session.post(collection_url, json=body, timeout=60)
    item_url = f"{collection_url}/{body['id']}"
    if resp.status_code in (200, 201) and teardown is not None:
        teardown.add(item_url, f"{what} (wrongly accepted)")
    assert resp.status_code in REFUSED_BODY, (
        f"{what}: want one of {REFUSED_BODY}, got {resp.status_code}: {resp.text[:500]}"
    )
    if resp.status_code == 422:
        assert error_reason(resp) == "INVALID_ARGUMENT", f"{what}: {resp.text[:500]}"
    left = api.get(session, item_url)
    assert left.status_code == 404, (
        f"{what}: a refused create must leave nothing, GET {item_url} is {left.status_code}"
    )
    return resp


def create(
    session, collection_url: str, body: dict[str, Any], what: str, teardown: "Teardown", *, timeout: float = GONE_TIMEOUT
) -> requests.Response:
    """POST a create and, once accepted, hand the object to ``teardown``, before
    the caller asserts anything about the response. ``timeout`` is its delete's."""
    resp = session.post(collection_url, json=body, timeout=60)
    if resp.status_code in (200, 201):
        teardown.add(f"{collection_url}/{body['id']}", what, timeout=timeout)
    return resp


class Teardown:
    """Delete what a test created, newest first, each until it is gone.

    Register each object right after its create is accepted; ``run()`` in a
    ``finally`` then deletes in reverse, which is child first. It never raises
    over the test's own failure: what cannot be removed is printed and returned.
    Once one object stays, the rest are tried once each rather than waited on,
    since their parents' deletes would only be refused until the timeout.

    Also used before a create to clear a leftover of an earlier run that reused
    ``E2E_RUN_ID``: objects that do not exist are skipped.
    """

    def __init__(self, session) -> None:
        self._session = session
        self._items: list[tuple[str, str, float]] = []

    def add(self, url: str, what: str, *, timeout: float = GONE_TIMEOUT) -> None:
        self._items.append((url, what, timeout))

    def run(self, steps: "Steps | None" = None) -> list[str]:
        left: list[str] = []
        for url, what, timeout in reversed(self._items):
            try:
                if api.get(self._session, url).status_code == 404:
                    continue
                if steps:
                    steps.info(f"teardown: deleting {what}")
                delete_and_await_gone(
                    self._session, url, what, timeout=30 if left else timeout, interval=10
                )
            except Exception as exc:  # noqa: BLE001 -- never mask the test's failure
                left.append(f"{what}: {exc!r}")
                print(f"cleanup: {what} ({url}) left behind: {exc!r}")
        return left


# ---------------------------------------------------------------------------
# lab inventory
# ---------------------------------------------------------------------------


def pool_capacity_left(
    session, api_base: str, region: str, pool_id: str, prefix_length: int
) -> int | None:
    """Free ``/prefix_length`` blocks the fabric last reported for the pool.

    None when that is not known: the deployment has no capacity read, or the
    pool's capacity has not been observed yet. Advisory, as the API says.
    """
    url = f"{api.region_url(api_base, region, ADDRESS_POOLS)}/{pool_id}/capacity"
    resp = api.get(session, url)
    if resp.status_code != 200:
        return None
    for slot in resp.json().get("freePrefixSlots") or []:
        if slot.get("prefixLength") == prefix_length:
            return slot.get("available")
    return None


def available_servers(session, api_base: str, region: str, machine_type: str) -> int | None:
    """How many servers of ``machine_type`` are free (``currentState=available``).

    None when the inventory cannot be read with the e2e identity, in which case
    the caller cannot tell and goes ahead.
    """
    resp = session.get(
        api.region_url(api_base, region, "infrastructure/servers"),
        params={"machineTypeName": machine_type, "status": "available", "limit": 200},
        timeout=30,
    )
    if resp.status_code != 200:
        return None
    return len(resp.json().get("servers") or [])


# ---------------------------------------------------------------------------
# The UFO objects behind a tenant VPC, network and subnet
# ---------------------------------------------------------------------------
#
# What the KNF-690 workflows apply, in the project namespace prj-<project>
# unless noted:
#
#   VPC      Vpc <ufoCrName> (vpc-<vpc uid>), spec.backend
#   network  Network net-<network uid>, spec.vpc = the VPC's ufoCrName
#   subnet   SubnetAllocation sna-<subnet uid>, which creates Subnet
#            sn-<subnet uid> (spec.cidr = the API's cidr); the CIDR is carved
#            by SubnetPoolAllocation snpa-<subnet uid> in the platform's system
#            namespace, which differs per lab, so it is looked up by name
#   default  SecurityGroup sg-<group uid>, rewritten as the VPC's subnets
#   group    come and go and deleted with the last one

UFO_GROUP = "ufo.mirantis.com"
UFO_VERSION = "v1alpha1"


def ufo_network_name(network_uid: str) -> str:
    return f"net-{network_uid}"


def ufo_subnet_name(subnet_uid: str) -> str:
    return f"sn-{subnet_uid}"


def ufo_subnet_allocation_name(subnet_uid: str) -> str:
    return f"sna-{subnet_uid}"


def ufo_subnet_pool_allocation_name(subnet_uid: str) -> str:
    return f"snpa-{subnet_uid}"


def ufo_get(kube, plural: str, namespace: str, name: str) -> dict[str, Any] | None:
    """A UFO object, or None when it does not exist."""
    return k8s.get_custom(kube, group=UFO_GROUP, version=UFO_VERSION, plural=plural, namespace=namespace, name=name)


def ufo_find_by_name(kube, plural: str, name: str) -> dict[str, Any] | None:
    """A UFO object by name in any namespace, or None."""
    from kubernetes import client

    items = client.CustomObjectsApi(kube).list_cluster_custom_object(
        group=UFO_GROUP, version=UFO_VERSION, plural=plural, field_selector=f"metadata.name={name}"
    ).get("items", [])
    return items[0] if items else None


def await_ufo_ready(
    kube, plural: str, namespace: str, name: str, *, steps: "Steps | None" = None, timeout: float = SETTLE_TIMEOUT
) -> dict[str, Any]:
    """Wait until the UFO object exists and reports ReconcileReady=True for its
    current generation; returns it."""

    def _ready():
        cr = ufo_get(kube, plural, namespace, name)
        return cr if cr is not None and k8s.reconcile_ready(cr) else None

    return wait.await_predicate(
        _ready, timeout=timeout, interval=5, desc=f"UFO {plural}/{name} ReconcileReady", steps=steps, log_every=4
    )


def await_ufo_gone(
    kube, plural: str, name: str, *, namespace: str | None = None, steps: "Steps | None" = None,
    timeout: float = GONE_TIMEOUT,
) -> None:
    """Wait until the UFO object no longer exists (any namespace when
    ``namespace`` is None)."""

    def _gone():
        cr = ufo_get(kube, plural, namespace, name) if namespace else ufo_find_by_name(kube, plural, name)
        return True if cr is None else None

    wait.await_predicate(_gone, timeout=timeout, interval=5, desc=f"UFO {plural}/{name} gone", steps=steps, log_every=4)


def ufo_generation(cr: dict[str, Any]) -> int | None:
    return (cr.get("metadata") or {}).get("generation")
