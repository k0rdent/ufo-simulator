"""Adding a worker to a cluster without a LoadBalancer subnet installs no MetalLB.

A cluster on network attachments of the project (k0rdent-apis KNF-692) carves no
subnet of its ClusterType's, so with metallb enabled in the type it still has no
LoadBalancer subnet, and its create skips MetalLB: there is no pool to serve.
A scale has to skip it as well. It does not (read from k0rdent-apis main
1d382e39b): the create's gate, ``metalLBServiceGate``, takes the subnet, while
the scale's, ``phaseResolveMetalLBStaticConfig``, looks at the type's services
alone, and its input does not carry the subnet. So the scale assembles the BGP
peers and applies the MultiClusterService ``metallb-bgppeers-<rid>``, which
depends on ``metallb-static-<rid>``, which the create never applied. The step
never fails the scale, so the cluster shows nothing.

On the lab, through the API:

  * a tenant VPC, network, subnet and project network attachment
    (``helpers/node_network.py``) and a cluster on ``nico-hcp-metallb``, one
    worker, linking it. Once it is ``active`` neither MultiClusterService exists;
  * the pool scaled to 2. The peers step ends before the scale does, so once the
    cluster is ``active`` again, with two Ready nodes, the object is there or it
    never will be;
  * deleting the cluster leaves neither object, and the tenant objects as they
    were.

The control plane's kind makes no difference to the scale, so a hosted one is
used: a standalone cluster would need a third server.

EXPECTED FAILURE: ``StrayPeers`` is raised for the stray object alone, once the
rest has passed, and the test is marked xfail for it, strictly. Any other failure
fails the test, and so does the fix: remove the marker then.

An absent object must mean the scale left it out, not that this lab could not
have made one. The worker makes none without a MetalLB catalog ServiceTemplate
name, with FRR-K8s off, or without its BGP AS number, nor for a node whose
gateway NICo has not reported. The test skips on the first three before it
creates anything, and on the last after the scale. The template name may be of
one that does not exist (``k0rdent_apis_metallb_catalog_service_template`` of
ansible/k0rdent-apis.yml): nothing looks it up before the object is applied.

Skips: also as test_hcp_cluster_tenant_networks, for two servers.

MOCK BOUNDARY: MOCK_MODE must be off; a mocked worker applies nothing.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from conftest import auth_configured, ensure_global_prereqs, ensure_metallb_prereqs, load_scenario_template
from helpers import api, clusters, k8s, node_network, workload
from helpers import tenant_networks as tn
from helpers.names import resource_id, stamp_id
from helpers.steps import Steps


class StrayPeers(AssertionError):
    """The scale applied a MetalLB object for a cluster that has no MetalLB."""


pytestmark = [
    pytest.mark.hcp,
    pytest.mark.tenantvpc,
    # 1800s each for the cluster's create, scale and delete, and the tenant
    # objects' on top.
    pytest.mark.timeout(7200),
    pytest.mark.skipif(not auth_configured(), reason="API_BASE required"),
]

_SCENARIO = "cluster_metallb_scale"
_SHORT_STEM = "test_mlbs"
_WORKERS_AFTER = 2
_WORKER_DEPLOYMENT = "workflow-worker"


def _metallb_objects(kube, rid: str) -> dict[str, dict[str, Any]]:
    """The MetalLB MultiClusterServices of a cluster that exist, by name."""
    found = {}
    for name in (f"metallb-static-{rid}", f"metallb-bgppeers-{rid}"):
        obj = k8s.get_cluster_custom(kube, "k0rdent.mirantis.com", "v1beta1", "multiclusterservices", name)
        if obj is not None:
            found[name] = obj
    return found


def _describe(obj: dict[str, Any]) -> str:
    """What to report of a stray object: what it waits for, and what KCM says."""
    spec, status = obj.get("spec") or {}, obj.get("status") or {}
    return json.dumps(
        {
            "created": obj["metadata"].get("creationTimestamp"),
            "dependsOn": spec.get("dependsOn"),
            "services": [
                {"name": s.get("name"), "template": s.get("template")}
                for s in (spec.get("serviceSpec") or {}).get("services") or []
            ],
            "conditions": [
                {k: c.get(k) for k in ("type", "status", "reason", "message")} for c in status.get("conditions") or []
            ],
        }
    )


def _require_peers_possible(kube) -> None:
    """Skip when this lab's worker would assemble no peers for any cluster."""
    env = k8s.deployment_env(kube, os.environ.get("K0R_NAMESPACE", "k0rdent-apis"), _WORKER_DEPLOYMENT)
    if env.get("MOCK_MODE", "false").lower() == "true":
        pytest.skip("MOCK_MODE is on: the worker applies nothing")
    if not env.get("METALLB_CATALOG_SERVICE_TEMPLATE"):
        pytest.skip(
            "the worker has no METALLB_CATALOG_SERVICE_TEMPLATE, so it skips the peers of every cluster and this "
            "test could not fail; set k0rdent_apis_metallb_catalog_service_template (any name) and re-run "
            "ansible/k0rdent-apis.yml"
        )
    if env.get("METALLB_FRRK8S_ENABLED", "").lower() != "true":
        pytest.skip("the worker has METALLB_FRRK8S_ENABLED off, so it skips the peers of every cluster")
    if not (env.get("DEFAULT_NICO_BGP_LOCAL_ASN") or "0").isdigit() or int(env.get("DEFAULT_NICO_BGP_LOCAL_ASN") or 0) <= 0:
        pytest.skip("the worker has no DEFAULT_NICO_BGP_LOCAL_ASN, so it skips the peers of every cluster")


def _nodes_with_gateway(kube, ns: str, cluster_deployment: str) -> list[str]:
    """The cluster's nodes NICo has reported a gateway for, which is what makes
    the worker give one a peer: CAPN's NicoNetworkConfigs, not UFO's."""
    items = k8s.list_custom(
        kube, group="infrastructure.cluster.x-k8s.io", version="v1beta2", plural="niconetworkconfigs", namespace=ns
    ).get("items", [])
    out = []
    for item in items:
        status = item.get("status") or {}
        interfaces = (status.get("nico") or {}).get("interfaces") or []
        if (status.get("cluster") or {}).get("name") == cluster_deployment and any(i.get("gatewayv4") for i in interfaces):
            out.append(item["metadata"]["name"])
    return out


@pytest.mark.xfail(
    raises=StrayPeers,
    strict=True,
    reason="k0rdent-apis: a worker scale does not check that the cluster has a LoadBalancer subnet",
)
def test_scale_without_lb_subnet_installs_no_metallb(session, api_base, region, project, run_id, request):
    """A cluster on tenant networks, metallb enabled in its type: no MetalLB
    object after the create, none after a worker is added, none after the delete."""
    log = Steps("A worker scale leaves MetalLB alone")
    log.info(f"run_id={run_id} project={project}")
    kube = k8s.api_client(os.environ.get("KUBECONFIG"))
    ns = k8s.project_namespace(project)

    log.step("the worker would assemble MetalLB peers for a cluster that has MetalLB")
    _require_peers_possible(kube)
    log.ok()

    net = node_network.NodeNetwork(
        session, api_base, region, project, test_name=request.node.name, short_stem=_SHORT_STEM, run_id=run_id,
    )
    cluster_id = resource_id(request.node.name, "cluster", run_id=run_id)
    clusters_url = api.region_url(api_base, region, clusters.CLUSTERS, project)
    cluster_url = f"{clusters_url}/{cluster_id}"

    log.step("ensure global prereqs and the nico-hcp-metallb ClusterType (never deleted)")
    ensure_global_prereqs(session, api_base, region)
    ensure_metallb_prereqs(session, api_base, region)
    node_network.require_attachments_served(session, api_base, region, project)
    log.ok()

    # --------------------------------------------------------- lab discovery
    cluster_yaml = load_scenario_template(_SCENARIO, "cluster.yaml")
    ct_link = cluster_yaml["clusterType"]
    (pool,) = cluster_yaml["nodePools"]
    assert pool["nodeCount"] < _WORKERS_AFTER, f"the scenario starts at {pool['nodeCount']} worker(s): nothing to add"
    log.step(f"read ClusterType {ct_link}: metallb on, NIC layout, address pool; {_WORKERS_AFTER} free servers")
    ct = api.get_json(session, f"{api_base}{ct_link}")
    services = {s.get("name"): s for s in (ct.get("k8s") or {}).get("services") or []}
    assert services.get("metallb", {}).get("enabled"), f"{ct_link} does not enable metallb: services={list(services)}"
    plan = node_network.discover(session, api_base, ct, [pool["id"]])
    node_network.require_free_prefixes(session, api_base, region, plan, {plan.prefix_length})
    node_network.require_free_servers(session, api_base, region, plan, _WORKERS_AFTER, steps=log)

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

        # ------------------------------------------------------------- create
        log.step(f"POST cluster {cluster_id} on {ct_link}, {pool['nodeCount']} worker(s), its pool linking {net.att_id}")
        body = net.link_pools(stamp_id(cluster_yaml, cluster_id))
        resp = tn.create(session, clusters_url, body, f"cluster {cluster_id}", teardown, timeout=clusters.TIMEOUT)
        if resp.status_code == 422 and "cannot link" in tn.error_message(resp):
            pytest.skip(
                "the deployed k0rdent-apis cannot link a project network attachment from a cluster yet: "
                f"{tn.error_message(resp)[:300]}"
            )
        assert resp.status_code in (200, 201), f"{resp.status_code}: {resp.text[:500]}"
        cluster_uid = resp.json()["uid"]
        log.ok(f"accepted ({resp.status_code}), uid={cluster_uid}")

        log.step("wait for cluster API state=active and its ClusterDeployment Ready")
        clusters.await_active(session, cluster_url, f"cluster {cluster_id}", steps=log)
        cd = clusters.await_deployment_ready(kube, ns, cluster_id, cluster_uid, steps=log)
        cd_name, rid = cd["metadata"]["name"], clusters.rid_of(cd)

        log.step("the create applied no MetalLB object: the cluster has no LoadBalancer subnet")
        after_create = _metallb_objects(kube, rid)
        assert not after_create, f"the create applied {[(n, _describe(o)) for n, o in after_create.items()]}"
        log.ok()

        # -------------------------------------------------------------- scale
        log.step(f"scale {pool['id']} {pool['nodeCount']} -> {_WORKERS_AFTER}, wait active with that many Ready nodes")
        clusters.scale_pool(session, cluster_url, pool["id"], _WORKERS_AFTER)
        clusters.await_active(session, cluster_url, f"cluster {cluster_id}", steps=log)
        workload.await_ready_nodes(workload.api_client(kube, ns, cd_name), _WORKERS_AFTER, steps=log)

        log.step("did the scale apply a MetalLB object?")
        stray = _metallb_objects(kube, rid)
        reported = {name: _describe(obj) for name, obj in stray.items()}
        for name, text in reported.items():
            log.info(f"STRAY {name}: {text}")
        if not stray:
            gateways = _nodes_with_gateway(kube, ns, cd_name)
            if not gateways:
                pytest.skip(f"NICo reports no gateway for any node of {cd_name}, so the worker had no peer to assemble")
            log.ok(f"none, with a gateway known for {len(gateways)} node(s)")

        # ------------------------------------------------------------- delete
        log.step(f"DELETE cluster {cluster_id}")
        clusters.delete_and_await_gone(session, cluster_url, f"cluster {cluster_id}", steps=log)
        log.step("no MetalLB object is left behind; the tenant objects stay")
        left_behind = _metallb_objects(kube, rid)
        assert not left_behind, f"the cluster's delete left {sorted(left_behind)}"
        net.assert_intact()
        log.ok()
        net.delete(log)

        if reported:
            raise StrayPeers(
                f"scaling {pool['id']} to {_WORKERS_AFTER} applied {reported} for cluster {cluster_id}, which has no "
                f"LoadBalancer subnet and no MetalLB"
            )
        log.done()
    finally:
        clusters.cancel_in_flight(session, cluster_url, log)
        left = teardown.run(log)
        if left:
            print(f"cleanup: left behind: {left}")
