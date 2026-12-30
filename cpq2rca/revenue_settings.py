"""Revenue Settings > Set Up Salesforce Pricing: the pricing procedure quotes and orders run.

Salesforce offers no API for this setting (Salesforce Labs: the Setup page's controller writes it, Metadata and
Tooling do not carry it), so the page is driven in headless Chromium after a frontdoor login with the connector's
session. Selectors follow the Salesforce Labs Robot suite for the same page: the step is an <li> holding the title
"Set Up Salesforce Pricing"; a set value shows as a pill; removing the pill saves an empty value at once; picking an
option saves it. Because of that, a failed switch puts the previous procedure back.

The session URL is never printed. Screenshots go to <run>/pricing/revenue_settings/ (run artifacts only).
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

STEP = "Set Up Salesforce Pricing"
PAGE = "/lightning/setup/RevenueSettings/home"


class SettingsError(RuntimeError):
    pass


def _ready(page) -> bool:
    try:
        return bool(page.evaluate("document.readyState === 'complete' && !!window.$A && "
                                  "typeof window.$A.getContext === 'function'"))
    except Exception:  # noqa: BLE001 - page navigating
        return False


def _where(page) -> str:
    """Where the browser is, without the query string (it can hold a session) or any page content."""
    try:
        u = urlsplit(page.url)
        info = {"host_kind": u.netloc.split(".", 1)[-1] if "." in u.netloc else u.netloc, "path": u.path,
                "ready": _ready(page), "login_form": bool(page.locator("#username, input[name=pw]").count()),
                "step_found": bool(page.get_by_text(STEP).count()),
                "setup_steps": page.locator("li .slds-pill__label").count()}
        return ", ".join(f"{k}={v}" for k, v in info.items())
    except Exception as e:  # noqa: BLE001
        return f"page state unreadable: {type(e).__name__}"


def _open(page, instance: str, token: str, timeout: int = 90) -> None:
    def arrived(wait):
        end = time.time() + wait
        while time.time() < end:  # frontdoor lands, then Setup reloads on its own domain a few seconds later
            if "/lightning/setup/RevenueSettings" in page.url and _ready(page) and page.get_by_text(STEP).count():
                return True
            time.sleep(1)
        return False

    page.goto(f"{instance}/secur/frontdoor.jsp?sid={quote(token)}&retURL={quote(PAGE)}", wait_until="load")
    if not arrived(timeout // 2):
        # the login hand-off can stall on a file-domain page (/secur/contentDoor); the session cookie is set by
        # then, so go to the page directly
        first = _where(page)
        page.goto(f"{instance}{PAGE}", wait_until="load")
        if not arrived(timeout):
            raise SettingsError(f"Revenue Settings did not open; nothing was changed (first: {first}; then: "
                                f"{_where(page)})")
    time.sleep(3)
    for name in ("Dismiss", "Got It", "Close"):  # in-app prompts that mask the page
        b = page.get_by_role("button", name=name, exact=True)
        if b.count() and b.first.is_visible():
            try:
                b.first.click(timeout=3000)
            except Exception:  # noqa: BLE001, S110 - best effort
                pass


def _step(page):
    li = page.locator(f"xpath=//li[.//span[contains(normalize-space(text()), '{STEP}')]]").last
    title = page.locator(f"xpath=//span[contains(normalize-space(text()), '{STEP}')]").first
    title.scroll_into_view_if_needed()
    title.click()
    time.sleep(2)
    return li


def _pill(li) -> str | None:
    p = li.locator(".slds-pill__label")
    try:
        p.first.wait_for(state="visible", timeout=5000)
        return p.first.inner_text().strip()
    except Exception:  # noqa: BLE001 - no pill: nothing selected
        return None


def _choose(page, li, label: str) -> None:
    cb = li.locator("[role='combobox'], .slds-combobox").first
    cb.scroll_into_view_if_needed()
    cb.click()
    time.sleep(2)
    opt = page.get_by_role("option", name=label, exact=True)
    if not opt.count():
        opt = page.locator(f"xpath=//lightning-base-combobox-item[normalize-space(.)='{label}']")
    if not opt.count():
        seen = page.evaluate("Array.from(document.querySelectorAll('[role=option]')).filter(o => o.offsetParent)"
                             ".map(o => o.textContent.trim().slice(0, 80))")
        page.keyboard.press("Escape")
        raise SettingsError(f"'{label}' is not offered (options: {seen}); it must be active and use a sales "
                            "transaction context")
    opt.first.click()
    time.sleep(3)


def read_or_set(conn, label: str | None, run_dir: Path, fallback: str | None = None) -> dict:
    """Read the pricing procedure in Revenue Settings and, if label is given, switch to it.
    fallback: what to put back if the switch fails after the old value was cleared (default: the old value)."""
    from playwright.sync_api import sync_playwright
    instance, token = conn.session_for_browser()
    shots = Path(run_dir) / "pricing" / "revenue_settings"
    shots.mkdir(parents=True, exist_ok=True)
    res = {"before": None, "after": None, "changed": False, "errors": []}
    with sync_playwright() as pw:
        exe = os.environ.get("CPQ2RCA_CHROMIUM")  # a preinstalled Chromium; default: Playwright's own
        browser = pw.chromium.launch(**({"executable_path": exe} if exe else {}))
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        try:
            _open(page, instance, token)
            li = _step(page)
            res["before"] = res["after"] = _pill(li)
            page.screenshot(path=str(shots / "1_before.png"))
            if label and res["before"] != label:
                if res["before"]:
                    btn = li.locator("button.slds-pill__remove").first
                    btn.evaluate("b => { b.scrollIntoView({block: 'center'}); b.click(); }")
                    li.locator(".slds-pill__label").first.wait_for(state="detached", timeout=10000)
                    time.sleep(1)
                try:
                    _choose(page, li, label)
                except Exception as e:  # noqa: BLE001 - any failure: put the old value back
                    back = fallback or res["before"]
                    res["errors"].append(f"switch failed: {str(e)[:400]}")
                    if back:
                        try:
                            _choose(page, li, back)
                            res["errors"].append(f"restored '{back}'")
                        except Exception as e2:  # noqa: BLE001
                            res["errors"].append(f"COULD NOT RESTORE '{back}': quotes cannot be priced until a "
                                                 f"procedure is set in Revenue Settings ({str(e2)[:200]})")
                # read back after a reload: the saved value, not what the page shows
                page.screenshot(path=str(shots / "2_selected.png"))
                page.reload(wait_until="load")
                time.sleep(6)
                li = _step(page)
                res["after"] = _pill(li)
                res["changed"] = res["after"] != res["before"]
                page.screenshot(path=str(shots / "3_after_reload.png"))
                if res["after"] != label and not res["errors"]:
                    res["errors"].append(f"after reload Revenue Settings shows '{res['after']}', not '{label}'")
        except Exception as e:  # noqa: BLE001
            res["errors"].append(str(e).replace(token, "***")[:600])
            try:
                page.screenshot(path=str(shots / "error.png"))
            except Exception:  # noqa: BLE001, S110 - best effort
                pass
        finally:
            browser.close()
    return res
