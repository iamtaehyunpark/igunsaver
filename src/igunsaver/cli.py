"""CLI entry point for igunsaver."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

from .api_unsaver import fetch_saved_posts, probe_saved_feed
from .browser import default_profile_dir, detect_username, ensure_logged_in, launch_browser_context
from .filters import (
    FilterConfig,
    apply_filters,
    load_keep_tokens_from_file,
    parse_author_list,
    parse_csv_tokens,
)
from .homemade_io import SavedPostRecord, emit_progress, export_records, get_output_dir
from .pacer import Pacer, PacingConfig, StopController
from .replay_unsaver import run_fast_capture_replay_unsave, run_streaming_capture_replay_unsave
from .ui_unsaver import run_ui_unsave


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="igunsaver",
        description=(
            "Safely unsave Instagram saved posts using a real Chrome session with "
            "human-like pacing, batch cooldowns, start-point & keep-list filters, "
            "automatic rate-limit protection, and JSON/CSV backup export."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "api", "ui"),
        default="auto",
        help="auto (default): probe in-browser API and fall back to UI clicks; api: in-browser fetch only; ui: DOM clicks only.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List saved posts, preview what would be kept vs unsaved, and export a JSON/CSV backup without unsaving anything.",
    )
    parser.add_argument(
        "--max-posts",
        type=int,
        default=250,
        help="Maximum posts to unsave in this session (0 = unlimited; default: 250).",
    )
    parser.add_argument(
        "--skip-first",
        type=int,
        default=0,
        help="Skip the first N saved posts (e.g., keep your 20 newest saves and start deleting from #21).",
    )
    parser.add_argument(
        "--start-from",
        type=str,
        default="",
        help="Instagram post URL, shortcode, or media ID to start deleting from (everything before it is kept).",
    )
    parser.add_argument(
        "--oldest-first",
        action="store_true",
        help="Start deleting from your oldest saved posts first instead of newest (API mode).",
    )
    parser.add_argument(
        "--keep-posts",
        type=str,
        default="",
        help="Comma-separated post URLs, shortcodes, or media IDs to NEVER delete.",
    )
    parser.add_argument(
        "--keep-file",
        type=str,
        default="",
        help="Path to a .txt, .csv, or .json file listing post URLs/shortcodes/IDs to NEVER delete.",
    )
    parser.add_argument(
        "--keep-authors",
        type=str,
        default="",
        help="Comma-separated Instagram usernames (with or without @) whose posts should NEVER be deleted (API mode).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=5,
        help="How many posts to unsave simultaneously per wave in fast replay mode (1-15; default: 5).",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=0.8,
        help="Minimum random delay in seconds between unsaves (default: 0.8).",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=1.8,
        help="Maximum random delay in seconds between unsaves (default: 1.8).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=50,
        help="Pause for a cooldown after this many unsaves (default: 50).",
    )
    parser.add_argument(
        "--batch-pause",
        type=float,
        default=20.0,
        help="Cooldown duration in seconds at each batch boundary (default: 20).",
    )
    parser.add_argument(
        "--fail-pause",
        type=float,
        default=120.0,
        help="Seconds to pause immediately when a wave fails, before starting a fresh batch (default: 120).",
    )
    parser.add_argument(
        "--max-fail-pauses",
        type=int,
        default=5,
        help="Max consecutive fail-pause cycles before stopping (resets when a wave succeeds; default: 5).",
    )
    parser.add_argument(
        "--username",
        type=str,
        default="",
        help="Optional Instagram username (auto-detected if omitted; used in UI mode).",
    )
    parser.add_argument(
        "--profile-dir",
        type=str,
        default="",
        help="Chrome user data dir for persistent login session (default: ~/.igunsaver/chrome-profile).",
    )
    parser.add_argument(
        "--login-timeout",
        type=int,
        default=300,
        help="Seconds to wait for manual login if not already signed in (default: 300).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chrome headless (not recommended; only works if already logged in).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        pacing_cfg = PacingConfig(
            min_delay=args.min_delay,
            max_delay=args.max_delay,
            batch_size=args.batch_size,
            batch_pause=args.batch_pause,
            fail_pause=args.fail_pause,
            max_fail_pauses=args.max_fail_pauses,
        )
        pacing_cfg.validate()

        keep_tokens = parse_csv_tokens(args.keep_posts)
        if args.keep_file.strip():
            keep_tokens.update(load_keep_tokens_from_file(Path(args.keep_file).expanduser().resolve()))

        filter_cfg = FilterConfig(
            skip_first=args.skip_first,
            start_from=args.start_from,
            oldest_first=args.oldest_first,
            keep_tokens=keep_tokens,
            keep_authors=parse_author_list(args.keep_authors),
        )
    except (ValueError, FileNotFoundError) as exc:
        parser.error(str(exc))

    stop = StopController()
    stop.install_signal_handlers()

    def _on_wait(seconds: float, msg: str) -> None:
        if seconds >= 10.0:
            print(f"[igunsaver] {msg}...", flush=True)

    pacer = Pacer(pacing_cfg, stop, on_wait=_on_wait)
    output_dir = get_output_dir()
    profile_dir = Path(args.profile_dir).expanduser().resolve() if args.profile_dir else default_profile_dir()

    print(
        f"[igunsaver] Mode: {args.mode} | Dry run: {args.dry_run} | Max posts: {args.max_posts} | "
        f"Skip first: {filter_cfg.skip_first} | Oldest first: {filter_cfg.oldest_first}",
        flush=True,
    )
    if filter_cfg.start_from:
        print(f"[igunsaver] Start from post: {filter_cfg.start_from}", flush=True)
    if filter_cfg.keep_tokens:
        print(f"[igunsaver] Keep-list size: {len(filter_cfg.keep_tokens)} post(s)", flush=True)
    if filter_cfg.keep_authors:
        print(f"[igunsaver] Keep authors: {', '.join(sorted(filter_cfg.keep_authors))}", flush=True)
    print(f"[igunsaver] Profile dir: {profile_dir}", flush=True)
    print(f"[igunsaver] Output dir:  {output_dir}", flush=True)
    emit_progress(2.0, "Launching Chrome browser...")

    records: list[SavedPostRecord] = []
    summary: dict[str, object] = {}

    with sync_playwright() as pw:
        context = launch_browser_context(pw, profile_dir=profile_dir, headless=args.headless)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            emit_progress(5.0, "Checking Instagram login session...")
            if not ensure_logged_in(context, page, timeout_seconds=args.login_timeout, stop=stop):
                print("[igunsaver] Timed out or stopped waiting for Instagram login.", file=sys.stderr, flush=True)
                return 1

            username = args.username.strip() or detect_username(page)
            if username:
                print(f"[igunsaver] Logged in as @{username}", flush=True)

            use_api = False
            first_page_data = None

            if args.mode in ("auto", "api"):
                emit_progress(10.0, "Probing Instagram saved posts feed...")
                probe = probe_saved_feed(page)
                if probe.outcome == "ok":
                    use_api = True
                    first_page_data = probe.data
                    print("[igunsaver] In-browser API feed probe succeeded.", flush=True)
                elif args.mode == "api":
                    print(
                        f"[igunsaver] API mode failed probe: {probe.outcome} ({probe.message}). "
                        "Try --mode ui instead.",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 2
                else:
                    print(
                        f"[igunsaver] In-browser API probe unavailable ({probe.outcome}: {probe.message}); "
                        "falling back to UI mode.",
                        flush=True,
                    )

            if use_api:
                can_stream = (not args.dry_run) and (not filter_cfg.oldest_first) and isinstance(first_page_data, dict)
                if can_stream:
                    emit_progress(12.0, "Warming up discovery (starts deleting at 40+ posts)...")
                    records, summary = run_streaming_capture_replay_unsave(
                        page,
                        first_page_data=first_page_data,
                        filter_cfg=filter_cfg,
                        max_posts=args.max_posts,
                        pacer=pacer,
                        stop=stop,
                        concurrency=max(1, min(15, args.concurrency)),
                        start_threshold=40,
                    )
                    if summary.get("stopped_reason") == "start_from_not_found":
                        return 2
                else:
                    emit_progress(15.0, "Fetching saved posts list...")
                    need_full_scan = bool(
                        filter_cfg.oldest_first
                        or filter_cfg.start_from
                        or filter_cfg.keep_tokens
                        or filter_cfg.keep_authors
                    )
                    fetch_limit = (
                        0
                        if (need_full_scan or args.max_posts == 0)
                        else (filter_cfg.skip_first + args.max_posts)
                    )
                    all_records, fetch_reason = fetch_saved_posts(
                        page,
                        max_posts=fetch_limit,
                        stop=stop,
                        first_page_data=first_page_data,
                    )
                    print(f"[igunsaver] Found {len(all_records)} saved posts ({fetch_reason}).", flush=True)

                    if all_records:
                        backup_json, backup_csv = export_records(
                            all_records,
                            output_dir=output_dir,
                            prefix="saved_posts_backup",
                            summary={"stage": "pre_unsave_backup", "count": len(all_records)},
                        )
                        print(f"[igunsaver] Saved backup to {backup_json} and {backup_csv}", flush=True)

                    to_unsave, skipped_records, start_from_found = apply_filters(
                        all_records,
                        filter_cfg,
                        max_posts=args.max_posts,
                    )
                    records = skipped_records + to_unsave

                    if filter_cfg.start_from and not start_from_found:
                        msg = (
                            f"Could not find --start-from post '{filter_cfg.start_from}' in your saved posts. "
                            "Stopping without unsaving anything for safety."
                        )
                        print(f"[igunsaver] {msg}", file=sys.stderr, flush=True)
                        summary = {
                            "mode": "api",
                            "dry_run": args.dry_run,
                            "discovered": len(all_records),
                            "queued": 0,
                            "skipped": len(skipped_records),
                            "unsaved": 0,
                            "failed": 0,
                            "stopped_reason": "start_from_not_found",
                        }
                        return 2

                    print(
                        f"[igunsaver] After filters: {len(to_unsave)} queued to unsave, "
                        f"{len(skipped_records)} kept/skipped.",
                        flush=True,
                    )

                    summary = run_fast_capture_replay_unsave(
                        page,
                        records=to_unsave,
                        pacer=pacer,
                        stop=stop,
                        dry_run=args.dry_run,
                        concurrency=max(1, min(15, args.concurrency)),
                    )
                    summary["discovered"] = len(all_records)
                    summary["skipped"] = len(skipped_records) + int(summary.get("skipped", 0))
                    summary["queued"] = len(to_unsave)
            else:
                records, summary = run_ui_unsave(
                    page,
                    username=username,
                    max_posts=args.max_posts,
                    pacer=pacer,
                    stop=stop,
                    dry_run=args.dry_run,
                    filters=filter_cfg,
                )
        finally:
            try:
                context.close()
            except Exception:
                pass

    if records or summary:
        prefix = "dry_run_saved_posts" if args.dry_run else "unsave_report"
        json_path, csv_path = export_records(records, output_dir=output_dir, prefix=prefix, summary=summary)
        print(f"\n[igunsaver] Report written to:\n  - {json_path}\n  - {csv_path}", flush=True)

    print(
        f"[igunsaver] Summary: mode={summary.get('mode')} discovered={summary.get('discovered', 0)} "
        f"skipped={summary.get('skipped', 0)} unsaved={summary.get('unsaved', 0)} "
        f"failed={summary.get('failed', 0)} reason={summary.get('stopped_reason', 'done')}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
