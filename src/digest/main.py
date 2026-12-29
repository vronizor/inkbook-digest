import argparse
import io
import logging
import random
import sys
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.events import EVENT_JOB_MISSED, JobExecutionEvent
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from digest import config, epub, favorites, intake, mailer, pool, schedule, sharing, store
from digest.reader import Reader, tag_names, word_count as reader_word_count

_PKG_DIR = Path(__file__).parent
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

log = logging.getLogger("digest")
is_running = threading.Lock()


def _setup_global_logging(level: str) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter(_LOG_FORMAT))
    root.addHandler(sh)


def _attach_run_buffer() -> tuple[io.StringIO, logging.Handler]:
    buf = io.StringIO()
    bh = logging.StreamHandler(buf)
    bh.setFormatter(logging.Formatter(_LOG_FORMAT))
    logging.getLogger().addHandler(bh)
    return buf, bh


def _ensure_placeholder(out_path: Path, label: str) -> None:
    if out_path.exists():
        return
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (600, 900), "#f5f5f5")
    draw = ImageDraw.Draw(img)
    draw.rectangle([(80, 150), (520, 750)], outline="#888", width=4, fill="white")
    draw.line([(80, 220), (520, 220)], fill="#bbb", width=2)
    draw.line([(80, 280), (520, 280)], fill="#bbb", width=2)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf", 96)
    except OSError:
        font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), label, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((600 - tw) / 2, (900 - th) / 2 - 20), label, fill="#444", font=font)
    img.save(out_path, format="PNG")
    log.info(f"generated placeholder cover: {out_path}")


def _scaffold(cfg: config.Config) -> None:
    (cfg.data_dir / "epubs").mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "library" / "files").mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "library" / "covers").mkdir(parents=True, exist_ok=True)
    static = _PKG_DIR / "static"
    _ensure_placeholder(static / "placeholder-epub.png", "EPUB")
    _ensure_placeholder(static / "placeholder-pdf.png", "PDF")


def run_once(
    cfg: config.Config,
    *,
    dry_run: bool = False,
    manual_trigger: bool = False,
    late_by: timedelta = timedelta(0),
) -> int:
    log_buf, buf_handler = _attach_run_buffer()
    today = datetime.now(ZoneInfo(cfg.tz)).date()
    mode_bits: list[str] = []
    if dry_run:
        mode_bits.append("dry-run")
    if manual_trigger:
        mode_bits.append("manual")
    mode = f" ({', '.join(mode_bits)})" if mode_bits else ""
    log.info(f"=== digest run start: {today.isoformat()}{mode} ===")
    log.info(f"sharing: {sharing.describe_mode(cfg.share_tag)}")
    if late_by >= LATE_NOTICE:
        log.warning(f"scheduled run started {schedule.format_delay(late_by)} late")

    conn = store.connect(cfg.data_dir)
    store.prune_old_runs(conn)
    run_id = store.record_run_start(conn)

    if not manual_trigger and store.get_setting(conn, "paused") == "true":
        log.info("paused — skipping scheduled run (use manual trigger to override)")
        store.record_run_end(conn, run_id, "paused", log_buf.getvalue())
        return 0

    if not manual_trigger:
        sched = schedule.load(conn)
        if not schedule.is_on_week(sched, today):
            log.info(f"off week for '{schedule.describe(sched)}' — skipping")
            store.record_run_end(conn, run_id, "off-week", log_buf.getvalue())
            return 0

    try:
        reader = Reader(cfg.reader_token)
        try:
            already = store.already_sent_ids(conn)
            queue = reader.list_queue(cfg.reader_tag_trigger)
            log.info(f"reader queue: {len(queue)} articles, {len(already)} previously sent")

            new = [a for a in queue if a["id"] not in already]
            ready = [a for a in new if (a.get("html_content") or a.get("content"))]
            for a in new:
                if a not in ready:
                    log.info(f"skipping unparsed article (no html yet): {a.get('title')!r}")
            log.info(f"eligible after parse-check: {len(ready)}")

            random.shuffle(ready)
            budget = store.get_word_budget(conn)
            log.info(f"word budget: {budget}")

            selected: list[tuple[dict, int]] = []
            total_words = 0
            for a in ready:
                wc = reader_word_count(a)
                selected.append((a, wc))
                total_words += wc
                log.info(
                    f"selected: {a.get('title')!r} ({wc} words, running total {total_words})"
                )
                if total_words >= budget:
                    log.info(f"budget exceeded ({total_words} >= {budget}), stopping selection")
                    break

            if not selected:
                store.record_digest(conn, 0, "empty")
                store.record_run_end(conn, run_id, "empty", log_buf.getvalue())
                log.info("empty run — no email")
                return 0

            volume = store.get_today_volume_number(conn)
            articles_only = [a for a, _ in selected]
            (cfg.data_dir / "epubs").mkdir(exist_ok=True)
            out_path = store.build_epub_path(cfg.data_dir, today.isoformat(), volume)
            epub.build_epub(
                today, articles_only, out_path, cfg.image_soft_cap_mb, volume=volume,
                star_base=store.star_base_url(conn, cfg.base_url),
            )
            log.info(
                f"epub built: {out_path} ({out_path.stat().st_size} bytes, "
                f"vol {volume}, {total_words} words)"
            )

            if dry_run:
                try:
                    sharing.render_dry_run(cfg, today, volume, articles_only)
                except Exception as e:
                    log.exception(f"dry-run sharing render failed: {e}")
                store.record_run_end(conn, run_id, "ok", log_buf.getvalue())
                log.info(f"=== dry-run done: {len(selected)} articles, epub at {out_path} ===")
                log.info("dry-run: skipped Reader tag-add and sent_articles recording")
                return 0

            digest_id = store.record_digest(
                conn, len(selected), "sent", volume=volume, total_words=total_words
            )
            tag_errors: list[str] = []
            for a, wc in selected:
                store.record_sent_article(
                    conn, digest_id, a["id"],
                    a.get("title"), a.get("source_url") or a.get("url"),
                    word_count=wc,
                )
                try:
                    reader.add_tag(a["id"], tag_names(a), cfg.reader_tag_done)
                except Exception as e:
                    tag_errors.append(f"{a['id']}: {e}")
                    log.warning(f"failed to add done-tag to {a['id']}: {e}")

            share_errors = sharing.share_digest(cfg, conn, digest_id, today, volume, articles_only)

            outcome = "ok" if not (tag_errors or share_errors) else "error"
            store.record_run_end(conn, run_id, outcome, log_buf.getvalue())

            if tag_errors or share_errors:
                _try_send_alert(cfg, today, log_buf.getvalue(),
                                f"[inkbook-digest] partial failure on {today.isoformat()}")
            log.info(f"=== digest run done: {len(selected)} articles, {total_words} words, vol {volume} ===")
            return 0
        finally:
            reader.close()

    except Exception as e:
        log.exception(f"digest run failed: {e}")
        store.record_run_end(conn, run_id, "error", log_buf.getvalue())
        if not dry_run:
            _try_send_alert(cfg, today, log_buf.getvalue(),
                            f"[inkbook-digest] failure on {today.isoformat()}")
        return 1
    finally:
        try:
            conn.close()
        except Exception:
            pass
        logging.getLogger().removeHandler(buf_handler)


# APScheduler's default grace is 1 s: any stall at fire time silently drops the run.
MISFIRE_GRACE_SECONDS = 6 * 3600
LATE_NOTICE = timedelta(minutes=1)


def run_with_lock(
    cfg: config.Config, *, manual_trigger: bool = False, late_by: timedelta = timedelta(0)
) -> None:
    """Wrapper for scheduler/trigger paths. Skips if another run is in progress."""
    if not is_running.acquire(blocking=False):
        log.warning("run skipped: another digest run is already in progress")
        return
    try:
        run_once(cfg, manual_trigger=manual_trigger, late_by=late_by)
    finally:
        is_running.release()


def scheduled_run(cfg: config.Config) -> None:
    conn = store.connect(cfg.data_dir)
    try:
        sched = schedule.load(conn)
    finally:
        conn.close()
    run_with_lock(cfg, late_by=schedule.lateness(sched, datetime.now(ZoneInfo(cfg.tz))))


def record_missed(cfg: config.Config, event: JobExecutionEvent) -> None:
    now = datetime.now(ZoneInfo(cfg.tz))
    conn = store.connect(cfg.data_dir)
    try:
        sched = schedule.load(conn)
        scheduled = event.scheduled_run_time.astimezone(ZoneInfo(cfg.tz))
        if store.get_setting(conn, "paused") == "true" or not schedule.is_on_week(sched, scheduled.date()):
            return
        late = schedule.format_delay(now.astimezone(timezone.utc) - event.scheduled_run_time.astimezone(timezone.utc))
        msg = (
            f"scheduled run for {scheduled:%a %d %b %H:%M} skipped: scheduler woke {late} late, "
            f"beyond the {MISFIRE_GRACE_SECONDS // 3600}h grace period"
        )
        log.warning(msg)
        store.record_missed_run(conn, scheduled, msg)
    except Exception as e:
        log.error(f"could not record missed run: {e}")
    finally:
        conn.close()


def _try_send_alert(cfg: config.Config, today: date, body: str, subject: str) -> None:
    try:
        mailer.send_alert(
            host=cfg.smtp_host, port=cfg.smtp_port,
            user=cfg.smtp_user, password=cfg.smtp_password,
            sender=cfg.smtp_from, recipient=cfg.alert_email,
            subject=subject, body=body,
        )
    except Exception as e:
        log.error(f"alert email failed too: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = config.load(require_smtp=True)
    _setup_global_logging(cfg.log_level)
    _scaffold(cfg)
    conn = store.connect(cfg.data_dir)
    try:
        sched = schedule.load(conn)
    finally:
        conn.close()
    scheduler = BackgroundScheduler(timezone=ZoneInfo(cfg.tz))
    scheduler.add_job(
        lambda: scheduled_run(cfg),
        schedule.trigger(sched, cfg.tz),
        id=schedule.JOB_ID,
        misfire_grace_time=MISFIRE_GRACE_SECONDS,
        coalesce=True,
    )
    scheduler.add_listener(lambda event: record_missed(cfg, event), EVENT_JOB_MISSED)
    scheduler.add_job(
        lambda: intake.run_with_lock(cfg),
        IntervalTrigger(minutes=cfg.intake_interval_minutes),
        id=intake.JOB_ID,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    scheduler.add_job(
        lambda: pool.snapshot_job(cfg),
        CronTrigger(hour=3, minute=15, timezone=ZoneInfo(cfg.tz)),
        id=pool.JOB_ID,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
    )
    scheduler.add_job(
        lambda: favorites.sync(cfg),
        IntervalTrigger(minutes=60),
        id=favorites.JOB_ID,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3),
    )
    scheduler.start()
    log.info(
        f"intake: every {cfg.intake_interval_minutes} min for subscribers"
        f" + {len(cfg.intake_senders)} INTAKE_SENDERS entr{'y' if len(cfg.intake_senders) == 1 else 'ies'}"
    )
    upcoming = schedule.next_runs(sched, datetime.now(ZoneInfo(cfg.tz)), 1)
    log.info(
        f"scheduler started: {schedule.describe(sched)} ({cfg.tz}), "
        f"next digest {upcoming[0].isoformat() if upcoming else 'none'}"
    )
    log.info(f"sharing: {sharing.describe_mode(cfg.share_tag)}")
    moved = store.migrate_root_epubs(cfg.data_dir)
    log.info(f"startup epub migration: {moved} file(s) moved to epubs/")
    if cfg.epub_retention_days > 0:
        pruned = store.prune_old_epubs(cfg.data_dir, cfg.epub_retention_days)
        log.info(f"startup epub prune (>{cfg.epub_retention_days}d): {pruned} file(s) removed")
    else:
        log.info("startup epub prune: disabled (EPUB_RETENTION_DAYS=0)")
    app.state.cfg = cfg
    app.state.scheduler = scheduler
    app.state.is_running = is_running
    app.state.run_with_lock = run_with_lock
    yield
    scheduler.shutdown(wait=False)
    log.info("scheduler stopped")


app = FastAPI(lifespan=lifespan, title="inkbook-digest")
app.mount("/static", StaticFiles(directory=str(_PKG_DIR / "static")), name="static")


@app.get("/healthz")
def healthz() -> dict[str, bool]:
    return {"ok": True}


from digest.dashboard import router as _dashboard_router  # noqa: E402
from digest.opds import router as _opds_router  # noqa: E402

app.include_router(_dashboard_router)
app.include_router(_opds_router)


def main() -> int:
    parser = argparse.ArgumentParser(prog="digest")
    parser.add_argument("--once", action="store_true", help="run a single digest and exit")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="build EPUB but skip SMTP send, Reader tag-add, and sent_articles recording",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="manual trigger: bypass the paused setting (mirrors the dashboard's Trigger button)",
    )
    args = parser.parse_args()

    cfg = config.load(require_smtp=not args.dry_run)
    _setup_global_logging(cfg.log_level)

    if args.once or args.dry_run:
        return run_once(cfg, dry_run=args.dry_run, manual_trigger=args.manual)

    print(
        "Server mode: run via `uvicorn digest.main:app --host 0.0.0.0 --port 8080`.\n"
        "CLI mode: pass --once or --dry-run.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
