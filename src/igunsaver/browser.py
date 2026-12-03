"""Real Chrome browser session management via Playwright persistent context."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page, Playwright

from .pacer import StopController

INSTAGRAM_HOME = "https://www.instagram.com/"
IG_WEB_APP_ID = "936619743392459"


def default_profile_dir() -> Path:
    path = Path.home() / ".igunsaver" / "chrome-profile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def launch_browser_context(
    playwright: Playwright,
    *,
    profile_dir: Path,
    headless: bool = False,
) -> BrowserContext:
    """Launch real Google Chrome with a persistent profile so login/2FA is preserved."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "viewport": {"width": 1280, "height": 860},
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ],
        "ignore_default_args": ["--enable-automation"],
    }

    try:
        return playwright.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
    except Exception as exc:
        print(
            f"[igunsaver] Could not launch system Google Chrome ({exc}); "
            "falling back to Playwright Chromium.",
            flush=True,
        )
        return playwright.chromium.launch_persistent_context(**launch_kwargs)


def has_session_cookie(context: BrowserContext) -> bool:
    cookies = context.cookies(INSTAGRAM_HOME)
    return any(c.get("name") == "sessionid" and bool(c.get("value")) for c in cookies)


def get_cookie_value(context: BrowserContext, name: str) -> str:
    for c in context.cookies(INSTAGRAM_HOME):
        if c.get("name") == name:
            return str(c.get("value") or "")
    return ""


def dismiss_common_popups(page: Page) -> None:
    """Best-effort dismissal of 'Not Now' / 'Save Login Info' / cookie dialogs."""
    for label in ("Not Now", "Not now", "Decline optional cookies"):
        try:
            btn = page.get_by_role("button", name=label).first
            if btn.is_visible(timeout=800):
                btn.click(timeout=1500)
                time.sleep(0.5)
        except Exception:
            pass


def ensure_logged_in(
    context: BrowserContext,
    page: Page,
    *,
    timeout_seconds: int,
    stop: StopController,
) -> bool:
    """Navigate to Instagram and wait for an authenticated session."""
    page.goto(INSTAGRAM_HOME, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(2.0)

    if has_session_cookie(context):
        dismiss_common_popups(page)
        return True

    print(
        "\n[igunsaver] Not logged in yet. Please log into Instagram in the Chrome window "
        f"(waiting up to {timeout_seconds}s)...",
        flush=True,
    )
    deadline = time.monotonic() + timeout_seconds
    while not stop.stopped and time.monotonic() < deadline:
        if has_session_cookie(context):
            print("[igunsaver] Login detected! Waiting for session to settle...", flush=True)
            stop.sleep(3.0)
            dismiss_common_popups(page)
            return True
        stop.sleep(2.0)

    return False


def detect_username(page: Page) -> str:
    """Best-effort detection of the logged-in Instagram username."""
    # 1. Try internal web endpoint first
    try:
        result = page.evaluate(
            """async (appId) => {
                try {
                    const res = await fetch('/api/v1/accounts/edit/web_form_data/', {
                        credentials: 'include',
                        headers: {
                            'X-IG-App-ID': appId,
                            'X-Requested-With': 'XMLHttpRequest',
                        },
                    });
                    if (!res.ok) return '';
                    const data = await res.json();
                    return (data && data.form_data && data.form_data.username) || '';
                } catch (_) {
                    return '';
                }
            }""",
            IG_WEB_APP_ID,
        )
        if isinstance(result, str) and result.strip():
            return result.strip()
    except Exception:
        pass

    # 2. Fall back to scanning nav links in DOM for Profile link
    try:
        href = page.evaluate(
            """() => {
                const links = Array.from(document.querySelectorAll('a[href]'));
                for (const a of links) {
                    const text = (a.textContent || '').trim();
                    const href = a.getAttribute('href') || '';
                    if (text === 'Profile' && /^\\/[A-Za-z0-9._]+\\/?$/.test(href)) {
                        return href;
                    }
                }
                return '';
            }"""
        )
        if isinstance(href, str) and href:
            match = re.match(r"^/([A-Za-z0-9._]+)/?$", href.strip())
            if match:
                return match.group(1)
    except Exception:
        pass

    return ""
