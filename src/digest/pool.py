"""Pool (Reader queue) measurement, daily snapshots and the dashboard's reading chart."""

import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from digest import store
from digest.reader import Reader, word_count

log = logging.getLogger(__name__)

JOB_ID = "pool-snapshot"
CHART_WEEKS = 12
AVG_ISSUES = 8
MONTH_LOOKBACK_DAYS = 30
MONTH_TOLERANCE_DAYS = 7
VIEW_W = 1000
VIEW_H = 220

_NUMBER_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")


def measure(cfg, conn: sqlite3.Connection) -> dict:
    reader = Reader(cfg.reader_token)
    try:
        articles = reader.list_queue(cfg.reader_tag_trigger)
    finally:
        reader.close()
    already = store.already_sent_ids(conn)
    pending = [a for a in articles if a["id"] not in already]
    return {"count": len(pending), "total_words": sum(word_count(a) for a in pending)}


def record(conn: sqlite3.Connection, tz: str, stats: dict) -> None:
    today = datetime.now(ZoneInfo(tz)).date().isoformat()
    store.record_pool_snapshot(conn, today, stats["count"], stats["total_words"])


def snapshot_job(cfg) -> None:
    conn = store.connect(cfg.data_dir)
    try:
        stats = measure(cfg, conn)
        record(conn, cfg.tz, stats)
        log.info(f"pool snapshot: {stats['count']} articles, {stats['total_words']} words")
    except Exception as e:
        log.warning(f"pool snapshot failed (next one retries): {e}")
    finally:
        conn.close()


def approx_words(words: int) -> str:
    if words < 1000:
        return f"{round(words, -1):,}" if words >= 100 else str(words)
    k = words / 1000
    return f"{k:.1f}k".replace(".0k", "k") if k < 10 else f"{round(k):,}k"


def approx_articles(n: int) -> str:
    if n < 10:
        return f"{n} article" + ("" if n == 1 else "s")
    return f"{n // 10 * 10}+ articles"


def _number(n: int) -> str:
    return _NUMBER_WORDS[n] if 0 <= n < len(_NUMBER_WORDS) else str(n)


def issues_worth(pool_words: int, avg_issue_words: int) -> str:
    if avg_issue_words <= 0:
        return ""
    x = pool_words / avg_issue_words
    if x < 0.75:
        return "less than one issue's worth"
    if x < 1.5:
        return "about one issue's worth"
    return f"roughly {_number(round(x))} issues' worth"


def average_issue_words(conn: sqlite3.Connection, fallback: int) -> int:
    rows = conn.execute(
        "SELECT total_words FROM digests WHERE status = 'sent' AND total_words > 0 "
        "ORDER BY sent_at DESC LIMIT ?", (AVG_ISSUES,),
    ).fetchall()
    return round(sum(r[0] for r in rows) / len(rows)) if rows else fallback


def words_around(conn: sqlite3.Connection, target: date) -> int | None:
    lo = (target - timedelta(days=MONTH_TOLERANCE_DAYS)).isoformat()
    hi = (target + timedelta(days=MONTH_TOLERANCE_DAYS)).isoformat()
    rows = conn.execute(
        "SELECT day, words FROM pool_snapshots WHERE day BETWEEN ? AND ?", (lo, hi)
    ).fetchall()
    if not rows:
        return None
    best = min(rows, key=lambda r: abs((date.fromisoformat(r[0]) - target).days))
    return best[1]


def summary(pool_words: int, pool_articles: int, avg_issue: int, month_ago: int | None) -> dict:
    out = {
        "words": approx_words(pool_words), "articles": approx_articles(pool_articles),
        "worth": issues_worth(pool_words, avg_issue), "trend": "",
    }
    if month_ago is not None:
        if month_ago and abs(pool_words - month_ago) / month_ago < 0.05:
            out["trend"] = "About the same as a month ago."
        else:
            out["trend"] = f"A month ago it was around {approx_words(month_ago)}."
    return out


def next_issue_phrase(next_run: datetime | None, now: datetime) -> str:
    if next_run is None:
        return "No issue scheduled."
    days = (next_run.date() - now.date()).days
    if days == 0:
        when = "today"
    elif days == 1:
        when = "tomorrow"
    elif days < 7:
        when = f"{next_run:%A}"
    else:
        when = f"{next_run:%A} {next_run.day} {next_run:%B}"
    return f"Next issue {when}, {next_run:%H:%M}."


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def window_start(today: date, weeks: int = CHART_WEEKS) -> date:
    return monday(today) - timedelta(weeks=weeks - 1)


def _utc_iso(day: date, tz: str) -> str:
    return datetime.combine(day, datetime.min.time(), ZoneInfo(tz)).astimezone(timezone.utc).isoformat()


def sent_before(conn: sqlite3.Connection, tz: str, day: date) -> tuple[int, int]:
    return conn.execute(
        "SELECT COALESCE(SUM(total_words), 0), COALESCE(SUM(article_count), 0) FROM digests WHERE status = 'sent' AND sent_at < ?",
        (_utc_iso(day, tz),),
    ).fetchone()


def weekly(conn: sqlite3.Connection, tz: str, today: date, weeks: int = CHART_WEEKS) -> list[dict]:
    zone = ZoneInfo(tz)
    first = window_start(today, weeks)
    buckets = {first + timedelta(weeks=i): {"words": 0, "n": 0} for i in range(weeks)}
    for sent_at, words in conn.execute(
        "SELECT sent_at, word_count FROM sent_articles WHERE sent_at >= ?", (_utc_iso(first, tz),)
    ):
        wk = monday(datetime.fromisoformat(sent_at).astimezone(zone).date())
        if wk in buckets:
            buckets[wk]["words"] += words or 0
            buckets[wk]["n"] += 1
    pool_end: dict[date, dict] = {}
    for snap in store.pool_snapshots(conn, first.isoformat()):
        pool_end[monday(date.fromisoformat(snap["day"]))] = snap
    return [
        {
            "monday": wk, "words": b["words"], "n": b["n"],
            "pool": pool_end[wk]["words"] if wk in pool_end else None,
            "pool_n": pool_end[wk]["articles"] if wk in pool_end else None,
        }
        for wk, b in sorted(buckets.items())
    ]


def _month(wk: date, prev: date | None) -> str:
    return f"{wk:%b}" if prev is None or prev.month != wk.month else ""


def axis_ticks(lo: int, hi: int) -> list[int]:
    span = max(hi - lo, 1000)
    step = next(m * 10**e for e in range(3, 9) for m in (1, 2, 5) if span / (m * 10**e) <= 4)
    ticks = list(range(lo // step * step, hi + step, step))
    return ticks if len(ticks) > 1 else [*ticks, ticks[0] + step]


def pool_view(weeks: list[dict]) -> dict | None:
    known = [(i, w["pool"]) for i, w in enumerate(weeks) if w["pool"] is not None]
    if len(known) < 2:
        return None
    ticks = axis_ticks(min(p for _, p in known), max(p for _, p in known))
    lo, hi = ticks[0], ticks[-1]

    def pct(v: int) -> float:
        return round((v - lo) / (hi - lo) * 100, 1)

    flow_top = max([w["words"] for w in weeks] + [w["added"] or 0 for w in weeks] + [1])
    n = len(weeks)
    return {
        "line_pts": " ".join(f"{(i + 0.5) / n * VIEW_W:.1f},{VIEW_H * (1 - pct(p) / 100):.1f}" for i, p in known),
        "ticks": [{"label": approx_words(t), "pct": pct(t)} for t in ticks],
        "flows": [
            {
                "added_h": round(max(w["added"] or 0, 0) / flow_top * 100, 1),
                "sent_h": round(w["words"] / flow_top * 100, 1),
            }
            for w in weeks
        ],
    }


def chart_view(rows: list[dict], budget: int, sent_before: tuple[int, int] = (0, 0)) -> dict:
    n = len(rows)
    top = max([r["words"] for r in rows] + [budget]) * 1.15
    xs = [round(i / (n - 1) * VIEW_W, 1) if n > 1 else 0 for i in range(n)]

    sent_cum, sent_n_cum = [], []
    total, total_n = sent_before
    for r in rows:
        total += r["words"]
        total_n += r["n"]
        sent_cum.append(total)
        sent_n_cum.append(total_n)
    known = [i for i, r in enumerate(rows) if r["pool"] is not None]
    saved_cum = [sc + r["pool"] if r["pool"] is not None else None for sc, r in zip(sent_cum, rows)]
    has_history = len(known) > 1
    hi = max(sent_cum + ([saved_cum[i] for i in known] if has_history else []) + [1]) * 1.08

    def y(v: float) -> float:
        return round(VIEW_H - v / hi * VIEW_H, 1)

    def gap_label(i: int) -> dict:
        middle = y((saved_cum[i] + sent_cum[i]) / 2)
        return {"words": approx_words(rows[i]["pool"]), "x": round(xs[i] / VIEW_W * 100, 1),
                "top": round(middle / VIEW_H * 100, 1)}

    saved_pts = " ".join(f"{xs[i]},{y(saved_cum[i])}" for i in known)
    sent_pts = " ".join(f"{xs[i]},{y(v)}" for i, v in enumerate(sent_cum))
    gap_pts = saved_pts + " " + " ".join(f"{xs[i]},{y(sent_cum[i])}" for i in reversed(known))

    weeks, prev = [], None
    for i, r in enumerate(rows):
        before = rows[i - 1] if i else None
        has_pair = r["pool"] is not None and before is not None and before["pool"] is not None
        added = r["pool"] - before["pool"] + r["words"] if has_pair else None
        added_n = r["pool_n"] - before["pool_n"] + r["n"] if has_pair else None
        weeks.append({
            "day": r["monday"].day, "month": _month(r["monday"], prev),
            "full": f"{r['monday'].day} {r['monday']:%b}",
            "words": r["words"], "n": r["n"],
            "words_k": approx_words(r["words"]) if r["words"] else "",
            "h": round(r["words"] / top * 100, 1),
            "pool": r["pool"], "pool_n": r["pool_n"], "added": added, "added_n": added_n,
            "sent_total": sent_cum[i], "sent_total_n": sent_n_cum[i],
            "x": xs[i],
        })
        prev = r["monday"]
    return {
        "weeks": weeks,
        "budget_pct": round(budget / top * 100, 1),
        "budget_k": approx_words(budget),
        "saved_pts": saved_pts if has_history else "",
        "gap_pts": gap_pts if has_history else "",
        "sent_pts": sent_pts,
        "gap_labels": [gap_label(known[0]), gap_label(known[-1])] if has_history else [],
        "pool_view": pool_view(weeks),
        "has_pool_history": has_history,
        "view_w": VIEW_W, "view_h": VIEW_H,
    }
