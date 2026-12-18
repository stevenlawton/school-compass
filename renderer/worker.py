from __future__ import annotations

import json
import os
import re
import sys
import time

from renderer import policy

DEADLINE_SECONDS = 22.0
NETWORK_IDLE_MS = 8_000
POLL_MS = 500
MIN_SETTLED_CHARS = 200
_ERROR_CODE = re.compile(r"net::ERR_[A-Z_]+")
_BODY_TEXT = "() => (document.body ? document.body.innerText : '')"


class ContentNotLoaded(Exception):
    pass


def _error(exc: BaseException) -> str:
    match = _ERROR_CODE.search(str(exc))
    return f"{type(exc).__name__}: {match.group()}" if match else type(exc).__name__


def _settle(page, deadline: float) -> str:
    last, stable = "", 0
    while time.monotonic() < deadline:
        text = page.evaluate(_BODY_TEXT) or ""
        if text == last and len(text.strip()) >= MIN_SETTLED_CHARS:
            stable += 1
            if stable >= 2:
                return text
        else:
            stable = 0
        last = text
        page.wait_for_timeout(POLL_MS)
    if len(last.strip()) < MIN_SETTLED_CHARS:
        raise ContentNotLoaded
    return last


def _read(page, hosts: tuple[str, ...], deadline: float) -> dict:
    validated = page.url
    refused = policy.request_decision(validated, hosts)
    if refused:
        return {"error": f"final page refused: {refused}"}
    text = _settle(page, deadline)
    refused = policy.final_url_refusal(validated, page.url, hosts)
    if refused:
        return {"error": f"final page refused: {refused}"}
    return {"text": policy.cap_text(text)}


def render(url: str, hosts: tuple[str, ...], *, resolver_rules: str | None = None,
           ignore_https_errors: bool = False) -> dict:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    deadline = time.monotonic() + DEADLINE_SECONDS
    blocked = policy.BlockedLog()

    def remaining_ms() -> int:
        return max(1, int((deadline - time.monotonic()) * 1000))

    def on_route(route):
        reason = policy.request_decision(route.request.url, hosts)
        if reason:
            blocked.add(route.request.url, reason)
            route.abort("blockedbyclient")
        else:
            route.continue_()

    def on_websocket(ws):
        blocked.add(ws.url, "websocket")
        ws.close()

    rules = resolver_rules if resolver_rules is not None else policy.resolver_rules(hosts)
    args = [f"--host-resolver-rules={rules}", "--disable-background-networking",
            "--disable-component-update", "--disable-domain-reliability", "--disable-sync",
            "--no-first-run", "--no-pings", "--dns-prefetch-disable",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]

    result: dict = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=args, chromium_sandbox=True, timeout=remaining_ms())
        try:
            context = browser.new_context(
                accept_downloads=False, service_workers="block", java_script_enabled=True,
                permissions=[], ignore_https_errors=ignore_https_errors,
            )
            context.route("**/*", on_route)
            context.route_web_socket(re.compile(r".*"), on_websocket)
            page = context.new_page()
            context.on("page", lambda extra: extra.close() if extra is not page else None)
            page.on("dialog", lambda dialog: dialog.dismiss())
            page.goto(url, wait_until="domcontentloaded", timeout=remaining_ms())
            try:
                page.wait_for_load_state("networkidle", timeout=min(NETWORK_IDLE_MS, remaining_ms()))
            except PlaywrightTimeout:
                pass
            result = _read(page, hosts, deadline)
        except ContentNotLoaded:
            result = {"error": "page content did not load in time"}
        except Exception as exc:
            result = {"error": _error(exc)}
        finally:
            browser.close()
    result["blocked"] = blocked.counts()
    return result


def main(argv: list[str]) -> int:
    try:
        hosts = policy.parse_hosts(os.environ.get("RENDER_HOSTS", ""))
        if len(argv) != 2:
            raise policy.Refused("usage: worker URL")
        policy.check_url(argv[1], hosts)
        result = render(argv[1], hosts)
    except policy.Refused as exc:
        result = {"error": exc.reason}
    except Exception as exc:
        result = {"error": _error(exc)}
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
