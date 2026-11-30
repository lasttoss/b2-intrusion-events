"""Record the 90-second demo from the running console.

Not a slideshow: the script drives the real UI with a real browser (Playwright records the context), so the
recording shows the product's actual behaviour -- an event arriving, the evidence pack opening, the filters and
the clip playing. Run it with the stack up:

    python3 scripts/demo-video.py            # writes docs/demo/console-demo.webm

Playwright needs its chromium: `python3 -m playwright install chromium`.
"""
from __future__ import annotations

import pathlib
import sys
import time

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8090"
OUT = pathlib.Path("docs/demo")
OUT.mkdir(parents=True, exist_ok=True)


def main() -> int:
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            record_video_dir=str(OUT),
            record_video_size={"width": 1280, "height": 800},
        )
        page = ctx.new_page()
        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_selector(".tile", timeout=30_000)
        time.sleep(10)                                 # tiles fill with annotated live frames
        page.screenshot(path=str(OUT / "shot-console.png"))

        # 1) the event table: rows arrive while we watch
        page.evaluate("document.querySelector('#events')?.scrollIntoView({block:'center'})")
        time.sleep(10)

        # 2) one event, opened: annotated snapshot, clip, JSON, reasons
        row = page.locator("#events tr[data-ev-id]").first
        row.wait_for(timeout=60_000)
        row.click()
        page.wait_for_selector("#ev-modal.on", timeout=15_000)
        time.sleep(3)
        clip = page.locator("#ev-clip")
        if clip.count():
            # play first, screenshot after: a paused <video> renders as a black box at 0:00 and the shot then
            # reads like a broken evidence pack instead of a clip that is running
            clip.evaluate("v => { v.muted = true; v.play().catch(() => {}); }")
            page.wait_for_function(
                "() => { const v = document.querySelector('#ev-clip');"
                " return v && v.readyState >= 2 && v.currentTime > 0.4; }", timeout=15_000)
        time.sleep(1)
        page.screenshot(path=str(OUT / "shot-evidence.png"))
        time.sleep(9)
        page.click("#ev-close")
        time.sleep(2)

        # 3) filters narrow the table by class
        if page.locator("#f-ev-class option[value='person']").count():
            page.select_option("#f-ev-class", "person")
        time.sleep(8)
        if page.locator("#btn-ev-reset").count():
            page.click("#btn-ev-reset")
        time.sleep(3)

        # 4) alerts and the activity ledger: what an operator reads when something is wrong
        page.evaluate("document.querySelector('#alerts')?.scrollIntoView({block:'center'})")
        time.sleep(8)
        page.evaluate("document.querySelector('#activity')?.scrollIntoView({block:'center'})")
        time.sleep(10)

        # 5) the same data over the API, for whoever graphs it
        page.goto(f"{BASE}/api/events?limit=3", wait_until="domcontentloaded")
        time.sleep(8)
        page.goto(f"{BASE}/api/alerts", wait_until="domcontentloaded")
        time.sleep(6)
        page.goto(BASE, wait_until="domcontentloaded")
        time.sleep(4)

        video = page.video.path()
        ctx.close()                                    # flushes the video
        browser.close()
        pathlib.Path(video).replace(OUT / "console-demo.webm")
        print(f"recorded {OUT / 'console-demo.webm'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
