"""In-browser Instagram web API engine for listing and unsaving saved posts."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from playwright.sync_api import Page

from .browser import IG_WEB_APP_ID
from .homemade_io import SavedPostRecord, emit_metric, emit_progress
from .pacer import Pacer, StopController

UNSAVE_ENDPOINT_TEMPLATES = (
    "/api/v1/web/save/{media_id}/unsave/",
    "/web/save/{media_id}/unsave/",
    "/api/v1/media/{media_id}/unsave/",
)

MEDIA_TYPE_MAP = {
    1: "photo",
    2: "video",
    8: "carousel",
}


@dataclass
class ApiCallResult:
    status_code: int
    outcome: str  # ok | rate_limited | challenge | login_required | not_found | error
    message: str = ""
    data: dict[str, Any] | None = None


def classify_api_response(status_code: int, body: dict[str, Any] | None, text: str = "") -> ApiCallResult:
    """Classify an Instagram web API response into an actionable outcome."""
    body = body if isinstance(body, dict) else {}
    msg = str(body.get("message") or body.get("feedback_message") or body.get("feedback_title") or "")
    lower_msg = (msg + " " + text).lower()

    if status_code == 429 or "please wait a few minutes" in lower_msg or "feedback_required" in lower_msg:
        return ApiCallResult(
            status_code=status_code,
            outcome="rate_limited",
            message=msg or "HTTP 429 / rate limited by Instagram",
            data=body,
        )

    if (
        "checkpoint_required" in lower_msg
        or "challenge_required" in lower_msg
        or "sentry_block" in lower_msg
        or "we restrict certain activity" in lower_msg
    ):
        return ApiCallResult(
            status_code=status_code,
            outcome="challenge",
            message=msg or "Instagram security checkpoint/challenge triggered",
            data=body,
        )

    if status_code == 401 or "login_required" in lower_msg:
        return ApiCallResult(
            status_code=status_code,
            outcome="login_required",
            message=msg or "Session expired (login_required)",
            data=body,
        )

    if status_code == 404:
        return ApiCallResult(
            status_code=status_code,
            outcome="not_found",
            message=msg or "Endpoint or media not found (404)",
            data=body,
        )

    if 200 <= status_code < 300:
        ig_status = str(body.get("status", "ok")).lower()
        if ig_status in ("ok", ""):
            return ApiCallResult(status_code=status_code, outcome="ok", message=msg, data=body)
        return ApiCallResult(
            status_code=status_code,
            outcome="error",
            message=msg or f"Unexpected status={ig_status}",
            data=body,
        )

    return ApiCallResult(
        status_code=status_code,
        outcome="error",
        message=msg or f"HTTP {status_code}",
        data=body,
    )


def parse_saved_feed_page(payload: dict[str, Any]) -> tuple[list[SavedPostRecord], str | None, bool]:
    """Parse `/api/v1/feed/saved/posts/` JSON into SavedPostRecord items + pagination cursor."""
    items = payload.get("items") or []
    records: list[SavedPostRecord] = []

    for entry in items:
        if not isinstance(entry, dict):
            continue
        media = entry.get("media") if isinstance(entry.get("media"), dict) else entry
        # Prefer string `id` ("<exact_pk>_<owner_id>") or exact Python int `pk`
        # to guarantee full 64-bit precision.
        raw_id = media.get("id") or media.get("pk")
        if not raw_id:
            continue
        media_id = str(raw_id).split("_")[0]
        shortcode = str(media.get("code") or "")
        user = media.get("user") if isinstance(media.get("user"), dict) else {}
        owner = str(user.get("username") or "")
        caption_obj = media.get("caption") if isinstance(media.get("caption"), dict) else {}
        caption_text = str(caption_obj.get("text") or "").replace("\n", " ").strip()
        if len(caption_text) > 120:
            caption_text = caption_text[:117] + "..."
        mtype = MEDIA_TYPE_MAP.get(media.get("media_type"), str(media.get("media_type") or ""))
        url = f"https://www.instagram.com/p/{shortcode}/" if shortcode else ""

        records.append(
            SavedPostRecord(
                media_id=media_id,
                shortcode=shortcode,
                url=url,
                owner_username=owner,
                caption_preview=caption_text,
                media_type=mtype,
                status="discovered",
            )
        )

    next_max_id = payload.get("next_max_id")
    more_available = bool(payload.get("more_available")) and bool(next_max_id)
    return records, (str(next_max_id) if next_max_id else None), more_available


def _in_browser_fetch(page: Page, url: str, method: str = "GET") -> ApiCallResult:
    """Run an authenticated fetch() inside the logged-in Instagram tab.

    Returns raw response text from JS and parses JSON in Python so 64-bit
    Instagram media PKs (> Number.MAX_SAFE_INTEGER) are never rounded.
    """
    raw = page.evaluate(
        """async ({ url, method, appId }) => {
            const csrfMatch = document.cookie.match(/(?:^|;\\s*)csrftoken=([^;]+)/);
            const csrf = csrfMatch ? decodeURIComponent(csrfMatch[1]) : '';
            const headers = {
                'X-IG-App-ID': appId,
                'X-Requested-With': 'XMLHttpRequest',
                'Accept': '*/*',
            };
            if (csrf) {
                headers['X-CSRFToken'] = csrf;
            }
            if (method === 'POST') {
                headers['Content-Type'] = 'application/x-www-form-urlencoded';
            }
            try {
                const res = await fetch(url, {
                    method,
                    credentials: 'include',
                    headers,
                });
                const text = await res.text();
                return { status: res.status, text };
            } catch (err) {
                return { status: 0, text: String(err) };
            }
        }""",
        {"url": url, "method": method, "appId": IG_WEB_APP_ID},
    )
    text = str(raw.get("text", ""))
    parsed: dict[str, Any] | None = None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            parsed = obj
    except Exception:
        parsed = None

    return classify_api_response(
        int(raw.get("status", 0)),
        parsed,
        text[:500],
    )


def probe_saved_feed(page: Page) -> ApiCallResult:
    """Check whether `/api/v1/feed/saved/posts/` works for this browser session."""
    res = _in_browser_fetch(page, "/api/v1/feed/saved/posts/", method="GET")
    if res.outcome == "ok" and isinstance(res.data, dict) and "items" in res.data:
        return res
    if res.outcome == "ok":
        return ApiCallResult(
            status_code=res.status_code,
            outcome="error",
            message="Saved feed response missing 'items' field",
            data=res.data,
        )
    return res


def fetch_saved_posts(
    page: Page,
    *,
    max_posts: int,
    stop: StopController,
    first_page_data: dict[str, Any] | None = None,
) -> tuple[list[SavedPostRecord], str]:
    """Paginate through saved posts and return (records, stop_reason)."""
    records: list[SavedPostRecord] = []
    seen_ids: set[str] = set()
    next_max_id: str | None = None
    page_num = 0

    while not stop.stopped:
        page_num += 1
        if page_num == 1 and first_page_data is not None:
            payload = first_page_data
        else:
            url = "/api/v1/feed/saved/posts/"
            if next_max_id:
                url += f"?max_id={next_max_id}"
            res = _in_browser_fetch(page, url, method="GET")
            if res.outcome != "ok" or not isinstance(res.data, dict):
                return records, f"Stopped listing on page {page_num}: {res.outcome} ({res.message})"
            payload = res.data

        batch, next_max_id, more_available = parse_saved_feed_page(payload)
        added = 0
        for rec in batch:
            if rec.media_id not in seen_ids:
                seen_ids.add(rec.media_id)
                records.append(rec)
                added += 1
                if max_posts > 0 and len(records) >= max_posts:
                    return records, "reached_max_posts"

        print(
            f"[igunsaver] Discovered {len(records)} saved posts (page {page_num}, +{added})...",
            flush=True,
        )
        emit_metric({"discovered": len(records), "pages_fetched": page_num})

        if not more_available or added == 0:
            return records, "all_fetched"

        # Polite delay between pagination requests
        if not stop.sleep(1.5):
            return records, stop.reason or "stopped"

    return records, stop.reason or "stopped"


def run_api_unsave(
    page: Page,
    *,
    records: list[SavedPostRecord],
    pacer: Pacer,
    stop: StopController,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Unsave discovered posts one-by-one via in-browser fetch with human pacing."""
    total = len(records)
    if dry_run:
        emit_progress(100.0, f"Dry run complete: found {total} saved posts")
        return {
            "mode": "api",
            "dry_run": True,
            "discovered": total,
            "unsaved": 0,
            "failed": 0,
            "stopped_reason": "dry_run",
        }

    unsaved = 0
    failed = 0
    endpoint_idx = 0
    stopped_reason = "completed"

    for idx, rec in enumerate(records, start=1):
        if stop.stopped:
            stopped_reason = stop.reason or "stopped"
            break

        rate_limit_attempts = 0
        while not stop.stopped:
            template = UNSAVE_ENDPOINT_TEMPLATES[endpoint_idx]
            url = template.format(media_id=rec.media_id)
            res = _in_browser_fetch(page, url, method="POST")

            if res.outcome == "not_found" and endpoint_idx + 1 < len(UNSAVE_ENDPOINT_TEMPLATES):
                # Try next known Instagram web unsave endpoint variant
                endpoint_idx += 1
                print(
                    f"[igunsaver] Endpoint {template} returned 404; switching to "
                    f"{UNSAVE_ENDPOINT_TEMPLATES[endpoint_idx]}",
                    flush=True,
                )
                continue

            if res.outcome == "ok":
                rec.status = "unsaved"
                rec.processed_at = datetime.now(timezone.utc).isoformat()
                unsaved += 1
                pct = (idx / total) * 100.0 if total else 100.0
                label = rec.shortcode or rec.media_id
                print(f"[igunsaver] [{idx}/{total}] Unsaved {label} (@{rec.owner_username})", flush=True)
                emit_progress(pct, f"Unsaved {unsaved}/{total} posts")
                emit_metric({"unsaved": unsaved, "failed": failed, "remaining": total - idx})
                break

            if res.outcome == "rate_limited":
                rate_limit_attempts += 1
                if rate_limit_attempts > pacer.config.max_rate_limit_retries:
                    rec.status = "failed"
                    rec.error = f"Rate limited: {res.message}"
                    failed += 1
                    stopped_reason = f"Rate limited by Instagram ({res.message}); stopping safely."
                    print(f"[igunsaver] {stopped_reason}", flush=True)
                    stop.request_stop(stopped_reason)
                    break
                backoff = pacer.rate_limit_backoff(rate_limit_attempts)
                print(
                    f"[igunsaver] Rate limit detected ({res.message}). "
                    f"Backing off {backoff:.0f}s (retry {rate_limit_attempts}/{pacer.config.max_rate_limit_retries})...",
                    flush=True,
                )
                emit_progress((idx / total) * 100.0, f"Rate limited, cooling down {backoff:.0f}s...")
                if not stop.sleep(backoff):
                    stopped_reason = stop.reason or "stopped"
                    break
                continue

            if res.outcome in ("challenge", "login_required"):
                rec.status = "failed"
                rec.error = f"{res.outcome}: {res.message}"
                failed += 1
                stopped_reason = f"Stopped due to {res.outcome}: {res.message}"
                print(f"[igunsaver] {stopped_reason}", flush=True)
                stop.request_stop(stopped_reason)
                break

            # Generic error (e.g., deleted post or transient 5xx): record and continue
            rec.status = "failed"
            rec.error = f"HTTP {res.status_code}: {res.message}"
            rec.processed_at = datetime.now(timezone.utc).isoformat()
            failed += 1
            print(f"[igunsaver] [{idx}/{total}] Failed {rec.media_id}: {rec.error}", flush=True)
            break

        if stop.stopped:
            break

        if idx < total:
            if not pacer.wait_between_actions(unsaved):
                stopped_reason = stop.reason or "stopped"
                break

    if not stop.stopped:
        emit_progress(100.0, f"Done: unsaved {unsaved}/{total} posts")

    return {
        "mode": "api",
        "dry_run": False,
        "discovered": total,
        "unsaved": unsaved,
        "failed": failed,
        "stopped_reason": stopped_reason,
    }
