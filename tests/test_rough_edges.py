"""What happens when things go wrong, in the owner's words, without losing a video."""
from unittest.mock import MagicMock

import pytest

import anthropic
from clip_engine import __main__ as app
from clip_engine import ai, dashboard, db, manual, pipeline
from clip_engine.config import Settings
from tests.test_core import FakePub
from tests.test_example import _run
from tests.test_smart_cuts import _answers, _moment


def _error(status, message):
    kind = {400: anthropic.BadRequestError, 401: anthropic.AuthenticationError, 529: anthropic.InternalServerError}[status]
    return kind(message, response=MagicMock(status_code=status, headers={}), body=None)


NO_CREDIT = _error(400, "Your credit balance is too low to access the Anthropic API.")


def test_problems_with_claude_are_told_apart_from_problems_with_a_video():
    assert ai.trouble(NO_CREDIT)[0] == "account" and "credit has run out" in ai.trouble(NO_CREDIT)[1]
    assert ai.trouble(_error(401, "invalid x-api-key"))[0] == "account"
    assert ai.trouble(_error(529, "Overloaded"))[0] == "busy"
    assert ai.trouble(_error(400, "messages: too long")) is None and ai.trouble(RuntimeError("ffmpeg")) is None


@pytest.mark.parametrize("extra", [{}, {"look": None}])
def test_running_out_of_credit_never_costs_you_the_video(tmp_path, monkeypatch, extra):
    claude = MagicMock()
    claude.beta.messages.create.side_effect = NO_CREDIT
    with pytest.raises(anthropic.BadRequestError):
        _run(tmp_path, monkeypatch, claude, **extra)
    conn = db.connect(tmp_path / "caps.db")
    for _ in range(4):  # more tries than a broken video gets
        with pytest.raises(anthropic.BadRequestError):
            pipeline.produce(conn, Settings(data_dir=tmp_path), claude, None, {"tiktok": FakePub("tiktok")}, 1)
    [item] = manual.queue(conn)
    assert (tmp_path / "uploads" / "ep1.mp4").exists() and not item.get("attempts")


def test_without_credit_it_waits_for_you_and_offers_try_again(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "x.db")
    settings = Settings(data_dir=tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    started = []
    monkeypatch.setattr(app, "start_producer", lambda: started.append(1))
    monkeypatch.setattr(pipeline, "nothing_to_do", lambda *a: "")
    db.put(conn, "ai_blocked", "1")
    pipeline.set_status(conn, "failed", ai.trouble(NO_CREDIT)[1])
    app.tick(conn, settings, {})
    assert not started
    page = dashboard._status(conn)
    assert "credit has run out" in page and "Try again</button>" in page
    db.put(conn, "run_now", "1")
    app.tick(conn, settings, {})
    assert started


def _spin(start, end, title):
    check = {"clips": [{"clip": 0, "keep": True, "start": start, "end": end, "title": title, "hook_text": "", "score": 8, "why": "w"}]}
    return {"clips": [_moment(start, end, title=title)]}, check


def test_two_clips_of_one_video_can_both_be_redone_and_never_repeat_each_other(tmp_path, monkeypatch):
    from clip_engine import strategy
    monkeypatch.setattr(strategy, "length_range", lambda arms: (5, 9))
    both = {"clips": [_moment(1, 7, title="First bit"), _moment(10, 18, title="Second bit")]}
    checked = {"clips": [{"clip": i, "keep": True, "start": s, "end": e, "title": t, "hook_text": "", "score": 8, "why": "w"}
                         for i, (s, e, t) in enumerate([(1, 7, "First bit"), (10, 18, "Second bit")])]}
    conn, _ = _run(tmp_path, monkeypatch, _answers(both, checked), count=2)
    assert conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0] == 2
    assert pipeline.redo(conn, 1, "more action").startswith("Got it")
    assert pipeline.redo(conn, 2, "more calm").startswith("Got it")  # used to say the video was gone
    assert len(manual.queue(conn)) == 2
    pubs, settings = {"tiktok": FakePub("tiktok")}, Settings(data_dir=tmp_path)
    assert pipeline.produce(conn, settings, _answers(*_spin(10, 18, "New one")), None, pubs, 1) == 1
    assert (tmp_path / "uploads" / "ep1.mp4").exists()  # the second one still needs it
    claude = _answers(*_spin(10, 18, "New one again"))  # the same footage as the clip just made
    assert pipeline.produce(conn, settings, claude, None, pubs, 1) == 0
    assert "10-18" in str(claude.beta.messages.create.call_args_list[0])


def test_fewer_clips_than_asked_is_explained(tmp_path, monkeypatch):
    conn, _ = _run(tmp_path, monkeypatch, _answers(*_spin(10, 18, "Only one")), count=3, seconds="10-20")
    assert "You asked for 3, but only 1 part was good enough." in db.get(conn, "produce_note")


def test_a_full_disk_is_explained_before_anything_is_sent(tmp_path, monkeypatch):
    import io
    from types import SimpleNamespace
    monkeypatch.setattr(manual.shutil, "disk_usage", lambda p: SimpleNamespace(free=10))
    with pytest.raises(manual.UploadError, match="enough space"):
        manual.save_upload(io.BytesIO(b"x" * 100), 100, "a.mp4", tmp_path)
