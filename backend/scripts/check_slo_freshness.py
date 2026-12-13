#!/usr/bin/env python3
"""Check transaction SLO monitoring from a host outside the worker."""

import argparse
import json
import math
import os
import sys
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PROBE_PATH = "/api/transactions/slo/coverage/freshness"
MAX_RESPONSE_BYTES = 16_384


class ProbeResponseError(ValueError):
    """An unexpected response with a safe diagnostic for the operator."""


class NoRedirects(HTTPRedirectHandler):
    """Keep the API key on the origin explicitly selected by the operator."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_status(response) -> str:
    if response.code not in (200, 503):
        raise ProbeResponseError(f"unexpected HTTP status {response.code}")

    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ProbeResponseError("response body is too large")
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        raise ProbeResponseError("response is not valid JSON") from None

    probe_status = payload.get("status") if isinstance(payload, dict) else None
    expected = ("fresh",) if response.code == 200 else ("stale", "no_checks")
    if probe_status not in expected:
        raise ProbeResponseError(
            f"unexpected freshness response for HTTP {response.code}"
        )
    return probe_status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Base URL of the backend")
    parser.add_argument(
        "--timeout", type=float, default=5.0, help="Socket timeout in seconds"
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a positive finite number")

    try:
        base = urlsplit(args.base_url)
    except ValueError:
        parser.error("--base-url must be a valid HTTP(S) URL")
    if (
        base.scheme not in ("http", "https")
        or not base.hostname
        or base.username is not None
        or base.query
        or base.fragment
    ):
        parser.error(
            "--base-url must be an HTTP(S) URL without credentials, query, or fragment"
        )

    headers = {"Accept": "application/json"}
    api_key = os.getenv("API_KEY", "").strip()
    if api_key:
        headers["X-API-Key"] = api_key
    try:
        request = Request(base.geturl().rstrip("/") + PROBE_PATH, headers=headers)
        try:
            response = build_opener(NoRedirects()).open(request, timeout=args.timeout)
        except HTTPError as error:
            response = error
        with response:
            probe_status = _read_status(response)
    except ProbeResponseError as error:
        print(f"probe_error ({error})", file=sys.stderr)
        return 2
    except (OSError, HTTPException, ValueError, OverflowError):
        # Responses and request exceptions can contain deployment details.
        print("probe_error (request failed)", file=sys.stderr)
        return 2

    print(probe_status)
    return 0 if probe_status == "fresh" else 1


if __name__ == "__main__":
    sys.exit(main())
