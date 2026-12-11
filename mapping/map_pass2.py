"""Second mapping pass for Vest. No orders: never clicks submit/close/cancel/claim/
leverage/risk/edit buttons, never presses Enter. Uses locator.fill() for the size box.

Allowed interactions: select an account (item body), tick/untick #tpsl, fill/clear
size-input, click size-unit-toggle (and restore it).
"""
import json
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

from map_vest import INTERACTIVE_JS, capture, redact, get_page, CDP

OUT = Path(__file__).resolve().parent
API = "api-gateway.hz.vestmarkets.com"
report = {"requests": [], "watch": {}}


def text(page, sel):
    loc = page.locator(sel)
    return loc.first.inner_text().strip() if loc.count() else None


def on_request(req):
    if API in req.url and (req.method != "GET" or "user-state" in req.url):
        path = req.url.split(API, 1)[1].split("?")[0]
        report["requests"].append({"method": req.method, "path": path})


def on_response(resp):
    if API not in resp.url:
        return
    path = resp.url.split(API, 1)[1].split("?")[0]
    if path in ("/v3/positions/opened", "/v3/positions/opened-orders", "/v3/user-state"):
        try:
            body = resp.json()
        except Exception:
            return
        if path == "/v3/user-state":
            body = {"lastUsedAccountId": (body.get("preferences") or {}).get("lastUsedAccountId")}
        elif path == "/v3/positions/opened":
            body = [{k: p.get(k) for k in ("accountId", "symbol", "side", "quantity", "openPrice", "leverage")}
                    for p in (body.get("positions") or [])]
        report["watch"].setdefault(path, []).append(body)


def safe_point(page, item):
    """A point inside the menu item that is not on any nested button."""
    box = item.bounding_box()
    btns = [b.bounding_box() for b in item.locator("button").all()]
    btns = [b for b in btns if b]
    for fx in (0.08, 0.5, 0.3, 0.7):
        for fy in (0.5, 0.25, 0.75):
            x, y = box["width"] * fx, box["height"] * fy
            ax, ay = box["x"] + x, box["y"] + y
            if not any(b["x"] - 3 <= ax <= b["x"] + b["width"] + 3 and b["y"] - 3 <= ay <= b["y"] + b["height"] + 3
                       for b in btns):
                return {"x": x, "y": y}
    raise RuntimeError("no safe click point on account item")


def select_account(page, n):
    page.click('[data-testid="account-selector-trigger"]')
    page.wait_for_timeout(800)
    item = page.locator('[data-testid="account-item-funded"]').filter(
        has_text=re.compile(rf"Account {n}(?!\d)"))
    assert item.count() == 1, f"expected one item for Account {n}, got {item.count()}"
    item.click(position=safe_point(page, item))
    page.wait_for_timeout(2500)
    trig = text(page, '[data-testid="account-selector-trigger"]')
    report.setdefault("switches", []).append({"to": n, "trigger_text": trig})
    if f"Account {n}" not in (trig or ""):
        page.keyboard.press("Escape")
        raise RuntimeError(f"switch to Account {n} not confirmed: {trig!r}")


def positions_row(page):
    page.click('[data-testid="account-tab-active-positions"]')
    page.wait_for_timeout(1500)
    ctl = page.get_attribute('[data-testid="account-tab-active-positions"]', "aria-controls")
    panel = page.locator(f'[id="{ctl}"]')
    (OUT / "pos74_panel.html").write_text(panel.inner_html(), encoding="utf-8")
    (OUT / "pos74_panel.txt").write_text(panel.inner_text(), encoding="utf-8")
    info = panel.evaluate(r"""(panel) => {
      const heads = [...panel.querySelectorAll('thead th, [role=columnheader]')].map(h => h.innerText.trim());
      const rows = [...panel.querySelectorAll('tbody tr, [role=row]')].filter(r => /NQ|NDX/.test(r.innerText));
      return rows.map(r => {
        const cells = [...r.querySelectorAll('td, [role=cell]')].map(c => c.innerText.trim());
        const ctrls = [...r.querySelectorAll('button, a, [role=button], svg[aria-label]')].map(b => {
          const a = {}; for (const x of b.attributes) if (/^(data-|aria-|title|type|href)/.test(x.name)) a[x.name] = x.value.slice(0,120);
          return {tag: b.tagName.toLowerCase(), text: (b.innerText||'').trim().slice(0,60), attrs: a};
        });
        return {headers: heads, cells, controls: ctrls, rowAttrs: Object.fromEntries([...r.attributes].map(x=>[x.name,x.value.slice(0,120)])),
                html: r.outerHTML};
      });
    }""")
    (OUT / "pos74_rows.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    report["pos74_rows"] = [{k: v for k, v in r.items() if k != "html"} for r in info]
    capture(page, "pos74_")


def find_claim(page, tag):
    hits = page.evaluate(r"""() => [...document.querySelectorAll('button, a, [role=button], [role=menuitem]')]
      .filter(e => /claim|payout|withdraw/i.test((e.innerText||'') + ' ' + (e.getAttribute('aria-label')||'')))
      .map(e => ({tag: e.tagName.toLowerCase(), text: e.innerText.trim().slice(0,80),
                  testid: e.getAttribute('data-testid'), aria: e.getAttribute('aria-label'), href: e.getAttribute('href'),
                  disabled: !!e.disabled}))""")
    body = page.inner_text("body")
    lines = [l.strip() for l in body.splitlines() if re.search(r"claim|payout|withdraw", l, re.I)]
    report.setdefault("claim", {})[tag] = {"controls": hits, "text_lines": lines[:20]}


def order_form(page):
    # No <form> element: use the nearest ancestor of the size box that also holds Buy/Long.
    return page.locator('[data-testid="size-input"]').locator(
        'xpath=ancestor::*[.//*[@data-testid="submit-long"]][1]')


def form_snapshot(page):
    form = order_form(page)
    t = form.inner_text()
    def grab(label):
        m = re.search(label + r"\s*\n+\s*([^\n]+)", t)
        return m.group(1).strip() if m else None
    fp = re.search(r"Fail Price\s*\n+\s*(Long[^\n]*)\s*\n+\s*(Short[^\n]*)", t)
    warn = [l for l in t.splitlines() if re.search(r"liquidat|warning|exceed|insufficient|max|leverage", l, re.I)]
    return {"order_value": grab("Order Value"), "fee": grab("Fee"), "est_slippage": grab("Est. Slippage"),
            "fail_price": [fp.group(1), fp.group(2)] if fp else None, "warning_lines": warn,
            "size_value": page.input_value('[data-testid="size-input"]'), "raw": t}


def size_tests(page):
    sel = page.locator('[data-testid="size-unit-select"]')
    if sel.count():
        # NQ form uses a Radix select instead of a toggle: open, read options, Escape (no change).
        report["size_unit_control"] = "size-unit-select (combobox)"
        report["size_unit_current"] = sel.inner_text().strip()
        sel.click()
        page.wait_for_timeout(700)
        report["size_unit_options"] = page.evaluate(r"""() => [...document.querySelectorAll('[role=option]')].map(o => ({
            text: o.innerText.trim(), testid: o.getAttribute('data-testid'), value: o.getAttribute('data-value'),
            selected: o.getAttribute('aria-selected')}))""")
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
        report["size_unit_final"] = sel.inner_text().strip()
        return size_fill(page)
    toggle = page.locator('[data-testid="size-unit-toggle"]')
    seq = [toggle.inner_text().strip()]
    for _ in range(4):
        toggle.click()
        page.wait_for_timeout(400)
        seq.append(toggle.inner_text().strip())
        if seq[-1] == seq[0]:
            break
    guard = 0
    while toggle.inner_text().strip() != "USD" and guard < 4:
        toggle.click(); page.wait_for_timeout(400); guard += 1
    report["size_unit_cycle"] = seq
    report["size_unit_final"] = toggle.inner_text().strip()
    return size_fill(page)


def size_fill(page):
    size = page.locator('[data-testid="size-input"]')
    report["form_before"] = form_snapshot(page)
    size.fill("1000")
    page.wait_for_timeout(1200)
    report["form_with_1000"] = form_snapshot(page)
    page.screenshot(path=str(OUT / "size1000_page.png"))
    size.fill("")
    page.wait_for_timeout(1000)
    report["form_after_clear"] = form_snapshot(page)


def tpsl(page):
    box = page.locator('#tpsl')
    before = set(json.dumps(e, sort_keys=True) for e in page.evaluate(INTERACTIVE_JS))
    box.click()
    page.wait_for_timeout(1000)
    after = page.evaluate(INTERACTIVE_JS)
    new = [e for e in after if json.dumps(e, sort_keys=True) not in before
           and (e["tag"] in ("input", "select", "button", "textarea") or e.get("role") == "combobox")]
    (OUT / "tpsl_new_elements.json").write_text(json.dumps(new, indent=1), encoding="utf-8")
    form_txt = order_form(page).inner_text()
    (OUT / "tpsl_form.txt").write_text(form_txt, encoding="utf-8")
    (OUT / "tpsl_form.html").write_text(order_form(page).inner_html(), encoding="utf-8")
    capture(page, "tpsl_")
    report["tpsl_state_on"] = page.get_attribute('#tpsl', "data-state")
    report["tpsl_new"] = [{k: e[k] for k in ("tag", "role", "name", "text", "id", "placeholder", "type", "value", "nameAttr")}
                          | {"attrs": {k: v for k, v in e["attrs"].items() if k.startswith(("data-testid", "aria-label", "data-state"))}}
                          for e in new]
    box.click()
    page.wait_for_timeout(600)
    report["tpsl_state_final"] = page.get_attribute('#tpsl', "data-state")


def main():
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(CDP)
        page = get_page(b)
        page.context.on("request", on_request)
        page.context.on("response", on_response)
        page.goto("https://next.vestmarkets.com/trade/NQ-PERP", wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        report["start_trigger"] = text(page, '[data-testid="account-selector-trigger"]')
        switched = False
        try:
            select_account(page, 74)
            switched = True
            positions_row(page)
            find_claim(page, "trade_page_acct74")
            # TP/SL and size tests on the NQ form (account 74)
            size_tests(page)
            tpsl(page)
            page.goto("https://next.vestmarkets.com/accounts", wait_until="domcontentloaded")
            page.wait_for_timeout(3500)
            find_claim(page, "accounts_page")
            capture(page, "accounts74_")
            page.goto("https://next.vestmarkets.com/trade/NQ-PERP", wait_until="domcontentloaded")
            page.wait_for_timeout(3500)
        finally:
            try:
                if page.input_value('[data-testid="size-input"]'):
                    page.locator('[data-testid="size-input"]').fill("")
                if page.get_attribute('#tpsl', "data-state") == "checked":
                    page.locator('#tpsl').click()
            except Exception as e:
                report["cleanup_error"] = str(e)
            if switched:
                select_account(page, 76)
            # final reload to pull fresh positions/orders for the "nothing changed" check
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(5000)
            report["end_trigger"] = text(page, '[data-testid="account-selector-trigger"]')
            (OUT / "pass2_report.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
            print("saved pass2_report.json")


if __name__ == "__main__":
    main()
