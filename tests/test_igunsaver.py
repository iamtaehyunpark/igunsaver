"""Unit tests for igunsaver core logic."""

from __future__ import annotations

import csv
import json
import random
from pathlib import Path

import pytest

from igunsaver.api_unsaver import classify_api_response, parse_saved_feed_page
from igunsaver.cli import build_parser
from igunsaver.homemade_io import SavedPostRecord, export_records
from igunsaver.pacer import Pacer, PacingConfig, StopController
from igunsaver.replay_unsaver import (
    CapturedUnsaveTemplate,
    _parse_replay_response,
    filter_replay_headers,
    is_matching_unsave_request,
)


def test_classify_api_response_outcomes() -> None:
    assert classify_api_response(200, {"status": "ok"}).outcome == "ok"
    assert classify_api_response(429, {"message": "Please wait a few minutes"}).outcome == "rate_limited"
    assert classify_api_response(400, {"message": "feedback_required"}).outcome == "rate_limited"
    assert classify_api_response(400, {"message": "challenge_required"}).outcome == "challenge"
    assert classify_api_response(401, {"message": "login_required"}).outcome == "login_required"
    assert classify_api_response(404, {}).outcome == "not_found"
    assert classify_api_response(500, {"message": "server error"}).outcome == "error"


def test_parse_saved_feed_page() -> None:
    payload = {
        "items": [
            {
                "media": {
                    "pk": "3123456789012345678_987654",
                    "code": "CxYz123AbC",
                    "media_type": 2,
                    "user": {"username": "alice"},
                    "caption": {"text": "Hello\nworld " + "x" * 150},
                }
            },
            {
                "media": {
                    "id": "999888777",
                    "code": "Def456",
                    "media_type": 1,
                    "user": {"username": "bob"},
                }
            },
        ],
        "more_available": True,
        "next_max_id": "cursor_abc",
    }

    records, next_cursor, more = parse_saved_feed_page(payload)
    assert len(records) == 2
    assert records[0].media_id == "3123456789012345678"
    assert records[0].shortcode == "CxYz123AbC"
    assert records[0].url == "https://www.instagram.com/p/CxYz123AbC/"
    assert records[0].owner_username == "alice"
    assert records[0].media_type == "video"
    assert records[0].caption_preview.endswith("...")
    assert len(records[0].caption_preview) == 120
    assert records[1].media_id == "999888777"
    assert records[1].media_type == "photo"
    assert next_cursor == "cursor_abc"
    assert more is True


def test_parse_saved_feed_preserves_64bit_media_id() -> None:
    payload = {
        "items": [
            {
                "media": {
                    # Simulate exact 19-digit id string vs potentially rounded pk
                    "id": "4040980445130355123_12345678",
                    "pk": 4040980445130355000,
                    "code": "DgUck4IS3LA",
                    "media_type": 2,
                }
            }
        ],
        "more_available": False,
    }
    records, _, _ = parse_saved_feed_page(payload)
    assert records[0].media_id == "4040980445130355123"


def test_pacer_bounds_and_validation() -> None:
    with pytest.raises(ValueError):
        PacingConfig(min_delay=0.1).validate()
    with pytest.raises(ValueError):
        PacingConfig(min_delay=5.0, max_delay=2.0).validate()

    stop = StopController()
    cfg = PacingConfig(min_delay=2.0, max_delay=4.0, batch_size=3, batch_pause=10.0)
    pacer = Pacer(cfg, stop, rng=random.Random(42))

    for _ in range(20):
        d = pacer.next_action_delay()
        assert 2.0 <= d <= 4.0

    # Immediate stop returns False without sleeping
    stop.request_stop("test")
    assert pacer.wait_between_actions(1) is False


def test_export_records(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    recs = [
        SavedPostRecord(
            media_id="123",
            shortcode="AbC",
            url="https://www.instagram.com/p/AbC/",
            owner_username="tester",
            media_type="photo",
            status="unsaved",
        )
    ]
    json_path, csv_path = export_records(recs, output_dir=tmp_path, prefix="test", summary={"unsaved": 1})
    assert json_path.exists()
    assert csv_path.exists()

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["summary"]["unsaved"] == 1
    assert data["posts"][0]["shortcode"] == "AbC"

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["url"] == "https://www.instagram.com/p/AbC/"

    out = capsys.readouterr().out
    assert "@homemade:artifact" in out


def test_cli_parser_defaults() -> None:
    parser = build_parser()
    args = parser.parse_args([])
    assert args.mode == "auto"
    assert args.dry_run is False
    assert args.max_posts == 250
    assert args.concurrency == 5
    assert args.min_delay == 0.8
    assert args.max_delay == 1.8
    assert args.batch_size == 50
    assert args.batch_pause == 20.0
    assert args.fail_pause == 120.0
    assert args.max_fail_pauses == 5


def test_parse_replay_response() -> None:
    assert _parse_replay_response({"status": 200, "text": '{"data": {"ok": true}}'})[0] == "ok"
    assert _parse_replay_response({"status": 429, "text": '{"message": "Please wait"}'})[0] == "rate_limited"
    assert (
        _parse_replay_response({"status": 200, "text": '{"errors": [{"message": "Rate limit exceeded"}]}'})[0]
        == "rate_limited"
    )


def test_capture_and_replay_template_substitution() -> None:
    url = "https://www.instagram.com/graphql/query"
    body = (
        "fb_dtsg=abc&fb_api_req_friendly_name=usePolarisSaveMutation"
        "&variables=%7B%22media_id%22%3A%224014292425127730309%22%7D&doc_id=123456"
    )
    assert is_matching_unsave_request(
        method="POST",
        url=url,
        post_data=body,
        media_id="4014292425127730309",
        shortcode="De1obEoR5yF",
    )
    assert not is_matching_unsave_request(
        method="GET",
        url=url,
        post_data=body,
        media_id="4014292425127730309",
        shortcode="De1obEoR5yF",
    )

    tpl = CapturedUnsaveTemplate(
        url=url,
        method="POST",
        headers=filter_replay_headers(
            {
                "content-type": "application/x-www-form-urlencoded",
                "x-fb-lsd": "xyz",
                "cookie": "secret=1",
                "host": "www.instagram.com",
            }
        ),
        post_data=body,
        seed_media_id="4014292425127730309",
        seed_shortcode="De1obEoR5yF",
    )
    assert "cookie" not in tpl.headers
    assert "host" not in tpl.headers
    assert tpl.headers["x-fb-lsd"] == "xyz"

    new_url, new_body = tpl.render_for("4040377863146711959", "DgSTkJ7NiuX")
    assert new_url == url
    assert "4040377863146711959" in new_body
    assert "4014292425127730309" not in new_body
