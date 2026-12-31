"""A hosted cluster on tenant networks: its workers reach an API outside their VPC.

k0rdent-apis KNF-692 (``docs/specs/2026-12-24-knf-692-clusters-on-tenant-networks-design.md``).
test_cluster_tenant_networks puts a standalone cluster on tenant networks, whose
API server is a node of its own. A hosted one's runs on the Control Platform, so
the workers leave the tenant VPC for a LoadBalancer address, on two ports: 6443
for the API, and 8132 for the konnectivity tunnel, which the API server uses to
reach the kubelets. On the lab, through the API:

  * a VPC of the project's own, an ``l3vpn`` network and a subnet in it, and the
    project network attachment that puts the pool's NIC there
    (``helpers/node_network.py``);
  * a cluster on ``nico-hcp`` whose pool links the attachment, with no
    ``networkSchemaRef`` and no ``vipSubnetRef``, which a hosted control plane has
    no use for: the create and the GET show the link, its NetworkBundle connects
    the NIC to the tenant network only, and it owns no VPC and no network;
  * it turns ``active`` with its worker Ready, so 6443 is reached, and a pod's
    logs and exec work, so 8132 is. The second is checked on its own: with that
    port closed the cluster still looks healthy;
  * deleting it leaves the VPC, the network, the subnet and the attachment as
    they were; they then delete one at a time.

LAB: the two ports have to be open in the groups UFO writes to NICo. That is the
operator's setting, the NICo backend's ``securityGroups.defaultRules`` in UFO's
config, and k0rdent-apis does not show it, so the test does not look for it: where
DPUs enforce the groups, a closed 6443 leaves the cluster short of ``active`` and
a closed 8132 fails logs and exec. The NICo mock enforces none.

Skips: no API_BASE; the deployment serves no project network attachments,
creates no tenant VPCs, or cannot link a project attachment from a cluster;
the layout cannot be mapped onto one tenant network; no usable address pool;
no free server of the pool's machine type.

MOCK BOUNDARY: the workload cluster has to exist, so MOCK_MODE must be off.
"""

from __future__ import annotations

import ipaddress
import os

import pytest

from conftest import auth_configured, ensure_global_prereqs, load_scenario_template
from helpers import api, clusters, k8s, node_network, workload
from helpers import tenant_networks as tn
from helpers.names import resource_id, stamp_id
from helpers.steps import Steps

pytestmark = [
    pytest.mark.hcp,
    pytest.mark.tenantvpc,
    # As test_cluster_tenant_networks: 1800s each for the cluster's create and
    # delete, and the tenant objects' on top.
    pytest.mark.timeout(5400),
    pytest.mark.skipif(not auth_configured(), reason="API_BASE required"),
]

_SCENARIO = "hcp_cluster_tenant_networks"
_SHORT_STEM = "test_hctn"
#: The konnectivity tunnel's port on the hosted API's address, for the log.
_KONNECTIVITY_PORT = 8132


def test_hcp_cluster_on_tenant_network(session, api_base, region, project, run_id, request):
    """VPC -> network -> subnet -> project attachment -> a hosted cluster on it,
    with logs and exec through its API; teardown leaves the tenant objects."""
    log = Steps("Hosted cluster on tenant networks")
    log.info(f"run_id={run_id} project={project}")

    net = node_network.NodeNetwork(
        session, api_base, region, project, test_name=request.node.name, short_stem=_SHORT_STEM, run_id=run_id,
    )
    cluster_id = resource_id(request.node.name, "cluster", run_id=run_id)
    clusters_url = api.region_url(api_base, region, clusters.CLUSTERS, project)
    cluster_url = f"{clusters_url}/{cluster_id}"

    log.step("ensure global prereqs (never deleted) and project network attachments")
    ensure_global_prereqs(session, api_base, region)
    node_network.require_attachments_served(session, api_base, region, project)
    log.ok()

    # --------------------------------------------------------- lab discovery
    cluster_yaml = load_scenario_template(_SCENARIO, "cluster.yaml")
    ct_link = cluster_yaml["clusterType"]
    pool_ids = [entry["id"] for entry in cluster_yaml["nodePools"]]
    nodes = sum(entry["nodeCount"] for entry in cluster_yaml["nodePools"])
    log.step(f"read ClusterType {ct_link}: machine type, NIC layout, address pool; {nodes} free server(s)")
    ct = api.get_json(session, f"{api_base}{ct_link}")
    assert (ct.get("k8s") or {}).get("controlPlane", {}).get("type") == "hcp", f"{ct_link} is not a hosted type"
    plan = node_network.discover(session, api_base, ct, pool_ids)
    node_network.require_free_prefixes(session, api_base, region, plan, {plan.prefix_length})
    node_network.require_free_servers(session, api_base, region, plan, nodes, steps=log)

    log.step("ensure clean slate (leftovers of a run that reused E2E_RUN_ID)")
    leftovers = tn.Teardown(session)
    for url, what in net.objects():
        leftovers.add(url, what)
    leftovers.add(cluster_url, f"cluster {cluster_id}", timeout=clusters.TIMEOUT)
    left = leftovers.run(log)
    assert not left, f"leftovers of an earlier run could not be removed: {left}"
    log.ok()

    teardown = tn.Teardown(session)
    try:
        net.create(plan, teardown, log)
        want_links = {pool_id: {"attachment": net.att_link} for pool_id in pool_ids}

        # ------------------------------------------------------------ cluster
        log.step(f"POST cluster {cluster_id} on {ct_link}, its pool linking {net.att_id}")
        body = net.link_pools(stamp_id(cluster_yaml, cluster_id))
        resp = tn.create(session, clusters_url, body, f"cluster {cluster_id}", teardown, timeout=clusters.TIMEOUT)
        if resp.status_code == 422 and "cannot link" in tn.error_message(resp):
            pytest.skip(
                "the deployed k0rdent-apis cannot link a project network attachment from a cluster yet: "
                f"{tn.error_message(resp)[:300]}"
            )
        assert resp.status_code in (200, 201), f"{resp.status_code}: {resp.text[:500]}"
        cluster_uid = resp.json()["uid"]
        _assert_linked(resp.json(), want_links, "create")
        log.ok(f"accepted ({resp.status_code}), uid={cluster_uid}")

        kube = k8s.api_client(os.environ.get("KUBECONFIG"))
        ns = k8s.project_namespace(project)
        net_cr = tn.ufo_network_name(net.network["uid"])
        log.step(f"its NetworkBundle connects the NIC to {net_cr} ({net.net_id}) only")
        cd = clusters.await_deployment(kube, ns, cluster_id, cluster_uid, steps=log)
        rid = clusters.rid_of(cd)
        log.ok(", ".join(clusters.await_bundles_on(kube, ns, rid, len(pool_ids), net_cr, steps=log)))

        log.step("wait for cluster API state=active and its ClusterDeployment Ready")
        cluster_obj = clusters.await_active(session, cluster_url, f"cluster {cluster_id}", steps=log)
        clusters.await_deployment_ready(kube, ns, cluster_id, cluster_uid, steps=log)

        log.step("the GET shows the link; the cluster owns no VPC or network")
        _assert_linked(cluster_obj, want_links, "GET")
        clusters.assert_owns_no_network(session, api_base, region, project, cluster_uid)
        log.ok()

        # ------------------------------------------------- the workload cluster
        guest = workload.api_client(kube, ns, cd["metadata"]["name"])
        host, port = workload.api_address(guest)
        subnet = net.subnet["cidr"]
        log.step(f"its API is {host}:{port}, outside the workers' subnet {subnet}; {nodes} Ready node(s)")
        assert ipaddress.ip_address(host) not in ipaddress.ip_network(subnet), (
            f"the hosted API {host} is in the tenant subnet {subnet}: this no longer tests a way out of the VPC"
        )
        node_names = workload.await_ready_nodes(guest, nodes, steps=log)

        for node in node_names:
            log.step(f"logs and exec of a pod on {node}, through the konnectivity tunnel ({_KONNECTIVITY_PORT})")
            workload.assert_logs_and_exec(guest, node, steps=log)

        # ------------------------------------------------------------ teardown
        log.step(f"DELETE cluster {cluster_id}")
        clusters.delete_and_await_gone(session, cluster_url, f"cluster {cluster_id}", steps=log)
        log.step("its NetworkBundles are gone; the tenant objects stay")
        clusters.await_bundles_gone(kube, ns, rid, steps=log)
        net.assert_intact()
        log.ok()
        net.delete(log)
        log.done()
    finally:
        clusters.cancel_in_flight(session, cluster_url, log)
        left = teardown.run(log)
        if left:
            print(f"cleanup: left behind: {left}")


def _assert_linked(cluster: dict, want_links: dict, what: str) -> None:
    got = {p.get("id"): p.get("networkAttachmentRef") for p in cluster.get("nodePools") or []}
    assert got == want_links, f"{what}: networkAttachmentRef per pool {got}, want {want_links}"
    for absent in ("networkSchemaRef", "vipSubnetRef"):
        assert not cluster.get(absent), f"{what}: {absent}={cluster.get(absent)!r}, want none"
