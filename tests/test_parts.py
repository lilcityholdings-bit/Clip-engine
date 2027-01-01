"""Videos arrive in pieces, so a dropped connection never means starting over."""
import base64
import io
import json
import shutil
import subprocess
import urllib.error
import urllib.request
from urllib.parse import urlencode

import pytest

from clip_engine import manual, media
from tests.test_manual import _campaign, _get, server  # noqa: F401  (server is a fixture)


def _send(base, path, body=b"", password="s3cret"):
    req = urllib.request.Request(base + path, data=body, method="POST")
    req.add_header("Origin", base)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"me:{password}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw.startswith(b"{") else raw


def test_a_video_sent_in_pieces_is_queued_whole(server, tmp_path, monkeypatch):  # noqa: F811
    base, conn = server
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    _campaign(tmp_path)
    part = lambda body, **q: _send(base, "/manual-video/part?" + urlencode({"total": 10, "name": "a.mp4", **q}), body)  # noqa: E731
    code, got = part(b"01234", id="", offset=0)
    assert code == 200 and got["size"] == 5
    assert part(b"01234", id=got["id"], offset=0)[1]["size"] == 5  # the reply got lost and it was sent again: not added twice
    done = {"campaign": "pod", "name": "a.mp4", "uploaded": got["id"], "total": 10, "count": 1, "review": 1, "last": 1}
    assert _send(base, "/manual-video/upload?" + urlencode(done))[0] == 400  # half a video is never queued
    assert part(b"56789", id=got["id"], offset=5)[1]["size"] == 10
    assert _send(base, "/manual-video/upload?" + urlencode(done))[0] == 200
    files = list((tmp_path / "uploads").iterdir())
    assert [f.read_bytes() for f in files] == [b"0123456789"] and not files[0].name.startswith("part-")


def test_pieces_need_the_password_and_a_real_video(server, tmp_path):  # noqa: F811
    base, _ = server
    q = {"id": "", "offset": 0, "total": 3, "name": "a.mp4"}
    assert _send(base, "/manual-video/part?" + urlencode(q), b"abc", password="no")[0] == 401
    assert _send(base, "/manual-video/part?" + urlencode({**q, "name": "a.exe"}), b"abc")[0] == 400
    assert _send(base, "/manual-video/part?" + urlencode({**q, "total": "x"}), b"abc")[0] == 400
    assert not list((tmp_path / "uploads").glob("*"))


def test_bad_piece_ids_and_sizes_are_refused(tmp_path):
    assert manual.save_part(io.BytesIO(b"abc"), 3, "../../etc/passwd", 0, 3, "a.mp4", tmp_path) == ("", 0)
    with pytest.raises(manual.UploadError, match="over"):
        manual.save_part(io.BytesIO(b"abc"), 3, "", 0, manual.MAX_UPLOAD_MB * 1024 * 1024 + 1, "a.mp4", tmp_path)
    with pytest.raises(manual.UploadError, match="completely"):
        manual.finish_parts("0" * 16, 3, tmp_path)


def test_tap_buttons_replace_the_menu(server, tmp_path):  # noqa: F811
    base, _ = server
    _campaign(tmp_path)
    page = _get(base + "/", "s3cret").read().decode()
    assert 'data-id="pod" aria-pressed="false"' in page and "My own clips</button>" in page and "Use the funny parts." in page


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_clip_font_is_the_one_that_ships_with_the_app(tmp_path):
    ass = tmp_path / "c.ass"
    ass.write_text(media.captions_ass([{"start": 0, "end": 1, "word": "hello"}], 0, 1, "short", hook="Look"))
    log = subprocess.run(["ffmpeg", "-v", "verbose", "-f", "lavfi", "-i", "color=s=108x192:d=0.2", "-vf",
                          f"subtitles=c.ass:fontsdir={media.FONTS}", "-f", "null", "-"], cwd=tmp_path, capture_output=True, text=True).stderr
    chosen = [line for line in log.splitlines() if "fontselect" in line]
    assert chosen and all("Montserrat-ExtraBold" in line.split("->")[1] for line in chosen), log[-1500:]


def test_what_arrived_before_a_drop_is_kept_and_a_late_copy_adds_nothing(tmp_path):
    whole = bytes(range(256)) * 12000  # about 3 MB, sent as one piece
    part_id, size = manual.save_part(io.BytesIO(whole[:2_000_000]), len(whole), "", 0, len(whole), "a.mp4", tmp_path)
    assert size == 2_000_000
    assert manual.save_part(io.BytesIO(whole), len(whole), part_id, 0, len(whole), "a.mp4", tmp_path)[1] == size
    rest = whole[size:]
    assert manual.save_part(io.BytesIO(rest), len(rest), part_id, size, len(whole), "a.mp4", tmp_path)[1] == len(whole)
    assert manual.finish_parts(part_id, len(whole), tmp_path).read_bytes() == whole


def test_choosing_the_video_again_carries_on(tmp_path):
    part_id, _ = manual.save_part(io.BytesIO(b"01234"), 5, "", 0, 10, "a.mp4", tmp_path)
    # the phone asks with one byte: whatever it remembers, the answer is what really arrived
    assert manual.save_part(io.BytesIO(b"2"), 1, part_id, 2, 10, "b.mp4", tmp_path) == (part_id, 5)
    assert manual.save_part(io.BytesIO(b"5"), 1, part_id, 5, 10, "b.mp4", tmp_path) == (part_id, 6)
    manual.save_part(io.BytesIO(b"6789"), 4, part_id, 6, 10, "b.mp4", tmp_path)
    assert manual.save_part(io.BytesIO(b"9"), 1, part_id, 9, 10, "b.mp4", tmp_path) == (part_id, 10)
    assert manual.finish_parts(part_id, 10, tmp_path).read_bytes() == b"0123456789"
    assert manual.save_part(io.BytesIO(b"9"), 1, part_id, 9, 10, "b.mp4", tmp_path) == ("", 0)  # used up: start again


def _piece(body, total, tmp_path):
    return manual.finish_parts(manual.save_part(io.BytesIO(body), len(body), "", 0, total, "a.mp4", tmp_path)[0], total, tmp_path)


def test_a_huge_video_lands_on_the_servers_own_disk_and_a_small_one_on_the_volume(tmp_path, monkeypatch):
    monkeypatch.setenv("BIG_UPLOAD_DIR", str(tmp_path / "big"))
    monkeypatch.setattr(manual, "BIG", 5)
    assert _piece(b"123456", 6, tmp_path).parent == tmp_path / "big"
    assert _piece(b"1234", 4, tmp_path).parent == tmp_path / "uploads"
    assert manual.MAX_UPLOAD_MB * 1024 * 1024 > 3_740_451_257  # the 4K trailer that used to be refused


def test_no_room_says_how_much_fits_and_a_disk_that_fills_up_stops_the_upload(tmp_path, monkeypatch):
    from types import SimpleNamespace
    free = [3_000_000_000]
    monkeypatch.setattr(manual.shutil, "disk_usage", lambda p: SimpleNamespace(free=free[0]))
    with pytest.raises(manual.UploadError, match="It is 3.7 GB and there is room for 2.7 GB"):
        manual.save_part(io.BytesIO(b"abc"), 3, "", 0, 3_740_451_257, "a.mp4", tmp_path)
    part, _ = manual.save_part(io.BytesIO(b"abc"), 3, "", 0, 6, "a.mp4", tmp_path)
    free[0] = 10
    with pytest.raises(manual.UploadError, match="filled up"):
        manual.save_part(io.BytesIO(b"def"), 3, part, 3, 6, "a.mp4", tmp_path)
    assert not list((tmp_path / "uploads").iterdir())


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("size, expected", [("3840x2160", (2560, 1440)), ("2160x3840", (1440, 2560)), ("1280x720", (1280, 720))])
def test_the_smaller_copy_is_sharp_and_complete(tmp_path, monkeypatch, size, expected):
    monkeypatch.setattr(media, "SHRINK_RATES", (1000, 16_000_000))
    big, out = tmp_path / "big.mp4", tmp_path / "out.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=60:d=1", "-f", "lavfi", "-i", "sine=d=1",
                    "-c:v", "libx264", "-preset", "ultrafast", "-qp", "5", "-pix_fmt", "yuv420p", str(big)], check=True)
    assert media.shrink(big, out, 10**9)
    assert media._dimensions(out) == expected and media.fps(out) == 60 and media.has_audio(out)
    assert abs(media.duration(out) - 1) < 0.2 and out.stat().st_size < big.stat().st_size and big.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["big.mp4", "out.mp4"]
    monkeypatch.setattr(media, "SHRINK_RATES", (10**12, 10**12))  # it would look soft: no copy
    assert not media.shrink(big, tmp_path / "no.mp4", 10**9) and not (tmp_path / "no.mp4").exists()


@pytest.mark.parametrize("outcome", ["smaller", "moved", "stays", "fails"])
def test_a_huge_video_is_settled_before_clipping(tmp_path, monkeypatch, outcome):
    from types import SimpleNamespace
    from clip_engine import db, pipeline
    from clip_engine.config import Settings
    monkeypatch.setenv("BIG_UPLOAD_DIR", str(tmp_path / "big"))
    (tmp_path / "big").mkdir()
    video = tmp_path / "big" / "abc.mov"
    video.write_bytes(b"x" * 50)

    def shrink(src, out, room):
        if outcome == "fails":
            raise RuntimeError("ffmpeg")
        if outcome == "smaller":
            out.write_bytes(b"s")
        return outcome == "smaller"
    monkeypatch.setattr(media, "shrink", shrink)
    if outcome == "stays":
        monkeypatch.setattr(pipeline.shutil, "disk_usage", lambda p: SimpleNamespace(free=manual.WORK_ROOM + 10))
    conn = db.connect(tmp_path / "x.db")
    item = {"kind": "file", "ref": str(video), "campaign_id": "pod"}
    job = SimpleNamespace(src=SimpleNamespace(video_url=str(video)), item=item)
    got = pipeline._settle(conn, job, video, Settings(data_dir=tmp_path))
    assert got == {"smaller": tmp_path / "uploads" / "abc.mp4", "moved": tmp_path / "uploads" / "abc.mov"}.get(outcome, video)
    assert got.exists() and job.src.video_url == item["ref"] == str(got) and video.exists() == (got == video)
    if got != video:  # a restart from here on finds the saved copy
        assert manual.recover_inflight(conn) and manual.queue(conn)[0]["ref"] == str(got)


def test_a_huge_video_lost_in_a_restart_is_explained(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from clip_engine import db, pipeline
    conn = db.connect(tmp_path / "x.db")
    manual.add(conn, {"kind": "file", "ref": str(tmp_path / "gone.mp4"), "campaign_id": "pod", "title": "My trailer"})
    camp = SimpleNamespace(id="pod", personal=False, name="Pod", program_url="")
    assert pipeline.manual_job(conn, [camp]) is None
    assert '"My trailer" was lost when the app restarted' in db.get(conn, "produce_note")
