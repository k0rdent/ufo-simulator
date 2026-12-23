"""VirtServerNicAttachment (VSNA): a VM taking some of its BM host's GPUs.

A VSNA names a host (by providerID), GPUs of it and the NVLink network they go
to. UFO writes the host's GPU -> partition list into two NicoNetworkConfigs,
its own and CAPN's; CAPN updates the NICo instance and reports what NICo has
applied; UFO turns that into the VSNA's phase.

:func:`host_problems` compares a host with the list it should have, all the way
down to the NICo instance. ``status.phase`` alone would prove only that UFO
believes it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from kubernetes import client
from kubernetes.client.rest import ApiException

from helpers import k8s, nico, wait
from helpers.held_update import held_update
from helpers.steps import Steps

_UFO = ("ufo.mirantis.com", "v1alpha1")
_CAPN = ("infrastructure.cluster.x-k8s.io", "v1beta2")
_NICO = ("nico.mirantis.com", "v1alpha1")

_VSNAS = "virtservernicattachments"
_CONFIGS = "niconetworkconfigs"

# On the UFO config while it holds a change for other VMs, and while VMs have GPUs.
_HOLD = "ufo.mirantis.com/nvlink-render-at"
_DEFAULTS = "ufo.mirantis.com/nvlink-defaults"

# How long UFO holds a change that only adds VMs or gives back the GPUs of stopped
# ones (nvLinkBatchWindow in UFO).
HOLD_SECONDS = 60
# For what UFO does at once. Well under HOLD_SECONDS, so a held change fails.
AT_ONCE_SECONDS = 40
# NICo syncs every 3 minutes and lists replaced interfaces for over 3 more, so
# a move takes 4 to 8 minutes.
MOVE_SECONDS = 900

VM_NETWORK = "vm-nvlink"
_VM_VPC = "vm"

# deviceInstance -> partition id
Gpus = dict[int, str]


def missing_support(kube) -> str | None:
    """Why this lab cannot run a VSNA test, or None when it can."""
    try:
        k8s.list_custom(kube, *_UFO, _VSNAS, "default")
    except ApiException as e:
        if e.status != 404:
            raise
        return "UFO has no VirtServerNicAttachment CRD"
    if (count := nico.min_gpus_per_machine()) < 4:
        return f"a NICo machine has {count} GPU(s), want 4 on each"
    return None


def await_none(
    problems: Callable[[], list[str]],
    *,
    desc: str,
    timeout: float,
    steps: Steps,
    interval: float = 5,
) -> None:
    """Wait until ``problems`` returns nothing; on timeout, fail with the last ones."""
    last: list[str] = []

    def _clear() -> bool:
        last.clear()  # so that it is empty when problems() itself asserts
        last.extend(problems())
        return not last

    try:
        wait.await_predicate(
            _clear, timeout=timeout, interval=interval, desc=desc, steps=steps, log_every=4
        )
    except AssertionError:
        # `last` empty: not a timeout, but an assert inside `problems`.
        if not last:
            raise
        raise AssertionError(
            f"{desc}: not within {timeout:.0f}s:\n  " + "\n  ".join(last)
        ) from None


# --- the VM's side: a namespace with its own VPC and NVLink network ----------------


def create_vm_network(kube, namespace: str, steps: Steps) -> str:
    """Create the VM's NVLink network; return the NICo id of its partition.

    In a namespace of its own, apart from the host's cluster, because that is
    where a cluster of VMs has its networks.
    """
    client.CoreV1Api(kube).create_namespace(
        {
            "metadata": {
                "name": namespace,
                "labels": {"app.k0rdent.ai/project-namespace": "true"},
            }
        }
    )
    for plural, kind, name, spec in (
        ("vpcs", "Vpc", _VM_VPC, {"backend": "nico"}),
        ("networks", "Network", VM_NETWORK, {"vpc": _VM_VPC, "type": "nvlink"}),
    ):
        k8s.create_custom(
            kube,
            plural,
            namespace,
            {
                "apiVersion": "/".join(_UFO),
                "kind": kind,
                "metadata": {"name": name},
                "spec": spec,
            },
        )

    def _partition_id() -> str | None:
        # The namespace holds one NVLink network, so its partition is the only one.
        items = k8s.list_custom(kube, *_NICO, "nvlinklogicalpartitions", namespace)["items"]
        return next((i["status"]["id"] for i in items if (i.get("status") or {}).get("id")), None)

    return wait.await_predicate(
        _partition_id,
        timeout=600,
        desc=f"NICo id of the partition of {namespace}/{VM_NETWORK}",
        steps=steps,
        log_every=6,
    )


def delete_vm_network(kube, namespace: str, steps: Steps) -> None:
    """Delete what create_vm_network created; a no-op when there is none."""
    core = client.CoreV1Api(kube)

    def _namespace_exists() -> bool:
        try:
            core.read_namespace(namespace)
        except ApiException as e:
            if e.status == 404:
                return False
            raise
        return True

    if not _namespace_exists():
        return
    for plural, name in (("networks", VM_NETWORK), ("vpcs", _VM_VPC)):
        k8s.delete_custom(kube, *_UFO, plural, namespace, name)
        wait.await_predicate(
            lambda p=plural, n=name: k8s.get_custom(kube, *_UFO, p, namespace, n) is None,
            timeout=600,
            desc=f"{plural} {namespace}/{name} deleted",
            steps=steps,
            log_every=6,
        )
    core.delete_namespace(namespace)
    wait.await_predicate(
        lambda: not _namespace_exists(),
        timeout=300,
        desc=f"namespace {namespace} deleted",
        steps=steps,
        log_every=6,
    )


# --- the host ------------------------------------------------------------------------


@dataclass
class Host:
    """A BM worker: a NicoMachine, and the two NicoNetworkConfigs named like it."""

    kube: Any
    namespace: str
    name: str
    provider_id: str
    # The host's own GPU -> partition list, set by await_host.
    defaults: Gpus = field(default_factory=dict)

    def _config(self, api: tuple[str, str]) -> dict[str, Any]:
        cfg = k8s.get_custom(self.kube, *api, _CONFIGS, self.namespace, self.name)
        assert cfg, f"{_CONFIGS}.{api[0]} {self.namespace}/{self.name} is gone"
        return cfg

    def ufo_config(self) -> dict[str, Any]:
        return self._config(_UFO)

    def capn_config(self) -> dict[str, Any]:
        return self._config(_CAPN)


def gpus(cfg: dict[str, Any]) -> Gpus:
    return {
        i["deviceInstance"]: i["partitionId"]
        for i in (cfg.get("spec") or {}).get("nvLinkInterfaces") or []
    }


def _annotations(cfg: dict[str, Any]) -> dict[str, str]:
    return cfg["metadata"].get("annotations") or {}


def held(host: Host) -> bool:
    """Whether UFO holds a change of the host's GPUs, waiting for other changes."""
    return _HOLD in _annotations(host.ufo_config())


def held_release(host: Host):
    """Hold UFO's next change of the host's GPUs open; see held_update."""
    return held_update(
        host.kube, *_UFO, _CONFIGS, host.namespace, host.name,
        when=lambda old, new: gpus(old) != gpus(new),
    )


def config_problems(host: Host, want: Gpus) -> list[str]:
    """How the host's two configs differ from ``want``; empty when they don't."""
    ufo, capn = host.ufo_config(), host.capn_config()
    out = []
    if gpus(ufo) != want:
        out.append(f"UFO's config has {gpus(ufo)}, want {want}")
    if gpus(capn) != want:
        out.append(f"CAPN's config has {gpus(capn)}, want {want}")
    if at := _annotations(ufo).get(_HOLD):
        out.append(f"UFO holds a change until {at}")
    if (_DEFAULTS in _annotations(ufo)) != (want != host.defaults):
        out.append(f"annotation {_DEFAULTS} must be there only while a VM has GPUs")
    return out


def host_problems(host: Host, want: Gpus) -> list[str]:
    """config_problems, plus whether CAPN and NICo show ``want`` as applied."""
    out = config_problems(host, want)
    capn = host.capn_config()
    generation = capn["metadata"]["generation"]
    applied = ((capn.get("status") or {}).get("nico") or {}).get("nvLinkAppliedGeneration")
    if applied != generation:
        out.append(f"CAPN reports generation {applied} applied, want {generation}")
    shown = nico.nvlink_interfaces(host.provider_id)
    if shown != [(device, partition, "Ready") for device, partition in sorted(want.items())]:
        out.append(f"NICo's instance has {shown}, want {want}, all Ready")
    return out


def await_host(kube, namespace: str, cluster_deployment: str, steps: Steps) -> Host:
    """The cluster's one worker, once NICo has all 4 GPUs in the host's partition."""
    machines = k8s.list_capi_machines(kube, namespace, cluster_name=cluster_deployment)
    assert len(machines) == 1, f"want 1 worker Machine, got {len(machines)}"
    name = machines[0]["spec"]["infrastructureRef"]["name"]
    machine = k8s.get_custom(kube, *_CAPN, "nicomachines", namespace, name)
    assert machine, f"NicoMachine {namespace}/{name} not found"
    host = Host(kube, namespace, name, machine["spec"]["providerID"])

    host.defaults = gpus(host.ufo_config())
    assert sorted(host.defaults) == [0, 1, 2, 3], f"want GPUs 0 to 3, got {host.defaults}"
    assert len(set(host.defaults.values())) == 1, f"want one host partition, got {host.defaults}"
    await_none(
        lambda: host_problems(host, host.defaults),
        desc="NICo has the 4 GPUs Ready in the host's partition "
        "(never happens on a nico-core-mock that reports no NVLink status)",
        timeout=MOVE_SECONDS,
        steps=steps,
    )
    return host


# --- attachments -----------------------------------------------------------------------


@dataclass(frozen=True)
class Attachment:
    kube: Any
    namespace: str
    name: str
    vmi_uid: str

    def create(self, host: Host, devices: list[int]) -> None:
        k8s.create_custom(
            self.kube,
            _VSNAS,
            self.namespace,
            {
                "apiVersion": "/".join(_UFO),
                "kind": "VirtServerNicAttachment",
                "metadata": {
                    "name": self.name,
                    "labels": {k8s.LABEL_NETWORK_BUNDLE: f"{self.name}-bundle"},
                },
                "spec": {
                    "nvlinks": [
                        {
                            "name": f"nvlink{i}",
                            "connectToNetwork": {"name": VM_NETWORK},
                            "device": {"deviceInstance": device},
                        }
                        for i, device in enumerate(devices)
                    ],
                    "placement": {
                        "providerID": host.provider_id,
                        "node": host.name,
                        "vmiUID": self.vmi_uid,
                    },
                },
            },
        )

    def stop(self) -> None:
        """What the VM provider does when the VM stops."""
        client.CustomObjectsApi(self.kube).patch_namespaced_custom_object(
            *_UFO, self.namespace, _VSNAS, self.name, {"spec": {"placement": {"vmiUID": ""}}}
        )

    def start(self, vmi_uid: str) -> None:
        """What the VM provider does when a stopped VM starts again on its GPUs."""
        client.CustomObjectsApi(self.kube).patch_namespaced_custom_object(
            *_UFO, self.namespace, _VSNAS, self.name, {"spec": {"placement": {"vmiUID": vmi_uid}}}
        )

    def delete(self) -> None:
        k8s.delete_custom(self.kube, *_UFO, _VSNAS, self.namespace, self.name)

    def get(self) -> dict[str, Any] | None:
        return k8s.get_custom(self.kube, *_UFO, _VSNAS, self.namespace, self.name)

    def await_gone(self, steps: Steps) -> None:
        wait.await_predicate(
            lambda: self.get() is None,
            timeout=MOVE_SECONDS,
            desc=f"{self.name} gone",
            steps=steps,
            log_every=6,
        )

    def status(self) -> dict[str, Any]:
        """The status, or {} while it is for an earlier spec."""
        obj = self.get()
        assert obj, f"VirtServerNicAttachment {self.namespace}/{self.name} is gone"
        status = obj.get("status") or {}
        if status.get("observedGeneration") != obj["metadata"]["generation"]:
            return {}
        return status
