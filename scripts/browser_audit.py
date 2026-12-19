"""Real-browser audit: accessibility (axe-core), CSP and keyboard use.

Starts the app on its own socket (see ``_smokeutil``), seeds a board via
the public API, then drives headless Chromium through the three views
(sign-in, boards list, board) and checks:

1. axe-core (WCAG 2.0/2.1/2.2 A + AA rules) reports no violations on
   any view;
2. the browser reported no Content-Security-Policy violation and no
   console error (so the strict CSP does not break the app);
3. the canvas is usable without a pointer (WCAG 2.1.1 / 2.5.7): with the
   canvas focused, ``n`` selects an item, the selection is announced in
   the live region, arrow keys move the item, and the move is committed
   to the server (checked through the REST snapshot).

Needs Playwright + Chromium (``pip install -r requirements-browser.txt``
then ``python -m playwright install --with-deps chromium-headless-shell``)
and downloads axe-core from the npm registry (pinned version + SRI hash
check). Usage: ``python scripts/browser_audit.py`` (exit 0 = AUDIT OK).
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import sys
import tempfile
import urllib.request
from pathlib import Path

import httpx
from _smokeutil import listen_socket, start_server, wait_healthy
from playwright.sync_api import Page, sync_playwright

AXE_VERSION = "4.14.1"
AXE_URL = f"https://registry.npmjs.org/axe-core/-/axe-core-{AXE_VERSION}.tgz"
AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]

SOCK = listen_socket()
PORT = SOCK.getsockname()[1]
BASE = f"http://127.0.0.1:{PORT}"


def check(condition: bool, label: str, detail: str = "") -> None:
    print(("  ok  " if condition else " FAIL ") + label)
    if not condition:
        if detail:
            print(detail)
        raise SystemExit(1)


def load_axe() -> str:
    """axe.min.js from the pinned npm tarball, integrity-checked."""
    import io
    import json
    import tarfile

    opener = urllib.request.build_opener()  # registry is remote: honour proxies
    meta = json.loads(opener.open(f"https://registry.npmjs.org/axe-core/{AXE_VERSION}").read())
    algo, want = meta["dist"]["integrity"].split("-", 1)
    blob = opener.open(AXE_URL).read()
    got = base64.b64encode(hashlib.new(algo, blob).digest()).decode()
    if got != want:
        raise RuntimeError(f"axe-core {AXE_VERSION} tarball failed its integrity check")
    with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
        member = tar.extractfile("package/axe.min.js")
        assert member is not None
        return member.read().decode()


def seed() -> tuple[str, int]:
    with httpx.Client(base_url=BASE, trust_env=False) as http:
        r = http.post("/auth/register", json={
            "username": "alice", "password": "password123", "display_name": "Alice",
        })
        r.raise_for_status()
        token = r.json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}
        r = http.post("/boards", json={"title": "Audit board", "description": "a11y"},
                      headers=auth)
        r.raise_for_status()
        bid = r.json()["id"]
        for item in (
            {"type": "note", "x": 100, "y": 100, "w": 240, "h": 160, "text": "Plan",
             "color": "#ffd166"},
            {"type": "rect", "x": 420, "y": 100, "w": 240, "h": 160, "text": "Build",
             "color": "#8ecae6"},
        ):
            http.post(f"/boards/{bid}/items", json=item, headers=auth).raise_for_status()
    return token, bid


def snapshot_items(token: str, bid: int) -> dict[int, dict]:
    with httpx.Client(base_url=BASE, trust_env=False) as http:
        r = http.get(f"/boards/{bid}/snapshot", headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        return {i["id"]: i for i in r.json()["items"]}


def run_axe(page: Page, axe_js: str, label: str) -> None:
    # evaluate() runs through the DevTools protocol, which the page's CSP
    # does not govern, so the app keeps its real, enforced policy.
    page.evaluate(axe_js)
    result = page.evaluate(
        "async (tags) => { const r = await axe.run(document, "
        "{runOnly: {type: 'tag', values: tags}}); "
        "return r.violations.map(v => ({id: v.id, impact: v.impact, help: v.help, "
        "nodes: v.nodes.map(n => n.target.join(' ')).slice(0, 5)})); }",
        AXE_TAGS,
    )
    detail = "\n".join(f"    {v['impact']}: {v['id']} — {v['help']} {v['nodes']}" for v in result)
    check(not result, f"axe-core: no WCAG A/AA violations on {label}", detail)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="collab-audit-"))
    env = dict(os.environ, COLLAB_DB_PATH=str(tmp / "audit.db"),
               COLLAB_SECRET=secrets.token_urlsafe(48))
    server_log = open(tmp / "server.log", "w+b")  # noqa: SIM115 - closed in finally
    proc = start_server(SOCK, env, stderr=server_log)
    try:
        wait_healthy(proc, BASE)
        axe_js = load_axe()
        token, bid = seed()
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            page.add_init_script(
                "window.__csp = []; document.addEventListener('securitypolicyviolation',"
                " e => window.__csp.push(e.violatedDirective + ' ' + e.blockedURI));"
            )
            errors: list[str] = []
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("response", lambda r: errors.append(
                f"HTTP {r.status} {r.request.method} {r.url}") if r.status >= 500 else None)

            page.goto(BASE + "/")
            page.wait_for_selector("#view-auth:not([hidden])")
            run_axe(page, axe_js, "sign-in view")

            page.fill("#login-username", "alice")
            page.fill("#login-password", "password123")
            page.click("#login-form button[type=submit]")
            page.wait_for_selector("#view-boards:not([hidden]) #boards-list button")
            run_axe(page, axe_js, "boards list")

            page.click("#boards-list button:has-text('Open')")
            page.wait_for_selector("#conn-status:has-text('Live')", timeout=10_000)
            run_axe(page, axe_js, "board view")

            # Keyboard-only editing of the canvas.
            before = snapshot_items(token, bid)
            page.focus("#board-canvas")
            page.keyboard.press("n")
            announced = page.text_content("#canvas-announcer") or ""
            check("selected" in announced, f"'n' selects an item and announces it ({announced!r})")
            for _ in range(3):
                page.keyboard.press("ArrowRight")
            page.keyboard.press("Shift+ArrowDown")
            page.wait_for_function(
                "() => (document.getElementById('canvas-announcer').textContent || '')"
                ".includes('Moved')", timeout=5_000,
            )
            after = snapshot_items(token, bid)
            moved = [
                (before[i], after[i]) for i in before
                if (after[i]["x"], after[i]["y"]) != (before[i]["x"], before[i]["y"])
            ]
            check(
                len(moved) == 1
                and moved[0][1]["x"] == moved[0][0]["x"] + 30
                and moved[0][1]["y"] == moved[0][0]["y"] + 50,
                "arrow keys moved exactly the selected item (+30, +50) and the move "
                "reached the server as one committed update",
                repr(moved),
            )
            check(moved[0][1]["version"] == moved[0][0]["version"] + 1,
                  "the four key presses were batched into one update op")

            # Toolbar <-> canvas tool sync. board.setTool used to call
            # onToolChange, which called board.setTool again: "Maximum call
            # stack size exceeded" on every toolbar click and on Escape.
            page.click("[data-tool=pan]")
            check(page.get_attribute("[data-tool=pan]", "aria-pressed") == "true",
                  "toolbar click switches the tool (no recursion)")
            page.focus("#board-canvas")
            page.keyboard.press("Escape")
            check(page.get_attribute("[data-tool=select]", "aria-pressed") == "true",
                  "Escape on the canvas resets the toolbar to Select")
            page.screenshot(path=str(tmp / "board.png"))
            print(f"  screenshot: {tmp / 'board.png'}")

            csp = page.evaluate("() => window.__csp")
            check(not csp, "no Content-Security-Policy violations", "\n".join(csp))
            check(not errors, "no console errors", "\n".join(errors))
            browser.close()
        print("AUDIT OK")
        return 0
    except SystemExit:
        server_log.seek(0)
        tail = server_log.read().decode(errors="replace").splitlines()[-40:]
        print("--- server log (tail) ---\n" + "\n".join(tail))
        raise
    finally:
        server_log.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
