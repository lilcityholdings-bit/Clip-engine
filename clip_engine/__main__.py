"""Entry point.

python -m clip_engine run        # run forever: dashboard + scheduler (what Railway runs)
python -m clip_engine produce    # one production cycle
python -m clip_engine publish    # post everything that's due
python -m clip_engine score      # one scoring cycle
python -m clip_engine narrate ID write|make  # words or a voice for one clip (the dashboard starts this)
python -m clip_engine report     # what the strategy has learned, earnings, links to submit
"""
import logging
import os
import subprocess
import sys
import time

import requests

from . import dashboard, db, manual, narrate, pipeline, platforms, strategy
from .config import Settings
from . import youtube
from .youtube import YouTube

TICK_MINUTES = 5
# While clips are being made, touch the network this often. Railway puts a sleeping-enabled service to
# sleep after 10 minutes without outbound traffic, and a long transcription makes none.
KEEP_AWAKE_URL = "https://www.gstatic.com/generate_204"
PRODUCE_EVERY_HOURS = 3
SCORE_EVERY_HOURS = 1
CLEANUP_EVERY_HOURS = 24  # delete leftover uploads and work files once a day
CLIPS_PER_CYCLE = 2

log = logging.getLogger("clip_engine")


# The hourly wake-up never lands on exactly the same second, so "every hour" allows a little early.
# Without it, a wake 30 seconds short of the hour would push the task back a whole hour.
DUE_GRACE_SECONDS = 10 * 60


def due(conn, key: str, every_hours: float) -> bool:
    """True (and records the run) if the task hasn't run in the last every_hours."""
    last = float(db.get(conn, key, "0"))
    if time.time() - last < every_hours * 3600 - DUE_GRACE_SECONDS:
        return False
    db.put(conn, key, str(time.time()))
    return True


_producer: subprocess.Popen | None = None


def connection_signature(conn, settings: Settings) -> tuple:
    return (youtube.stored_token(conn, settings), youtube.auto_posting_on(conn))


def build_publishers(conn, base_settings: Settings):
    """(settings with the current YouTube token, YouTube client or None, publishers by platform)."""
    settings = youtube.effective_settings(conn, base_settings)
    yt = YouTube(settings) if settings.youtube_refresh_token else None
    pubs = platforms.enabled(settings, conn, yt)
    auto = [name for name, pub in pubs.items() if not platforms.is_manual(pub)]
    db.put(conn, "auto_platforms", ",".join(auto))
    # A platform posted by hand has nothing to send on its own: anything still queued for it waits for you instead.
    for name in pubs:
        if name not in auto:
            conn.execute("UPDATE posts SET status = 'ready' WHERE platform = ? AND status = 'queued'", (name,))
    conn.commit()
    log.info("posting automatically to: %s; from your phone: %s", ", ".join(auto) or "none",
             ", ".join(n for n in pubs if n not in auto) or "none")
    return settings, yt, pubs


def start_producer() -> subprocess.Popen:
    """Make clips in a separate process. Whisper and the video frames need up to 3 GB; when the
    process exits that memory goes back, so the always-on part stays small (Railway bills memory
    by the minute). Scheduled posts keep going out meanwhile."""
    global _producer
    _producer = subprocess.Popen([sys.executable, "-m", "clip_engine", "produce"])
    return _producer


def producing() -> bool:
    return _producer is not None and _producer.poll() is None


def can_produce() -> bool:
    """Clips need Claude. Without a key, skip the download and transcription instead of failing after them."""
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def keep_awake() -> None:
    try:
        requests.head(KEEP_AWAKE_URL, timeout=10)
    except requests.RequestException:
        pass


def wait_for_next_tick(conn, seconds: int = TICK_MINUTES * 60, step: int = 10, sleep=time.sleep) -> None:
    """Sleep until the next 5-minute tick, but wake within seconds when Make clips now is tapped."""
    for _ in range(seconds // step):
        sleep(step)
        if db.get(conn, "run_now") == "1" and db.get(conn, "paused") != "1" and not producing():
            return


def tick(conn, settings: Settings, pubs) -> None:
    """One pass of the scheduler. Every step is isolated so one failure doesn't stop the rest."""
    if db.get(conn, "paused") == "1":
        return
    steps = [("publish", lambda: pipeline.publish_due(conn, settings, pubs)),
             ("alerts", lambda: pipeline.send_alerts(conn, settings.digest_webhook_url, settings.public_base_url))]
    if not producing() and due(conn, "last_cleanup", CLEANUP_EVERY_HOURS):
        # checked again when it runs: a clip run may have started in this same tick
        steps.append(("cleanup", lambda: 0 if producing() else pipeline.cleanup_orphans(conn, settings)))
    if due(conn, "last_score", SCORE_EVERY_HOURS):
        steps += [("score", lambda: pipeline.score(conn, settings, pubs)),
                  ("views", lambda: pipeline.refresh_views(conn, pubs)),
                  ("digest", lambda: pipeline.send_digest(conn, settings.digest_webhook_url))]
    if not producing() and manual.recover_inflight(conn):
        # The clip-making process died part-way (out of memory, killed) and never finished: retry your video.
        pipeline.set_status(conn, "idle", "The last run stopped before it finished. Your video is back in line and is "
                                          "being clipped again.")
        db.put(conn, "run_now", "1")
    if can_produce() and not producing():
        asked = db.get(conn, "run_now") == "1"
        # No credit or a bad key: starting again by itself would only waste server time until you fix it.
        if asked or db.get(conn, "ai_blocked") != "1" and due(conn, "last_produce", PRODUCE_EVERY_HOURS):
            db.put(conn, "run_now", "0")
            reason = pipeline.nothing_to_do(conn, settings)
            if not reason:
                pipeline.set_status(conn, "running", "Step 1 of 4: opening your video.")
                start_producer()
            elif asked:
                pipeline.set_status(conn, "idle", reason)
    for name, fn in steps:
        try:
            fn()
        except Exception as exc:
            log.exception("%s failed; will retry later", name)
            pipeline.notify(settings.digest_webhook_url, f"clip-engine: {name} failed and will retry: {exc!r}")


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    command = argv[1] if len(argv) > 1 else "run"
    settings = Settings()
    conn = db.connect(settings.db_path)

    if command == "narrate":
        if argv[3] in ("hook", "hooks"):
            from . import hooks
            return 0 if hooks.run(conn, settings, int(argv[2]), argv[3]) else 1
        return 0 if narrate.run(conn, settings, int(argv[2]), argv[3]) else 1
    if command == "report":
        print("What works (higher score = more views/earnings):")
        for row in strategy.leaderboard(conn):
            print(f"  {row['dimension']:12} {row['arm']:24} n={row['n']:<4} score={row['mean']:.2f}")
        print("\nEstimated campaign earnings:")
        for row in pipeline.earnings(conn, settings):
            print(f"  {row['campaign']:24} posts={row['posts']:<4} views={row['views']:<9} ${row['estimated_usd']}")
        print("\nLinks to submit:")
        for row in pipeline.pending_submissions(conn):
            print(f"  [{row['campaign_id']}] {row['platform']:9} {row['url']}  {row['title']}")
        return 0

    # base holds only the Railway variables. The saved YouTube login is layered on top each time, so
    # a Disconnect isn't undone by an old copy of the login kept in memory.
    base = settings
    settings, yt, pubs = build_publishers(conn, base)
    if command == "produce":
        waiting = len(manual.queue(conn))
        try:
            import anthropic  # loaded only here, in the short-lived clip-making process
            made = pipeline.produce(conn, settings, anthropic.Anthropic(), yt, pubs, CLIPS_PER_CYCLE)
        except Exception as exc:
            log.exception("produce failed; will retry next cycle")
            from . import ai
            kind, text = ai.trouble(exc) or ("", (
                "Something went wrong. Your video is saved and I'll try again by myself within 3 hours." if manual.queue(conn)
                else "That video didn't work after a few tries. Try another one."))
            db.put(conn, "ai_blocked", "1" if kind == "account" else "0")
            if kind == "busy":
                db.put(conn, "last_produce", str(time.time() - (PRODUCE_EVERY_HOURS - 1) * 3600))
            pipeline.set_status(conn, "failed", text)
            pipeline.notify(settings.digest_webhook_url, f"clip-engine: produce failed and will retry: {exc!r}")
            return 1
        db.put(conn, "ai_blocked", "0")
        pipeline.chain_next(conn, made or len(manual.queue(conn)) < waiting)
        if made:
            pipeline.set_status(conn, "done", f"Made {made} new clip{'s' if made > 1 else ''}. Scroll up to review "
                                              f"{'them' if made > 1 else 'it'}. {db.get(conn, 'produce_note')}".strip())
        else:
            pipeline.set_status(conn, "idle", db.get(conn, "produce_note") or "No clips were made this time.")
    elif command == "publish":
        pipeline.publish_due(conn, settings, pubs)
    elif command == "score":
        pipeline.score(conn, settings, pubs)
    elif command == "run":
        if manual.recover_inflight(conn):
            log.info("a video that was being clipped when the server stopped is back in the queue")
        dashboard.start(base)
        signature = connection_signature(conn, base)
        while True:
            # Picks up Connect, Disconnect and the automatic-posting switch without a restart.
            if connection_signature(conn, base) != signature:
                signature = connection_signature(conn, base)
                settings, yt, pubs = build_publishers(conn, base)
            tick(conn, settings, pubs)
            if producing():
                keep_awake()
            wait_for_next_tick(conn)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
