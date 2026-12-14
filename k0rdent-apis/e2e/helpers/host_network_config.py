"""A ClusterType's host agent settings and network operator profile.

Two ClusterType fields end up in UFO objects of their own:

  * ``nodePools[].networkAttachment.host_agent`` (``enabled``, ``template``)
    is rendered into the pool's UFO NetworkBundle as ``spec.host_config``
    (k0rdent-apis KNF-525). The hosts provisioned from that bundle get the
    ufo-host-agent and a HostConfig, seeded from the named HostConfigTemplate.
    A ClusterType is all-inline or all-templated, so with the lab's templated
    types the setting lives in the pool's network attachment *template*.
  * ``k8s.networkOperatorProfile`` names the NetworkOperatorProfile the cluster
    runs. The create workflow applies a UFO NetworkOperatorConfig for it, named
    like the cluster's ClusterDeployment and with the same ``spec.clusterName``
    (UFO allows one per cluster); terminate deletes it (KNF-622). The API does
    not check that the profile exists.

What the tests expect is read from the scenario YAML rather than repeated here,
so the files stay the one place a value is written down.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from helpers import k8s

UFO_GROUP = "ufo.mirantis.com"
UFO_VERSION = "v1alpha1"


@dataclass(frozen=True)
class Expected:
    """What a ClusterType built from the scenario YAML must carry."""

    host_agent: dict[str, Any]
    profile: str
    # The pool's networkAttachmentRef.template, as the type sends it.
    attachment_template: str


def covers(got: Any, want: dict[str, Any]) -> bool:
    """True when ``got`` carries every key of ``want`` with the same value.

    Not equality: the API and the NetworkBundle CRD default what a template
    leaves out (``enabled`` is true unless set), so a setting written as just
    ``template`` may read back with ``enabled`` filled in.
    """
    return isinstance(got, dict) and all(got.get(k) == v for k, v in want.items())


def expected(type_yaml: dict[str, Any], attachment_yaml: dict[str, Any]) -> Expected:
    """Derive the expectations from the ClusterType and its attachment template."""
    host_agent = (attachment_yaml.get("networkAttachment") or {}).get("host_agent")
    profile = (type_yaml.get("k8s") or {}).get("networkOperatorProfile")
    ref = (type_yaml["nodePools"][0].get("networkAttachmentRef") or {}).get("template")
    assert host_agent, "attachment template YAML sets no networkAttachment.host_agent"
    assert profile, "ClusterType YAML sets no k8s.networkOperatorProfile"
    assert ref, "ClusterType YAML's pool has no networkAttachmentRef.template"
    return Expected(host_agent=host_agent, profile=profile, attachment_template=ref)


def assert_cluster_type(ct: dict[str, Any], want: Expected, *, hint: str = "") -> None:
    """A ClusterType as the API returns it carries both settings, resolved.

    ``host_agent`` is read from ``nodePools[].networkAttachment``, which for a
    templated pool shows the referenced template's layout, so this also proves
    the template's setting reaches the type.
    """
    where = f"ClusterType {ct.get('id')!r}"
    suffix = f" {hint}" if hint else ""

    profile = (ct.get("k8s") or {}).get("networkOperatorProfile")
    assert profile == want.profile, (
        f"{where}: k8s.networkOperatorProfile is {profile!r}, want {want.profile!r}.{suffix}"
    )

    pools = ct.get("nodePools") or []
    assert pools, f"{where} has no node pools.{suffix}"
    for pool in pools:
        pool_id = pool.get("id")
        ref = (pool.get("networkAttachmentRef") or {}).get("template")
        assert ref == want.attachment_template, (
            f"{where} pool {pool_id!r}: networkAttachmentRef.template is {ref!r}, "
            f"want {want.attachment_template!r}.{suffix}"
        )
        got = (pool.get("networkAttachment") or {}).get("host_agent")
        assert covers(got, want.host_agent), (
            f"{where} pool {pool_id!r}: networkAttachment.host_agent is {got!r}, "
            f"want {want.host_agent!r}.{suffix}"
        )


def network_bundle_host_configs(
    kube, namespace: str, names: list[str]
) -> dict[str, dict[str, Any] | None]:
    """``spec.host_config`` of each named NetworkBundle; None when it has none.

    A bundle that does not exist reads as None too, so a missing bundle and a
    bundle rendered without the setting fail the same assertion.
    """
    out: dict[str, dict[str, Any] | None] = {}
    for name in names:
        bundle = k8s.get_custom(
            kube, UFO_GROUP, UFO_VERSION, "networkbundles", namespace, name
        )
        out[name] = ((bundle or {}).get("spec") or {}).get("host_config")
    return out


def assert_network_operator_config(
    noc: dict[str, Any] | None,
    name: str,
    want: Expected,
    *,
    namespace: str = "",
    hint: str = "",
) -> None:
    """The cluster's NetworkOperatorConfig exists and follows the ClusterType.

    ``name`` is the ClusterDeployment's: the create workflow names the config
    like it, and UFO allows one config per cluster, keyed by ``spec.clusterName``.
    """
    where = f"NetworkOperatorConfig {name}" + (f" in {namespace}" if namespace else "")
    suffix = f" {hint}" if hint else ""
    assert noc is not None, (
        f"no {where}: the create workflow applies one, named like the ClusterDeployment, "
        f"when the ClusterType names a profile.{suffix}"
    )
    got_name = (noc.get("metadata") or {}).get("name")
    assert got_name == name, f"{where}: metadata.name is {got_name!r}"
    spec = noc.get("spec") or {}
    assert spec.get("clusterName") == name, (
        f"{where}: spec.clusterName is {spec.get('clusterName')!r}, want {name!r}: "
        "UFO needs the config's name to equal it"
    )
    assert spec.get("profile") == want.profile, (
        f"{where}: spec.profile is {spec.get('profile')!r}, want {want.profile!r} "
        "(the ClusterType's k8s.networkOperatorProfile)"
    )


def get_network_operator_config(kube, namespace: str, name: str) -> dict[str, Any] | None:
    """The cluster's UFO NetworkOperatorConfig; None when it does not exist."""
    return k8s.get_custom(
        kube, UFO_GROUP, UFO_VERSION, "networkoperatorconfigs", namespace, name
    )
