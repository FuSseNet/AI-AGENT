"""Read-only backend reachability check, intended to run inside gateway container."""

import json
import os
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main() -> int:
    base = os.environ.get("UNSLOTH_API_BASE", "").rstrip("/")
    model = os.environ.get("UNSLOTH_MODEL", "")
    if not base or not model:
        print("FAIL: backend configuration is incomplete.")
        return 2
    key = os.environ.get("UNSLOTH_API_KEY", "")
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    request = Request(base + "/models", headers=headers)
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=8) as response:
            raw = response.read(524_289)
        if len(raw) > 524_288:
            raise ValueError()
        data = json.loads(raw.decode("utf-8"))
        models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(models, list):
            raise ValueError()
    except HTTPError as error:
        print(f"FAIL: backend returned HTTP {error.code}; response body is suppressed.")
        error.close()
        return 1
    except Exception:
        print("FAIL: backend is unreachable or returned invalid data from this container.")
        print("Check Windows API listener, host.docker.internal route and scoped firewall rule.")
        return 1
    if not any(isinstance(item, dict) and item.get("id") == model for item in models):
        print("FAIL: backend is reachable, but configured model ID is not in /models.")
        return 1
    print("OK: backend is reachable from container and configured model is available.")
    print("Tool calling, usage and generation still require a separate inference check.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
