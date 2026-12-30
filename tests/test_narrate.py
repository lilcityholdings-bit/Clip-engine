"""Narration: a voice on a finished clip that can be changed or taken off, only where the rules allow it."""
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlencode

import numpy as np
import pytest

from clip_engine import ai, campaigns, dashboard, db, media, narrate, pipeline, speech
from clip_engine.config import Settings
from tests.test_manual import _campaign, _get, server  # noqa: F401  (server is a fixture)
from tests.test_parts import _send

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
TOKEN = "a" * 32


def _tone(seconds, hz=300):
    return (0.3 * np.sin(2 * np.pi * hz * np.arange(int(seconds * speech.RATE)) / speech.RATE)).astype(np.float32)


@pytest.fixture
def voice(monkeypatch):
    """A stand-in voice: half a second per word."""
    asked = []

    def say(text, name, data_dir, speed=1.0):
        asked.append((text, name, round(speed, 2)))
        words = text.split()
        return _tone(0.5 * len(words) / speed), [{"word": w, "start": 0.5 * n / speed, "end": 0.5 * (n + 1) / speed} for n, w in enumerate(words)]
    monkeypatch.setattr(speech, "say", say)
    return asked


def _clip(tmp_path, campaign=None, status="review", sound=False, seconds=4):
    conn, folder = db.connect(tmp_path / "clip_engine.db"), tmp_path / "clips"
    folder.mkdir(exist_ok=True)
    f = folder / f"{TOKEN}.mp4"
    extra = ["-f", "lavfi", "-i", f"sine=1000:d={seconds}", "-shortest"] if sound else []
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=blue:s=270x480:d={seconds}:r=30", *extra, "-pix_fmt", "yuv420p", str(f)], check=True)
    cid = conn.execute("INSERT INTO clips (source_identifier, campaign_id, start_sec, end_sec, title, description, tags, arms, file_path, media_token)"
                       " VALUES ('s', ?, 0, 4, 'The keep', 'cap', '[]', '{}', ?, ?)", (campaign, str(f), TOKEN)).lastrowid
    conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (?, 'tiktok', ?, datetime('now'))", (cid, status))
    conn.commit()
    return conn, Settings(data_dir=tmp_path), cid


def _make(conn, settings, cid, script="Not welcome in here", voice="af_heart", words=True):
    narrate.ask(conn, settings, cid, "make", script, voice, words, start=lambda *a: None)
    return narrate.run(conn, settings, cid, "make")


def _file(conn, cid):
    return Path(conn.execute("SELECT file_path FROM clips WHERE id = ?", (cid,)).fetchone()[0])


def _level(video, start, seconds, hz):
    """How strong one tone is in a part of the sound."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(seconds), "-i", str(video), "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.float32)
    return float(np.abs(np.fft.rfft(x))[int(round(hz * len(x) / 8000))] / len(x))


def test_a_silent_clip_gets_a_voice_with_its_words_and_can_go_back(tmp_path, voice):
    conn, settings, cid = _clip(tmp_path)
    before = _file(conn, cid)
    assert _make(conn, settings, cid), narrate.info(conn, cid)
    after = _file(conn, cid)
    assert after != before and before.exists() and media.has_audio(after) and abs(media.duration(after) - 4) < 0.1
    assert conn.execute("SELECT media_token FROM clips").fetchone()[0] == after.stem  # a new address, so phones don't play the old one
    assert _level(after, 0.5, 1.5, 300) > 20 * _level(after, 3, 0.9, 300)

    def white(f):
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(f), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
        return (np.frombuffer(raw, np.uint8) > 200).sum()
    assert white(after) > 50 and white(before) == 0
    assert _make(conn, settings, cid, "Other words", words=False)  # made from the clean clip again, not on top of the first voice
    again = _file(conn, cid)
    assert not after.exists() and before.exists() and white(again) == 0
    narrate.take_off(conn, settings, cid)
    assert _file(conn, cid) == before and not again.exists() and narrate.info(conn, cid)["script"] == "Other words"


def test_the_games_own_sound_drops_while_the_voice_talks(tmp_path, voice):
    conn, settings, cid = _clip(tmp_path, sound=True)
    assert _make(conn, settings, cid, "one two three")
    out = _file(conn, cid)
    assert _level(out, 0.6, 1, 1000) < 0.4 * _level(out, 3, 0.9, 1000) and _level(out, 0.6, 1, 300) > _level(out, 0.6, 1, 1000)


def test_a_script_that_is_too_long_is_read_faster_or_sent_back(tmp_path, voice):
    conn, settings, cid = _clip(tmp_path)
    assert _make(conn, settings, cid, "one two three four five six seven eight") and voice[-1][2] > 1
    assert not _make(conn, settings, cid, " ".join(["word"] * 20))
    got = narrate.info(conn, cid)
    assert got["state"] == "failed" and "Take out about" in got["message"] and got["script"].startswith("word")
    assert not list((tmp_path / "clips").glob("*.voice")) and _file(conn, cid).exists()


def test_a_campaign_must_allow_it_and_a_posted_clip_is_left_alone(tmp_path, voice):
    camp = _campaign(tmp_path)
    conn, settings, cid = _clip(tmp_path, "pod")
    with pytest.raises(narrate.NarrationError, match="off for this campaign"):
        _make(conn, settings, cid)
    camp.allow_narration = True
    campaigns.save(tmp_path, camp)
    assert _make(conn, settings, cid)
    campaigns.remove(tmp_path, "pod")
    with pytest.raises(narrate.NarrationError, match="deleted"):
        _make(conn, settings, cid)
    campaigns.save(tmp_path, camp)
    narrate.ask(conn, settings, cid, "make", "Hi there", "af_heart", start=lambda *a: None)
    with pytest.raises(narrate.NarrationError, match="still working"):
        _make(conn, settings, cid)
    was = _file(conn, cid)
    conn.execute("UPDATE posts SET status = 'posted'")  # it went out while the voice was being made
    conn.commit()
    assert not narrate.run(conn, settings, cid, "make") and _file(conn, cid) == was and was.exists()
    assert len(list((tmp_path / "clips").glob("*.mp4"))) == 2


def test_your_own_recording(tmp_path, monkeypatch):
    conn, settings, cid = _clip(tmp_path)
    with pytest.raises(narrate.NarrationError, match="Record your voice"):
        _make(conn, settings, cid, "", narrate.ME)
    f = tmp_path / "r.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=300:d=9", "-c:a", "libopus", str(f)], check=True)
    with open(f, "rb") as s:
        narrate.save_recording(s, f.stat().st_size, settings, cid)
    monkeypatch.setattr(media, "transcribe", lambda path, model: ([], [{"word": " Hello", "start": 0.2, "end": 0.8}]) if path.exists() else 1 / 0)
    assert _make(conn, settings, cid, "", narrate.ME), narrate.info(conn, cid)
    assert abs(media.duration(_file(conn, cid)) - 4) < 0.1 and not narrate.computer_voice(narrate.info(conn, cid))
    narrate.recording_path(settings, cid).write_bytes(b"noise")
    assert not _make(conn, settings, cid, "", narrate.ME) and "Record it again" in narrate.info(conn, cid)["message"]


def test_deleting_a_clip_removes_everything_and_cleanup_keeps_what_is_needed(tmp_path, voice):
    conn, settings, cid = _clip(tmp_path)
    assert _make(conn, settings, cid)
    narrate.recording_path(settings, cid).write_bytes(b"x")
    pipeline.cleanup_orphans(conn, settings, now=__import__("time").time() + 10 * 86400)
    assert len(list((tmp_path / "clips").glob("*.mp4"))) == 2
    narrate.recording_path(settings, cid).write_bytes(b"x")
    pipeline.delete_clip(conn, cid)
    assert not list((tmp_path / "clips").iterdir())


def test_claude_writes_words_the_owner_can_read_first(tmp_path, monkeypatch):
    conn, settings, cid = _clip(tmp_path)
    seen = {}

    def answer(client, prompt, schema, effort):
        seen["text"] = prompt[0]["text"]
        return {"script": "The keep is not welcome. "}
    monkeypatch.setattr(ai, "_json_call", answer)
    narrate.ask(conn, settings, cid, "write", "about the paladins", start=lambda *a: None)
    assert narrate.run(conn, settings, cid, "write", claude=object())
    got = narrate.info(conn, cid)
    assert (got["state"], got["script"]) == ("written", "The keep is not welcome.") and _file(conn, cid).stem == TOKEN  # nothing on the clip yet
    assert "about the paladins" in seen["text"] and f"At most {narrate.word_limit(4)} words" in seen["text"] and "Never invent" in seen["text"]
    monkeypatch.setattr(ai, "_json_call", lambda *a, **k: {"script": ""})
    narrate.ask(conn, settings, cid, "write", start=lambda *a: None)
    assert not narrate.run(conn, settings, cid, "write", claude=object()) and "Write it yourself" in narrate.info(conn, cid)["message"]


def test_the_page(server, tmp_path, monkeypatch, voice):  # noqa: F811
    base, _ = server
    camp = _campaign(tmp_path)
    conn, settings, cid = _clip(tmp_path, "pod")
    started = []
    monkeypatch.setattr(narrate, "_start", lambda *a: started.append(a))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    def page():
        return _get(f"{base}/clip/{cid}", "s3cret").read().decode()

    def post(**form):
        return _get(base + "/clip/narrate", "s3cret", data=urlencode({"id": cid, **form}).encode()).read().decode()
    assert "Narration is off for this campaign" in page() and "off for this campaign" in post(do="make", notes="Hi", voice="af_heart") and not started
    camp.allow_narration = True
    campaigns.save(tmp_path, camp)
    assert 'data-voice="me"' in page() and "Write it for me" in page()
    assert "Write what the voice should say first" in post(do="make", notes=" ", voice="af_heart")
    assert "Adding the voice" in post(do="make", notes="It's <b>here</b>", voice="am_michael", words="on") and started == [(cid, "make")]
    assert narrate.run(conn, settings, cid, "make")
    done = page()
    assert "The voice is on" in done and "AI-generated" in done and "&lt;b&gt;here" in done and "<b>here</b>" not in done
    post(do="off")
    assert _file(conn, cid).stem == TOKEN
    assert _send(base, f"/clip/voice?id={cid}", b"abc")[0] == 200 and _send(base, "/clip/voice?id=999", b"abc")[0] == 400
    assert _send(base, f"/clip/voice?id={cid}", b"abc", password="no")[0] == 401
    conn.execute("UPDATE posts SET status = 'posted'")
    conn.commit()
    assert "Add narration" not in page()
    form = {"name": "A", "program_url": "https://x.y", "rate": "1", "allow_narration": "on"}
    assert campaigns.from_form(form, ["tiktok"]).allow_narration and "any other sound" in " ".join(dashboard.campaign_checklist(campaigns.from_form(form, ["tiktok"])))


def test_a_run_that_died_does_not_block_the_clip(tmp_path):
    conn, _, cid = _clip(tmp_path)
    conn.execute("UPDATE clips SET narration = ?", (json.dumps({"state": "making", "at": 1}),))
    assert narrate.info(conn, cid)["state"] == "failed"


def test_words_and_their_times():
    assert speech.sentences("Hi there... it\u2019s \U0001f600 on. New #one!") == ["Hi there\u2026", "it's on.", "New one!"]
    assert speech._spread(["$10,000", "in"], [(0, 1), (1, 2), (2, 3)])[0]["end"] == pytest.approx(3 * 8 / 11)
    assert speech.BREAK.split("It is 1.5, or $10,000.")[::2] == ["It is 1.5", " or $10,000", ""]


@pytest.mark.skipif(not shutil.which("espeak-ng"), reason="needs espeak-ng")
def test_how_words_sound():
    assert speech._sounds("their own").endswith("ˈOn") and speech._sounds("$10,000").endswith("dˈɑləɹz")  # the last sound isn't lost


def test_only_the_exact_voice_files_are_used(tmp_path, monkeypatch):
    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            yield b"something else"
    monkeypatch.setattr(speech.requests, "get", lambda *a, **k: Reply())
    with pytest.raises(RuntimeError, match="not the voice file"):
        speech._fetch(tmp_path, "tokenizer.json")
    assert not [f for f in tmp_path.rglob("*") if f.is_file()]
