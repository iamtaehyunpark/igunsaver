"""Fallback real-DOM UI automation engine for Instagram saved posts."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any

from playwright.sync_api import Page

from .filters import FilterConfig
from .homemade_io import SavedPostRecord, emit_metric, emit_progress
from .pacer import Pacer, StopController

RATE_LIMIT_PHRASES = (
    "try again later",
    "we restrict certain activity",
    "action blocked",
    "please wait a few minutes",
)

REMOVE_BOOKMARK_SELECTORS = (
    'div[role="dialog"] svg[aria-label="Remove"]',
    'div[role="dialog"] svg[aria-label="Unsave"]',
    'article svg[aria-label="Remove"]',
    'article svg[aria-label="Unsave"]',
    'main svg[aria-label="Remove"]',
    'main svg[aria-label="Unsave"]',
    'svg[aria-label="Remove"]',
    'svg[aria-label="Unsave"]',
)

UNAVAILABLE_POST_PHRASES = (
    "sorry, this page isn't available",
    "this page isn't available",
    "link you followed may be broken",
)


def _has_rate_limit_banner(page: Page) -> str | None:
    try:
        body_text = page.locator("body").inner_text(timeout=2000).lower()
    except Exception:
        return None
    for phrase in RATE_LIMIT_PHRASES:
        if phrase in body_text:
            return phrase
    return None


def _extract_shortcode(href: str) -> str:
    match = re.search(r"/(?:p|reel|tv)/([^/?#]+)", href)
    return match.group(1) if match else ""


def _is_post_unavailable(page: Page) -> bool:
    try:
        body_text = page.locator("body").inner_text(timeout=2000).lower()
    except Exception:
        return False
    return any(phrase in body_text for phrase in UNAVAILABLE_POST_PHRASES)


def _click_remove_bookmark(page: Page, *, timeout_ms: int = 4000) -> bool:
    """Find and click the filled bookmark ('Remove'/'Unsave') button on the current post."""
    for sel in REMOVE_BOOKMARK_SELECTORS:
        icon = page.locator(sel).first
        try:
            if icon.is_visible(timeout=timeout_ms):
                btn = icon.locator("xpath=ancestor::*[@role='button' or self::button][1]")
                btn.scroll_into_view_if_needed(timeout=3000)
                btn.click(timeout=5000)
                return True
        except Exception:
            continue
        # Only use full timeout on the first selector; subsequent fallbacks check quickly
        timeout_ms = 500
    return False


def run_direct_post_unsave(
    page: Page,
    *,
    records: list[SavedPostRecord],
    pacer: Pacer,
    stop: StopController,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Unsave a pre-fetched list of posts by opening each post URL and clicking Remove.

    Combines fast API feed discovery (exact ordering, all filters, backup export)
    with real Instagram UI bookmark clicks so it never breaks on deprecated REST
    endpoints or rotating GraphQL doc_ids.
    """
    total = len(records)
    if dry_run:
        emit_progress(100.0, f"Dry run complete: {total} posts queued to unsave")
        return {
            "mode": "api+direct-ui",
            "dry_run": True,
            "discovered": total,
            "unsaved": 0,
            "failed": 0,
            "stopped_reason": "dry_run",
        }

    unsaved = 0
    failed = 0
    skipped = 0
    stopped_reason = "completed"

    for idx, rec in enumerate(records, start=1):
        if stop.stopped:
            stopped_reason = stop.reason or "stopped"
            break

        post_url = rec.url or (f"https://www.instagram.com/p/{rec.shortcode}/" if rec.shortcode else "")
        if not post_url:
            rec.status = "skipped"
            rec.error = "Missing post URL/shortcode"
            skipped += 1
            continue

        label = rec.shortcode or rec.media_id
        try:
            page.goto(post_url, wait_until="domcontentloaded", timeout=45_000)
            # Wait briefly for React to render the post action bar
            stop.sleep(1.5)

            banner = _has_rate_limit_banner(page)
            if banner:
                rec.status = "failed"
                rec.error = f"Rate limit banner: {banner}"
                failed += 1
                stopped_reason = f"Instagram rate-limit dialog detected ('{banner}'); stopping safely."
                print(f"[igunsaver] {stopped_reason}", flush=True)
                stop.request_stop(stopped_reason)
                break

            if _is_post_unavailable(page):
                rec.status = "skipped"
                rec.error = "Post is unavailable or deleted by author"
                skipped += 1
                print(f"[igunsaver] [{idx}/{total}] Skipped {label}: post unavailable", flush=True)
                continue

            if _click_remove_bookmark(page, timeout_ms=5000):
                stop.sleep(1.0)
                banner = _has_rate_limit_banner(page)
                if banner:
                    rec.status = "failed"
                    rec.error = f"Rate limit banner: {banner}"
                    failed += 1
                    stopped_reason = f"Instagram rate-limit dialog detected ('{banner}'); stopping safely."
                    print(f"[igunsaver] {stopped_reason}", flush=True)
                    stop.request_stop(stopped_reason)
                    break

                rec.status = "unsaved"
                rec.processed_at = datetime.now(timezone.utc).isoformat()
                unsaved += 1
                pct = (idx / total) * 100.0 if total else 100.0
                author_str = f" (@{rec.owner_username})" if rec.owner_username else ""
                print(f"[igunsaver] [{idx}/{total}] Unsaved {label}{author_str}", flush=True)
                emit_progress(pct, f"Unsaved {unsaved}/{total} posts")
                emit_metric({"unsaved": unsaved, "failed": failed, "remaining": total - idx})
            else:
                rec.status = "skipped"
                rec.error = "Bookmark 'Remove' icon not found (may already be unsaved)"
                skipped += 1
                print(f"[igunsaver] [{idx}/{total}] Skipped {label}: {rec.error}", flush=True)

        except Exception as exc:
            rec.status = "failed"
            rec.error = str(exc)
            rec.processed_at = datetime.now(timezone.utc).isoformat()
            failed += 1
            print(f"[igunsaver] [{idx}/{total}] Failed {label}: {exc}", flush=True)

        if stop.stopped:
            break

        if idx < total:
            if not pacer.wait_between_actions(unsaved):
                stopped_reason = stop.reason or "stopped"
                break

    if not stop.stopped:
        emit_progress(100.0, f"Done: unsaved {unsaved}/{total} posts")

    return {
        "mode": "api+direct-ui",
        "dry_run": False,
        "discovered": total,
        "unsaved": unsaved,
        "skipped": skipped,
        "failed": failed,
        "stopped_reason": stopped_reason,
    }


def _open_saved_all_posts(page: Page, username: str) -> None:
    if username:
        url = f"https://www.instagram.com/{username}/saved/all-posts/"
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(3.0)
        return

    # Fallback: navigate via Profile -> Saved
    page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=60_000)
    time.sleep(2.5)
    profile_link = page.locator('a:has-text("Profile")').first
    profile_link.click(timeout=10_000)
    time.sleep(2.5)
    saved_tab = page.locator('a[href*="/saved/"]').first
    saved_tab.click(timeout=10_000)
    time.sleep(2.5)
    all_posts = page.locator('a[href*="/saved/all-posts/"]').first
    if all_posts.is_visible(timeout=4000):
        all_posts.click(timeout=10_000)
        time.sleep(2.5)


def run_ui_unsave(
    page: Page,
    *,
    username: str,
    max_posts: int,
    pacer: Pacer,
    stop: StopController,
    dry_run: bool = False,
    filters: FilterConfig | None = None,
) -> tuple[list[SavedPostRecord], dict[str, Any]]:
    """Unsave posts by clicking through /saved/all-posts/ in real Chrome."""
    cfg = filters or FilterConfig()
    if cfg.keep_authors:
        print(
            "[igunsaver] Warning: --keep-authors is only supported in API mode; "
            "UI grid does not expose post authors before opening.",
            flush=True,
        )
    if cfg.oldest_first:
        print(
            "[igunsaver] Warning: --oldest-first is only supported in API mode; "
            "UI mode processes top-to-bottom (newest first).",
            flush=True,
        )

    print("[igunsaver] Opening Saved -> All Posts page (UI mode)...", flush=True)
    _open_saved_all_posts(page, username)

    records: list[SavedPostRecord] = []
    seen_shortcodes: set[str] = set()
    unsaved = 0
    skipped = 0
    failed = 0
    targeted = 0
    stopped_reason = "completed"
    stagnant_scrolls = 0
    started = not bool(cfg.start_from)
    remaining_skip = cfg.skip_first

    while not stop.stopped:
        if max_posts > 0 and targeted >= max_posts:
            stopped_reason = "reached_max_posts"
            break

        banner = _has_rate_limit_banner(page)
        if banner:
            stopped_reason = f"Instagram rate-limit dialog detected ('{banner}'); stopping safely."
            print(f"[igunsaver] {stopped_reason}", flush=True)
            stop.request_stop(stopped_reason)
            break

        # Collect visible saved post links in the grid
        links = page.locator('main a[href*="/p/"], main a[href*="/reel/"]')
        count = links.count()

        target_index = -1
        target_href = ""
        target_code = ""
        for i in range(count):
            href = links.nth(i).get_attribute("href") or ""
            code = _extract_shortcode(href)
            if code and code not in seen_shortcodes:
                target_index = i
                target_href = href
                target_code = code
                break

        if target_index == -1:
            prev_height = page.evaluate("document.body.scrollHeight")
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            stop.sleep(2.5)
            new_height = page.evaluate("document.body.scrollHeight")
            if new_height > prev_height:
                stagnant_scrolls = 0
            else:
                stagnant_scrolls += 1
                if stagnant_scrolls >= 6:
                    stopped_reason = "no_more_visible_posts"
                    break
            continue

        stagnant_scrolls = 0
        seen_shortcodes.add(target_code)
        full_url = f"https://www.instagram.com{target_href}" if target_href.startswith("/") else target_href
        rec = SavedPostRecord(
            media_id=target_code,
            shortcode=target_code,
            url=full_url,
            status="discovered",
        )
        records.append(rec)

        # Apply start-point and keep-list filters before clicking
        if not started:
            if cfg.matches_token(rec, cfg.start_from):
                started = True
                print(f"[igunsaver] Reached --start-from post: {target_code}", flush=True)
            else:
                rec.status = "skipped"
                rec.error = f"Before --start-from ({cfg.start_from})"
                skipped += 1
                continue

        if remaining_skip > 0:
            remaining_skip -= 1
            rec.status = "skipped"
            rec.error = f"Skipped by --skip-first ({cfg.skip_first})"
            skipped += 1
            print(f"[igunsaver] Skipped {target_code} ({rec.error})", flush=True)
            continue

        keep_reason = cfg.keep_reason(rec)
        if keep_reason:
            rec.status = "skipped"
            rec.error = keep_reason
            skipped += 1
            print(f"[igunsaver] Kept {target_code} ({keep_reason})", flush=True)
            continue

        targeted += 1

        if dry_run:
            print(f"[igunsaver] [dry-run] Would unsave post: {full_url}", flush=True)
            emit_metric({"discovered": len(records), "would_unsave": targeted, "skipped": skipped})
            continue

        try:
            target_link = links.nth(target_index)
            target_link.scroll_into_view_if_needed(timeout=5_000)
            target_link.click(timeout=10_000)
            stop.sleep(1.5)

            clicked_remove = False
            for sel in REMOVE_BOOKMARK_SELECTORS:
                icon = page.locator(sel).first
                if icon.is_visible(timeout=1500):
                    # Click the parent button/clickable wrapper of the SVG
                    icon.locator("xpath=ancestor::*[@role='button' or self::button][1]").click(timeout=5000)
                    clicked_remove = True
                    break

            if clicked_remove:
                stop.sleep(1.0)
                banner = _has_rate_limit_banner(page)
                if banner:
                    rec.status = "failed"
                    rec.error = f"Rate limit banner: {banner}"
                    failed += 1
                    stopped_reason = f"Instagram rate-limit dialog detected ('{banner}'); stopping safely."
                    stop.request_stop(stopped_reason)
                else:
                    rec.status = "unsaved"
                    rec.processed_at = datetime.now(timezone.utc).isoformat()
                    unsaved += 1
                    pct = (unsaved / max_posts * 100.0) if max_posts > 0 else min(99.0, unsaved * 1.0)
                    print(f"[igunsaver] [UI #{unsaved}] Unsaved {target_code}", flush=True)
                    emit_progress(pct, f"Unsaved {unsaved} posts (UI mode)")
                    emit_metric({"unsaved": unsaved, "failed": failed})
            else:
                rec.status = "skipped"
                rec.error = "Bookmark 'Remove' icon not found (may already be unsaved)"
                print(f"[igunsaver] Skipped {target_code}: {rec.error}", flush=True)

            # Close the post modal
            page.keyboard.press("Escape")
            stop.sleep(0.8)

        except Exception as exc:
            rec.status = "failed"
            rec.error = str(exc)
            rec.processed_at = datetime.now(timezone.utc).isoformat()
            failed += 1
            print(f"[igunsaver] Failed on {target_code}: {exc}", flush=True)
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass

        if stop.stopped:
            break

        if not pacer.wait_between_actions(unsaved):
            stopped_reason = stop.reason or "stopped"
            break

    emit_progress(100.0, f"UI mode finished: unsaved {unsaved} posts (skipped {skipped})")
    return records, {
        "mode": "ui",
        "dry_run": dry_run,
        "discovered": len(records),
        "unsaved": unsaved,
        "skipped": skipped,
        "failed": failed,
        "stopped_reason": stopped_reason,
    }
