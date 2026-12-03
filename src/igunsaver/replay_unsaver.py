"""Fast capture-and-replay unsave engine.

Clicks the real 'Remove' bookmark button on the FIRST post once while listening
to Chrome's network traffic to capture Instagram's exact live GraphQL/API unsave
mutation (URL, headers, fb_dtsg, lsd, doc_id, variables), then replays it
in-browser via fetch() for all remaining posts with zero page reloads.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from playwright.sync_api import Page, Request

from .api_unsaver import _in_browser_fetch, classify_api_response, parse_saved_feed_page
from .browser import IG_WEB_APP_ID
from .filters import FilterConfig, IncrementalFilter
from .homemade_io import SavedPostRecord, emit_metric, emit_progress
from .pacer import Pacer, StopController
from .ui_unsaver import _click_remove_bookmark, _has_rate_limit_banner, _is_post_unavailable, run_direct_post_unsave

_SAFE_REPLAY_HEADERS = {
    "content-type",
    "x-asbd-id",
    "x-bloks-version-id",
    "x-csrftoken",
    "x-fb-friendly-name",
    "x-fb-lsd",
    "x-ig-app-id",
    "x-ig-www-claim",
    "x-requested-with",
    "x-root-field-name",
}


@dataclass
class CapturedUnsaveTemplate:
    url: str
    method: str
    headers: dict[str, str]
    post_data: str
    seed_media_id: str
    seed_shortcode: str

    def render_for(self, media_id: str, shortcode: str) -> tuple[str, str]:
        """Substitute the seed post's media_id/shortcode with the target post's."""
        new_url = self.url
        new_body = self.post_data
        if self.seed_media_id:
            new_url = new_url.replace(self.seed_media_id, media_id)
            new_body = new_body.replace(self.seed_media_id, media_id)
        if self.seed_shortcode and shortcode:
            new_url = new_url.replace(self.seed_shortcode, shortcode)
            new_body = new_body.replace(self.seed_shortcode, shortcode)
        return new_url, new_body


def is_matching_unsave_request(
    *,
    method: str,
    url: str,
    post_data: str,
    media_id: str,
    shortcode: str,
) -> bool:
    """Return True if a captured browser request looks like Instagram's unsave mutation."""
    if method.upper() != "POST":
        return False
    combined = f"{url} {post_data}"
    has_id = bool(media_id and media_id in combined) or bool(shortcode and shortcode in combined)
    if not has_id:
        return False
    lower = combined.lower()
    return any(
        kw in lower
        for kw in ("unsave", "save", "collection", "graphql")
    )


def filter_replay_headers(raw_headers: dict[str, str]) -> dict[str, str]:
    """Keep only browser-allowed custom/content headers for in-page fetch()."""
    out: dict[str, str] = {}
    for k, v in raw_headers.items():
        if k.lower() in _SAFE_REPLAY_HEADERS:
            out[k] = v
    return out


def _capture_template_from_first_post(
    page: Page,
    rec: SavedPostRecord,
    stop: StopController,
) -> tuple[CapturedUnsaveTemplate | None, str]:
    """Navigate to one post, click Remove, and capture the exact POST request."""
    post_url = rec.url or (f"https://www.instagram.com/p/{rec.shortcode}/" if rec.shortcode else "")
    if not post_url:
        return None, "missing_url"

    captured: list[CapturedUnsaveTemplate] = []

    def _on_request(req: Request) -> None:
        try:
            post_data = req.post_data or ""
            if is_matching_unsave_request(
                method=req.method,
                url=req.url,
                post_data=post_data,
                media_id=rec.media_id,
                shortcode=rec.shortcode,
            ):
                captured.append(
                    CapturedUnsaveTemplate(
                        url=req.url,
                        method=req.method,
                        headers=filter_replay_headers(req.headers),
                        post_data=post_data,
                        seed_media_id=rec.media_id,
                        seed_shortcode=rec.shortcode,
                    )
                )
        except Exception:
            pass

    page.on("request", _on_request)
    try:
        page.goto(post_url, wait_until="domcontentloaded", timeout=45_000)
        stop.sleep(1.5)

        banner = _has_rate_limit_banner(page)
        if banner:
            return None, f"rate_limit:{banner}"

        if _is_post_unavailable(page):
            return None, "unavailable"

        if not _click_remove_bookmark(page, timeout_ms=5000):
            return None, "already_unsaved"

        # Wait briefly for the POST request to fire
        for _ in range(15):
            if captured or stop.stopped:
                break
            stop.sleep(0.2)
    finally:
        try:
            page.remove_listener("request", _on_request)
        except Exception:
            pass

    if not captured:
        return None, "clicked_but_no_request_captured"

    # Prefer a request explicitly mentioning save/unsave if multiple matched
    for tpl in captured:
        if "save" in (tpl.url + " " + tpl.post_data).lower():
            return tpl, "captured"
    return captured[0], "captured"


def _parse_replay_response(raw: dict[str, Any]) -> tuple[str, int, str]:
    """Classify one raw fetch result dict into (outcome, status_code, message)."""
    status = int(raw.get("status", 0))
    text = str(raw.get("text", ""))
    parsed: dict[str, Any] | None = None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            parsed = obj
    except Exception:
        parsed = None

    if isinstance(parsed, dict) and parsed.get("errors"):
        err_str = json.dumps(parsed["errors"])[:300]
        lower_err = err_str.lower()
        if "rate" in lower_err or "limit" in lower_err or "wait" in lower_err:
            return "rate_limited", status, err_str
        return "error", status, f"GraphQL error: {err_str}"

    res = classify_api_response(status, parsed, text[:500])
    return res.outcome, res.status_code, res.message


def _replay_wave_with_optional_feed(
    page: Page,
    template: CapturedUnsaveTemplate,
    wave: list[SavedPostRecord],
    next_feed_url: str = "",
) -> tuple[list[tuple[str, int, str]], dict[str, Any] | None]:
    """Replay an unsave wave and optionally fetch the next saved-posts page concurrently."""
    requests_payload = []
    for rec in wave:
        target_url, target_body = template.render_for(rec.media_id, rec.shortcode)
        requests_payload.append({"url": target_url, "body": target_body})

    raw = page.evaluate(
        """async ({ items, method, headers, feedUrl, appId }) => {
            const csrfMatch = document.cookie.match(/(?:^|;\\s*)csrftoken=([^;]+)/);
            const finalHeaders = Object.assign({}, headers);
            if (csrfMatch) {
                finalHeaders['x-csrftoken'] = decodeURIComponent(csrfMatch[1]);
            }
            const unsavePromises = items.map(async ({ url, body }) => {
                try {
                    const res = await fetch(url, {
                        method,
                        credentials: 'include',
                        headers: finalHeaders,
                        body,
                    });
                    const text = await res.text();
                    return { status: res.status, text };
                } catch (err) {
                    return { status: 0, text: String(err) };
                }
            });

            const feedPromise = feedUrl
                ? (async () => {
                    try {
                        const res = await fetch(feedUrl, {
                            method: 'GET',
                            credentials: 'include',
                            headers: {
                                'X-IG-App-ID': appId,
                                'X-Requested-With': 'XMLHttpRequest',
                                'Accept': '*/*',
                            },
                        });
                        const text = await res.text();
                        return { status: res.status, text };
                    } catch (err) {
                        return { status: 0, text: String(err) };
                    }
                })()
                : Promise.resolve(null);

            const [waveResults, feedResult] = await Promise.all([
                Promise.all(unsavePromises),
                feedPromise,
            ]);
            return { waveResults, feedResult };
        }""",
        {
            "items": requests_payload,
            "method": template.method,
            "headers": template.headers,
            "feedUrl": next_feed_url,
            "appId": IG_WEB_APP_ID,
        },
    )

    outcomes = [_parse_replay_response(item) for item in raw.get("waveResults", [])]
    feed_raw = raw.get("feedResult")
    feed_payload: dict[str, Any] | None = None
    if isinstance(feed_raw, dict) and int(feed_raw.get("status", 0)) == 200:
        try:
            obj = json.loads(str(feed_raw.get("text", "")))
            if isinstance(obj, dict):
                feed_payload = obj
        except Exception:
            feed_payload = None
    return outcomes, feed_payload


def _start_background_discovery(page: Page, *, start_max_id: str) -> None:
    """Start a continuous, independent JS discovery loop inside Chrome.

    Keeps paginating `/api/v1/feed/saved/posts/` in the background without
    pausing during unsave waves or cooldowns, pushing raw JSON text so Python
    parses 64-bit media IDs with exact precision.
    """
    page.evaluate(
        """({ startMaxId, appId }) => {
            if (window.__igDiscovery) {
                window.__igDiscovery.stop = true;
            }
            const state = {
                pages: [],
                done: false,
                stop: false,
                error: '',
            };
            window.__igDiscovery = state;

            (async () => {
                let cursor = startMaxId;
                while (!state.stop && cursor) {
                    try {
                        const res = await fetch('/api/v1/feed/saved/posts/?max_id=' + encodeURIComponent(cursor), {
                            method: 'GET',
                            credentials: 'include',
                            headers: {
                                'X-IG-App-ID': appId,
                                'X-Requested-With': 'XMLHttpRequest',
                                'Accept': '*/*',
                            },
                        });
                        const text = await res.text();
                        if (!res.ok) {
                            state.error = `HTTP ${res.status}`;
                            break;
                        }
                        state.pages.push(text);
                        let nextCursor = '';
                        try {
                            const parsed = JSON.parse(text);
                            if (parsed && parsed.more_available && parsed.next_max_id) {
                                nextCursor = String(parsed.next_max_id);
                            }
                        } catch (_) {}
                        cursor = nextCursor;
                        if (cursor && !state.stop) {
                            await new Promise((r) => setTimeout(r, 400));
                        }
                    } catch (err) {
                        state.error = String(err);
                        break;
                    }
                }
                state.done = true;
            })();
        }""",
        {"startMaxId": start_max_id, "appId": IG_WEB_APP_ID},
    )


def _drain_background_discovery(page: Page) -> tuple[list[dict[str, Any]], bool, str]:
    """Drain all newly fetched feed pages buffered by the background JS loop."""
    raw = page.evaluate(
        """() => {
            const s = window.__igDiscovery;
            if (!s) return { pages: [], done: true, error: '' };
            const out = s.pages.splice(0, s.pages.length);
            return { pages: out, done: Boolean(s.done), error: String(s.error || '') };
        }"""
    )
    payloads: list[dict[str, Any]] = []
    for text in raw.get("pages", []):
        try:
            obj = json.loads(str(text))
            if isinstance(obj, dict):
                payloads.append(obj)
        except Exception:
            pass
    return payloads, bool(raw.get("done", True)), str(raw.get("error", ""))


def _stop_background_discovery(page: Page) -> None:
    try:
        page.evaluate("() => { if (window.__igDiscovery) window.__igDiscovery.stop = true; }")
    except Exception:
        pass


def _replay_wave(
    page: Page,
    template: CapturedUnsaveTemplate,
    wave: list[SavedPostRecord],
) -> list[tuple[str, int, str]]:
    """Replay a micro-batch of unsave POSTs concurrently inside Chrome via Promise.all."""
    outcomes, _ = _replay_wave_with_optional_feed(page, template, wave, next_feed_url="")
    return outcomes


def run_fast_capture_replay_unsave(
    page: Page,
    *,
    records: list[SavedPostRecord],
    pacer: Pacer,
    stop: StopController,
    dry_run: bool = False,
    concurrency: int = 5,
) -> dict[str, Any]:
    """Unsave posts at high speed by learning the live unsave request from post #1."""
    concurrency = max(1, int(concurrency))
    total = len(records)
    if dry_run or total == 0:
        emit_progress(100.0, f"Dry run complete: {total} posts queued to unsave")
        return {
            "mode": "fast-replay",
            "dry_run": dry_run,
            "discovered": total,
            "unsaved": 0,
            "skipped": 0,
            "failed": 0,
            "stopped_reason": "dry_run" if dry_run else "no_posts",
        }

    unsaved = 0
    skipped = 0
    failed = 0
    template: CapturedUnsaveTemplate | None = None
    start_idx = 0

    print(
        "[igunsaver] Learning Instagram's live unsave request from the first post (one-time)...",
        flush=True,
    )

    # Try up to 3 posts to capture a live unsave request (in case #1 was deleted/already unsaved)
    for i in range(min(3, total)):
        if stop.stopped:
            break
        rec = records[i]
        tpl, status = _capture_template_from_first_post(page, rec, stop)
        start_idx = i + 1

        if status.startswith("rate_limit:"):
            reason = f"Instagram rate-limit dialog detected ('{status}'); stopping safely."
            rec.status = "failed"
            rec.error = reason
            failed += 1
            stop.request_stop(reason)
            return {
                "mode": "fast-replay",
                "dry_run": False,
                "discovered": total,
                "unsaved": unsaved,
                "skipped": skipped,
                "failed": failed,
                "stopped_reason": reason,
            }

        if status in ("unavailable", "already_unsaved", "missing_url"):
            rec.status = "skipped"
            rec.error = f"Skipped during capture ({status})"
            skipped += 1
            continue

        if tpl is not None:
            template = tpl
            rec.status = "unsaved"
            rec.processed_at = datetime.now(timezone.utc).isoformat()
            unsaved += 1
            print(
                f"[igunsaver] [{start_idx}/{total}] Captured live unsave mutation ({tpl.url}) "
                f"and unsaved {rec.shortcode or rec.media_id}! Replaying fast for remaining posts...",
                flush=True,
            )
            emit_progress((start_idx / total) * 100.0, f"Unsaved {unsaved}/{total} posts")
            emit_metric({"unsaved": unsaved, "failed": failed, "remaining": total - start_idx})
            break

        # Clicked Remove successfully, but no matching POST was captured
        rec.status = "unsaved"
        rec.processed_at = datetime.now(timezone.utc).isoformat()
        unsaved += 1
        print(
            f"[igunsaver] [{start_idx}/{total}] Unsaved {rec.shortcode or rec.media_id}, "
            "but could not capture replayable request; falling back to direct post clicks.",
            flush=True,
        )
        break

    if stop.stopped:
        return {
            "mode": "fast-replay",
            "dry_run": False,
            "discovered": total,
            "unsaved": unsaved,
            "skipped": skipped,
            "failed": failed,
            "stopped_reason": stop.reason or "stopped",
        }

    remaining = records[start_idx:]
    if not remaining:
        emit_progress(100.0, f"Done: unsaved {unsaved}/{total} posts")
        return {
            "mode": "fast-replay",
            "dry_run": False,
            "discovered": total,
            "unsaved": unsaved,
            "skipped": skipped,
            "failed": failed,
            "stopped_reason": "completed",
        }

    # If capture didn't yield a template, fall back cleanly to direct post clicks
    if template is None:
        fallback = run_direct_post_unsave(
            page,
            records=remaining,
            pacer=pacer,
            stop=stop,
            dry_run=False,
        )
        return {
            "mode": "api+direct-ui",
            "dry_run": False,
            "discovered": total,
            "unsaved": unsaved + int(fallback.get("unsaved", 0)),
            "skipped": skipped + int(fallback.get("skipped", 0)),
            "failed": failed + int(fallback.get("failed", 0)),
            "stopped_reason": fallback.get("stopped_reason", "completed"),
        }

    # Fast concurrent wave replay loop — zero page loads!
    stopped_reason = "completed"
    consecutive_fail_pauses = 0
    processed = start_idx
    batch_unsaved = 0  # counts unsaves in the current batch; resets after any pause

    pos = 0
    while pos < len(remaining) and not stop.stopped:
        wave = remaining[pos : pos + concurrency]
        pos += len(wave)

        # Apply batch cooldown if current batch reached batch_size, else normal wave delay
        if pacer.config.batch_pause > 0 and batch_unsaved >= pacer.config.batch_size:
            batch_unsaved = 0
            pause = pacer.config.batch_pause
            print(f"[igunsaver] Batch cooldown after {unsaved} unsaves ({pause:.0f}s)...", flush=True)
            emit_progress(
                min(100.0, (processed / total) * 100.0),
                f"Batch cooldown ({pause:.0f}s)...",
            )
            if not stop.sleep(pause):
                stopped_reason = stop.reason or "stopped"
                break
        else:
            delay = pacer.next_action_delay()
            if not stop.sleep(delay):
                stopped_reason = stop.reason or "stopped"
                break

        pending_wave = list(wave)
        while pending_wave and not stop.stopped:
            outcomes = _replay_wave(page, template, pending_wave)
            retry_wave: list[SavedPostRecord] = []
            failure_reason = ""
            wave_ok = 0

            for rec, (outcome, status_code, msg) in zip(pending_wave, outcomes):
                if outcome == "ok":
                    rec.status = "unsaved"
                    rec.processed_at = datetime.now(timezone.utc).isoformat()
                    unsaved += 1
                    batch_unsaved += 1
                    processed += 1
                    wave_ok += 1
                elif outcome in ("challenge", "login_required"):
                    rec.status = "failed"
                    rec.error = f"{outcome}: {msg}"
                    failed += 1
                    processed += 1
                    stopped_reason = f"Stopped due to {outcome}: {msg}"
                    print(f"[igunsaver] {stopped_reason}", flush=True)
                    stop.request_stop(stopped_reason)
                else:
                    # Any rate limit or error triggers immediate fail-pause + fresh batch
                    retry_wave.append(rec)
                    failure_reason = msg or f"HTTP {status_code}"

            pct = min(100.0, (processed / total) * 100.0)
            if wave_ok:
                consecutive_fail_pauses = 0
                print(
                    f"[igunsaver] [{processed}/{total}] Unsaved wave of {wave_ok}/{len(pending_wave)} "
                    f"(total unsaved: {unsaved})",
                    flush=True,
                )
            emit_progress(pct, f"Unsaved {unsaved}/{total} posts (concurrency={concurrency})")
            emit_metric({"unsaved": unsaved, "failed": failed, "remaining": max(0, total - processed)})

            if stop.stopped:
                break

            if retry_wave:
                consecutive_fail_pauses += 1
                if consecutive_fail_pauses > pacer.config.max_fail_pauses:
                    for rec in retry_wave:
                        rec.status = "failed"
                        rec.error = f"Failed after {pacer.config.max_fail_pauses} pause(s): {failure_reason}"
                        rec.processed_at = datetime.now(timezone.utc).isoformat()
                        failed += 1
                        processed += 1
                    stopped_reason = (
                        f"Stopped after {pacer.config.max_fail_pauses} consecutive fail-pauses ({failure_reason})."
                    )
                    print(f"[igunsaver] {stopped_reason}", flush=True)
                    stop.request_stop(stopped_reason)
                    break

                pause_sec = pacer.config.fail_pause
                # Start a fresh batch after the pause
                batch_unsaved = 0
                print(
                    f"[igunsaver] Failure detected on {len(retry_wave)} post(s) ({failure_reason}). "
                    f"Pausing {pause_sec:.0f}s right away before starting a fresh batch "
                    f"({consecutive_fail_pauses}/{pacer.config.max_fail_pauses})...",
                    flush=True,
                )
                emit_progress(pct, f"Failure detected — pausing {pause_sec:.0f}s before new batch...")
                if not stop.sleep(pause_sec):
                    stopped_reason = stop.reason or "stopped"
                    break
                pending_wave = retry_wave
            else:
                break

    if not stop.stopped:
        emit_progress(100.0, f"Done: unsaved {unsaved}/{total} posts")

    return {
        "mode": f"fast-replay(x{concurrency})",
        "dry_run": False,
        "discovered": total,
        "unsaved": unsaved,
        "skipped": skipped,
        "failed": failed,
        "stopped_reason": stopped_reason,
    }


def run_streaming_capture_replay_unsave(
    page: Page,
    *,
    first_page_data: dict[str, Any],
    filter_cfg: FilterConfig,
    max_posts: int,
    pacer: Pacer,
    stop: StopController,
    concurrency: int = 5,
    start_threshold: int = 40,
) -> tuple[list[SavedPostRecord], dict[str, Any]]:
    """Start deleting as soon as 40+ posts are discovered, then discover & delete concurrently."""
    concurrency = max(1, int(concurrency))
    target_warmup = min(start_threshold, max_posts) if max_posts > 0 else start_threshold

    inc_filter = IncrementalFilter(filter_cfg, max_posts=max_posts)
    all_discovered: list[SavedPostRecord] = []
    seen_ids: set[str] = set()
    queue: deque[SavedPostRecord] = deque()
    pages_fetched = 0
    next_max_id: str | None = None
    more_available = True

    def _ingest_page(payload: dict[str, Any]) -> int:
        nonlocal pages_fetched, next_max_id, more_available
        pages_fetched += 1
        batch, next_max_id, more_available = parse_saved_feed_page(payload)
        fresh: list[SavedPostRecord] = []
        for rec in batch:
            if rec.media_id not in seen_ids:
                seen_ids.add(rec.media_id)
                all_discovered.append(rec)
                fresh.append(rec)
        accepted = inc_filter.feed(fresh)
        queue.extend(accepted)
        if len(fresh) == 0:
            more_available = False
        return len(accepted)

    # 1. Warm-up discovery until we have 40+ deletable posts (or reach feed end / max_posts)
    _ingest_page(first_page_data)
    print(
        f"[igunsaver] Discovered {len(all_discovered)} saved posts "
        f"(queued: {len(queue)}, page {pages_fetched})...",
        flush=True,
    )
    emit_metric({"discovered": len(all_discovered), "remaining": len(queue)})

    while (
        not stop.stopped
        and more_available
        and not inc_filter.reached_limit
        and len(queue) < target_warmup
    ):
        url = "/api/v1/feed/saved/posts/" + (f"?max_id={next_max_id}" if next_max_id else "")
        res = _in_browser_fetch(page, url, method="GET")
        if res.outcome != "ok" or not isinstance(res.data, dict):
            print(
                f"[igunsaver] Stopped initial discovery on page {pages_fetched + 1}: "
                f"{res.outcome} ({res.message})",
                flush=True,
            )
            more_available = False
            break
        _ingest_page(res.data)
        print(
            f"[igunsaver] Discovered {len(all_discovered)} saved posts "
            f"(queued: {len(queue)}, page {pages_fetched})...",
            flush=True,
        )
        emit_metric({"discovered": len(all_discovered), "remaining": len(queue)})
        if len(queue) < target_warmup and more_available and not inc_filter.reached_limit:
            stop.sleep(0.6)

    if filter_cfg.start_from and not inc_filter.start_from_found:
        msg = (
            f"Could not find --start-from post '{filter_cfg.start_from}' in your saved posts. "
            "Stopping without unsaving anything for safety."
        )
        print(f"[igunsaver] {msg}", flush=True)
        return all_discovered, {
            "mode": f"streaming-replay(x{concurrency})",
            "dry_run": False,
            "discovered": len(all_discovered),
            "queued": 0,
            "skipped": len(inc_filter.skipped_records),
            "unsaved": 0,
            "failed": 0,
            "stopped_reason": "start_from_not_found",
        }

    if not queue:
        emit_progress(100.0, "No matching saved posts to unsave.")
        return all_discovered, {
            "mode": f"streaming-replay(x{concurrency})",
            "dry_run": False,
            "discovered": len(all_discovered),
            "queued": 0,
            "skipped": len(inc_filter.skipped_records),
            "unsaved": 0,
            "failed": 0,
            "stopped_reason": "no_posts",
        }

    print(
        f"[igunsaver] Queue ready ({len(queue)} posts queued; more_available={more_available}) — "
        "starting deletion now and discovering remaining posts concurrently!",
        flush=True,
    )

    # 2. Capture live unsave mutation from the first queued post
    unsaved = 0
    extra_skipped = 0
    failed = 0
    template: CapturedUnsaveTemplate | None = None

    for _ in range(min(3, len(queue))):
        if stop.stopped or not queue:
            break
        rec = queue.popleft()
        tpl, status = _capture_template_from_first_post(page, rec, stop)

        if status.startswith("rate_limit:"):
            reason = f"Instagram rate-limit dialog detected ('{status}'); stopping safely."
            rec.status = "failed"
            rec.error = reason
            failed += 1
            stop.request_stop(reason)
            return all_discovered, {
                "mode": f"streaming-replay(x{concurrency})",
                "dry_run": False,
                "discovered": len(all_discovered),
                "queued": inc_filter.queued_count,
                "skipped": len(inc_filter.skipped_records) + extra_skipped,
                "unsaved": unsaved,
                "failed": failed,
                "stopped_reason": reason,
            }

        if status in ("unavailable", "already_unsaved", "missing_url"):
            rec.status = "skipped"
            rec.error = f"Skipped during capture ({status})"
            extra_skipped += 1
            continue

        rec.status = "unsaved"
        rec.processed_at = datetime.now(timezone.utc).isoformat()
        unsaved += 1
        if tpl is not None:
            template = tpl
            print(
                f"[igunsaver] Captured live unsave mutation ({tpl.url}) and unsaved "
                f"{rec.shortcode or rec.media_id}! Streaming waves of {concurrency}...",
                flush=True,
            )
            emit_metric({"discovered": len(all_discovered), "unsaved": unsaved, "failed": failed, "remaining": len(queue)})
            break
        print(
            f"[igunsaver] Unsaved {rec.shortcode or rec.media_id}, but could not capture replayable request; "
            "falling back to direct post clicks for queued posts.",
            flush=True,
        )
        break

    if stop.stopped:
        return all_discovered, {
            "mode": f"streaming-replay(x{concurrency})",
            "dry_run": False,
            "discovered": len(all_discovered),
            "queued": inc_filter.queued_count,
            "skipped": len(inc_filter.skipped_records) + extra_skipped,
            "unsaved": unsaved,
            "failed": failed,
            "stopped_reason": stop.reason or "stopped",
        }

    if template is None:
        fallback = run_direct_post_unsave(
            page,
            records=list(queue),
            pacer=pacer,
            stop=stop,
            dry_run=False,
        )
        return all_discovered, {
            "mode": "api+direct-ui",
            "dry_run": False,
            "discovered": len(all_discovered),
            "queued": inc_filter.queued_count,
            "skipped": len(inc_filter.skipped_records) + extra_skipped + int(fallback.get("skipped", 0)),
            "unsaved": unsaved + int(fallback.get("unsaved", 0)),
            "failed": failed + int(fallback.get("failed", 0)),
            "stopped_reason": fallback.get("stopped_reason", "completed"),
        }

    # 3. Launch continuous background discovery loop in Chrome (never pauses during deletion/cooldowns!)
    bg_running = False
    if more_available and next_max_id and not inc_filter.reached_limit:
        _start_background_discovery(page, start_max_id=next_max_id)
        bg_running = True
        print("[igunsaver] Background discovery running continuously while deleting waves...", flush=True)

    def _drain_bg() -> None:
        nonlocal bg_running, more_available
        if not bg_running:
            return
        payloads, done, err = _drain_background_discovery(page)
        total_added = 0
        for payload in payloads:
            total_added += _ingest_page(payload)
        if total_added:
            print(
                f"[igunsaver] Background discovered +{total_added} posts "
                f"(total discovered: {len(all_discovered)}, queue: {len(queue)})",
                flush=True,
            )
            emit_metric(
                {
                    "discovered": len(all_discovered),
                    "unsaved": unsaved,
                    "failed": failed,
                    "remaining": len(queue),
                }
            )
        if inc_filter.reached_limit:
            _stop_background_discovery(page)
            bg_running = False
            more_available = False
        elif done:
            bg_running = False
            more_available = False
            if err:
                print(f"[igunsaver] Background discovery ended ({err}).", flush=True)
            else:
                print(
                    f"[igunsaver] Background discovery finished all {len(all_discovered)} saved posts!",
                    flush=True,
                )

    def _sleep_while_draining(seconds: float) -> bool:
        """Sleep for `seconds` while continuing to ingest background-discovered pages."""
        remaining_sec = seconds
        while remaining_sec > 0 and not stop.stopped:
            step = min(1.0, remaining_sec)
            if not stop.sleep(step):
                return False
            remaining_sec -= step
            _drain_bg()
        return not stop.stopped

    stopped_reason = "completed"
    consecutive_fail_pauses = 0
    batch_unsaved = 0

    try:
        while not stop.stopped:
            _drain_bg()
            if not queue:
                if bg_running:
                    if not stop.sleep(0.3):
                        stopped_reason = stop.reason or "stopped"
                        break
                    continue
                break

            wave: list[SavedPostRecord] = []
            while queue and len(wave) < concurrency:
                wave.append(queue.popleft())

            # Batch cooldown vs normal wave delay (background discovery keeps running!)
            if pacer.config.batch_pause > 0 and batch_unsaved >= pacer.config.batch_size:
                batch_unsaved = 0
                pause = pacer.config.batch_pause
                print(f"[igunsaver] Batch cooldown after {unsaved} unsaves ({pause:.0f}s)...", flush=True)
                emit_progress(
                    min(99.0, (unsaved / max(1, inc_filter.queued_count)) * 100.0),
                    f"Batch cooldown ({pause:.0f}s)...",
                )
                if not _sleep_while_draining(pause):
                    stopped_reason = stop.reason or "stopped"
                    break
            else:
                if not _sleep_while_draining(pacer.next_action_delay()):
                    stopped_reason = stop.reason or "stopped"
                    break

            pending_wave = list(wave)
            while pending_wave and not stop.stopped:
                outcomes = _replay_wave(page, template, pending_wave)
                _drain_bg()

                retry_wave: list[SavedPostRecord] = []
                failure_reason = ""
                wave_ok = 0

                for rec, (outcome, status_code, msg) in zip(pending_wave, outcomes):
                    if outcome == "ok":
                        rec.status = "unsaved"
                        rec.processed_at = datetime.now(timezone.utc).isoformat()
                        unsaved += 1
                        batch_unsaved += 1
                        wave_ok += 1
                    elif outcome in ("challenge", "login_required"):
                        rec.status = "failed"
                        rec.error = f"{outcome}: {msg}"
                        failed += 1
                        stopped_reason = f"Stopped due to {outcome}: {msg}"
                        print(f"[igunsaver] {stopped_reason}", flush=True)
                        stop.request_stop(stopped_reason)
                    else:
                        retry_wave.append(rec)
                        failure_reason = msg or f"HTTP {status_code}"

                denom = max_posts if max_posts > 0 else max(1, inc_filter.queued_count)
                pct = min(99.0 if bg_running else 100.0, (unsaved / max(1, denom)) * 100.0)
                if wave_ok:
                    consecutive_fail_pauses = 0
                    print(
                        f"[igunsaver] Unsaved wave of {wave_ok}/{len(pending_wave)} "
                        f"(total unsaved: {unsaved}, discovered: {len(all_discovered)}, queue: {len(queue)})",
                        flush=True,
                    )
                emit_progress(pct, f"Unsaved {unsaved} posts (discovered {len(all_discovered)}, queue {len(queue)})")
                emit_metric(
                    {
                        "discovered": len(all_discovered),
                        "unsaved": unsaved,
                        "failed": failed,
                        "remaining": len(queue) + len(retry_wave),
                    }
                )

                if stop.stopped:
                    break

                if retry_wave:
                    consecutive_fail_pauses += 1
                    if consecutive_fail_pauses > pacer.config.max_fail_pauses:
                        for rec in retry_wave:
                            rec.status = "failed"
                            rec.error = f"Failed after {pacer.config.max_fail_pauses} pause(s): {failure_reason}"
                            rec.processed_at = datetime.now(timezone.utc).isoformat()
                            failed += 1
                        stopped_reason = (
                            f"Stopped after {pacer.config.max_fail_pauses} consecutive fail-pauses ({failure_reason})."
                        )
                        print(f"[igunsaver] {stopped_reason}", flush=True)
                        stop.request_stop(stopped_reason)
                        break

                    pause_sec = pacer.config.fail_pause
                    batch_unsaved = 0
                    print(
                        f"[igunsaver] Failure detected on {len(retry_wave)} post(s) ({failure_reason}). "
                        f"Pausing {pause_sec:.0f}s right away before starting a fresh batch "
                        f"({consecutive_fail_pauses}/{pacer.config.max_fail_pauses})...",
                        flush=True,
                    )
                    emit_progress(pct, f"Failure detected — pausing {pause_sec:.0f}s before new batch...")
                    if not _sleep_while_draining(pause_sec):
                        stopped_reason = stop.reason or "stopped"
                        break
                    pending_wave = retry_wave
                else:
                    break
    finally:
        _stop_background_discovery(page)

    if not stop.stopped:
        emit_progress(100.0, f"Done: unsaved {unsaved} posts (discovered {len(all_discovered)})")

    return all_discovered, {
        "mode": f"streaming-replay(x{concurrency})",
        "dry_run": False,
        "discovered": len(all_discovered),
        "queued": inc_filter.queued_count,
        "skipped": len(inc_filter.skipped_records) + extra_skipped,
        "unsaved": unsaved,
        "failed": failed,
        "stopped_reason": stopped_reason,
    }
