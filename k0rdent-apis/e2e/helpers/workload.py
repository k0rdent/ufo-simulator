"""The workload cluster itself: its API server, its nodes, a pod's logs and exec.

Reached with the admin kubeconfig Cluster API writes for each cluster, Secret
``<ClusterDeployment name>-kubeconfig`` in the project namespace. It names the
API server the nodes use: for a hosted control plane the Control Platform's
LoadBalancer address, which the CMP reaches.

Logs and exec are what a Ready node does not show. The API server opens those
connections to the kubelet, and a hosted one has no route to the workers: it goes
through the konnectivity tunnel, which each worker's agent opens to a port of its
own (8132) beside the API's 6443. With that port closed the nodes are Ready and
the cluster is active, and only these fail.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import yaml
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from kubernetes.stream import stream

from helpers import wait

if TYPE_CHECKING:
    from helpers.steps import Steps

_KUBE_SYSTEM = "kube-system"
#: A DaemonSet pod every k0s node runs, whose image needs no shell for the exec:
#: ``kube-proxy --version``.
_PROBE_LABEL = "k8s-app=kube-proxy"
_PROBE_COMMAND = ["kube-proxy", "--version"]
_PROBE_OUTPUT = "Kubernetes v"
_REQUEST_TIMEOUT = 30


def api_client(kube, ns: str, cluster_deployment: str) -> client.ApiClient:
    """A client of the workload cluster, as its admin."""
    secret = client.CoreV1Api(kube).read_namespaced_secret(f"{cluster_deployment}-kubeconfig", ns)
    return config.new_client_from_config_dict(yaml.safe_load(base64.b64decode(secret.data["value"])))


def api_address(workload: client.ApiClient) -> tuple[str, int]:
    """Host and port of the workload cluster's API server."""
    url = urlsplit(workload.configuration.host)
    return url.hostname, url.port or 443


def ready_nodes(workload: client.ApiClient) -> list[str]:
    nodes = client.CoreV1Api(workload).list_node(_request_timeout=_REQUEST_TIMEOUT).items
    return sorted(
        n.metadata.name
        for n in nodes
        if any(c.type == "Ready" and c.status == "True" for c in (n.status.conditions or []))
    )


def await_ready_nodes(workload: client.ApiClient, count: int, *, steps: "Steps | None" = None, timeout: float = 900) -> list[str]:
    """Wait until exactly ``count`` nodes are Ready; returns their names."""
    return wait.await_predicate(
        lambda: (lambda names: names if len(names) == count else None)(ready_nodes(workload)),
        timeout=timeout, interval=15, desc=f"{count} Ready node(s)", steps=steps, log_every=2,
    )


def _probe_pod(workload: client.ApiClient, node: str) -> str | None:
    pods = client.CoreV1Api(workload).list_namespaced_pod(
        _KUBE_SYSTEM, label_selector=_PROBE_LABEL, field_selector=f"spec.nodeName={node}", _request_timeout=_REQUEST_TIMEOUT,
    ).items
    return next((p.metadata.name for p in pods if p.status.phase == "Running"), None)


def assert_logs_and_exec(workload: client.ApiClient, node: str, *, steps: "Steps | None" = None, timeout: float = 300) -> None:
    """``kubectl logs`` and ``kubectl exec`` work on a pod of ``node``.

    Retried up to ``timeout``: the tunnel's agent is a pod too, and can come up
    after the node turns Ready. The assertion names the last error of each.
    """
    core = client.CoreV1Api(workload)
    errors: dict[str, str] = {}

    def _attempt(what: str, call) -> bool:
        try:
            out = call()
        except Exception as exc:  # noqa: BLE001 -- ApiException, a refused websocket, or a timeout
            detail = exc.body or exc.reason if isinstance(exc, ApiException) else exc
            errors[what] = f"{type(exc).__name__}: {str(detail)[:400]}"
            return False
        errors.pop(what, None)
        if steps:
            steps.ok(f"{what}: {out}")
        return True

    def _logs(pod: str) -> str:
        text = core.read_namespaced_pod_log(pod, _KUBE_SYSTEM, tail_lines=20, _request_timeout=_REQUEST_TIMEOUT)
        assert text.strip(), "no output"
        return f"{len(text.splitlines())} line(s) of {pod}"

    def _exec(pod: str) -> str:
        # stream() replaces the request method of the client it is given.
        shell = client.CoreV1Api(client.ApiClient(workload.configuration))
        text = stream(
            shell.connect_get_namespaced_pod_exec, pod, _KUBE_SYSTEM, command=_PROBE_COMMAND,
            stderr=True, stdin=False, stdout=True, tty=False, _request_timeout=_REQUEST_TIMEOUT,
        )
        assert _PROBE_OUTPUT in text, f"{_PROBE_COMMAND} printed {text[:200]!r}"
        return text.strip()

    def _both() -> bool:
        pod = _probe_pod(workload, node)
        if pod is None:
            errors["pod"] = f"no Running pod {_PROBE_LABEL} on {node}"
            return False
        errors.pop("pod", None)
        return all([_attempt("logs", lambda: _logs(pod)), _attempt("exec", lambda: _exec(pod))])

    try:
        wait.await_predicate(_both, timeout=timeout, interval=15, desc=f"logs and exec on {node}", steps=steps, log_every=2)
    except AssertionError as exc:
        raise AssertionError(f"{exc}; last errors: {errors}") from None
