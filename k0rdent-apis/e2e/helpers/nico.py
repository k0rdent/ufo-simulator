"""Read-only NICo REST client: what NICo itself says, past every controller.

Defaults and variable names are those of ansible/k0r.sh.
"""

from __future__ import annotations

import os
from typing import Any

import requests

from helpers import api


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


def _get(path: str) -> Any:
    host = _env("NICO_HOST", "10.200.0.1")
    keycloak = _env("NICO_KEYCLOAK_BASE_URL", f"http://{host}:8082")
    realm = _env("NICO_KEYCLOAK_REALM", "nico-dev")
    # A token per read: they expire within minutes, and reads are far apart.
    token = requests.post(
        f"{keycloak}/realms/{realm}/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": _env("NICO_CLIENT_ID", "nico-api"),
            "client_secret": _env("NICO_CLIENT_SECRET", "nico-local-secret"),
            "username": _env("NICO_USERNAME", "admin@example.com"),
            "password": _env("NICO_PASSWORD", "adminpassword"),
        },
        timeout=30,
    )
    api.raise_for_status(token)
    base = _env("NICO_REST_API_BASE_URL", f"http://{host}:8388")
    org = _env("NICO_ORG", "test-org")
    resp = requests.get(
        f"{base}/v2/org/{org}/nico/{path}",
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        timeout=30,
    )
    api.raise_for_status(resp)
    return resp.json()


def min_gpus_per_machine() -> int:
    """The GPU count of the NICo machine that has the fewest."""
    counts = [
        sum(
            c.get("count") or 0
            for c in machine.get("machineCapabilities") or []
            if c.get("type") == "GPU"
        )
        for machine in _get("machine?pageNumber=1&pageSize=100")
    ]
    return min(counts, default=0)


def nvlink_interfaces(provider_id: str) -> list[tuple[int, str, str]]:
    """(deviceInstance, partition id, status) of an instance's NVLink interfaces.

    ``provider_id`` is ``nico://<org>/<instance id>``. While NICo moves a GPU it
    lists the old and the new interface side by side, so a GPU can come twice.
    """
    instance = _get(f"instance/{provider_id.rsplit('/', 1)[-1]}")
    return sorted(
        (
            i.get("deviceInstance") or 0,
            # NICo spells it with a lowercase l in "logical".
            i.get("nvLinklogicalPartitionId") or i.get("nvLinkLogicalPartitionId") or "",
            i.get("status") or "",
        )
        for i in instance.get("nvLinkInterfaces") or []
    )
