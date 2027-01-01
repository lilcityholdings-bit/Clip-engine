"""Clips are easy to find, and asking for a new version never leaves you with nothing."""
import pytest

from clip_engine import dashboard, db, manual, pipeline
from clip_engine.config import Settings
from tests.test_core import FakePub
from tests.test_rough_edges import _spin
from tests.test_example import _run
from tests.test_smart_cuts import _answers


def _one(tmp_path, monkeypatch):
    from clip_engine import strategy
    monkeypatch.setattr(strategy, "length_range", lambda arms: (5, 9))
    conn, _ = _run(tmp_path, monkeypatch, _answers(*_spin(1, 7, "First one")), count=1)
    return conn, Settings(data_dir=tmp_path)


def _ids(conn):
    return [c["id"] for c in pipeline.awaiting_review(conn)]


def test_home_lists_the_other_clips_and_the_clips_page_is_never_blank(tmp_path, monkeypatch):
    conn, settings = _one(tmp_path, monkeypatch)
    page = dashboard.render(conn, settings)
    assert 'id="home-clips"' not in page  # the only clip is already in the big box
    for n in range(2, 8):
        conn.execute("INSERT INTO clips (source_identifier, start_sec, end_sec, title, description, tags, arms, file_path, media_token)"
                     " SELECT source_identifier, ?, ?, 'Clip ' || ?, description, tags, arms, file_path, ? FROM clips WHERE id = 1", (n, n + 9, n, str(n) * 32))
        conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, 'tiktok', 'review', datetime('now'))", (n,))
    home = dashboard.render(conn, settings).split('id="home-clips"')[1].split("</section>")[0]
    assert "More clips (6)" in home and home.count('class="clip"') == 4 and "See all my clips" in home
    for n in range(1, 8):
        conn.execute("UPDATE posts SET status = 'rejected' WHERE clip_id = ?", (n,))
    pipeline.set_status(conn, "done", "None scored 75 or more.")
    page = dashboard.render(conn, settings)
    empty = page.split('id="clips"')[1].split("</section>")[0]
    assert "No clips here right now" in empty and "None scored 75" in empty and "Add a video" in empty and "You have no clips right now" in page


@pytest.mark.parametrize("better", [True, False])
def test_the_old_clip_stays_until_a_better_one_is_made(tmp_path, monkeypatch, better):
    conn, settings = _one(tmp_path, monkeypatch)
    assert "stays until" in pipeline.redo(conn, 1, "more action")
    assert _ids(conn) == [] and "A new version is being made" in dashboard.render(conn, settings)
    if not better:  # every try scores too low
        monkeypatch.setenv("MIN_SCORE", "75")
        monkeypatch.setattr(pipeline, "finish", lambda *a, **k: {"grades": {"score": 40, "start": 4, "hold": 4, "payoff": 4}})
        monkeypatch.setattr(pipeline, "_story", lambda *a, **k: None)
    answers = _answers(*_spin(10, 18, "New one"))
    made = pipeline.produce(conn, settings, answers, None, {"tiktok": FakePub("tiktok")}, 1)
    assert made == int(better) and _ids(conn) == ([2] if better else [1]) and manual.being_redone(conn) == set()
    if not better:
        assert "scored 40" in db.get(conn, "produce_note") and "I kept your old clip" in db.get(conn, "produce_note")
        assert pipeline.redo(conn, 1, "try again").startswith("Got it")  # its video is still here


def test_clips_with_the_same_caption_are_told_apart_by_their_big_words():
    row = {"id": 1, "title": "#Ad", "hook_text": "He walked in <alone>", "has_video": False, "media_token": "", "state": "waiting", "posts": [], "seconds": 20}
    assert "He walked in &lt;alone&gt;" in dashboard._clip_row(row) and "#Ad" not in dashboard._clip_row(row)
    assert "#Ad" in dashboard._clip_row({**row, "hook_text": ""})


def test_progress_is_shown_while_more_videos_wait_their_turn(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    db.put(conn, "run_now", "1")
    assert "Starting now" in dashboard._status(conn)
    pipeline.set_status(conn, "running", "Step 4 of 4: making clip 2 of 8.")
    assert "making clip 2 of 8" in dashboard._status(conn)
