"""Videos that aren't in English, films with subtitles, and wide pictures with no face to follow."""
import json
import shutil
import subprocess
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest

from clip_engine import ai, layout, manual, media, moments, pipeline
from tests.test_example import _run
from tests.test_manual import _campaign, server  # noqa: F401  (server is a fixture)
from tests.test_parts import _send
from tests.test_smart_cuts import _answers, _moment

SRT = "1\r\n00:00:10,000 --> 00:00:12,000\r\n<i>Screw</i> nationalism...\r\n\r\n2\n00:00:13.5 --> 00:01:15.25 align:left\nWe just\ngot a call.\n\nnonsense"


def test_subtitle_files_are_read():
    assert manual.clean_subtitles(SRT) == [[10.0, 12.0, "Screw nationalism..."], [13.5, 75.25, "We just got a call."]]
    assert manual.clean_subtitles("WEBVTT\n\n00:01.000 --> 00:02.000\nHi") == [[1.0, 2.0, "Hi"]]
    assert manual.clean_subtitles("") == [] == manual.clean_subtitles("hello\n\nthere")


def test_known_words_are_timed_across_their_line():
    words = moments.spread("Hey, Makoto friend", 10, 13)
    assert [w["word"] for w in words] == [" Hey,", " Makoto", " friend"] and words[0]["start"] == 10 and words[-1]["end"] == pytest.approx(13, abs=0.01)
    assert all(a["end"] == b["start"] for a, b in zip(words, words[1:])) and moments.spread("", 1, 2) == []


def test_only_letters_the_captions_cannot_show_count_as_foreign():
    assert moments.foreign("もういい") and moments.foreign("Привет") and moments.foreign("ok もういいよ")
    assert not any(map(moments.foreign, ("Hello", "¿Qué pasó, señor?", "Łódź", "123 !", "")))


def _said(*lines):
    segments = [{"start": float(a), "end": float(b), "text": t, "window": 0, "energy": 1.0} for a, b, t in lines]
    return segments, [{"start": s["start"], "end": s["end"], "word": " " + s["text"]} for s in segments]


@pytest.mark.parametrize("answer, expected", [
    (["Enough already", ""], ["Enough", "already", "Hello"]),   # a line it can't make out is left out
    (["もういい", "Go"], ["Hello", "Go"]),                       # still not English: never shown as boxes
    (["only one"], ["Hello"]), (None, ["Hello"])])
def test_other_languages_become_english_captions(tmp_path, monkeypatch, answer, expected):
    monkeypatch.setattr(media, "frame_at", lambda *a: b"j")
    claude = _answers({"lines": answer}) if answer else MagicMock()
    if not answer:
        claude.beta.messages.create.side_effect = RuntimeError("down")
    segments, words = _said((0, 2, "もういい"), (3, 4, "Hello"), (5, 6, "行くぞ"))
    segments, words = pipeline._english(claude, tmp_path / "v.mp4", segments, words, tmp_path / "w")
    assert [w["word"].strip() for w in words] == expected and not any(moments.foreign(s["text"]) for s in segments)


def test_english_videos_never_ask(tmp_path):
    claude = MagicMock()
    given = _said((0, 2, "Hello there"))
    assert pipeline._english(claude, tmp_path / "v.mp4", *given, tmp_path) == given and not claude.beta.messages.create.called


def test_the_shape_follows_what_has_to_stay_visible():
    w, h = 3840, 1588  # a film
    face, two, wide = (0.4, 0.6), (0.3, 0.6), (0.3, 0.7)
    shape = lambda *s: layout.fit([(n * 2.0, 2.0, *x) for n, x in enumerate(s)], w, h)  # noqa: E731
    assert (shape(face, face).kind, shape(face, face).keys) == ("track", [(0.0, 0.5), (2.0, 0.5)])
    assert (shape(two, two).kind, shape(two, two).ratio, shape(two, two).whole) == ("window", 4 / 5, [])
    assert (shape(wide, wide, face).kind, shape(wide, wide, face).ratio) == ("window", 1.0)
    mixed = shape(face, face, (0, 1))  # full screen, and the shot that needs its width gets it
    assert (mixed.kind, mixed.ratio, mixed.whole) == ("window", 9 / 16, [(4.0, 6.0)]) and shape((0, 1), (0, 1), face).kind == "blur"
    assert layout.fit([(0, 5, 0.4, 0.5)], 1080, 1920).kind == "blur"
    both = shape((0.22, 0.78), (0.22, 0.78), face)  # two people far apart: bigger than a thin strip
    assert (both.kind, both.ratio, both.whole) == ("window", 4 / 3, [])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("ratio, kind", [(9 / 16, "track"), (4 / 5, "window"), (1.0, "window")])
def test_the_picture_is_cut_around_each_shot(tmp_path, ratio, kind):
    wide, out = tmp_path / "w.mp4", tmp_path / "o.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=480x400:r=30:d=2", "-f", "lavfi", "-i", "color=blue:s=480x400:r=30:d=2",
                    "-filter_complex", "hstack", str(wide)], check=True)
    subs = media.captions_ass([], 0, 2, "short")
    media.render(wide, out, 0, 2, "short", subs, frame=layout.Layout(kind, keys=[(0.0, 0.1), (1.0, 0.9)], ratio=ratio))
    assert media._dimensions(out) == (1080, 1920)

    def middle(at):
        return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(out), "-frames:v", "1", "-vf", "crop=40:40,scale=1:1", "-f", "rawvideo",
                               "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    first, last = middle(0.5), middle(1.5)
    assert first[0] > 200 > first[2] and last[2] > 200 > last[0]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_shot_that_needs_its_width_is_shown_whole(tmp_path):
    wide, out = tmp_path / "w.mp4", tmp_path / "o.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=480x400:r=30:d=2", "-f", "lavfi", "-i", "color=blue:s=480x400:r=30:d=2",
                    "-filter_complex", "hstack", str(wide)], check=True)
    media.render(wide, out, 0, 2, "short", media.captions_ass([], 0, 2, "short"),
                 frame=layout.Layout("window", keys=[(0.0, 0.1), (1.0, 0.1)], whole=[(1.0, 2.0)]))

    def right(at):
        return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(out), "-frames:v", "1", "-vf", "crop=40:40:1000:940,scale=1:1", "-f", "rawvideo",
                               "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    assert right(0.5)[0] > 200 and right(0.94)[0] > 200 and right(1.04)[2] > 200 and right(1.5)[2] > 200


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_aiming_looks_at_every_shot_and_falls_back_to_the_whole_picture(tmp_path):
    film = tmp_path / "f.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=white:s=960x400:r=30:d=3", "-f", "lavfi", "-i", "color=black:s=960x400:r=30:d=3",
                    "-filter_complex", "concat=n=2", str(film)], check=True)
    got = pipeline._aim(_answers({"shots": [{"left": 10, "right": 20}, {"left": 90, "right": 80}]}), film, 1, 6, tmp_path)
    assert got.kind == "track" and got.keys == [(0.0, pytest.approx(0.15)), (pytest.approx(2, abs=0.05), pytest.approx(0.85))]
    assert pipeline._aim(_answers({"shots": []}), film, 1, 6, tmp_path).kind == "blur"


def test_a_subtitle_file_gives_the_captions_and_survives_the_queue(tmp_path, monkeypatch, server):  # noqa: F811
    monkeypatch.setattr(media, "transcribe", lambda *a: pytest.fail("the words were given"))
    check = {"clips": [{"clip": 0, "keep": True, "start": 10, "end": 18, "title": "Go", "hook_text": "Look", "score": 8, "why": "w"}]}
    lines = [[10.5, 17.5, "We could always just make our own country"], [20, 24, "one two three four five six seven eight nine ten eleven twelve thirteen"]]
    conn, seen = _run(tmp_path, monkeypatch, _answers({"clips": [_moment(10, 18)]}, check), subtitles=lines)
    assert "COUNTRY" in seen["captions"].upper() and conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0] == 1
    base, other = server
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    _campaign(tmp_path)
    assert _send(base, "/manual-video/upload?" + urlencode({"campaign": "pod", "name": "a.mp4", "subtitles": SRT}), b"abc")[0] == 200
    assert manual.queue(other)[-1]["subtitles"][0] == [10.0, 12.0, "Screw nationalism..."]


def test_the_questions_say_what_matters():
    claude = _answers({"lines": ["Hi"]})
    assert ai.in_english(claude, [({"start": 1, "end": 2, "text": "やあ"}, b"j")]) == ["Hi"]
    assert "printed on the picture, copy those exactly" in json.dumps(claude.beta.messages.create.call_args.kwargs["messages"])


def test_captions_never_mix_two_sentences():
    words = moments.spread("Not happy lately. Listen, Mr. Ono. Be free", 0, 6)
    import re
    shown = {re.sub(r"{[^}]*}", "", line.split(",", 4)[4]) for line in media.captions_ass(words, 0, 6, "short").splitlines() if line.startswith("Dialogue")}
    assert shown == {"NOT HAPPY LATELY.", "LISTEN, MR.", "ONO.", "BE FREE"}
