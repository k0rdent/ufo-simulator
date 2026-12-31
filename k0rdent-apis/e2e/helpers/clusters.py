"""Compute clusters: lifecycle waits, worker scale, and the objects behind one.

The names come from k0rdent-apis: a cluster's ClusterDeployment is ``cd-<rid>``,
where rid is the compressed cluster uid, and what the workflows create for it
carries the same rid (NetworkBundles ``nb-<rid>-<pool>``, MultiClusterServices
``metallb-static-<rid>`` and ``metallb-bgppeers-<rid>``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from helpers import api, k8s, secgroups, wait
from helpers import tenant_networks as tn

if TYPE_CHECKING:
    from helpers.steps import Steps

CLUSTERS = "compute/clusters"

#: As test_hcp_cluster: each of a cluster's create, scale and delete.
TIMEOUT = 1800
INTERVAL = 15
#: The ClusterDeployment and the bundles appear early in the create workflow: on
#: kof2 both within about a minute of the create.
RENDER_TIMEOUT = 300


# ---------------------------------------------------------------------------
# through the API
# ---------------------------------------------------------------------------


def await_active(session, url: str, what: str, *, steps: "Steps | None" = None) -> dict[str, Any]:
    return tn.await_active(session, url, what, steps=steps, timeout=TIMEOUT, interval=INTERVAL)


def cancel_in_flight(session, url: str, steps: "Steps") -> None:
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
        steps.info(f"teardown: cancel {url.rsplit('/', 1)[-1]} ({cluster.get('state')}): {cancelled.status_code}")
    except Exception as exc:  # noqa: BLE001 -- never mask the test's failure
        print(f"cleanup: cancel {url}: {exc!r}")


def delete_and_await_gone(session, url: str, what: str, *, steps: "Steps | None" = None) -> None:
    """DELETE a settled cluster, accepted the first time, and wait for the 404."""
    deleted = api.delete(session, url)
    assert deleted.status_code in (202, 204), f"DELETE {what}: {deleted.status_code}: {deleted.text[:500]}"
    tn.await_gone(session, url, what, steps=steps, timeout=TIMEOUT, interval=INTERVAL)


def scale_pool(session, url: str, pool_id: str, node_count: int) -> dict[str, Any]:
    """Set one node pool's size (an absolute count); returns the accepted cluster.

    It must be ``updating`` in the response: a wait for ``active`` straight after
    this one would otherwise return before the scale has run.
    """
    resp = session.post(f"{url}/scale", json={"nodePools": [{"id": pool_id, "nodeCount": node_count}]}, timeout=60)
    assert resp.status_code in (200, 202), f"scale {pool_id} to {node_count}: {resp.status_code}: {resp.text[:500]}"
    cluster = resp.json()
    assert cluster.get("state") == "updating", f"scale {pool_id} to {node_count}: state={cluster.get('state')!r}, want 'updating'"
    return cluster


def assert_owns_no_network(session, api_base: str, region: str, project: str, cluster_uid: str) -> None:
    """A cluster on a project network attachment creates no VPC and no network."""
    owned = secgroups.owner_vpcs(
        session, api_base, region, project, owner_kind="cluster", owner_uid=cluster_uid, backend=None,
    )
    assert owned == [], f"a cluster on a project attachment creates no VPC, but owns {[v.get('id') for v in owned]}"
    networks = api.list_items(session, api.region_url(api_base, region, tn.NETWORKS, project), params={"limit": 500})
    owned = [n.get("id") for n in networks if n.get("ownerKind") == "cluster" and n.get("ownerId") == cluster_uid]
    assert owned == [], f"a cluster on a project attachment creates no network, but owns {owned}"


# ---------------------------------------------------------------------------
# in the management cluster
# ---------------------------------------------------------------------------


def await_deployment(kube, ns: str, cluster_id: str, cluster_uid: str, *, steps: "Steps | None" = None) -> dict[str, Any]:
    """Wait until the cluster's ClusterDeployment exists; returns it."""
    return wait.await_predicate(
        lambda: k8s.find_cluster_deployment(kube, ns, slug=cluster_id, uid=cluster_uid),
        timeout=RENDER_TIMEOUT,
        interval=INTERVAL,
        desc=f"ClusterDeployment of {cluster_id}",
        steps=steps,
        log_every=2,
    )


def await_deployment_ready(kube, ns: str, cluster_id: str, cluster_uid: str, *, steps: "Steps | None" = None) -> dict[str, Any]:
    def _ready():
        found = k8s.find_cluster_deployment(kube, ns, slug=cluster_id, uid=cluster_uid)
        return found if found and k8s.cluster_deployment_ready(found) else None

    return wait.await_predicate(
        _ready, timeout=TIMEOUT, interval=INTERVAL, desc="ClusterDeployment Ready", steps=steps, log_every=2,
    )


def rid_of(cluster_deployment: dict[str, Any]) -> str:
    return cluster_deployment["metadata"]["name"].removeprefix("cd-")


def bundles(kube, ns: str, rid: str) -> list[dict[str, Any]]:
    """The UFO NetworkBundles of a cluster, one per node pool."""
    items = k8s.list_custom(kube, group=tn.UFO_GROUP, version=tn.UFO_VERSION, plural="networkbundles", namespace=ns)
    return [b for b in items.get("items", []) if b["metadata"]["name"].startswith(f"nb-{rid}-")]


def await_bundles_on(kube, ns: str, rid: str, pools: int, network_cr: str, *, steps: "Steps | None" = None) -> list[str]:
    """Wait for a NetworkBundle per pool, each connecting its NIC to
    ``network_cr`` and no other network; returns their names."""
    found = wait.await_predicate(
        lambda: (lambda got: got if len(got) == pools else None)(bundles(kube, ns, rid)),
        timeout=RENDER_TIMEOUT,
        interval=INTERVAL,
        desc=f"{pools} NetworkBundle(s) nb-{rid}-*",
        steps=steps,
        log_every=2,
    )
    for bundle in found:
        ethernets = ((bundle.get("spec") or {}).get("networkv2") or {}).get("ethernets") or {}
        nets = {(e.get("connectToNetwork") or {}).get("name") for e in ethernets.values() if e.get("connectToNetwork")}
        assert nets == {network_cr}, (
            f"NetworkBundle {bundle['metadata']['name']} connects {sorted(n for n in nets if n)}, want only {network_cr}"
        )
    return [b["metadata"]["name"] for b in found]


def await_bundles_gone(kube, ns: str, rid: str, *, steps: "Steps | None" = None) -> None:
    wait.await_predicate(
        lambda: True if not bundles(kube, ns, rid) else None,
        timeout=tn.GONE_TIMEOUT, interval=10, desc=f"bundles nb-{rid}-* gone", steps=steps,
    )
