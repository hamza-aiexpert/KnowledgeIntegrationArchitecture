"""Record a silent, captioned walkthrough of the Open Context UI.

Drives the real UI in Chrome with Playwright (headless), draws a step caption,
a highlight ring and a click cursor *inside the page* (so they are part of the
recording, no post-production timing), then converts the WebM to H.264 MP4
with ffmpeg.

Requires the UI on http://127.0.0.1:7860 and the API on :8000 with the sample
data ingested. Playwright is not a project dependency; install it once with:

    uv pip install playwright

Usage:

    uv run python scripts/record_walkthrough.py
    uv run python scripts/record_walkthrough.py --out docs/assets/walkthrough.mp4
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright
from playwright.sync_api import TimeoutError as PWTimeout

URL = "http://127.0.0.1:7860"
WIDTH, HEIGHT = 1280, 800
STEPS = 7

BOOT_JS = """
(() => {
  const boot = () => {
    if (!document.body) { requestAnimationFrame(boot); return; }
    const d = document.createElement('div');
    d.id = 'oc-boot';
    d.style.cssText = 'position:fixed;inset:0;background:#0c0e12;z-index:2147483600;' +
      'color:#f2f4f8;display:flex;align-items:center;justify-content:center;' +
      'font:600 18px "Segoe UI",system-ui;letter-spacing:.28em;';
    d.textContent = 'OPEN CONTEXT';
    document.body.appendChild(d);
  };
  boot();
})();
"""

STYLE = """
html { scroll-behavior: smooth; }
body { padding-bottom: 108px !important; }
#oc-caption {
  position: fixed; left: 16px; right: 16px; bottom: 16px; z-index: 2147483000;
  display: flex; gap: 16px; align-items: flex-start;
  background: rgba(15, 18, 24, .95); color: #f4f6fa;
  border-left: 5px solid #ff7a1a; border-radius: 12px;
  padding: 12px 20px 13px; box-shadow: 0 12px 34px rgba(0,0,0,.30);
  font-family: "Segoe UI", system-ui, sans-serif; pointer-events: none;
  opacity: 0; transform: translateY(10px); transition: opacity .35s, transform .35s;
}
#oc-caption.show { opacity: 1; transform: none; }
#oc-step {
  font: 700 11.5px/1.9 "Segoe UI", system-ui; letter-spacing: .09em;
  color: #ff9a4d; white-space: nowrap; padding-top: 2px;
}
#oc-title { font-size: 16px; font-weight: 650; margin: 0 0 3px; }
#oc-detail { font-size: 13.8px; line-height: 1.38; color: #c8ced9; }
.oc-hl {
  outline: 3px solid #ff7a1a !important; outline-offset: 3px;
  border-radius: 8px; box-shadow: 0 0 0 7px rgba(255,122,26,.16) !important;
  transition: outline-color .25s, box-shadow .25s;
}
#oc-cursor {
  position: fixed; left: 0; top: 0; z-index: 2147483600; pointer-events: none;
  transform: translate(-200px, -200px); transition: transform .38s cubic-bezier(.2,.7,.3,1);
  opacity: 0;
}
#oc-cursor .dot {
  width: 19px; height: 19px; margin: -9.5px 0 0 -9.5px; border-radius: 50%;
  background: rgba(20,22,28,.55); border: 2.5px solid #fff;
  box-shadow: 0 2px 10px rgba(0,0,0,.45), 0 0 0 1.5px rgba(0,0,0,.25);
}
.oc-ripple {
  position: fixed; width: 26px; height: 26px; margin: -13px 0 0 -13px; z-index: 2147483550;
  border: 2.5px solid #ff7a1a; border-radius: 50%; pointer-events: none;
  animation: oc-rip .55s ease-out forwards;
}
@keyframes oc-rip {
  from { transform: scale(.35); opacity: .95; }
  to { transform: scale(1.7); opacity: 0; }
}
#oc-veil {
  position: fixed; inset: 0; z-index: 2147483650; background: #0b0d11;
  opacity: 0; transition: opacity .35s; pointer-events: none;
}
#oc-card {
  position: fixed; inset: 0; z-index: 2147483700; display: flex; flex-direction: column;
  justify-content: center; padding: 0 9%; color: #f5f7fb;
  background: radial-gradient(1100px 620px at 28% 18%, #1c2634 0%, #0b0d11 68%);
  font-family: "Segoe UI", system-ui, sans-serif; opacity: 0;
}
#oc-card.show { opacity: 1; }
#oc-kicker {
  font: 700 12px/1 "Segoe UI", system-ui; letter-spacing: .18em; color: #ff9a4d;
  margin-bottom: 16px;
}
#oc-h1 { font-size: 40px; font-weight: 650; letter-spacing: -.4px; margin: 0 0 12px; }
#oc-sub { font-size: 17px; color: #b9c1cd; margin: 0 0 26px; max-width: 900px; }
.oc-bullets { display: grid; gap: 10px; margin: 0; padding: 0; list-style: none; }
.oc-bullets li { font-size: 15px; color: #d3d9e2; display: flex; gap: 10px; align-items: baseline; }
.oc-bullets li::before { content: "\\25B8"; color: #ff7a1a; font-weight: 700; }
#oc-code {
  font: 14px/1.65 Consolas, "Cascadia Mono", monospace; color: #e7ebf2;
  background: #14181f; border: 1px solid #242b36; border-radius: 10px;
  padding: 16px 18px; margin: 0 0 16px; white-space: pre; max-width: 1000px;
}
#oc-foot { font-size: 13px; color: #8f98a6; margin-top: 14px; }
"""


def install(page: Page) -> None:
    page.add_style_tag(content=STYLE)
    page.evaluate(
        """
        () => {
          const boot = document.getElementById('oc-boot');
          if (boot) boot.remove();
          if (!document.getElementById('oc-cursor')) {
            const c = document.createElement('div');
            c.id = 'oc-cursor';
            c.innerHTML = '<div class="dot"></div>';
            document.body.appendChild(c);
          }
          if (!document.getElementById('oc-caption')) {
            const cap = document.createElement('div');
            cap.id = 'oc-caption';
            cap.innerHTML = '<div id="oc-step"></div><div><div id="oc-title"></div>' +
              '<div id="oc-detail"></div></div>';
            document.body.appendChild(cap);
          }
          window.__ocCaption = (n, total, title, detail) => {
            const cap = document.getElementById('oc-caption');
            document.getElementById('oc-step').textContent =
              'STEP ' + n + ' / ' + total;
            document.getElementById('oc-title').textContent = title;
            document.getElementById('oc-detail').textContent = detail;
            cap.classList.add('show');
          };
          window.__ocHideCaption = () => {
            document.getElementById('oc-caption').classList.remove('show');
          };
          window.__ocMove = (x, y) => {
            const c = document.getElementById('oc-cursor');
            c.style.opacity = '1';
            c.style.transform = 'translate(' + x + 'px,' + y + 'px)';
          };
          window.__ocRipple = (x, y) => {
            const r = document.createElement('div');
            r.className = 'oc-ripple';
            r.style.left = x + 'px';
            r.style.top = y + 'px';
            document.body.appendChild(r);
            r.addEventListener('animationend', () => r.remove());
          };
          window.__ocHighlight = (el) => {
            if (window.__ocHl) window.__ocHl.classList.remove('oc-hl');
            window.__ocHl = el;
            el.classList.add('oc-hl');
          };
          window.__ocVeil = (on) => {
            let v = document.getElementById('oc-veil');
            if (!v) {
              v = document.createElement('div');
              v.id = 'oc-veil';
              document.body.appendChild(v);
            }
            v.style.opacity = on ? '1' : '0';
          };
          window.__ocCard = (html) => {
            let card = document.getElementById('oc-card');
            if (!card) {
              card = document.createElement('div');
              card.id = 'oc-card';
              document.body.appendChild(card);
            }
            card.innerHTML = html;
            void card.offsetWidth;
            card.classList.add('show');
          };
          window.__ocCardHide = () => {
            const card = document.getElementById('oc-card');
            if (card) { card.classList.remove('show'); card.style.pointerEvents = 'none'; }
          };
        }
        """
    )


def cursor_to(page: Page, locator, scroll: bool = True) -> tuple[float, float]:
    if scroll:
        smooth_scroll(page, locator, "nearest")
        page.wait_for_timeout(250)
    else:
        page.wait_for_timeout(280)
    box = locator.bounding_box()
    if box is None:
        raise RuntimeError("no bounding box")
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    page.evaluate("([x, y]) => window.__ocMove(x, y)", [x, y])
    page.wait_for_timeout(420)
    return x, y


def click(page: Page, locator, pause: int = 500, scroll: bool = True) -> None:
    x, y = cursor_to(page, locator, scroll)
    page.evaluate("([x, y]) => window.__ocRipple(x, y)", [x, y])
    page.mouse.move(x, y, steps=6)
    page.mouse.down()
    page.wait_for_timeout(70)
    page.mouse.up()
    page.wait_for_timeout(pause)


def highlight(page: Page, locator) -> None:
    locator.evaluate("(el) => window.__ocHighlight(el)")


def clear_highlight(page: Page) -> None:
    page.evaluate(
        "() => { if (window.__ocHl) { window.__ocHl.classList.remove('oc-hl');"
        " window.__ocHl = null; } }"
    )


def smooth_scroll(page: Page, locator, block: str = "center") -> None:
    locator.evaluate(
        "(el, b) => el.scrollIntoView({behavior: 'smooth', block: b})",
        block,
    )
    page.wait_for_timeout(650)


def caption(page: Page, n: int, title: str, detail: str) -> None:
    clear_highlight(page)
    page.evaluate(
        "([n, total, t, d]) => window.__ocCaption(n, total, t, d)", [n, STEPS, title, detail]
    )


def set_detail(page: Page, detail: str) -> None:
    page.evaluate("(d) => { document.getElementById('oc-detail').textContent = d; }", detail)


def intro(page: Page) -> None:
    page.evaluate("() => window.__ocVeil(true)")
    page.wait_for_timeout(380)
    page.evaluate(
        """
        () => window.__ocCard(`
          <div id="oc-kicker">OPEN CONTEXT &middot; DEMO WALKTHROUGH</div>
          <div id="oc-h1">Permission-aware knowledge, with sources.</div>
          <div id="oc-sub">A two-minute tour of how to check it: identity, retrieval,
          permissions, freshness, citations, the knowledge graph and the audit trail.</div>
          <ul class="oc-bullets">
            <li>Same question, two identities &mdash; different results.</li>
            <li>Every answer cites the passages it may read.</li>
            <li>Every request is recorded with what was withheld.</li>
          </ul>
        `)
        """
    )
    page.wait_for_timeout(150)
    page.evaluate("() => window.__ocVeil(false)")
    page.wait_for_timeout(4700)
    page.evaluate("() => window.__ocVeil(true)")
    page.wait_for_timeout(400)
    page.evaluate("() => window.__ocCardHide()")
    page.wait_for_timeout(100)
    page.evaluate("() => window.__ocVeil(false)")
    page.wait_for_timeout(450)


def outro(page: Page) -> None:
    page.evaluate("() => window.__ocVeil(true)")
    page.wait_for_timeout(400)
    page.evaluate(
        """
        () => window.__ocCard(`
          <div id="oc-kicker">CHECK IT YOURSELF</div>
          <div id="oc-h1">Reproduce the whole run</div>
          <div id="oc-sub">The UI is a thin client over the API; the same checks are
          available from the CLI, the API, MCP and the golden evaluation.</div>
          <div id="oc-code">uv run python scripts/generate_test_pdfs.py
uv run --env-file .env oc ingest
uv run --env-file .env oc eval --golden eval/golden_new_data.yaml
uv run python scripts/api_smoke_test.py
uv run python scripts/mcp_smoke_test.py
uv run --env-file .env pytest -q</div>
          <div id="oc-foot">Docs: README.md &middot; docs/guides/sample_data.md
          &middot; docs/reports/eval_results.md</div>
        `)
        """
    )
    page.wait_for_timeout(150)
    page.evaluate("() => window.__ocVeil(false)")
    page.wait_for_timeout(400)


def run(url: str) -> float:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context(
            viewport={"width": WIDTH, "height": HEIGHT},
            record_video_dir=RAW_DIR,
            record_video_size={"width": WIDTH, "height": HEIGHT},
        )
        context.add_init_script(BOOT_JS)
        page = context.new_page()
        started = time.monotonic()
        page.goto(url, wait_until="load")
        page.get_by_text("Permission-aware company knowledge").wait_for(
            state="visible", timeout=90000
        )
        page.wait_for_function(
            "() => (document.querySelector('input[aria-label=\"Demo identity\"]')||{}).value"
        )
        page.wait_for_timeout(800)
        install(page)
        intro(page)

        combo = page.get_by_label("Demo identity")
        query = page.get_by_label("Ask or search")

        # 1 - identity
        caption(
            page,
            1,
            "Pick a demo identity",
            "Every request carries this identity to the API. Here: Carol Diaz, the CFO.",
        )
        click(page, combo)
        page.wait_for_timeout(1300)
        click(
            page,
            page.get_by_role(
                "option", name="Carol Diaz (CFO): groups finance, executives, all-staff"
            ),
            700,
            scroll=False,
        )
        page.wait_for_timeout(1000)
        highlight(page, combo)
        page.wait_for_timeout(1400)

        # 2 - search as Carol
        caption(
            page,
            2,
            "Search as Carol",
            "Only passages Carol may read are retrieved. Ask a finance question.",
        )
        page.wait_for_timeout(600)
        click(page, query)
        page.keyboard.type("What discount can account executives approve?", delay=32)
        click(page, page.get_by_role("button", name="Search", exact=True))
        page.get_by_text("result(s) for user").first.wait_for(timeout=60000)
        page.wait_for_timeout(1200)
        first = page.locator(".oc-hit").first
        smooth_scroll(page, first, "center")
        highlight(page, first)
        badge = first.locator(".oc-stale").first
        highlight(page, badge)
        set_detail(
            page,
            "Result 1 is the 2027 pricing policy - flagged STALE at 400 days old, "
            "with its page citation.",
        )
        page.wait_for_timeout(2400)

        # 3 - cited answer
        caption(
            page,
            3,
            "Ask for a cited answer",
            "The model may only use the passages on screen; every claim carries a citation.",
        )
        page.wait_for_timeout(500)
        click(page, page.get_by_role("button", name="Answer with LLM"))
        try:
            page.get_by_text("Answer for user").wait_for(timeout=150000)
            page.wait_for_timeout(1000)
            answer = page.locator(".oc-answer")
            smooth_scroll(page, answer, "center")
            highlight(page, answer)
            set_detail(
                page,
                "The stale source is flagged inside the answer; citations point at the page "
                "the claim came from.",
            )
        except PWTimeout:
            print("WARNING: the answer panel did not appear")
        page.wait_for_timeout(2800)

        # 4 - switch to Dave
        caption(
            page,
            4,
            "Switch identity to Dave - same question",
            "The query stays; permissions change. This user is an external contractor.",
        )
        click(page, combo)
        page.wait_for_timeout(900)
        click(
            page,
            page.get_by_role("option", name="Dave Kim (External Contractor): groups contractors"),
            600,
            scroll=False,
        )
        page.get_by_text("5 results hidden by access rules").wait_for(timeout=60000)
        page.wait_for_timeout(1400)
        hidden = page.get_by_text("5 results hidden by access rules")
        smooth_scroll(page, hidden, "center")
        highlight(page, hidden)
        set_detail(
            page,
            "5 results hidden by access rules - Carol's pricing document is gone; "
            "only Dave's contractor guide is returned.",
        )
        page.wait_for_timeout(2800)

        # 5 - sources
        clear_highlight(page)
        caption(
            page,
            5,
            "Sources - what this identity can see",
            "Document and staleness counts are computed from the store, per identity.",
        )
        click(page, page.get_by_role("tab", name="Sources"))
        page.get_by_text("Documents you can see").first.wait_for(timeout=60000)
        page.wait_for_timeout(1000)
        table = page.locator("table:visible").first
        smooth_scroll(page, table, "center")
        highlight(page, table)
        page.wait_for_timeout(2600)

        # 6 - audit
        clear_highlight(page)
        caption(
            page,
            6,
            "Audit - who searched for what",
            "Every call is logged with identity, client, returned and withheld counts.",
        )
        click(page, page.get_by_role("tab", name="Audit"))
        page.get_by_text("most recent entries").first.wait_for(timeout=60000)
        page.wait_for_timeout(1200)
        audit = page.locator("table:visible").first
        smooth_scroll(page, audit, "center")
        highlight(page, audit)
        page.wait_for_timeout(2800)

        # 7 - graph
        clear_highlight(page)
        caption(
            page,
            7,
            "Knowledge graph - permission-aware entities",
            "An entity is visible only if you may read every source it was built from.",
        )
        click(page, page.get_by_role("tab", name="Knowledge graph"))
        page.wait_for_timeout(600)
        gq = page.get_by_label("Find an entity")
        click(page, gq)
        page.keyboard.type("Polder", delay=45)
        click(page, page.get_by_role("button", name="Find", exact=True))
        hidden_ent = page.get_by_text("1 entity hidden by access rules")
        hidden_ent.wait_for(timeout=60000)
        page.wait_for_timeout(600)
        highlight(page, hidden_ent)
        set_detail(
            page,
            "Dave cannot see Polder Foods: one entity is withheld because its sources "
            "are not all readable.",
        )
        page.wait_for_timeout(2200)
        gq = page.get_by_label("Find an entity")
        gq.fill("Kestrel")
        click(page, page.get_by_role("button", name="Find", exact=True))
        page.get_by_text("4 entities for user").wait_for(timeout=60000)
        page.wait_for_timeout(700)
        dd = page.get_by_label("Entity (related entities are added after you open one)")
        click(page, dd)
        page.wait_for_timeout(700)
        click(
            page,
            page.get_by_role("option", name="Kestrel K1 (Product)"),
            600,
            scroll=False,
        )
        page.get_by_text("Product \u00b7 Product:KES-K1").wait_for(timeout=60000)
        page.wait_for_timeout(900)
        entity = page.locator(".oc-entity").first
        smooth_scroll(page, entity, "start")
        page.wait_for_timeout(600)
        highlight(page, entity)
        set_detail(
            page,
            "Kestrel K1 opens with its properties, its sources and the passages that "
            "mention it - all permission-checked.",
        )
        page.wait_for_timeout(3000)

        page.evaluate("() => window.__ocHideCaption()")
        page.wait_for_timeout(500)
        outro_at = time.monotonic() - started
        outro(page)
        page.wait_for_timeout(10000)

        context.close()
        browser.close()
        return outro_at + 11.2


def encode(raw: Path, out: Path, trim: float | None = None) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg not found on PATH")
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(raw),
        "-r",
        "30",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "21",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-metadata",
        "title=Open Context walkthrough",
    ]
    if trim is not None:
        cmd += ["-t", f"{trim:.2f}"]
    cmd.append(str(out))
    subprocess.run(cmd, check=True)


def main() -> int:
    global RAW_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=URL)
    ap.add_argument("--out", default="docs/assets/walkthrough.mp4")
    args = ap.parse_args()

    raw_dir = Path(tempfile.mkdtemp(prefix="oc-walkthrough-"))
    RAW_DIR = str(raw_dir)
    out = Path(args.out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    trim = run(args.url)
    videos = sorted(raw_dir.glob("*.webm"))
    if not videos:
        raise SystemExit("no recording produced")
    raw = videos[0]
    print(f"raw: {raw} ({raw.stat().st_size / 1e6:.1f} MB)")
    encode(raw, out, trim)
    print(f"video: {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


RAW_DIR = ""

if __name__ == "__main__":
    sys.exit(main())
