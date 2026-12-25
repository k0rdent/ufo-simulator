"""VMs taking two of a BM host's GPUs over NVLink, and giving them back.

No VM is started: the test writes the VirtServerNicAttachments a VM provider
would write.
"""

from __future__ import annotations

import os
import time

import pytest

from conftest import (
    auth_configured,
    ensure_global_prereqs,
    ensure_nvlink_prereqs,
    load_scenario_template,
)
from helpers import api, k8s, materialized_networking, vsna, wait
from helpers.names import resource_id, stamp_id
from helpers.steps import Steps

pytestmark = [pytest.mark.nvlink, pytest.mark.timeout(4 * 3600)]

_SCENARIO = "vsna_nvlink"


def _await_attached(host: vsna.Host, vm: vsna.Attachment, want: vsna.Gpus, log: Steps):
    """From just after ``vm`` asked for GPUs 2 and 3 until NICo has moved them."""
    log.info(f"UFO holds the change for other VMs: {vm.name} Pending, the host unchanged")

    def _held():
        phase = vm.status().get("phase")
        assert phase != "Attached", f"{vm.name} is Attached before any GPU moved"
        # The configs are read before the hold is seen, so it was there throughout.
        before = vsna.gpus(host.ufo_config()), vsna.gpus(host.capn_config())
        return before if phase == "Pending" and vsna.held(host) else None

    before = wait.await_predicate(
        _held, timeout=vsna.AT_ONCE_SECONDS, interval=2, desc="the change held", steps=log
    )
    assert before == (host.defaults, host.defaults), f"held, but the configs have {before}"

    def _attached():
        status = vm.status()
        assert status.get("phase") != "Error", f"{vm.name}: {status}"
        return status if status.get("phase") == "Attached" else None

    status = wait.await_predicate(
        _attached, timeout=vsna.MOVE_SECONDS, desc=f"{vm.name} Attached", steps=log, log_every=6
    )
    # No waiting here: Attached means NICo is done.
    assert not (problems := vsna.host_problems(host, want)), "Attached too early: " + "; ".join(problems)
    assert status.get("vmiUID") == vm.vmi_uid, status
    ports = {p["deviceInstance"]: (p["partitionId"], p["state"]) for p in status["ports"]}
    assert ports == {device: (want[device], "Ready") for device in (2, 3)}, status
    log.ok(f"NICo has {want}")


def _stop(host: vsna.Host, vm: vsna.Attachment, want: vsna.Gpus, log: Steps):
    """Stop ``vm``; return once UFO holds the return of its GPUs."""
    vm.stop()
    wait.await_predicate(
        lambda: vsna.held(host),
        timeout=vsna.AT_ONCE_SECONDS,
        interval=1,
        desc=f"the return of the GPUs of {vm.name} held",
        steps=log,
    )
    assert vsna.gpus(host.capn_config()) == want, f"the GPUs of {vm.name} went back without a wait"


def _restart(host: vsna.Host, vm: vsna.Attachment, want: vsna.Gpus, log: Steps):
    """Stop ``vm`` and start it again: its GPUs stay, so it is Attached at once."""
    generation = host.capn_config()["metadata"]["generation"]
    _stop(host, vm, want, log)
    vmi_uid = "33333333-0000-4000-8000-00000000000a"
    vm.start(vmi_uid)

    def _not_attached() -> list[str]:
        status = vm.status()
        got = status.get("phase"), status.get("vmiUID")
        out = vsna.host_problems(host, want)
        return out if got == ("Attached", vmi_uid) else [*out, f"{vm.name} is {got}"]

    vsna.await_none(
        _not_attached,
        desc=f"{vm.name} Attached at once after a restart",
        timeout=vsna.AT_ONCE_SECONDS,
        interval=2,
        steps=log,
    )
    assert host.capn_config()["metadata"]["generation"] == generation, "a restart changed CAPN's config"
    log.ok("NICo was not asked for anything")


def _hand_over(
    host: vsna.Host, old: vsna.Attachment, new: vsna.Attachment, want: vsna.Gpus, log: Steps
):
    """Stop ``old`` and start ``new`` on its GPUs, while UFO gives them back to the host.

    UFO once called ``new`` Attached in that moment, from the config it was about to
    change, and then took the GPUs from a VM that could be running
    (unified-fabric-operator PR 832). The two overlap for milliseconds, so the test
    holds UFO's write open.
    """
    with vsna.held_release(host) as await_held:
        _stop(host, old, want, log)
        await_held(vsna.HOLD_SECONDS + 30)
        new.create(host, [2, 3])
        attached = False
        deadline = time.monotonic() + 10
        while not attached and time.monotonic() < deadline:
            attached = new.status().get("phase") == "Attached"
            time.sleep(0.5)
    wait.await_predicate(
        lambda: vsna.gpus(host.capn_config()) == host.defaults,
        timeout=vsna.AT_ONCE_SECONDS,
        interval=1,
        desc=f"the GPUs of {old.name} given back to the host",
        steps=log,
    )
    assert not attached, f"{new.name} was Attached, and then UFO took its GPUs out of its partition"


def _detach(host: vsna.Host, vm: vsna.Attachment, log: Steps):
    """Delete ``vm``; return once it is gone, which must not be before NICo is done."""
    vm.delete()

    def _not_released() -> list[str]:
        # Let go before NICo is done, another VM could get GPUs still in this partition.
        left = vm.get()
        assert left, "the attachment is gone before NICo gave the GPUs back"
        phase = (left.get("status") or {}).get("phase")
        out = vsna.config_problems(host, host.defaults)
        return out if phase == "Detaching" else [*out, f"{vm.name} is {phase}, want Detaching"]

    vsna.await_none(
        _not_released,
        desc=f"{vm.name} Detaching, and both configs give the GPUs back at once",
        timeout=vsna.AT_ONCE_SECONDS,
        interval=2,
        steps=log,
    )
    vm.await_gone(log)
    assert not (problems := vsna.host_problems(host, host.defaults)), (
        "gone too early: " + "; ".join(problems)
    )


@pytest.mark.skipif(not auth_configured(), reason="API_BASE required")
def test_vsna_nvlink(session, api_base, region, project, run_id, request):
    """Give 2 of a host's 4 GPUs to a VM, restart it, give them to another one, then back to the host."""
    log = Steps("VSNA: a VM's GPUs over NVLink")
    log.info(f"run_id={run_id}")
    kube = k8s.api_client(os.environ.get("KUBECONFIG"))
    if reason := vsna.missing_support(kube):
        pytest.skip(reason)

    ns = k8s.project_namespace(project)
    vm_ns = f"e2e-vsna-{run_id}"
    vm_a = vsna.Attachment(kube, vm_ns, "vm-a", "11111111-0000-4000-8000-00000000000a")
    vm_b = vsna.Attachment(kube, vm_ns, "vm-b", "22222222-0000-4000-8000-00000000000b")
    cluster_id = resource_id(request.node.name, "cluster", run_id=run_id)
    clusters_url = api.region_url(api_base, region, "compute/clusters", project=project)
    cluster_url = f"{clusters_url}/{cluster_id}"

    def _cleanup():
        """The attachments, then the host, then the partition its GPUs were in."""
        try:
            vm_a.delete()
            vm_b.delete()
            vm_a.await_gone(log)
            vm_b.await_gone(log)
        finally:
            # Always give the server and the HCP address back.
            deleted = api.delete(session, cluster_url)
            assert deleted.status_code in (202, 204, 404), deleted.text
            wait.await_api_absent(
                lambda: None if api.get(session, cluster_url).status_code == 404 else True,
                timeout=1800,
                interval=15,
                desc=f"cluster {cluster_id} deleted",
                steps=log,
                log_every=2,
            )
            vsna.delete_vm_network(kube, vm_ns, log)

    log.step("ensure prereqs (address pools, NVLink templates, HCPConfig, cluster type; never deleted)")
    ensure_global_prereqs(session, api_base, region)
    ensure_nvlink_prereqs(session, api_base, region)
    log.ok()

    log.step("ensure clean slate (leftovers of a run with the same E2E_RUN_ID)")
    _cleanup()

    net = None
    try:
        # First, because it takes a minute and the host takes twenty.
        log.step(f"create the VM's NVLink network in {vm_ns}")
        vm_partition = vsna.create_vm_network(kube, vm_ns, log)

        log.step(f"POST create cluster {cluster_id}")
        body = stamp_id(load_scenario_template(_SCENARIO, "cluster.yaml"), cluster_id)
        created = session.post(clusters_url, json=body, timeout=60)
        assert created.status_code in (200, 201), created.text
        log.ok(f"create accepted ({created.status_code})")

        cluster = wait.await_api_state(
            lambda: api.get_json(session, cluster_url),
            "active",
            what=f"cluster {cluster_id}",
            timeout=1800,
            interval=15,
            steps=log,
            log_every=2,
        )
        net = materialized_networking.snapshot(
            session, api_base, region, project, kube,
            owner_kind="cluster", owner_uid=cluster["uid"],
        )
        deployment = k8s.find_cluster_deployment(kube, ns, slug=cluster_id, uid=cluster["uid"])
        assert deployment, f"no ClusterDeployment for {cluster_id} in {ns}"

        log.step("the host has its 4 GPUs in its own partition")
        host = vsna.await_host(kube, ns, deployment["metadata"]["name"], log)
        log.info(f"host {host.name}, {host.provider_id}")
        assert vm_partition not in host.defaults.values(), host.defaults
        with_vm = host.defaults | {2: vm_partition, 3: vm_partition}

        log.step("start vm-a with GPUs 2 and 3")
        vm_a.create(host, [2, 3])
        _await_attached(host, vm_a, with_vm, log)

        log.step("restart vm-a: its GPUs stay in its partition")
        _restart(host, vm_a, with_vm, log)

        log.step("stop vm-a, and start vm-b on its GPUs while UFO gives them back")
        _hand_over(host, vm_a, vm_b, with_vm, log)
        _await_attached(host, vm_b, with_vm, log)

        log.step("delete both VMs")
        vm_a.delete()
        vm_a.await_gone(log)
        _detach(host, vm_b, log)
    finally:
        log.step("clean up")
        _cleanup()
        if net is not None:
            materialized_networking.await_gone(session, api_base, region, kube, net, steps=log)
    log.done()
