#!/usr/bin/env python3
"""Answer cloud-init's phone_home for NICo instances in the simulator.

NICo adds a phone_home block to every instance's user-data:

    phone_home:
      url: http://169.254.169.254:7777/latest/meta-data/phone_home
      post: all

On real sites NICo's metadata service answers it. In the simulator nothing did, so cloud-init
retried 10 times, about 2 minutes each, and cloud-final.service, and everything ordered after it
(ufo-host-agent.service among them), waited about 22 minutes. nftables on the CMP sends
169.254.169.254:7777 from the server bridges here; this answers every GET and POST with 200 and
logs who phoned home.
"""

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

# The fields of cloud-init's POST worth a log line; the public host keys are left out.
LOGGED_FIELDS = ("instance_id", "hostname", "fqdn")


class Handler(BaseHTTPRequestHandler):
    server_version = "nico-phone-home"

    def _reply(self):
        body = b"{}\n"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        form = parse_qs(raw.decode("utf-8", "replace"))
        fields = {k: form[k][0] for k in LOGGED_FIELDS if k in form}
        print(f"phone_home from {self.client_address[0]} {self.path}: {json.dumps(fields)}", flush=True)
        self._reply()

    def log_message(self, fmt, *args):
        # One line per request, to stdout (the journal under systemd).
        print(f"{self.client_address[0]} {fmt % args}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen", default="0.0.0.0", help="address to listen on")
    parser.add_argument("--port", type=int, default=7777, help="port to listen on")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.listen, args.port), Handler)
    print(f"nico-phone-home listening on {args.listen}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
