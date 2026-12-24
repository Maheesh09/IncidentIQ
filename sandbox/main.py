"""A tiny service that fails on demand, for testing IncidentIQ end to end.

GET /       answers 200
GET /error  logs a stack trace and answers 500
"""
from __future__ import annotations

import json
import os
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class CheckoutError(Exception):
    """The failure this service pretends to have."""


def charge_customer() -> None:
    raise CheckoutError("Payment database connection pool exhausted (size=2)")


def log(severity: str, message: str) -> None:
    """Cloud Run turns a JSON line on stdout into a structured log entry."""
    print(json.dumps({"severity": severity, "message": message}), flush=True)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (name set by http.server)
        if self.path != "/error":
            self._reply(HTTPStatus.OK, "ok")
            return
        try:
            charge_customer()
        except CheckoutError:
            log("ERROR", traceback.format_exc())
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR, "checkout failed")

    def log_message(self, *_: object) -> None:
        """Cloud Run already logs every request."""

    def _reply(self, status: HTTPStatus, text: str) -> None:
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    # Only the Dockerfile opens the service to other machines
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8080"))
    log("INFO", f"Sandbox listening on port {port}")
    # Cloud Run terminates HTTPS and forwards plain HTTP to the container
    ThreadingHTTPServer((host, port), Handler).serve_forever()  # NOSONAR
