import time
from typing import Any, Optional
from playwright.sync_api import Page, Response


def _extract_loading_url(title: str) -> Optional[str]:
    """Returns the target URL when Playwright Firefox reports a stuck 'Loading <url>' title."""
    if not isinstance(title, str) or not title.startswith("Loading "):
        return None
    candidate = title[len("Loading "):].strip()
    if candidate.startswith(("http://", "https://")):
        return candidate
    return None


def settle_pending_navigation(
    page: Page,
    fallback_url: Optional[str] = None,
    wait_seconds: float = 5.0,
    grace_ms: int = 400,
    poll_ms: int = 200,
) -> bool:
    """Waits for an immediate client-side redirect reported by Juggler as 'Loading <url>'.
    If navigation remains wedged past wait_seconds, retries it once with safe_goto."""
    if grace_ms > 0:
        page.wait_for_timeout(grace_ms)

    try:
        title = page.title()
    except Exception:
        return False

    pending_url = _extract_loading_url(title)
    if not pending_url:
        return False

    deadline = time.monotonic() + max(0.0, wait_seconds)
    while time.monotonic() < deadline:
        page.wait_for_timeout(poll_ms)
        try:
            title = page.title()
        except Exception:
            continue
        next_pending = _extract_loading_url(title)
        if not next_pending:
            return True
        pending_url = next_pending

    recovery_url = pending_url or fallback_url or getattr(page, "url", None)
    if recovery_url and recovery_url != "about:blank":
        try:
            safe_goto(page, recovery_url, wait_until="domcontentloaded", timeout=15000)
            return True
        except Exception:
            return False
    return False


def safe_goto(
    page: Page,
    url: str,
    wait_until: str = "domcontentloaded",
    timeout: int = 30000,
    **kwargs: Any,
) -> Optional[Response]:
    """
    Navigate page safely, catching Gecko/Firefox client-redirect aborts (NS_BINDING_ABORTED).
    """
    try:
        return page.goto(url, wait_until=wait_until, timeout=timeout, **kwargs)
    except Exception as e:
        err_msg = str(e)
        if "NS_BINDING_ABORTED" in err_msg or "net::ERR_ABORTED" in err_msg:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=min(timeout, 15000))
                return None
            except Exception:
                return None
        raise
