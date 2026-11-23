"""Record docs/live-edit.gif: two real browser windows editing one board.

Optional tooling (not needed to run or test the app):

    pip install playwright && python -m playwright install chromium
    python scripts/record_demo_gif.py          # needs ffmpeg + ImageMagick

It boots the real server on a throwaway DB, signs two users into two
separate headless Chromium contexts, and drives real pointer events:
Alice drags a note (Bob sees her live cursor, then the note lands),
then Bob double-clicks to add a note and drags another (Alice sees both).
Each step is a screenshot of both windows; ImageMagick puts them side
by side and ffmpeg turns the frames into a palette-optimised GIF.
Nothing is mocked or edited.
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PORT = 8151
BASE = f"http://127.0.0.1:{PORT}"
OUT = ROOT / "docs" / "live-edit.gif"
VIEWPORT = {"width": 900, "height": 560}

ITEMS = [
    {"type": "note", "x": 100, "y": 100, "w": 240, "h": 160,
     "text": "Design review", "color": "#ffd166"},
    {"type": "note", "x": 420, "y": 100, "w": 240, "h": 160,
     "text": "Write tests", "color": "#8ecae6"},
    {"type": "rect", "x": 100, "y": 340, "w": 560, "h": 200,
     "text": "Launch week", "color": "#b8e0d2"},
]


def wait_health() -> None:
    deadline = time.monotonic() + 20
    with httpx.Client(trust_env=False) as http:
        while time.monotonic() < deadline:
            try:
                if http.get(f"{BASE}/health").status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.2)
    raise RuntimeError("server did not start")


def seed() -> tuple[str, str, int]:
    with httpx.Client(base_url=BASE, trust_env=False) as http:
        tokens = {}
        for username, name in (("alice", "Alice"), ("bob", "Bob")):
            r = http.post("/auth/register", json={
                "username": username, "password": "password123", "display_name": name,
            })
            r.raise_for_status()
            tokens[username] = r.json()["access_token"]
        auth = {"Authorization": f"Bearer {tokens['alice']}"}
        board = http.post("/boards", json={"title": "Launch plan"}, headers=auth)
        board.raise_for_status()
        bid = board.json()["id"]
        http.post(f"/boards/{bid}/members", json={"username": "bob", "role": "editor"},
                  headers=auth).raise_for_status()
        for item in ITEMS:
            http.post(f"/boards/{bid}/items", json=item, headers=auth).raise_for_status()
    return tokens["alice"], tokens["bob"], bid


def open_board(browser, token: str) -> Page:
    context = browser.new_context(viewport=VIEWPORT, device_scale_factor=1)
    context.add_init_script(f"localStorage.setItem('collab.token', {token!r});")
    page = context.new_page()
    page.goto(BASE + "/")
    page.click("#boards-list button:has-text('Open')")
    page.wait_for_selector("#conn-status:has-text('Live')", timeout=10_000)
    page.wait_for_timeout(300)
    return page


def to_screen(page: Page, wx: float, wy: float) -> tuple[float, float]:
    """World -> page coordinates, using the same fit() the board ran."""
    rect = page.evaluate(
        "() => { const r = document.getElementById('board-canvas')"
        ".getBoundingClientRect(); return {l: r.left, t: r.top, w: r.width, h: r.height}; }"
    )
    min_x = min(i["x"] for i in ITEMS)
    min_y = min(i["y"] for i in ITEMS)
    bw = max(200, max(i["x"] + i["w"] for i in ITEMS) - min_x)
    bh = max(200, max(i["y"] + i["h"] for i in ITEMS) - min_y)
    scale = max(0.05, min((rect["w"] - 80) / bw, (rect["h"] - 80) / bh, 1.5))
    ox = (rect["w"] - bw * scale) / 2 - min_x * scale
    oy = (rect["h"] - bh * scale) / 2 - min_y * scale
    return rect["l"] + wx * scale + ox, rect["t"] + wy * scale + oy


class Recorder:
    def __init__(self, alice: Page, bob: Page, frames: Path) -> None:
        self.alice, self.bob, self.frames, self.n = alice, bob, frames, 0

    def snap(self, repeat: int = 1) -> None:
        a = self.frames / "a.png"
        b = self.frames / "b.png"
        self.alice.screenshot(path=str(a))
        self.bob.screenshot(path=str(b))
        frame = self.frames / f"f{self.n:04d}.png"
        subprocess.run([
            "convert",
            "(", str(a), "-gravity", "north", "-background", "#1d3557", "-fill", "white",
            "-pointsize", "18", "-splice", "0x30", "-annotate", "+0+5", "Alice's window", ")",
            "(", str(b), "-gravity", "north", "-background", "#1d3557", "-fill", "white",
            "-pointsize", "18", "-splice", "0x30", "-annotate", "+0+5", "Bob's window", ")",
            "-background", "#1d3557", "-splice", "0x0", "+append",
            "-resize", "1200x", str(frame),
        ], check=True)
        self.n += 1
        for _ in range(repeat - 1):
            shutil.copy(frame, self.frames / f"f{self.n:04d}.png")
            self.n += 1


def drag(rec: Recorder, page: Page, start: tuple[float, float],
         end: tuple[float, float], steps: int = 10) -> None:
    page.mouse.move(*start)
    page.mouse.down()
    for i in range(1, steps + 1):
        x = start[0] + (end[0] - start[0]) * i / steps
        y = start[1] + (end[1] - start[1]) * i / steps
        page.mouse.move(x, y, steps=2)
        page.wait_for_timeout(80)   # lets the cursor relay reach the other window
        rec.snap()
    page.mouse.up()
    page.wait_for_timeout(400)      # op round-trip
    rec.snap(repeat=6)


def main() -> int:
    for tool in ("ffmpeg", "convert"):
        if shutil.which(tool) is None:
            print(f"missing {tool}")
            return 1
    tmp = Path(tempfile.mkdtemp(prefix="collab-gif-"))
    env = dict(os.environ, COLLAB_DB_PATH=str(tmp / "demo.db"),
               COLLAB_SECRET=secrets.token_urlsafe(48))
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        wait_health()
        alice_token, bob_token, _bid = seed()
        frames = tmp / "frames"
        frames.mkdir()
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            alice = open_board(browser, alice_token)
            bob = open_board(browser, bob_token)
            rec = Recorder(alice, bob, frames)
            rec.snap(repeat=8)
            # 1. Alice drags "Design review" to the empty right side; Bob
            #    sees her cursor move live, then the note lands for him.
            drag(rec, alice, to_screen(alice, 220, 180), to_screen(alice, 820, 440))
            # 2. Bob double-clicks the free spot to add a note: it appears
            #    for Alice too.
            bob.mouse.dblclick(*to_screen(bob, 130, 110))
            bob.wait_for_timeout(500)
            rec.snap(repeat=6)
            # 3. Bob drags "Write tests" across; Alice sees it move.
            drag(rec, bob, to_screen(bob, 540, 180), to_screen(bob, 840, 180))
            browser.close()
        OUT.parent.mkdir(exist_ok=True)
        palette = tmp / "palette.png"
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-framerate", "8",
            "-i", str(frames / "f%04d.png"),
            "-vf", "scale=1200:-1:flags=lanczos,palettegen=max_colors=128", str(palette),
        ], check=True)
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-framerate", "8",
            "-i", str(frames / "f%04d.png"), "-i", str(palette),
            "-lavfi", "scale=1200:-1:flags=lanczos[x];[x][1:v]paletteuse=dither=bayer",
            "-loop", "0", str(OUT),
        ], check=True)
        print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KB, {rec.n} frames)")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
