"""Hold one update of a CR open at the API server, to test what happens meanwhile.

A temporary validating webhook, served by the test itself, answers only once the
test is done. It never refuses an update, and the API server goes on without it
if the test dies (``failurePolicy: Ignore``). The API server has to reach the
test at 127.0.0.1, so run it on the CMP.
"""

from __future__ import annotations

import base64
import json
import ssl
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from kubernetes import client
from kubernetes.client.rest import ApiException

from helpers import wait

# The API server's maximum for a webhook. A held update goes through after it.
HOLD_LIMIT_SECONDS = 30

# Fixed, so that a run finds the webhook a killed one left.
_WEBHOOK = "e2e-held-update"


@contextmanager
def held_update(
    kube,
    group: str,
    version: str,
    plural: str,
    namespace: str,
    name: str,
    *,
    when: Callable[[dict[str, Any], dict[str, Any]], bool],
) -> Iterator[Callable[[float], None]]:
    """Hold updates of one CR for which ``when(old, new)``, until the block ends.

    Yields a function that waits, for at most the seconds given, until an update is held.
    """
    reached, held, release = threading.Event(), threading.Event(), threading.Event()

    class _Webhook(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["request"]
            if request["name"] == name:
                if request.get("dryRun"):
                    reached.set()
                elif when(request["oldObject"], request["object"]):
                    held.set()
                    release.wait(HOLD_LIMIT_SECONDS)
            body = json.dumps(
                {
                    "apiVersion": "admission.k8s.io/v1",
                    "kind": "AdmissionReview",
                    "response": {"uid": request["uid"], "allowed": True},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Webhook)
    tls, ca = _self_signed()
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    admission = client.AdmissionregistrationV1Api(kube)
    _delete_webhook(admission)
    admission.create_validating_webhook_configuration(
        {
            "metadata": {"name": _WEBHOOK},
            "webhooks": [
                {
                    "name": "held-update.e2e.k0rdent.ai",
                    "admissionReviewVersions": ["v1"],
                    "sideEffects": "None",
                    "failurePolicy": "Ignore",
                    "timeoutSeconds": HOLD_LIMIT_SECONDS,
                    "clientConfig": {
                        "url": f"https://127.0.0.1:{server.server_port}/",
                        "caBundle": base64.b64encode(ca).decode(),
                    },
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": namespace}
                    },
                    "rules": [
                        {
                            "apiGroups": [group],
                            "apiVersions": [version],
                            "resources": [plural],
                            "operations": ["UPDATE"],
                        }
                    ],
                }
            ],
        }
    )

    def _reached() -> bool:
        client.CustomObjectsApi(kube).patch_namespaced_custom_object(
            group, version, namespace, plural, name,
            {"metadata": {"annotations": {"e2e-held-update": "probe"}}},
            dry_run="All",
        )
        return reached.is_set()

    try:
        wait.await_predicate(
            _reached,
            timeout=30,
            interval=1,
            desc="the API server calling the test's webhook at 127.0.0.1 (run the test on the CMP)",
        )
        yield lambda timeout: wait.await_predicate(
            held.is_set, timeout=timeout, interval=0.2, desc=f"an update of {plural} {name} held"
        )
    finally:
        release.set()
        _delete_webhook(admission)
        server.shutdown()
        server.server_close()


def _delete_webhook(admission: client.AdmissionregistrationV1Api) -> None:
    try:
        admission.delete_validating_webhook_configuration(_WEBHOOK)
    except ApiException as e:
        if e.status != 404:
            raise


def _self_signed() -> tuple[ssl.SSLContext, bytes]:
    """A TLS server context for 127.0.0.1, and its certificate."""
    with tempfile.TemporaryDirectory() as tmp:
        key, cert = Path(tmp, "key.pem"), Path(tmp, "cert.pem")
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=e2e", "-addext", "subjectAltName=IP:127.0.0.1",
                "-keyout", key, "-out", cert,
            ],
            check=True,
            capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        return context, cert.read_bytes()
