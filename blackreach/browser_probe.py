"""Explicit browser smoke test. No model, user profile, cookies or site required."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from blackreach.dom_walker import walk_dom

_SETUP = """
(() => {
    if (location.href !== 'about:blank' || !document.body) return false;
    document.body.innerHTML =
        '<main>Blackreach local check</main><input id="sample" placeholder="Fixture">' +
        '<button id="record">Record</button><output id="count">0</output>';
    const count = document.querySelector('#count');
    document.querySelector('#record').addEventListener('click', () => {
        count.textContent = String(Number(count.textContent) + 1);
    });
    return true;
})()
"""
_VERIFY = """
document.querySelector('#sample').value === 'local check' &&
document.querySelector('#count').textContent === '1'
"""


def probe_browser(browser: str, runtime: dict) -> dict:
    """Exercise only an isolated new page and return non-sensitive outcomes."""
    result = {"success": False, "launched": False, "released": False, "code": "client_unavailable"}
    if not runtime.get("client_importable"):
        return result

    from blackreach.browser import Hand, _starsearch_available

    if runtime["backend"] == "starsearch":
        if browser != "chromium":
            return {**result, "code": "unsupported_browser"}
        if not _starsearch_available():
            return {**result, "code": "daemon_unavailable"}

    start = monotonic()
    hand = None
    try:
        with TemporaryDirectory(prefix="blackreach-probe-") as root:
            result["code"] = "launch_failed"
            hand = Hand(headless=True, browser_type=browser, download_dir=Path(root), use_cdp=False)
            try:
                hand.wake()
                result["launched"] = True
                result["code"] = "unexpected_page"
                if hand.get_url() != "about:blank":
                    return result
                page = hand.page
                result["code"] = "fixture_failed"
                if page.evaluate(_SETUP) is not True:
                    return result
                item = walk_dom(page)
                result["code"] = "observation_failed"
                if "Blackreach local check" not in item.get("text_summary", ""):
                    return result
                result["code"] = "interaction_failed"
                page.locator("#sample").first.fill("local check")
                page.locator("#record").first.click()
                if page.evaluate(_VERIFY) is not True:
                    return result
                result["code"] = "ok"
            finally:
                try:
                    hand.sleep()
                    result["released"] = True
                except Exception:
                    result["code"] = "cleanup_failed"
    except Exception:
        # Driver diagnostics may contain private paths or connection options.
        if result["code"] == "ok":
            result["code"] = "cleanup_failed"
    finally:
        result["elapsed_ms"] = round((monotonic() - start) * 1000)
    result["success"] = result["code"] == "ok" and result["released"]
    return result
