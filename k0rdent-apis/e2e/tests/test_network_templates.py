"""Network schema and attachment templates (k0rdent-apis KNF-460) on the lab.

Creates no clusters and finishes in seconds. Upstream's MOCK_MODE suite
(``k0rdent-apis/tests/e2e/compute/tests/test_network_templates_crud.py``) covers
CRUD, refusals and the status lifecycle exhaustively against kind. This file
checks what only a lab can:

  * the lab's global ClusterTypes really reference templates and resolve them
    through Kong. ``ensure_exists`` never replaces an existing object, so a lab
    that still holds the inline ClusterTypes from before the move to templates
    (same ids) fails here, with the fix in the message, instead of silently
    running every provisioning test on inline networking;
  * the template lifecycle against the lab's real ``global-default`` address
    pool and ``nico-lab`` MachineType: draft refused as a reference, in-use
    templates undeletable, deprecation keeping the existing type working;
  * the create-time checks that read lab objects: the address pool's prefix
    window and the MachineType's existence;
  * network quotas (k0rdent-apis KNF-637), where the deployed k0rdent-apis has
    them: a project network schema copied from the lab's ``nico`` template is
    charged the VPCs, networks and subnets the template declares, and gives
    them back when it is deleted. Past a limit the copy is refused, checked
    only where an operator has switched the dimension's enforcement on.

Status codes and messages are the ones the upstream suite pins, so the two
suites cannot drift.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import pytest
import requests

from conftest import (
    GLOBAL_PREREQS,
    SCHEMA_TEMPLATES,
    VERITY_PREREQS,
    attachment_templates,
    auth_configured,
    ensure_global_prereqs,
    ensure_verity_prereqs,
    fabric_backend,
    load_template,
)
from helpers import api, wait
from helpers.names import resource_id
from helpers.steps import Steps

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.templates,
    pytest.mark.skipif(not auth_configured(), reason="API_BASE required"),
]

_CLUSTER_TYPES = "compute/cluster-types"
# As upstream: one page holds every template of the region.
_ALL = {"limit": 500}

_NICO_SCHEMA_YAML = "global/network-schema-template-nico.yaml"
_NICO_ATTACHMENT_YAML = "global/network-attachment-template-nico-lab.yaml"
_NICO_TYPE_YAML = "global/cluster-type-nico-hcp.yaml"

_NETWORK_SCHEMAS = "networking/network-schemas"
# The network quota dimensions (KNF-637), each with the network schema field
# whose entries it counts: a schema is charged one per entry.
_QUOTA_DIMENSIONS = {"vpc_count": "vpcs", "network_count": "networks", "subnet_count": "subnets"}
# Far above what a lab project holds: refuses nothing, even while enforced.
_QUOTA_ROOMY = 1000
# A delete gives its count back once it settles, through compute's quota outbox.
_QUOTA_TIMEOUT = 180
_SCHEMA_TIMEOUT = 600


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _error(resp) -> dict[str, Any]:
    try:
        return (resp.json() or {}).get("error") or {}
    except ValueError:
        return {}


def _reason(resp) -> str | None:
    details = _error(resp).get("details") or [{}]
    return details[0].get("reason")


def _message(resp) -> str:
    return _error(resp).get("message") or resp.text


def _set_status(session, url: str, status: str):
    return session.patch(url, json={"status": status}, timeout=60)


def _listed_ids(session, url: str, key: str, **params: Any) -> set[str]:
    resp = session.get(url, params={**_ALL, **params}, timeout=30)
    api.raise_for_status(resp)
    return {t["id"] for t in resp.json().get(key) or []}


def _link(region: str, resource: str, obj_id: str) -> str:
    return f"/v1/regions/{region}/{resource}/{obj_id}"


def _global_template_yamls(region: str) -> dict[str, tuple[str, dict[str, Any]]]:
    """Template link -> (YAML name, body) for every template the suite ensures."""
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for name, resource in GLOBAL_PREREQS + VERITY_PREREQS:
        if resource.startswith(SCHEMA_TEMPLATES):
            body = load_template(name)
            out[_link(region, resource, body["id"])] = (name, body)
    return out


def _cluster_type_params() -> list:
    params = [
        pytest.param(name, id=Path(name).stem)
        for name, resource in GLOBAL_PREREQS
        if resource == _CLUSTER_TYPES
    ]
    params += [
        pytest.param(
            name,
            id=Path(name).stem,
            marks=pytest.mark.skipif(
                fabric_backend() != "verity",
                reason="verity labs only (E2E_FABRIC_BACKEND)",
            ),
        )
        for name, resource in VERITY_PREREQS
        if resource == _CLUSTER_TYPES
    ]
    return params


def _assert_global_template(
    obj: dict[str, Any], link: str, yaml_name: str, yaml_body: dict[str, Any], *fields: str
) -> None:
    assert obj.get("selfLink") == link, f"{link}: selfLink={obj.get('selfLink')!r}"
    assert obj.get("status") == "available", (
        f"{link} has status {obj.get('status')!r}: a new ClusterType can reference "
        "only an available template"
    )
    for field in fields:
        assert obj.get(field) == yaml_body[field], (
            f"{link}.{field} differs from {yaml_name}. Network templates cannot "
            "change after create and ensure_exists never replaces them, so the lab "
            "still holds the old content. Delete the ClusterTypes that reference it, "
            "then the attachment template, then the schema template, and rerun "
            "(see e2e/README.md, 'Network templates')."
        )


@pytest.fixture(scope="module")
def globals_ready(session, api_base, region) -> None:
    ensure_global_prereqs(session, api_base, region)
    if fabric_backend() == "verity":
        ensure_verity_prereqs(session, api_base, region)


class _Cleanup:
    """Best-effort delete of what a test created, newest first.

    The tests delete everything as asserted steps; this only catches what a
    failure left behind, and never raises over the original failure.
    """

    def __init__(self, session) -> None:
        self._session = session
        self._urls: list[str] = []

    def add(self, url: str) -> None:
        self._urls.append(url)

    def run(self) -> None:
        for url in reversed(self._urls):
            try:
                resp = api.delete(self._session, url)
            except Exception as exc:  # noqa: BLE001 -- never mask the test's failure
                print(f"cleanup: DELETE {url} raised {exc!r}")
                continue
            if resp.status_code not in (204, 404):
                print(f"cleanup: DELETE {url} returned {resp.status_code}: {resp.text[:300]}")


def _quota_org() -> str:
    """The organization PROJECT belongs to: `kind` for the lab's `kind-main`."""
    return (os.environ.get("E2E_ORG") or "kind").strip()


def _declared(template: dict[str, Any]) -> dict[str, int]:
    """What a schema copied from ``template`` is charged, per quota dimension."""
    schema = template["networkSchema"]
    return {dim: len(schema.get(field) or []) for dim, field in _QUOTA_DIMENSIONS.items()}


class _ProjectQuota:
    """PROJECT's own quota limits and recorded usage on the network dimensions.

    Usage is read from the project's quota assignment, which reports a charged
    dimension's usage whether or not its enforcement is on. The quota view omits
    it while enforcement is off, the shipped default.
    """

    def __init__(self, session, api_base: str, org: str, project: str) -> None:
        self._session = session
        self.org = org
        self.project = project
        self._org_url = f"{api_base}/v1/regions/global/organizations/{org}"
        self.assignments = f"{self._org_url}/quota-assignments"
        self._target = {"targetType": "project", "targetId": project}

    def list_assignments(self) -> requests.Response:
        return self._session.get(self.assignments, params={"limit": 500}, timeout=30)

    def own(self) -> dict[str, Any] | None:
        resp = self.list_assignments()
        api.raise_for_status(resp)
        for assignment in resp.json().get("quotaAssignments") or []:
            if (assignment.get("targetType"), assignment.get("targetId")) == ("project", self.project):
                return assignment
        return None

    def put_limits(self, limits: dict[str, int]) -> requests.Response:
        return self._session.put(self.assignments, json={**self._target, "limits": limits}, timeout=60)

    def unassign(self) -> requests.Response:
        return self._session.delete(self.assignments, json=self._target, timeout=60)

    def usage(self) -> dict[str, int | None]:
        own = self.own()
        assert own is not None, f"project {self.project} no longer holds quota limits of its own"
        return {dim: (own.get("usage") or {}).get(dim) for dim in _QUOTA_DIMENSIONS}

    def view(self) -> dict[str, dict[str, Any]]:
        """The project quota view's rows, by dimension."""
        body = api.get_json(self._session, f"{self._org_url}/projects/{self.project}/quota")
        return {row["dimension"]: row for row in body.get("dimensions") or []}


@pytest.fixture
def project_quota(session, api_base, project):
    """Give PROJECT roomy limits of its own on the network dimensions; remove them after.

    Skips where the deployed k0rdent-apis has no network quotas (KNF-637) or the
    e2e identity cannot set a project's limits (an organization admin can), and
    on a project that already holds limits of its own: unassigning could not put
    those back as they were, so they are never replaced.
    """
    quota = _ProjectQuota(session, api_base, _quota_org(), project)
    resp = quota.list_assignments()
    if resp.status_code in (403, 404):
        pytest.skip(
            f"cannot read organization {quota.org!r}'s quota assignments ({resp.status_code}: "
            f"{_message(resp)}); set E2E_ORG to {project}'s organization"
        )
    own = quota.own()
    if own is not None:
        pytest.skip(
            f"project {project} holds quota limits of its own ({own.get('effectiveLimits')}); "
            "the network quota checks replace a project's limits, and would not restore these"
        )
    resp = quota.put_limits({dim: _QUOTA_ROOMY for dim in _QUOTA_DIMENSIONS})
    if resp.status_code == 422 and "unknown limits dimension" in _message(resp):
        pytest.skip(f"the deployed k0rdent-apis has no network quotas (KNF-637): {_message(resp)}")
    if resp.status_code == 403:
        pytest.skip(f"the e2e identity cannot set project {project}'s quota limits: {_message(resp)}")
    try:
        api.raise_for_status(resp)
        usage = resp.json().get("usage") or {}
        uncharged = [dim for dim in _QUOTA_DIMENSIONS if usage.get(dim) is None]
        if uncharged:
            pytest.skip(f"the platform charges nothing for {', '.join(uncharged)} (usage null)")
        yield quota
    finally:
        resp = quota.unassign()
        if resp.status_code not in (204, 404):
            print(f"cleanup: unassign project {project}'s quota limits returned "
                  f"{resp.status_code}: {resp.text[:300]}")


def _await_schema_settled(session, url: str, log: Steps | None = None) -> dict[str, Any]:
    """Poll a project network schema until it is `active` or `failed`."""
    def settled():
        obj = api.get_json(session, url)
        return obj if obj.get("state") in ("active", "failed") else None

    return wait.await_predicate(
        settled,
        timeout=_SCHEMA_TIMEOUT,
        interval=5,
        desc=f"network schema {url.rsplit('/', 1)[-1]} active or failed",
        steps=log,
    )


def _delete_schema(session, url: str, log: Steps | None = None) -> None:
    """Delete a project network schema once it settles, and wait until it is gone.

    DELETE refuses a schema that is still `creating` (409 CONFLICT_STATE).
    """
    _await_schema_settled(session, url, log)
    resp = api.delete(session, url)
    assert resp.status_code in (204, 404), f"DELETE {url}: {resp.status_code}: {resp.text[:500]}"
    wait.await_predicate(
        lambda: api.get(session, url).status_code == 404,
        timeout=_SCHEMA_TIMEOUT,
        interval=5,
        desc=f"network schema {url.rsplit('/', 1)[-1]} gone",
        steps=log,
    )


def _drop_schema(session, url: str) -> None:
    """Best-effort _delete_schema for a finally block; never masks the test's failure."""
    try:
        if api.get(session, url).status_code != 404:
            _delete_schema(session, url)
    except Exception as exc:  # noqa: BLE001
        print(f"cleanup: network schema {url}: {exc!r}")


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ct_yaml", _cluster_type_params())
def test_global_cluster_type_resolves_its_templates(
    session, api_base, region, globals_ready, ct_yaml
):
    """A global ClusterType references its templates, and GET resolves them."""
    want = load_template(ct_yaml)
    ct_id = want["id"]
    log = Steps(f"ClusterType {ct_id} resolves its network templates")
    yamls = _global_template_yamls(region)

    log.step(f"GET {_CLUSTER_TYPES}/{ct_id}: references, not inline networking")
    ct = api.get_json(session, f"{api.region_url(api_base, region, _CLUSTER_TYPES)}/{ct_id}")
    assert ct.get("networkSchemaRef") == want["networkSchemaRef"], (
        f"ClusterType {ct_id} has networkSchemaRef={ct.get('networkSchemaRef')!r}, "
        f"want {want['networkSchemaRef']!r}. The lab still holds the ClusterType "
        "created before the suite moved to network templates, and ensure_exists "
        f"never replaces it: `k0r.sh delete {_CLUSTER_TYPES} {ct_id}` and rerun "
        "(see e2e/README.md, 'Network templates')."
    )
    log.ok(f"networkSchemaRef={ct['networkSchemaRef']['template']}")

    schema_link = want["networkSchemaRef"]["template"]
    schema_name, schema_yaml = yamls[schema_link]
    log.step(f"GET {schema_link}: available, matches {schema_name}, listed")
    schema = api.get_json(session, f"{api_base}{schema_link}")
    _assert_global_template(schema, schema_link, schema_name, schema_yaml, "networkSchema")
    assert ct.get("networkSchema") == schema["networkSchema"], (
        f"ClusterType {ct_id} resolves a networkSchema that differs from {schema_link}"
    )
    schemas_url = api.region_url(api_base, region, SCHEMA_TEMPLATES)
    assert schema["id"] in _listed_ids(session, schemas_url, "networkSchemaTemplates")
    log.ok()

    pools = {p.get("id"): p for p in ct.get("nodePools") or []}
    assert set(pools) == {p["id"] for p in want["nodePools"]}, f"node pools: {sorted(pools)}"
    for want_pool in want["nodePools"]:
        pool = pools[want_pool["id"]]
        link = want_pool["networkAttachmentRef"]["template"]
        att_name, att_yaml = yamls[link]
        log.step(f"pool {pool['id']}: GET {link}: available, matches {att_name}, listed")
        assert pool.get("networkAttachmentRef") == want_pool["networkAttachmentRef"], (
            f"pool {pool['id']}: networkAttachmentRef={pool.get('networkAttachmentRef')!r}"
        )
        att = api.get_json(session, f"{api_base}{link}")
        _assert_global_template(
            att, link, att_name, att_yaml, "networkAttachment", "machineTypes"
        )
        assert att.get("networkSchemaTemplate") == schema_link, (
            f"{link}: parent {att.get('networkSchemaTemplate')!r}, want {schema_link}"
        )
        assert pool.get("machineType") in att["machineTypes"], (
            f"pool {pool['id']}: machineType {pool.get('machineType')!r} is not one "
            f"of {link}'s machineTypes {att['machineTypes']!r}"
        )
        assert pool.get("networkAttachment") == att["networkAttachment"], (
            f"pool {pool['id']} resolves a networkAttachment that differs from {link}"
        )
        nested = api.region_url(api_base, region, attachment_templates(schema["id"]))
        assert att["id"] in _listed_ids(session, nested, "networkAttachmentTemplates")
        log.ok()
    log.done()


def test_network_template_lifecycle(session, api_base, region, run_id, request, globals_ready):
    """draft -> available -> deprecated on templates built from the lab's own
    pool and MachineType, with a ClusterType referencing them in between."""
    log = Steps("network template lifecycle on lab objects")
    log.info(f"run_id={run_id}")

    def rid(kind: str) -> str:
        return resource_id(request.node.name, kind, run_id=run_id)

    schema_id, att_id, ct_id, ct2_id = rid("nst"), rid("nat"), rid("ct"), rid("ct2")
    schemas = api.region_url(api_base, region, SCHEMA_TEMPLATES)
    schema_url = f"{schemas}/{schema_id}"
    nested = api.region_url(api_base, region, attachment_templates(schema_id))
    att_url = f"{nested}/{att_id}"
    cts = api.region_url(api_base, region, _CLUSTER_TYPES)
    ct_url = f"{cts}/{ct_id}"
    schema_link = _link(region, SCHEMA_TEMPLATES, schema_id)
    att_link = _link(region, attachment_templates(schema_id), att_id)

    schema_body = {**load_template(_NICO_SCHEMA_YAML), "id": schema_id}
    schema_body["displayName"] = f"e2e {schema_id}"
    att_body = {**load_template(_NICO_ATTACHMENT_YAML), "id": att_id, "status": "draft"}
    att_body["displayName"] = f"e2e {att_id}"
    type_yaml = load_template(_NICO_TYPE_YAML)

    def type_body(new_id: str) -> dict[str, Any]:
        body = copy.deepcopy(type_yaml)
        body["id"] = new_id
        body["displayName"] = f"e2e templated {new_id}"
        body["networkSchemaRef"] = {"template": schema_link}
        for pool in body["nodePools"]:
            pool["networkAttachmentRef"] = {"template": att_link}
        return body

    cleanup = _Cleanup(session)

    def refused_type(new_id: str, want: str, what: str) -> None:
        resp = session.post(cts, json=type_body(new_id), timeout=60)
        if resp.status_code in (200, 201):
            cleanup.add(f"{cts}/{new_id}")
        assert resp.status_code == 422 and want in _message(resp), (
            f"{what}: {resp.status_code}: {resp.text[:500]}"
        )

    try:
        log.step(f"POST schema template {schema_id} (available, global-default pool)")
        resp = session.post(schemas, json=schema_body, timeout=60)
        api.raise_for_status(resp)
        cleanup.add(schema_url)
        created = resp.json()
        assert created["status"] == "available", created
        assert created["selfLink"] == schema_link, created
        assert created["networkSchema"] == schema_body["networkSchema"], created
        log.ok()

        log.step(f"POST attachment template {att_id} as draft (nico-lab MachineType)")
        resp = session.post(nested, json=att_body, timeout=60)
        api.raise_for_status(resp)
        cleanup.add(att_url)
        created = resp.json()
        assert created["status"] == "draft", created
        assert created["networkSchemaTemplate"] == schema_link, created
        assert created["machineTypes"] == att_body["machineTypes"], created
        log.ok()

        log.step("a ClusterType cannot reference a draft attachment template (422)")
        refused_type(
            ct_id,
            f'network attachment template "{att_id}" has status "draft"',
            "create on a draft attachment template",
        )
        log.ok()

        log.step(f"PATCH {att_id} -> available, then create ClusterType {ct_id}")
        resp = _set_status(session, att_url, "available")
        assert resp.status_code == 200 and resp.json()["status"] == "available", (
            f"{resp.status_code}: {resp.text[:500]}"
        )
        resp = session.post(cts, json=type_body(ct_id), timeout=60)
        if resp.status_code in (200, 201):
            cleanup.add(ct_url)
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        log.ok()

        def assert_type_resolves(what: str) -> None:
            ct = api.get_json(session, ct_url)
            assert ct.get("networkSchemaRef") == {"template": schema_link}, (what, ct)
            assert ct.get("networkSchema") == schema_body["networkSchema"], (what, ct)
            pool = ct["nodePools"][0]
            assert pool.get("networkAttachmentRef") == {"template": att_link}, (what, pool)
            assert pool.get("networkAttachment") == att_body["networkAttachment"], (what, pool)

        log.step(f"GET {ct_id}: references plus the templates' networking")
        assert_type_resolves("after create")
        log.ok()

        log.step("templates in use are not deletable (409 CONFLICT_IN_USE)")
        for url in (att_url, schema_url):
            resp = api.delete(session, url)
            assert resp.status_code == 409 and _reason(resp) == "CONFLICT_IN_USE", (
                f"DELETE {url}: {resp.status_code}: {resp.text[:500]}"
            )
        log.ok()

        log.step("deprecate both: the existing type still resolves, lists hide them")
        for url in (schema_url, att_url):
            resp = _set_status(session, url, "deprecated")
            assert resp.status_code == 200 and resp.json()["status"] == "deprecated", (
                f"PATCH {url}: {resp.status_code}: {resp.text[:500]}"
            )
        assert_type_resolves("after deprecation")
        assert schema_id not in _listed_ids(session, schemas, "networkSchemaTemplates")
        assert schema_id in _listed_ids(
            session, schemas, "networkSchemaTemplates", includeDeprecated="true"
        )
        assert att_id not in _listed_ids(session, nested, "networkAttachmentTemplates")
        assert att_id in _listed_ids(
            session, nested, "networkAttachmentTemplates", includeDeprecated="true"
        )
        log.ok()

        log.step("deprecation is forward only and refuses new references (422)")
        resp = _set_status(session, schema_url, "available")
        assert resp.status_code == 422, f"backward move: {resp.status_code}: {resp.text[:500]}"
        refused_type(ct2_id, 'has status "deprecated"', "create on deprecated templates")
        log.ok()

        log.step("delete type -> attachment -> schema; each goes once unreferenced")
        for url in (ct_url, att_url, schema_url):
            resp = api.delete(session, url)
            assert resp.status_code == 204, f"DELETE {url}: {resp.status_code}: {resp.text[:500]}"
            gone = api.get(session, url)
            assert gone.status_code == 404, f"GET {url} after delete: {gone.status_code}"
        log.ok()
        log.done()
    finally:
        cleanup.run()


def test_network_template_create_checks_lab_objects(
    session, api_base, region, run_id, request, globals_ready
):
    """The create-time checks that read lab objects: the address pool's prefix
    window and the MachineType's existence."""
    log = Steps("network template create checks against lab objects")

    def rid(kind: str) -> str:
        return resource_id(request.node.name, kind, run_id=run_id)

    schemas = api.region_url(api_base, region, SCHEMA_TEMPLATES)
    schema_yaml = load_template(_NICO_SCHEMA_YAML)
    att_yaml = load_template(_NICO_ATTACHMENT_YAML)
    pool_link = schema_yaml["networkSchema"]["subnets"][0]["addressPool"]
    pool = api.get_json(session, f"{api_base}{pool_link}")
    cleanup = _Cleanup(session)

    try:
        too_long = pool["maxPrefixLength"] + 2
        bad_id = rid("window")
        log.step(f"prefixLength {too_long} outside {pool['id']}'s window -> 422")
        bad = copy.deepcopy(schema_yaml)
        bad["id"] = bad_id
        bad["networkSchema"]["subnets"][0]["prefixLength"] = too_long
        resp = session.post(schemas, json=bad, timeout=60)
        if resp.status_code in (200, 201):
            cleanup.add(f"{schemas}/{bad_id}")
        assert resp.status_code == 422 and "allocatable window" in resp.text, (
            f"{resp.status_code}: {resp.text[:500]}"
        )
        log.ok()

        schema_id = rid("nst")
        log.step("attachment template naming a MachineType that does not exist -> 422")
        resp = session.post(schemas, json={**schema_yaml, "id": schema_id}, timeout=60)
        api.raise_for_status(resp)
        cleanup.add(f"{schemas}/{schema_id}")
        nested = api.region_url(api_base, region, attachment_templates(schema_id))
        att_id = rid("nat")
        ghost = _link(region, "infrastructure/machine-types", rid("ghost-mt"))
        resp = session.post(
            nested, json={**att_yaml, "id": att_id, "machineTypes": [ghost]}, timeout=60
        )
        if resp.status_code in (200, 201):
            cleanup.add(f"{nested}/{att_id}")
        assert resp.status_code == 422 and _reason(resp) == "INVALID_ARGUMENT", (
            f"{resp.status_code}: {resp.text[:500]}"
        )
        log.ok()

        log.step(f"delete schema template {schema_id}")
        resp = api.delete(session, f"{schemas}/{schema_id}")
        assert resp.status_code == 204, f"{resp.status_code}: {resp.text[:500]}"
        log.ok()
        log.done()
    finally:
        cleanup.run()


def test_network_schema_from_template_counts_against_quota(
    session, api_base, region, project, run_id, request, globals_ready, project_quota
):
    """A project network schema copied from the `nico` template is charged one
    VPC, network and subnet per entry the template declares, keeps them once it
    settles, and gives them back when it is deleted (KNF-637).

    Usage is compared with what PROJECT held before, so tenant networks, subnets
    or schemas created in it meanwhile by something else break the count.
    Networking that clusters and instance groups create is not charged.
    """
    log = Steps("network schema from template counts against network quotas")
    template = load_template(_NICO_SCHEMA_YAML)
    declared = _declared(template)
    template_link = _link(region, SCHEMA_TEMPLATES, template["id"])
    schemas = api.region_url(api_base, region, _NETWORK_SCHEMAS, project)
    schema_id = resource_id(request.node.name, "ns", run_id=run_id)
    schema_url = f"{schemas}/{schema_id}"
    created = False

    try:
        log.step(f"project {project}: limits listed in its quota view, usage before the copy")
        view = project_quota.view()
        for dim in _QUOTA_DIMENSIONS:
            row = view.get(dim)
            assert row is not None, f"project quota view has no {dim} row: {sorted(view)}"
            own = [s for s in row.get("scopes") or [] if s.get("scope") == "project"]
            assert len(own) == 1 and own[0].get("limit") == _QUOTA_ROOMY, (
                f"{dim}: want one project scope with limit {_QUOTA_ROOMY}: {row}"
            )
        before = project_quota.usage()
        enforced = [dim for dim in _QUOTA_DIMENSIONS if view[dim].get("enforced")]
        log.ok(f"usage={before} enforced={enforced or 'none'}")

        log.step(f"POST {_NETWORK_SCHEMAS}/from-template {schema_id} from {template_link}")
        resp = session.post(
            f"{schemas}/from-template",
            json={"id": schema_id, "fromTemplate": template_link},
            timeout=60,
        )
        created = resp.status_code in (200, 201)
        assert resp.status_code == 201, f"{resp.status_code}: {resp.text[:500]}"
        log.ok()

        want = {dim: before[dim] + declared[dim] for dim in _QUOTA_DIMENSIONS}
        log.step(f"usage goes up by what {template['id']} declares: {declared}")
        wait.await_predicate(
            lambda: project_quota.usage() == want,
            timeout=_QUOTA_TIMEOUT,
            interval=2,
            desc=f"usage {want}",
            steps=log,
        )

        log.step(f"{schema_id} settles and keeps its count, failed or not")
        settled = _await_schema_settled(session, schema_url, log)
        assert project_quota.usage() == want, (
            f"after {schema_id} settled {settled['state']!r}: usage "
            f"{project_quota.usage()}, want {want}"
        )
        log.ok(f"state={settled['state']}")

        log.step(f"DELETE {schema_id}: usage back to {before}")
        _delete_schema(session, schema_url, log)
        wait.await_predicate(
            lambda: project_quota.usage() == before,
            timeout=_QUOTA_TIMEOUT,
            interval=5,
            desc=f"usage {before}",
            steps=log,
        )
        log.done()
    finally:
        if created:
            _drop_schema(session, schema_url)


def test_network_schema_from_template_over_quota_is_refused(
    session, api_base, region, project, run_id, request, globals_ready, project_quota
):
    """With no room left under PROJECT's limit, a copy of the `nico` template is
    refused 409 QUOTA_EXCEEDED for every enforced network dimension, and no
    schema is created (KNF-637).

    Runs only where one of vpc_count, network_count and subnet_count is
    enforced. Enforcement is off by default and platform-wide, and switching it
    needs platform.quotas.manage, which the lab's e2e identity does not hold, so
    the test never switches it. PROJECT's limits are lowered to its usage for
    the test and removed after.
    """
    view = project_quota.view()
    enforced = [dim for dim in _QUOTA_DIMENSIONS if (view.get(dim) or {}).get("enforced")]
    if not enforced:
        pytest.skip(
            "enforcement of vpc_count, network_count and subnet_count is off (the shipped "
            "default); switching it on needs platform.quotas.manage"
        )
    log = Steps("network schema from template refused over network quota")
    template = load_template(_NICO_SCHEMA_YAML)
    declared = _declared(template)
    schemas = api.region_url(api_base, region, _NETWORK_SCHEMAS, project)
    schema_id = resource_id(request.node.name, "ns", run_id=run_id)
    schema_url = f"{schemas}/{schema_id}"
    created = False

    try:
        used = project_quota.usage()
        limits = {dim: used[dim] if dim in enforced else _QUOTA_ROOMY for dim in _QUOTA_DIMENSIONS}
        log.step(f"project {project}: limits {limits} leave no room on {enforced}")
        api.raise_for_status(project_quota.put_limits(limits))
        log.ok()

        log.step(f"POST {_NETWORK_SCHEMAS}/from-template {schema_id} -> 409 QUOTA_EXCEEDED")
        resp = session.post(
            f"{schemas}/from-template",
            json={"id": schema_id, "fromTemplate": _link(region, SCHEMA_TEMPLATES, template["id"])},
            timeout=60,
        )
        created = resp.status_code in (200, 201)
        err = _error(resp)
        assert resp.status_code == 409 and err.get("reason") == "QUOTA_EXCEEDED", (
            f"{resp.status_code}: {resp.text[:500]}"
        )
        refused = {
            (d.get("metadata") or {}).get("dimension"): d.get("metadata") or {}
            for d in err.get("details") or []
        }
        for dim in enforced:
            md = refused.get(dim)
            assert md is not None, f"{dim} is not among the refused dimensions: {refused}"
            got = (md.get("requested"), md.get("admissible"), md.get("bindingScope"))
            assert got == (declared[dim], 0, "project"), f"{dim}: {md}"
        log.ok(f"refused {sorted(refused)}")

        log.step(f"no schema {schema_id}, usage unchanged")
        gone = api.get(session, schema_url)
        assert gone.status_code == 404, f"GET {schema_url} after a refusal: {gone.status_code}"
        assert project_quota.usage() == used, f"usage {project_quota.usage()}, want {used}"
        log.ok()
        log.done()
    finally:
        if created:
            _drop_schema(session, schema_url)
