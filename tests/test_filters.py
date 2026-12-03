"""Unit tests for post keep-lists and start-point filters."""

from __future__ import annotations

import json
from pathlib import Path

from igunsaver.filters import (
    FilterConfig,
    IncrementalFilter,
    apply_filters,
    load_keep_tokens_from_file,
    normalize_post_token,
    parse_author_list,
    parse_csv_tokens,
)
from igunsaver.homemade_io import SavedPostRecord


def _make_records() -> list[SavedPostRecord]:
    return [
        SavedPostRecord(media_id="101", shortcode="AAA", url="https://www.instagram.com/p/AAA/", owner_username="alice"),
        SavedPostRecord(media_id="102", shortcode="BBB", url="https://www.instagram.com/p/BBB/", owner_username="nasa"),
        SavedPostRecord(media_id="103", shortcode="CCC", url="https://www.instagram.com/p/CCC/", owner_username="bob"),
        SavedPostRecord(media_id="104", shortcode="DDD", url="https://www.instagram.com/p/DDD/", owner_username="carol"),
        SavedPostRecord(media_id="105", shortcode="EEE", url="https://www.instagram.com/p/EEE/", owner_username="dave"),
    ]


def test_normalize_post_token() -> None:
    assert normalize_post_token("https://www.instagram.com/p/CxYz123/?igsh=abc") == "CxYz123"
    assert normalize_post_token("https://www.instagram.com/reel/Reel999/") == "Reel999"
    assert normalize_post_token("/p/Short1/") == "Short1"
    assert normalize_post_token("31234567890_99999") == "31234567890"
    assert normalize_post_token("  PlainCode  ") == "PlainCode"


def test_load_keep_tokens_from_files(tmp_path: Path) -> None:
    txt = tmp_path / "keep.txt"
    txt.write_text("# comment\nhttps://www.instagram.com/p/AAA/\nBBB, 103\n", encoding="utf-8")
    assert load_keep_tokens_from_file(txt) == {"AAA", "BBB", "103"}

    csv_file = tmp_path / "keep.csv"
    csv_file.write_text("shortcode,url\nCCC,https://www.instagram.com/p/CCC/\n", encoding="utf-8")
    assert load_keep_tokens_from_file(csv_file) == {"CCC"}

    json_file = tmp_path / "keep.json"
    json_file.write_text(
        json.dumps({"posts": [{"shortcode": "DDD", "media_id": "104"}]}),
        encoding="utf-8",
    )
    assert load_keep_tokens_from_file(json_file) == {"DDD", "104"}


def test_apply_filters_skip_first_and_keep_lists() -> None:
    cfg = FilterConfig(
        skip_first=1,
        keep_tokens=parse_csv_tokens("https://www.instagram.com/p/DDD/"),
        keep_authors=parse_author_list("@NASA"),
    )
    to_unsave, skipped, found = apply_filters(_make_records(), cfg, max_posts=10)
    assert found is True
    assert [r.shortcode for r in to_unsave] == ["CCC", "EEE"]
    assert {r.shortcode for r in skipped} == {"AAA", "BBB", "DDD"}
    assert all(r.status == "skipped" for r in skipped)


def test_apply_filters_start_from_and_max_posts() -> None:
    cfg = FilterConfig(start_from="https://www.instagram.com/p/CCC/")
    to_unsave, skipped, found = apply_filters(_make_records(), cfg, max_posts=2)
    assert found is True
    assert [r.shortcode for r in to_unsave] == ["CCC", "DDD"]
    assert [r.shortcode for r in skipped] == ["AAA", "BBB", "EEE"]


def test_apply_filters_start_from_missing() -> None:
    cfg = FilterConfig(start_from="DOES_NOT_EXIST")
    to_unsave, skipped, found = apply_filters(_make_records(), cfg, max_posts=10)
    assert found is False
    assert to_unsave == []
    assert len(skipped) == 5


def test_apply_filters_oldest_first() -> None:
    cfg = FilterConfig(oldest_first=True, skip_first=1)
    to_unsave, skipped, found = apply_filters(_make_records(), cfg, max_posts=2)
    assert found is True
    # Reversed order: EEE (skipped), DDD, CCC, BBB (deferred), AAA (deferred)
    assert [r.shortcode for r in to_unsave] == ["DDD", "CCC"]
    assert skipped[0].shortcode == "EEE"


def test_incremental_filter_matches_batch_filter() -> None:
    cfg = FilterConfig(
        skip_first=1,
        keep_tokens=parse_csv_tokens("DDD"),
        keep_authors=parse_author_list("nasa"),
    )
    recs = _make_records()
    inc = IncrementalFilter(cfg, max_posts=1)
    # Feed in two pages
    p1 = inc.feed(recs[:3])
    p2 = inc.feed(recs[3:])
    assert [r.shortcode for r in (p1 + p2)] == ["CCC"]
    assert inc.reached_limit is True
    assert {r.shortcode for r in inc.skipped_records} == {"AAA", "BBB", "DDD", "EEE"}
