"""East-west ClusterType with host agent settings and a network operator profile.

A ClusterType can set two things that end up in UFO objects of their own (see
``helpers/host_network_config``):

  * ``host_agent`` in a pool's network attachment, rendered into the pool's
    NetworkBundle as ``spec.host_config`` (HostConfig; k0rdent-apis KNF-525);
  * ``k8s.networkOperatorProfile``, applied as the cluster's NetworkOperatorConfig
    (KNF-622).

Both tests use ``scenarios/templates/global/cluster-type-nico-verity-hcp-ew-hostcfg.yaml``:
``nico-verity-hcp-ew`` (Verity Spectrum-X east-west fabric) plus a network
operator profile. Its pool's attachment template, shared with
``nico-verity-hcp-ew``, sets ``host_agent``.

  * ``test_cluster_type_with_host_agent_and_network_operator_profile`` makes sure
    the type exists (creates it if the lab lacks it), and reads both settings
    back through Kong (the type's pool references an attachment template, so
    ``host_agent`` comes back resolved from it). Creates no cluster and finishes
    in seconds. The type is shared and, like every global ClusterType, never
    deleted: the cluster test and the next run use it.
  * ``test_hcp_cluster_hostcfg_create_ready_terminate`` creates an HCP cluster
    from the shared ``nico-verity-hcp-ew-hostcfg`` type and asserts what the
    workflow made of both settings. The NetworkOperatorConfig is checked as soon
    as the ClusterDeployment exists (created, named like it, with the type's
    profile), then again once the cluster is Ready; the NetworkBundle's
    ``spec.host_config`` once it is Ready; and terminate must remove both. The
    cluster is deleted however the test ends: it holds the lab's only HCP
    address and a machine, and a leak would block the next run.

VERITY LABS ONLY: the type's networking is the Spectrum-X schema, so both tests
skip unless ``E2E_FABRIC_BACKEND`` is ``verity``.

MOCK BOUNDARY. The cluster test requires MOCK_MODE **off**
(``lab-inject.sh mock off``). Under mock the workflow synthesizes outcomes and
applies neither the NetworkBundle's ``host_config`` nor the NetworkOperatorConfig,
so those assertions are the point of the test and fail loudly rather than pass.

The profile the type names does not exist in the lab. The API does not check it
and UFO reports an unresolved profile in the NetworkOperatorConfig's status
without acting on it, so the cluster comes up as any other and UFO delivers no
Network Operator into a lab VM.
"""

from __future__ import annotations

import os

import pytest

from conftest import (
    auth_configured,
    ensure_global_prereqs,
    ensure_hostcfg_prereqs,
    ensure_verity_prereqs,
    fabric_backend,
    load_scenario_template,
    load_template,
)
from helpers import api, ew_verity, host_network_config, k8s, materialized_networking, wait
from helpers.names import resource_id, stamp_id
from helpers.steps import Steps


pytestmark = [pytest.mark.smoke, pytest.mark.hostcfg]

_CLUSTER_TYPES = "compute/cluster-types"
_TYPE_YAML = "global/cluster-type-nico-verity-hcp-ew-hostcfg.yaml"
# The attachment template the type's pool references; it carries `host_agent`.
_ATTACHMENT_YAML = "global/network-attachment-template-nico-lab-verity-ew.yaml"
_SCENARIO = "hcp_cluster_ew_verity_hostcfg"

_needs_api = pytest.mark.skipif(not auth_configured(), reason="API_BASE required")
_MOCK_HINT = "MOCK_MODE on? Run `lab-inject.sh mock off`."
_TYPE_ID = load_template(_TYPE_YAML)["id"]
# ensure_exists never replaces an existing object, so a lab that holds an older
# copy of the type keeps it however the YAML changes.
_STALE_TYPE_HINT = (
    "ensure_exists never replaces an existing object, so a lab holding an older "
    f"{_TYPE_ID} keeps it: `k0r.sh delete {_CLUSTER_TYPES} {_TYPE_ID}` (no cluster may "
    "use it) and rerun."
)
_verity_only = pytest.mark.skipif(
    fabric_backend() != "verity",
    reason="verity lab required (E2E_FABRIC_BACKEND)",
)


def _expected() -> host_network_config.Expected:
    return host_network_config.expected(
        load_template(_TYPE_YAML), load_template(_ATTACHMENT_YAML)
    )


@pytest.mark.templates
@_needs_api
@_verity_only
def test_cluster_type_with_host_agent_and_network_operator_profile(
    session, api_base, region
):
    """Ensure the type exists, read both settings back. Never deletes it."""
    log = Steps("ClusterType host_agent + networkOperatorProfile: ensure → read → listed")
    want = _expected()

    log.step("ensure prereqs (address pools; verity schema + nico-lab-verity-ew attachment templates)")
    ensure_global_prereqs(session, api_base, region)
    ensure_verity_prereqs(session, api_base, region)
    log.ok()

    cts = api.region_url(api_base, region, _CLUSTER_TYPES)
    ct_url = f"{cts}/{_TYPE_ID}"

    log.step(
        f"ensure ClusterType {_TYPE_ID} exists "
        f"(profile {want.profile}, host_agent {want.host_agent}; never deleted)"
    )
    existing = api.get(session, ct_url)
    if existing.status_code == 200:
        log.ok("already there, left in place")
    else:
        assert existing.status_code == 404, f"{existing.status_code}: {existing.text[:500]}"
        resp = session.post(cts, json=load_template(_TYPE_YAML), timeout=60)
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        log.ok("create accepted (201)")

    log.step("GET: both settings read back, host_agent resolved from the attachment template")
    host_network_config.assert_cluster_type(
        api.get_json(session, ct_url), want, hint=_STALE_TYPE_HINT
    )
    log.ok()

    log.step("the type is listed")
    resp = session.get(cts, params={"limit": 500}, timeout=30)
    api.raise_for_status(resp)
    listed = {t["id"] for t in resp.json().get("clusterTypes") or []}
    assert _TYPE_ID in listed, f"{_TYPE_ID} missing from the cluster-types list"
    log.ok()
    log.done()


@pytest.mark.hcp
@_needs_api
@_verity_only
# pytest.ini sets a global 1800s wall-clock kill. A Verity cluster is slower than
# the plain NICo one: see test_hcp_cluster_ew_verity for why.
@pytest.mark.timeout(3600)
def test_hcp_cluster_hostcfg_create_ready_terminate(
    session, api_base, region, project, run_id, request
):
    """Deploy from the host_agent + networkOperatorProfile type; assert both land."""
    log = Steps("Verity E/W HCP cluster with host_agent + networkOperatorProfile: create → assert → terminate")
    log.info(f"run_id={run_id}")
    want = _expected()
    type_id = _TYPE_ID

    log.step("ensure prereqs (address pools, verity templates, HCPConfig, cluster type; never deleted)")
    ensure_global_prereqs(session, api_base, region)
    ensure_verity_prereqs(session, api_base, region)
    ensure_hostcfg_prereqs(session, api_base, region)
    log.ok()

    log.step(f"the shared ClusterType {type_id} carries both settings")
    ct = api.get_json(
        session, f"{api.region_url(api_base, region, _CLUSTER_TYPES)}/{type_id}"
    )
    host_network_config.assert_cluster_type(ct, want, hint=_STALE_TYPE_HINT)
    log.ok()

    cluster_id = resource_id(request.node.name, "cluster", run_id=run_id)
    cluster = stamp_id(load_scenario_template(_SCENARIO, "cluster.yaml"), cluster_id)
    assert cluster["clusterType"].endswith(f"/{_CLUSTER_TYPES}/{type_id}"), (
        f"scenario cluster.yaml names {cluster['clusterType']!r}, not {type_id}"
    )
    clusters_url = api.region_url(api_base, region, "compute/clusters", project=project)
    cluster_url = f"{clusters_url}/{cluster_id}"

    log.step(f"ensure clean slate for cluster {cluster_id}")
    existing = api.get(session, cluster_url)
    if existing.status_code == 200:
        log.info("leftover cluster present — deleting")
        api.delete(session, cluster_url)
        wait.await_api_absent(
            lambda: None if api.get(session, cluster_url).status_code == 404 else True,
            timeout=1800,
            interval=15,
            desc=f"cluster {cluster_id} gone before recreate",
            steps=log,
            log_every=2,
        )
    elif existing.status_code != 404:
        api.raise_for_status(existing)
    else:
        log.info("no leftover cluster")
    log.ok()

    kube = k8s.api_client(os.environ.get("KUBECONFIG"))
    ns = k8s.project_namespace(project)

    # Assignments are named per physical host, so a leak from an earlier run
    # blocks this one no matter how clean the API side looks.
    ew_verity.assert_no_stuck_hgx(kube, ns, log)

    log.step(f"POST create cluster {cluster_id} on {type_id}")
    created = session.post(clusters_url, json=cluster, timeout=60)
    assert created.status_code in (200, 201), created.text
    log.ok(f"create accepted ({created.status_code})")

    def _get_cluster():
        resp = api.get(session, cluster_url)
        api.raise_for_status(resp)
        return resp.json()

    # The workflow applies the NetworkOperatorConfig right after the
    # ClusterDeployment, long before the cluster is Ready, and rolls it back with
    # everything else if the cluster then fails. So it is checked as soon as the
    # ClusterDeployment exists, rather than only after the wait for `active`:
    # a failure later in provisioning would otherwise hide whether the config was
    # ever created.
    def _noc_created():
        state = _get_cluster().get("state")
        assert state != "failed", (
            f"cluster {cluster_id} entered 'failed' before its NetworkOperatorConfig was "
            "seen: the create workflow rolls the config back with the rest"
        )
        found = k8s.find_cluster_deployment(kube, ns, slug=cluster_id)
        if not found:
            return None
        name = found["metadata"]["name"]
        noc = host_network_config.get_network_operator_config(kube, ns, name)
        return (name, noc) if noc else None

    # Set as the test gets that far. Teardown asserts only what was recorded: a
    # cluster that failed early has no complete network to check.
    cd_name = None
    net = None
    try:
        log.step("NetworkOperatorConfig is created (named like the ClusterDeployment, with the type's profile)")
        cd_name, noc = wait.await_predicate(
            _noc_created,
            timeout=900,
            interval=10,
            desc=f"NetworkOperatorConfig for cluster {cluster_id} ({_MOCK_HINT})",
            steps=log,
            log_every=3,
        )
        host_network_config.assert_network_operator_config(
            noc, cd_name, want, namespace=ns, hint=_MOCK_HINT
        )
        log.ok(f"{cd_name}: spec.profile={noc['spec']['profile']}")

        log.step("wait for cluster API state=active")
        cluster_obj = wait.await_api_state(
            _get_cluster,
            "active",
            what=f"cluster {cluster_id}",
            timeout=1800,
            interval=15,
            steps=log,
            log_every=2,
        )
        cluster_uid = cluster_obj["uid"]
        log.info(f"cluster uid={cluster_uid}")

        def _cd_ready():
            cd = k8s.find_cluster_deployment(kube, ns, slug=cluster_id, uid=cluster_uid)
            if not cd:
                return None
            if not k8s.cluster_deployment_ready(cd):
                return None
            return cd

        log.step(f"wait for ClusterDeployment Ready in {ns} (slug={cluster_id})")
        cd = wait.await_predicate(
            _cd_ready,
            timeout=1800,
            interval=15,
            desc="ClusterDeployment Ready",
            steps=log,
            log_every=2,
        )
        assert cd["metadata"]["name"] == cd_name, (
            f"ClusterDeployment is {cd['metadata']['name']!r}, but the NetworkOperatorConfig "
            f"was created for {cd_name!r}"
        )
        log.info(f"ClusterDeployment {cd_name} Ready")

        log.step("record the cluster's materialized networking (VPC rows + UFO objects)")
        net = materialized_networking.snapshot(
            session, api_base, region, project, kube,
            owner_kind="cluster", owner_uid=cluster_uid,
        )
        log.ok(net.describe())

        log.step("host_agent reached every pool's NetworkBundle as spec.host_config")
        bundles = net.crs.get("networkbundles") or []
        assert bundles, (
            f"no NetworkBundle in {ns} for cluster {cluster_id}: the workflow rendered none. "
            + _MOCK_HINT
        )
        for name, host_config in host_network_config.network_bundle_host_configs(
            kube, ns, bundles
        ).items():
            assert host_network_config.covers(host_config, want.host_agent), (
                f"NetworkBundle {name}: spec.host_config is {host_config!r}, "
                f"want {want.host_agent!r} (the pool's networkAttachment.host_agent)"
            )
            log.info(f"{name}: spec.host_config = {host_config}")
        log.ok()

        log.step(f"the NetworkOperatorConfig {cd_name} is still there now the cluster is Ready")
        host_network_config.assert_network_operator_config(
            host_network_config.get_network_operator_config(kube, ns, cd_name),
            cd_name,
            want,
            namespace=ns,
            hint=_MOCK_HINT,
        )
        log.ok()
    finally:
        # Always give the machine and the HCP address back, whatever failed above:
        # the lab has one address, so a leaked cluster blocks every later HCP run,
        # and leaves HGXTenantAssignments that block the next Verity run too.
        log.step(f"DELETE cluster {cluster_id}")
        deleted = api.delete(session, cluster_url)
        assert deleted.status_code in (202, 204), deleted.text
        log.ok(f"delete accepted ({deleted.status_code})")

        log.step("wait for cluster gone")
        wait.await_api_absent(
            lambda: None if api.get(session, cluster_url).status_code == 404 else True,
            timeout=1800,
            interval=15,
            desc=f"cluster {cluster_id} deleted",
            steps=log,
            log_every=2,
        )

        if net is not None:
            log.step("assert the cluster's materialized networking went with it")
            materialized_networking.await_gone(session, api_base, region, kube, net, steps=log)

        if cd_name is not None:
            log.step(f"assert the NetworkOperatorConfig {cd_name} went with it")
            wait.await_predicate(
                lambda: host_network_config.get_network_operator_config(kube, ns, cd_name) is None,
                timeout=300,
                interval=5,
                desc=f"NetworkOperatorConfig {cd_name} deleted",
                steps=log,
            )
    log.done()
