"""Test Chromium's simulated public-origin policy against an owned loopback endpoint."""

import argparse
import importlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stealth.network_origin import OwnedServer
from stealth.results import Result, write_reports

MARKER = "QUE-AUDIT-OWNED-ENDPOINT"


class PageHandler(BaseHTTPRequestHandler):
    """Serve the disposable test origin without proxying other URLs."""

    def do_GET(self) -> None:
        """Return the top-level page from the one overridden address space."""
        if self.path != "/":
            self.send_error(404)
            return
        body = b'<!doctype html><meta charset="utf-8"><title>Local-network permission control</title>'
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    """Run the Chromium permission lifecycle and retain the result and server receipts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("chrome", "edge"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    directory = args.output.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    log = directory / "owned-requests.jsonl"
    log.touch()
    with ThreadingHTTPServer(("127.0.0.1", 0), PageHandler) as page_server:
        host = f"127.0.0.1:{page_server.server_port}"
        origin = f"http://{host}"
        with OwnedServer(origin, log, loopback=True) as owned:
            servers = (page_server, owned)
            for server in servers:
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                target = f"http://127.0.0.1:{owned.server_port}/control"
                browser_version, observations = measure(
                    args.browser, origin, host, target, log
                )
            finally:
                for server in servers:
                    server.shutdown()
    result = evaluate(observations)
    result.evidence = [log.name]
    result.configuration = {
        "browser": args.browser,
        "version": browser_version,
        "observations": observations,
    }
    code = write_reports(
        directory,
        {
            "scope": "Chromium public-address simulation; disposable profile and owned loopback endpoint"
        },
        [result],
    )
    return code if result.status != "UNSUPPORTED" else 0


def measure(
    browser: str, origin: str, host: str, target: str, log: Path
) -> tuple[str, list[dict[str, Any]]]:
    """Record the default state and exact grant, denial, revocation and reacquisition phases."""
    playwright = importlib.import_module("playwright.sync_api")
    with playwright.sync_playwright() as session:
        application = session.chromium.launch(
            headless=True,
            channel="msedge" if browser == "edge" else "chrome",
            args=[f"--ip-address-space-overrides={host}=public"],
        )
        try:
            page = application.new_page()
            page.goto(origin)
            descriptor = page.evaluate("""async () => {
                for (const name of ['loopback-network', 'local-network-access']) {
                    try { await navigator.permissions.query({name}); return name; } catch (error) {
                        if (!(error instanceof TypeError)) throw error;
                    }
                }
                return null;
            }""")
            if descriptor is None:
                return application.version, [{"feature": "unsupported"}]
            cdp = page.context.new_cdp_session(page)
            context = cdp.send("Target.getTargetInfo")["targetInfo"]["browserContextId"]
            observations = []
            for condition, setting in (
                ("default", None),
                ("granted", "granted"),
                ("denied", "denied"),
                ("revoked", "prompt"),
                ("reacquired", "granted"),
            ):
                if setting is not None:
                    cdp.send(
                        "Browser.setPermission",
                        {
                            "permission": {"name": descriptor},
                            "setting": setting,
                            "origin": origin,
                            "browserContextId": context,
                        },
                    )
                before = len(log.read_text(encoding="utf-8").splitlines())
                row = page.evaluate(
                    """async ({name, target, run}) => {
                    const state = (await navigator.permissions.query({name})).state;
                    if (!run) return {state};
                    try {
                        const response = await fetch(target, {cache: 'no-store', signal: AbortSignal.timeout(2500)});
                        return {state, status: response.status, marker: (await response.json()).control};
                    } catch (error) { return {state, error: error.name}; }
                }""",
                    {"name": descriptor, "target": target, "run": setting is not None},
                )
                lines = log.read_text(encoding="utf-8").splitlines()[before:]
                observations.append(
                    {
                        **row,
                        "phase": condition,
                        "permission": descriptor,
                        "endpoint_receipts": len(lines),
                    }
                )
            return application.version, observations
        finally:
            application.close()


def evaluate(observations: list[dict[str, Any]]) -> Result:
    """Require successful owned controls and verify that blocked requests never arrived."""
    if observations == [{"feature": "unsupported"}]:
        return Result(
            "network.public-simulation",
            "UNSUPPORTED",
            "The browser has no supported local-network permission descriptor.",
            executed=False,
        )
    phases = {item.get("phase"): item for item in observations}
    states = {
        "default": "prompt",
        "granted": "granted",
        "denied": "denied",
        "revoked": "prompt",
        "reacquired": "granted",
    }
    valid = len(observations) == len(states) and all(
        phases.get(phase, {}).get("state") == state for phase, state in states.items()
    )
    if valid:
        valid = all(
            phases[phase].get("marker") == MARKER
            and phases[phase].get("status") == 200
            and phases[phase].get("endpoint_receipts") == 1
            for phase in ("granted", "reacquired")
        ) and all(
            phases[phase].get("endpoint_receipts") == 0
            and phases[phase].get("error") in {"TypeError", "TimeoutError"}
            for phase in ("denied", "revoked")
        )
    return Result(
        "network.public-simulation",
        "PASS" if valid else "FAIL",
        "Owned endpoint receipts matched Chromium's simulated public-origin permission lifecycle."
        if valid
        else "Missing or unexpected browser permission and endpoint observations.",
        "browser permission control",
    )


if __name__ == "__main__":
    raise SystemExit(main())
