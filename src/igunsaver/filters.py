"""Post selection filters: keep-lists, author exclusions, and start-point controls."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .homemade_io import SavedPostRecord

_SHORTCODE_RE = re.compile(r"instagram\.com/(?:p|reel|tv)/([^/?#]+)", re.IGNORECASE)
_REL_SHORTCODE_RE = re.compile(r"^/(?:p|reel|tv)/([^/?#]+)", re.IGNORECASE)


def normalize_post_token(raw: str) -> str:
    """Normalize an Instagram post URL, shortcode, or media_id into a comparable token."""
    text = raw.strip()
    if not text:
        return ""
    match = _SHORTCODE_RE.search(text) or _REL_SHORTCODE_RE.search(text)
    if match:
        return match.group(1).strip()
    # Strip trailing slashes or query params if someone pasted a partial path
    text = text.split("?", 1)[0].split("#", 1)[0].strip("/")
    # If it looks like a composite Instagram media_id "<pk>_<owner_id>", keep the numeric pk
    if "_" in text and text.split("_", 1)[0].isdigit():
        return text.split("_", 1)[0]
    return text


def parse_csv_tokens(raw: str) -> set[str]:
    """Parse a comma- or newline-separated string of post URLs/shortcodes/IDs."""
    tokens: set[str] = set()
    for part in re.split(r"[,\n]+", raw or ""):
        tok = normalize_post_token(part)
        if tok:
            tokens.add(tok)
    return tokens


def parse_author_list(raw: str) -> set[str]:
    """Parse comma-separated Instagram usernames (case-insensitive, strips leading @)."""
    authors: set[str] = set()
    for part in re.split(r"[,\n]+", raw or ""):
        name = part.strip().lstrip("@").lower()
        if name:
            authors.add(name)
    return authors


def load_keep_tokens_from_file(path: Path) -> set[str]:
    """Load post URLs, shortcodes, or media IDs from a .txt, .csv, or .json file."""
    if not path.exists():
        raise FileNotFoundError(f"Keep file not found: {path}")

    suffix = path.suffix.lower()
    tokens: set[str] = set()

    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("posts", []) if isinstance(data, dict) else data
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str):
                    tok = normalize_post_token(item)
                    if tok:
                        tokens.add(tok)
                elif isinstance(item, dict):
                    for key in ("shortcode", "url", "media_id", "code", "id"):
                        val = item.get(key)
                        if val:
                            tok = normalize_post_token(str(val))
                            if tok:
                                tokens.add(tok)
        return tokens

    if suffix == ".csv":
        with path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                target_cols = [c for c in ("shortcode", "url", "media_id", "code", "id") if c in reader.fieldnames]
                if not target_cols:
                    target_cols = [reader.fieldnames[0]]
                for row in reader:
                    for col in target_cols:
                        tok = normalize_post_token(str(row.get(col) or ""))
                        if tok:
                            tokens.add(tok)
        return tokens

    # Default: plain text file, one URL/shortcode/ID per line (# comments allowed)
    for line in path.read_text(encoding="utf-8").splitlines():
        cleaned = line.split("#", 1)[0].strip()
        if not cleaned:
            continue
        tokens.update(parse_csv_tokens(cleaned))
    return tokens


@dataclass
class FilterConfig:
    skip_first: int = 0
    start_from: str = ""
    oldest_first: bool = False
    keep_tokens: set[str] = field(default_factory=set)
    keep_authors: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.skip_first < 0:
            raise ValueError("skip_first must be >= 0.")
        if self.start_from:
            self.start_from = normalize_post_token(self.start_from)
        self.keep_tokens = {normalize_post_token(t) for t in self.keep_tokens if normalize_post_token(t)}
        self.keep_authors = {a.strip().lstrip("@").lower() for a in self.keep_authors if a.strip()}

    def matches_token(self, rec: SavedPostRecord, token: str) -> bool:
        if not token:
            return False
        candidates = {
            normalize_post_token(rec.media_id),
            normalize_post_token(rec.shortcode),
            normalize_post_token(rec.url),
        }
        return token in candidates

    def keep_reason(self, rec: SavedPostRecord) -> str:
        """Return a non-empty reason string if this post must NOT be deleted."""
        candidates = {
            normalize_post_token(rec.media_id),
            normalize_post_token(rec.shortcode),
            normalize_post_token(rec.url),
        } - {""}
        if candidates & self.keep_tokens:
            return "Kept by keep-list"
        if rec.owner_username and rec.owner_username.strip().lstrip("@").lower() in self.keep_authors:
            return f"Kept by author (@{rec.owner_username})"
        return ""


def apply_filters(
    records: list[SavedPostRecord],
    cfg: FilterConfig,
    *,
    max_posts: int = 0,
) -> tuple[list[SavedPostRecord], list[SavedPostRecord], bool]:
    """Split records into (to_unsave, skipped, start_from_found).

    Ordering:
    1. If `oldest_first` is True, reverse the fetched list first.
    2. If `start_from` is set, skip posts until a matching post is encountered
       (deleting starts AT that post, unless it is also in keep_tokens/keep_authors).
    3. Skip the first `skip_first` posts after the start point.
    4. Skip any post matching `keep_tokens` or `keep_authors`.
    5. Cap `to_unsave` to `max_posts` (when > 0).
    """
    ordered = list(reversed(records)) if cfg.oldest_first else list(records)
    to_unsave: list[SavedPostRecord] = []
    skipped: list[SavedPostRecord] = []

    started = not bool(cfg.start_from)
    start_from_found = started
    remaining_skip = cfg.skip_first

    for rec in ordered:
        if not started:
            if cfg.matches_token(rec, cfg.start_from):
                started = True
                start_from_found = True
            else:
                rec.status = "skipped"
                rec.error = f"Before --start-from ({cfg.start_from})"
                skipped.append(rec)
                continue

        if remaining_skip > 0:
            remaining_skip -= 1
            rec.status = "skipped"
            rec.error = f"Skipped by --skip-first ({cfg.skip_first})"
            skipped.append(rec)
            continue

        reason = cfg.keep_reason(rec)
        if reason:
            rec.status = "skipped"
            rec.error = reason
            skipped.append(rec)
            continue

        if max_posts > 0 and len(to_unsave) >= max_posts:
            rec.status = "skipped"
            rec.error = f"Deferred by --max-posts ({max_posts})"
            skipped.append(rec)
            continue

        to_unsave.append(rec)

    return to_unsave, skipped, start_from_found


class IncrementalFilter:
    """Stateful streaming filter matching `apply_filters` for newest-first discovery."""

    def __init__(self, cfg: FilterConfig, *, max_posts: int = 0) -> None:
        self.cfg = cfg
        self.max_posts = max_posts
        self.started = not bool(cfg.start_from)
        self.start_from_found = self.started
        self.remaining_skip = cfg.skip_first
        self.queued_count = 0
        self.skipped_records: list[SavedPostRecord] = []

    @property
    def reached_limit(self) -> bool:
        return self.max_posts > 0 and self.queued_count >= self.max_posts

    def feed(self, records: list[SavedPostRecord]) -> list[SavedPostRecord]:
        """Classify a newly discovered page of records and return those to unsave."""
        accepted: list[SavedPostRecord] = []
        for rec in records:
            if not self.started:
                if self.cfg.matches_token(rec, self.cfg.start_from):
                    self.started = True
                    self.start_from_found = True
                else:
                    rec.status = "skipped"
                    rec.error = f"Before --start-from ({self.cfg.start_from})"
                    self.skipped_records.append(rec)
                    continue

            if self.remaining_skip > 0:
                self.remaining_skip -= 1
                rec.status = "skipped"
                rec.error = f"Skipped by --skip-first ({self.cfg.skip_first})"
                self.skipped_records.append(rec)
                continue

            reason = self.cfg.keep_reason(rec)
            if reason:
                rec.status = "skipped"
                rec.error = reason
                self.skipped_records.append(rec)
                continue

            if self.reached_limit:
                rec.status = "skipped"
                rec.error = f"Deferred by --max-posts ({self.max_posts})"
                self.skipped_records.append(rec)
                continue

            self.queued_count += 1
            accepted.append(rec)

        return accepted
