"""Vincent's starred articles: local state, two-way sync with a Reader tag, yearly "best of" lists."""
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from digest import store
from digest.reader import Reader, tag_names

log = logging.getLogger(__name__)

JOB_ID = "favorites_sync"
SYNC_TTL = 60
NOTE_MAX = 1000
TEXT_FIELDS = ("title", "author", "source", "note")

_DOMAIN_RE = re.compile(r"^[\w-]+(\.[\w-]+)+$")
_ARCHIVE_RE = re.compile(r"^(www\.)?archive\.(is|ph|today|li|vn|fo|md)$")
# A Reader list fetched just after a push can still show the old tag.
_LIST_LAG = timedelta(minutes=2)

_push_lock = threading.Lock()
_pull_lock = threading.Lock()
_pulled: dict = {"at": 0.0, "error": None}

_COLS = (
    "f.reader_document_id, f.starred, f.starred_at, f.title, f.author, f.source, f.url, "
    "f.original_url, f.note, f.year, f.position, a.sent_at, a.rowid"
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_archive(url: str | None) -> bool:
    return bool(_ARCHIVE_RE.match(urlparse(url or "").hostname or ""))


def is_web_url(url: str) -> bool:
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def clean_metadata(doc: dict) -> dict[str, str]:
    """Reader fills author and site with the bare domain when it finds none."""
    url = doc.get("source_url") or doc.get("url") or ""
    site = (doc.get("site_name") or "").strip()
    author = (doc.get("author") or "").strip()
    title = (doc.get("title") or "").strip()
    if site:
        title = title.removesuffix(f" | {site}").removesuffix(f" - {site}")
    return {
        "title": title or "(untitled)",
        "author": "" if _DOMAIN_RE.match(author) else author,
        "source": "" if is_archive(url) else site,
        "url": url,
    }


def set_star(conn: sqlite3.Connection, doc_id: str, starred: bool) -> str | None:
    """Returns the article's title, or None if Kiosk doesn't know the document."""
    row = conn.execute(
        "SELECT title, starred FROM favorites WHERE reader_document_id = ?", (doc_id,)
    ).fetchone()
    now = _now().isoformat()
    if row:
        if bool(row[1]) != starred:
            conn.execute(
                "UPDATE favorites SET starred = ?, pending = 1, changed_at = ? WHERE reader_document_id = ?",
                (int(starred), now, doc_id),
            )
        return row[0]
    sent = conn.execute(
        "SELECT title, url FROM sent_articles WHERE reader_document_id = ?", (doc_id,)
    ).fetchone()
    if not sent:
        return None
    title = sent[0] or "(untitled)"
    if starred:
        conn.execute(
            "INSERT INTO favorites (reader_document_id, starred, pending, starred_at, changed_at, title, url) "
            "VALUES (?, 1, 1, ?, ?, ?, ?)",
            (doc_id, now, now, title, sent[1] or ""),
        )
    return title


def _fill_metadata(conn: sqlite3.Connection, doc_id: str, doc: dict) -> None:
    """Runs once per article (source is NULL until then), so later edits are never overwritten."""
    meta = clean_metadata(doc)
    conn.execute(
        "UPDATE favorites SET author = COALESCE(author, ?), source = ?, url = ?, "
        "title = CASE WHEN instr(title, ?) = 1 THEN ? ELSE title END "
        "WHERE reader_document_id = ? AND source IS NULL",
        (meta["author"], meta["source"], meta["url"], meta["title"], meta["title"], doc_id),
    )


def _pending(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    return conn.execute(
        "SELECT reader_document_id, starred FROM favorites WHERE pending = 1 ORDER BY changed_at"
    ).fetchall()


def _flush(cfg, conn: sqlite3.Connection) -> bool:
    tag = cfg.reader_tag_favorite
    ok = True
    reader = Reader(cfg.reader_token)
    try:
        for doc_id, starred in _pending(conn):
            try:
                doc = reader.get_document(doc_id, with_html=False)
                if doc is None:
                    log.warning(f"favorite {doc_id} is no longer in Reader, keeping it in Kiosk only")
                else:
                    current = tag_names(doc)
                    wanted = [t for t in current if t != tag] + ([tag] if starred else [])
                    if set(wanted) != set(current):
                        reader.set_tags(doc_id, wanted)
                    _fill_metadata(conn, doc_id, doc)
            except httpx.HTTPError as e:
                log.warning(f"favorite {doc_id} not synced to Reader, will retry: {e}")
                ok = False
                continue
            conn.execute(
                "UPDATE favorites SET pending = 0 WHERE reader_document_id = ? AND starred = ?",
                (doc_id, starred),
            )
    finally:
        reader.close()
    return ok


def push_pending(cfg) -> None:
    """Writes local star changes to Reader. Failures stay pending for the next sync."""
    conn = store.connect(cfg.data_dir)
    try:
        # Rechecking after release catches a star set while another thread held the lock.
        while _pending(conn) and _push_lock.acquire(blocking=False):
            try:
                ok = _flush(cfg, conn)
            finally:
                _push_lock.release()
            if not ok:
                return
    finally:
        conn.close()


def _pull(cfg, conn: sqlite3.Connection) -> None:
    now = _now()
    settled = (now - _LIST_LAG).isoformat()
    reader = Reader(cfg.reader_token)
    try:
        docs = {d["id"]: d for d in reader.list_tagged_documents(cfg.reader_tag_favorite)}
        for doc_id, doc in docs.items():
            meta = clean_metadata(doc)
            conn.execute(
                "INSERT INTO favorites (reader_document_id, starred, pending, starred_at, changed_at, "
                "title, author, source, url) VALUES (?, 1, 0, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(reader_document_id) DO UPDATE SET starred = 1, changed_at = excluded.changed_at "
                "WHERE starred = 0 AND pending = 0 AND changed_at < ?",
                (doc_id, now.isoformat(), now.isoformat(), meta["title"], meta["author"], meta["source"],
                 meta["url"], settled),
            )
            _fill_metadata(conn, doc_id, doc)
        local = conn.execute(
            "SELECT reader_document_id FROM favorites WHERE starred = 1 AND pending = 0 AND changed_at < ?",
            (settled,),
        ).fetchall()
        for (doc_id,) in local:
            if doc_id in docs:
                continue
            doc = reader.get_document(doc_id, with_html=False)
            # Deleting an article in Reader must not drop it from the best of.
            if doc is None or cfg.reader_tag_favorite in tag_names(doc):
                continue
            conn.execute(
                "UPDATE favorites SET starred = 0, changed_at = ? "
                "WHERE reader_document_id = ? AND pending = 0 AND changed_at < ?",
                (now.isoformat(), doc_id, settled),
            )
    finally:
        reader.close()


def sync(cfg, *, max_age: float = 0) -> str | None:
    """Push then pull, unless the last pull is younger than max_age seconds. Returns an error message or None."""
    with _pull_lock:
        if time.monotonic() - _pulled["at"] < max_age and _pulled["at"]:
            return _pulled["error"]
        push_pending(cfg)
        conn = store.connect(cfg.data_dir)
        try:
            _pull(cfg, conn)
            _pulled["error"] = None
        except httpx.HTTPError as e:
            log.warning(f"favorites sync failed: {e}")
            _pulled["error"] = str(e)
        finally:
            conn.close()
        _pulled["at"] = time.monotonic()
        return _pulled["error"]


def _local(iso: str, tz: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(ZoneInfo(tz))


def _favorite(r: tuple, tz: str) -> dict:
    read_at = r[11] or r[2]
    read_year = _local(read_at, tz).year
    url, original = r[6] or "", r[7]
    links = []
    if original:
        links.append({"label": "Original", "url": original})
    if is_web_url(url) and url != original:
        links.append({"label": "Archive" if is_archive(url) else "Link" if original else "Original", "url": url})
    author, source = r[4] or "", r[5] or ""
    return {
        "id": r[0], "starred": bool(r[1]), "title": r[3] or "(untitled)", "author": author, "source": source,
        "byline": ", ".join(b for b in (author, source) if b),
        "original_url": original, "note": r[8], "links": links,
        "wants_original": is_archive(url) and not original,
        "printed": r[11] is not None, "read_at": read_at, "year": r[9] or read_year,
        "other_year": None if r[11] else (read_year if r[9] and r[9] != read_year else read_year - 1),
        "position": r[10], "sort": (r[10] is None, r[10] or 0, read_at, r[12] or 0),
    }


def all_starred(conn: sqlite3.Connection, tz: str) -> list[dict]:
    rows = conn.execute(
        f"SELECT {_COLS} FROM favorites f "
        "LEFT JOIN sent_articles a ON a.reader_document_id = f.reader_document_id WHERE f.starred = 1"
    )
    return sorted((_favorite(r, tz) for r in rows), key=lambda f: f["sort"])


def best_of(conn: sqlite3.Connection, tz: str, year: int) -> list[dict]:
    """Manual order first, then oldest read first."""
    return [f for f in all_starred(conn, tz) if f["year"] == year]


def printed_issues(conn: sqlite3.Connection, tz: str, year: int) -> list[dict]:
    issues: dict[int, dict] = {}
    for digest_id, sent_at, volume, doc_id, title, url, starred in conn.execute(
        "SELECT d.id, d.sent_at, d.volume, a.reader_document_id, a.title, a.url, COALESCE(f.starred, 0) "
        "FROM sent_articles a JOIN digests d ON d.id = a.digest_id "
        "LEFT JOIN favorites f ON f.reader_document_id = a.reader_document_id "
        "ORDER BY d.sent_at, a.rowid"
    ):
        if _local(sent_at, tz).year != year:
            continue
        issue = issues.setdefault(digest_id, {"sent_at": sent_at, "volume": volume, "articles": []})
        issue["articles"].append(
            {"id": doc_id, "title": title or "(untitled)", "url": url or "", "starred": bool(starred)}
        )
    return list(issues.values())


def years(conn: sqlite3.Connection, tz: str) -> list[int]:
    printed = {_local(r[0], tz).year for r in conn.execute("SELECT sent_at FROM digests WHERE status = 'sent'")}
    return sorted(printed | {f["year"] for f in all_starred(conn, tz)} | {_now().astimezone(ZoneInfo(tz)).year},
                  reverse=True)


def default_year(available: list[int], now: datetime) -> int:
    """In January the list people want is last year's."""
    return now.year - 1 if now.month == 1 and now.year - 1 in available else now.year


def update_field(conn: sqlite3.Connection, doc_id: str, field: str, value: str) -> bool:
    value = value.strip()
    if field in TEXT_FIELDS:
        value = " ".join(value.split())[:NOTE_MAX]
        if field == "title" and not value:
            return False
        stmt, arg = f"{field} = ?", value
    elif field == "original_url":
        if value and not is_web_url(value):
            return False
        stmt, arg = "original_url = ?", value
    elif field == "year":
        if not re.fullmatch(r"20\d\d", value):
            return False
        stmt, arg = "position = NULL, year = ?", int(value)
    else:
        return False
    cur = conn.execute(f"UPDATE favorites SET {stmt} WHERE reader_document_id = ?", (arg, doc_id))
    return cur.rowcount == 1


def set_order(conn: sqlite3.Connection, tz: str, year: int, doc_ids: list[str]) -> None:
    """An empty list goes back to oldest first."""
    rank = {doc_id: i for i, doc_id in enumerate(doc_ids)}
    conn.execute("BEGIN")
    try:
        for f in best_of(conn, tz, year):
            conn.execute(
                "UPDATE favorites SET position = ? WHERE reader_document_id = ?", (rank.get(f["id"]), f["id"])
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def email_heading(year: int) -> str:
    return f"My favourite reads of {year}"


def email_text(year: int, items: list[dict]) -> str:
    blocks = [email_heading(year)]
    for f in items:
        lines = [f["title"], f["byline"], f["note"], *(f"{link['label']}: {link['url']}" for link in f["links"])]
        blocks.append("\n".join(line for line in lines if line))
    return "\n\n".join(blocks)
