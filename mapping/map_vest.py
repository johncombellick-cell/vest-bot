"""Read-only mapper for the Vest trading UI.

Attaches to the bot's Edge window over CDP (127.0.0.1:9222) and saves page
snapshots into this folder. It never clicks order/account controls and never
types into inputs.

Usage:
  python map_vest.py capture [prefix]          # snapshot the current trade page
  python map_vest.py goto <url> [prefix]       # navigate (same site only) then snapshot
  python map_vest.py network [seconds]         # record websocket + JSON endpoints
"""
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parent
CDP = "http://127.0.0.1:9222"
ALLOWED_HOST = "next.vestmarkets.com"

INTERACTIVE_JS = r"""
() => {
  const sel = 'button, input, select, textarea, a, [role=button], [role=tab], [role=menuitem],' +
              '[role=option], [role=combobox], [role=switch], [role=slider], [role=checkbox], [role=radio]';
  const out = [];
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (r.width === 0 || r.height === 0 || cs.visibility === 'hidden' || cs.display === 'none') continue;
    const attrs = {};
    for (const a of el.attributes) {
      if (a.name.startsWith('data-') || a.name.startsWith('aria-')) attrs[a.name] = a.value.slice(0, 200);
    }
    let name = el.getAttribute('aria-label') || '';
    if (!name && el.getAttribute('aria-labelledby')) {
      name = el.getAttribute('aria-labelledby').split(/\s+/)
        .map(id => (document.getElementById(id) || {}).innerText || '').join(' ');
    }
    if (!name && el.id) {
      const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lab) name = lab.innerText;
    }
    out.push({
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role'),
      name: (name || '').trim().slice(0, 200),
      text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 200),
      id: el.id || null,
      class: (typeof el.className === 'string' ? el.className : '').slice(0, 300),
      attrs,
      nameAttr: el.getAttribute('name'),
      placeholder: el.getAttribute('placeholder'),
      type: el.getAttribute('type'),
      value: ('value' in el && el.tagName !== 'BUTTON') ? String(el.value).slice(0, 100) : null,
      href: el.getAttribute('href'),
      disabled: !!el.disabled,
      box: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)},
    });
  }
  return out;
}
"""

SECRET_KEYS = re.compile(r"(token|auth|cookie|session|secret|signature|sig|key|password|jwt|bearer|apikey)", re.I)


def redact(obj):
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if SECRET_KEYS.search(k) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj[:5]]
    if isinstance(obj, str):
        s = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", "[REDACTED_JWT]", obj)
        s = re.sub(r"0x[0-9a-fA-F]{40,}", lambda m: "0x…" + m.group(0)[-4:], s)
        return s[:300]
    return obj


def redact_url(url):
    u = urlparse(url)
    q = "&".join(
        (p.split("=")[0] + "=[REDACTED]") if SECRET_KEYS.search(p.split("=")[0]) else p
        for p in u.query.split("&") if p
    )
    return u._replace(query=q).geturl()


def get_page(browser):
    for ctx in browser.contexts:
        for pg in ctx.pages:
            if ALLOWED_HOST in pg.url:
                return pg
    raise SystemExit("No Vest page found in the attached Edge window")


def capture(page, prefix=""):
    page.wait_for_timeout(1500)
    (OUT / f"{prefix}page.html").write_text(page.content(), encoding="utf-8")
    (OUT / f"{prefix}page.txt").write_text(page.inner_text("body"), encoding="utf-8")
    els = page.evaluate(INTERACTIVE_JS)
    (OUT / f"{prefix}elements.json").write_text(json.dumps(els, indent=1), encoding="utf-8")
    page.screenshot(path=str(OUT / f"{prefix}page.png"), full_page=True)
    print(f"[{prefix or 'main'}] {page.url} | {page.title()!r} | {len(els)} interactive elements")


def network(page, seconds=15):
    seen_ws, seen_http = {}, {}

    def on_ws(ws):
        entry = seen_ws.setdefault(redact_url(ws.url), {"url": redact_url(ws.url), "sent": [], "received": []})

        def keep(kind, payload):
            if len(entry[kind]) >= 3:
                return
            try:
                entry[kind].append(redact(json.loads(payload)))
            except Exception:
                entry[kind].append(redact(str(payload)[:300]))

        ws.on("framereceived", lambda p: keep("received", p))
        ws.on("framesent", lambda p: keep("sent", p))

    def on_resp(resp):
        ct = resp.headers.get("content-type", "")
        if "json" not in ct:
            return
        key = redact_url(resp.url.split("?")[0])
        if key in seen_http:
            seen_http[key]["count"] += 1
            return
        sample = None
        try:
            sample = redact(resp.json())
        except Exception:
            pass
        seen_http[key] = {"url": redact_url(resp.url), "method": resp.request.method,
                          "status": resp.status, "count": 1, "sample": sample}

    page.on("websocket", on_ws)
    page.context.on("response", on_resp)
    # Websockets opened before we attached are not visible to page.on("websocket");
    # a same-URL reload re-opens them without touching any control.
    page.reload(wait_until="domcontentloaded")
    end = time.time() + seconds
    while time.time() < end:
        page.wait_for_timeout(500)
    data = {"page": page.url, "websockets": list(seen_ws.values()), "json_endpoints": list(seen_http.values())}
    (OUT / "network.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(f"{len(seen_ws)} websockets, {len(seen_http)} JSON endpoints -> network.json")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "capture"
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP)
        page = get_page(browser)
        if cmd == "capture":
            capture(page, sys.argv[2] if len(sys.argv) > 2 else "")
        elif cmd == "goto":
            url = sys.argv[2]
            if urlparse(url).hostname != ALLOWED_HOST:
                raise SystemExit(f"Refusing to leave {ALLOWED_HOST}")
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(3000)
            capture(page, sys.argv[3] if len(sys.argv) > 3 else "")
        elif cmd == "accounts":
            # Open the account switcher, snapshot it, close with Escape. Selects nothing.
            page.click('[data-testid="account-selector-trigger"]')
            page.wait_for_timeout(1000)
            menu = page.locator('[role="menu"]').first
            (OUT / "acct_menu.html").write_text(menu.inner_html(), encoding="utf-8")
            (OUT / "acct_menu.txt").write_text(menu.inner_text(), encoding="utf-8")
            capture(page, "acct_")
            page.keyboard.press("Escape")
        elif cmd == "panels":
            # Switch read-only account tabs and save each panel's text.
            for tab in ["active-positions", "open-orders", "trade-history", "order-history",
                        "positions-history", "funding-history"]:
                page.click(f'[data-testid="account-tab-{tab}"]')
                page.wait_for_timeout(1200)
                panel = page.locator('[role="tabpanel"][data-state="active"]', has=page.locator("table, div")).last
                ctl = page.get_attribute(f'[data-testid="account-tab-{tab}"]', "aria-controls")
                if ctl:
                    panel = page.locator(f'[id="{ctl}"]')
                (OUT / f"panel_{tab}.txt").write_text(panel.inner_text(), encoding="utf-8")
                (OUT / f"panel_{tab}.html").write_text(panel.inner_html(), encoding="utf-8")
            page.click('[data-testid="account-tab-active-positions"]')
            capture(page, "panel_")
        elif cmd == "network":
            network(page, int(sys.argv[2]) if len(sys.argv) > 2 else 15)
        else:
            raise SystemExit(__doc__)
        # No browser.close(): exiting only disconnects, Edge stays open.


if __name__ == "__main__":
    main()
