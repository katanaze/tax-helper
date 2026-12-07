#!/usr/bin/env python3
"""Type the app's figures into etaxnbr.gov.bd, one page at a time.

Opens a Chromium window on the e-return site. You sign in yourself, then open a page
(Salaries, Financial Assets, Rebate, Expenditure or Assets & Liabilities) and press Enter
in this terminal: the script types that page's figures in. It only types and picks from
lists. It never clicks Save, Submit, Pay or anything else, so check each page and save it yourself.

The figures come from the running app (Enter on the website → Send to autofill), so start
the app first. Needs Playwright, which the rest of the app doesn't:

    python3 -m pip install playwright
    python3 -m playwright install chromium
    python3 autofill.py
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.request

SITE = "https://etaxnbr.gov.bd/"


def get_plan(app):
    try:
        with urllib.request.urlopen(app.rstrip("/") + "/api/autofill", timeout=5) as r:
            return json.load(r).get("plan")
    except (urllib.error.URLError, OSError) as e:
        print(f"  Can't reach the app at {app} ({e}). Is it running?")
        return None


def amount(v):
    try:
        return float(re.sub(r"[^0-9.\-]", "", str(v or "")))
    except ValueError:
        return None


def same(current, wanted, kind):
    if kind == "amount":
        return amount(current) is not None and amount(current) == amount(wanted)
    return str(current or "").strip() == str(wanted).strip()


def visible(loc):
    out = []
    for k in range(loc.count()):
        el = loc.nth(k)
        try:
            if el.is_visible():
                out.append(el)
        except Exception:
            pass
    return out


def pick_option(el, wanted):
    """Select the option whose text matches wanted (exactly, then by prefix, then contained)."""
    opts = el.locator("option").all_inner_texts()
    w = wanted.strip().lower()
    for test in (lambda o: o.strip().lower() == w, lambda o: o.strip().lower().startswith(w), lambda o: w in o.strip().lower()):
        hit = next((o for o in opts if test(o)), None)
        if hit is not None:
            el.select_option(label=hit)
            return True
    return False


def fill_field(page, f):
    """Returns (status, note): status is filled, same, missing, readonly or failed."""
    cands = visible(page.locator(f["sel"]))
    n = f.get("nth", 0)
    if len(cands) <= n:
        return "missing", ""
    el = cands[n]
    try:
        if el.is_disabled() or el.get_attribute("readonly") is not None:
            shown = el.input_value() if el.evaluate("e => 'value' in e") else ""
            return ("same", "") if same(shown, f["value"], f["type"]) else ("readonly", shown)
        tag = el.evaluate("e => e.tagName")
        if f["type"] == "select" or tag == "SELECT":
            if tag != "SELECT":
                return "failed", "not a list"
            current = el.evaluate("e => e.options[e.selectedIndex] ? e.options[e.selectedIndex].text : ''")
            if same(current, f["value"], "text"):
                return "same", ""
            return ("filled", "") if pick_option(el, str(f["value"])) else ("failed", f"no option like '{f['value']}'")
        if same(el.input_value(), f["value"], f["type"]):
            return "same", ""
        el.fill(str(f["value"]))
        # the site recalculates its totals on keyup and checks fields on blur
        el.dispatch_event("keyup")
        el.dispatch_event("blur")
        return "filled", ""
    except Exception as e:  # a field that changed under us, a detached element, …
        return "failed", str(e).splitlines()[0][:120]


def fill_page(page, spec):
    print(f"\n  {spec['title']}")
    counts = {"filled": 0, "same": 0}
    missing_rows, problems = {}, []
    for f in spec["fields"]:
        status, note = fill_field(page, f)
        if status in counts:
            counts[status] += 1
            if status == "filled":
                print(f"    ✓ {f['label']}: {f['value']}")
        elif status == "missing" and (f.get("row") is not None or f.get("nth")):
            sec = f.get("section") or "this section"
            need = (f.get("row") if f.get("row") is not None else f.get("nth")) + 1
            missing_rows[sec] = max(missing_rows.get(sec, 0), need)
        elif status == "missing":
            problems.append(f"{f['label']}: {f['value']} — field not found (is its section open?)")
        elif status == "readonly":
            problems.append(f"{f['label']}: {f['value']} — the site fills this itself (shows {note or 'blank'}); compare it")
        else:
            problems.append(f"{f['label']}: {f['value']} — couldn't fill ({note})")
    print(f"    {counts['filled']} filled, {counts['same']} already right")
    for sec, need in missing_rows.items():
        print(f"    ! {sec}: needs {need} row(s). Click Add there until it has them, then press Enter again.")
    for p in problems:
        print(f"    ! {p}")
    if spec.get("manual"):
        print("    By hand:")
        for m in spec["manual"]:
            print(f"      - {m}")


def site_page(context):
    """The most recently opened e-return tab."""
    pages = [p for p in context.pages if "etaxnbr.gov.bd" in p.url]
    return pages[-1] if pages else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", default="http://127.0.0.1:8765", help="where the Tax Return Helper is running")
    args = ap.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("Playwright isn't installed. Run:\n  python3 -m pip install playwright\n  python3 -m playwright install chromium")

    plan = get_plan(args.app)
    if plan:
        print(f"Figures for {plan.get('personName') or plan.get('person')}, AY {plan.get('assessmentYear')}.")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context(viewport=None)  # nothing is kept after you close it
        context.new_page().goto(SITE)
        print("A browser window is open on etaxnbr.gov.bd. Sign in there yourself.")
        while True:
            try:
                cmd = input("\nOpen a page of your return, then press Enter to fill it (q to quit): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                break
            if cmd in ("q", "quit", "exit"):
                break
            if not browser.is_connected():
                print("  The browser was closed.")
                break
            plan = get_plan(args.app)
            if not plan:
                print("  No figures yet. In the app, open 'Fill in the website' and click 'Send to autofill'.")
                continue
            page = site_page(context)
            if page is None:
                print("  No etaxnbr.gov.bd tab is open.")
                continue
            if not plan.get("balanced"):
                print("  Warning: the app's Assets & liabilities difference isn't 0, so these figures may still change.")
            specs = [s for s in plan["pages"] if re.search(s["route"], page.url.split("#", 1)[-1])]
            if not specs:
                print(f"  Nothing to fill on this page ({page.url.split('#', 1)[-1] or '/'}).")
                print("  Pages with figures: " + ", ".join(s["title"] for s in plan["pages"] if s["fields"] or s["manual"]))
                continue
            for spec in specs:
                fill_page(page, spec)
            print("\n  Check the page, then click the site's Save button yourself.")
        try:
            browser.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
