"""Banners and logos: added per campaign, placed clear of the words, and really on the finished clip."""
import io
import shutil
import subprocess
from urllib.parse import urlencode

import pytest

from clip_engine import campaigns, dashboard, layout, manual, media, overlays
from tests.test_manual import _campaign, _get, server  # noqa: F401  (server is a fixture)
from tests.test_parts import _send

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _make(path, source, *more):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", source, *more, str(path)], check=True)
    return path


def _add(tmp_path, file, campaign="pod"):
    data = file.read_bytes()
    return overlays.add(io.BytesIO(data), len(data), file.name, tmp_path, campaign)


def _logo(tmp_path):
    return _make(tmp_path / "logo.png", "color=red:s=200x200", "-frames:v", "1")


def _green_banner(tmp_path):
    """A moving magenta banner in the middle of a green screen, 1 second long."""
    return _make(tmp_path / "banner.mp4", "color=0x00FF00:s=800x240:d=1:r=20,drawbox=x=100:y=60:w=600:h=120:c=magenta:t=fill", "-pix_fmt", "yuv420p")


def _pixel(video, at, x, y):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(video), "-frames:v", "1", "-vf", f"crop=2:2:{x}:{y},format=rgb24",
                          "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return tuple(raw[:3])


def test_a_green_banner_and_a_logo_land_on_the_clip_for_its_whole_length(tmp_path):
    banner, logo = _add(tmp_path, _green_banner(tmp_path)), _add(tmp_path, _logo(tmp_path))
    assert banner["green"] and (banner["place"], banner["size"]) == ("bottom", "large") and (logo["place"], logo["size"]) == ("top left", "small")
    src = _make(tmp_path / "s.mp4", "color=blue:s=360x640:d=3:r=60", "-f", "lavfi", "-i", "sine=d=3", "-pix_fmt", "yuv420p", "-shortest")
    over = overlays.items(tmp_path, "pod")
    for music in (None, _make(tmp_path / "m.wav", "sine=300:d=1")):
        out = media.render(src, tmp_path / "o.mp4", 0, 2.6, "short", media.captions_ass([], 0, 2.6, "short"), layout.Layout("blur"),
                           music=music, over=over)
        assert media._dimensions(out) == (1080, 1920) and abs(media.duration(out) - 2.6) < 0.15 and media.has_audio(out)
        x, y, w, h = overlays.box(banner)
        for at in (0.2, 2.4):  # the 1 second banner keeps going to the end
            r, g, b = _pixel(out, at, x + w // 2, y + h // 2)
            assert r > 180 and b > 180 and g < 90
            r, g, b = _pixel(out, at, x - 20, y + 10)
            assert b > 150 and g < 90 and r < 90  # the green is gone: the video shows through
            r, g, b = _pixel(out, at, 150, 200)
            assert r > 180 and b < 90
    rate = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", str(out)],
                          capture_output=True, text=True).stdout.strip()
    assert rate == "60/1"  # a slower banner doesn't slow the game down


@pytest.mark.parametrize("name,codec", [("b.webm", ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p"]), ("b.mov", ["-c:v", "qtrle", "-pix_fmt", "argb"]),
                                        ("b.gif", ["GIF"])])
def test_see_through_files_keep_their_see_through_parts(tmp_path, name, codec):
    source = "color=black@0:s=600x200:d=0.6:r=10,format=rgba,drawbox=x=200:y=50:w=200:h=100:c=red@1:t=fill:replace=1," \
             "drawbox=x=60:y=150:w=40:h=40:c=red@1:t=fill:replace=1"
    if codec == ["GIF"]:
        source, codec = source + ",split[a][b];[a]palettegen=reserve_transparent=1[p];[b][p]paletteuse", []
    f = _make(tmp_path / name, source, *codec)
    item = _add(tmp_path, f)
    assert not item["green"] and item["filled"] < 0.6
    src = _make(tmp_path / "s.mp4", "color=blue:s=360x640:d=1:r=20", "-pix_fmt", "yuv420p")
    out = media.render(src, tmp_path / "o.mp4", 0, 1, "short", media.captions_ass([], 0, 1, "short"), layout.Layout("blur"), over=overlays.items(tmp_path, "pod"))
    x, y, w, h = overlays.box(item)
    assert _pixel(out, 0.7, x + w // 2, y + h // 2)[0] > 180 and _pixel(out, 0.7, x + 20, y + 20)[2] > 150


def test_a_full_screen_banner_is_laid_over_exactly_and_the_words_move_away(tmp_path):
    f = _make(tmp_path / "full.mp4", "color=0x00FF00:s=540x960:d=1:r=10,drawbox=x=40:y=680:w=460:h=120:c=red:t=fill", "-pix_fmt", "yuv420p")
    item = _add(tmp_path, f)
    assert item["size"] == overlays.WHOLE and overlays.box(item) == (0, 0, 1080, 1920)
    room = overlays.room(overlays.items(tmp_path, "pod"))
    assert room["hook_top"] == 260 and 1920 - room["words_up"] < 1360  # the banner starts at 1360
    ass = media.captions_ass([], 0, 1, "short", **room)
    assert f",2,110,110,{room['words_up']}\n" in ass
    assert overlays.room([]) == {"hook_top": 260, "words_up": 0}
    top = {**item, "size": "large", "place": "top", "w": 900, "h": 300, "crop": [0, 0, 900, 300]}
    assert overlays.room([top])["hook_top"] == 120 + 300 + 45


def test_wrong_files_are_refused_in_plain_words_and_leave_nothing_behind(tmp_path):
    gameplay = _make(tmp_path / "game.mp4", "testsrc2=s=540x960:d=1", "-pix_fmt", "yuv420p")
    broken = tmp_path / "x.png"
    broken.write_bytes(b"not a picture")
    other = tmp_path / "x.pdf"
    other.write_bytes(b"x")
    for file, words in ((gameplay, "cover the whole clip"), (broken, "can't be opened"), (other, "Choose a picture")):
        with pytest.raises(manual.UploadError, match=words):
            _add(tmp_path, file)
    with pytest.raises(manual.UploadError, match="completely"):
        overlays.add(io.BytesIO(b"abc"), 10, "a.png", tmp_path, "pod")
    assert overlays.items(tmp_path, "pod") == [] and not [f for f in (tmp_path / "overlays").rglob("*") if f.is_file()]


def test_the_page_adds_moves_and_removes_and_each_campaign_keeps_its_own(server, tmp_path):  # noqa: F811
    base, _ = server
    _campaign(tmp_path)
    logo = _logo(tmp_path).read_bytes()
    assert _send(base, "/look/add?id=pod&name=logo.png", logo)[0] == 200
    assert _send(base, "/look/add?id=pod&name=logo.png", logo, password="no")[0] == 401
    assert _send(base, "/look/add?id=gone&name=logo.png", logo)[0] == 400
    page = _get(base + "/look?id=pod", "s3cret").read().decode()
    item = overlays.items(tmp_path, "pod")[0]
    assert "logo.png" in page and 'name="place" value="top left" aria-pressed="true"' in page and "Pod Show" in page
    assert "Banner and logo (1)" in _get(base + "/", "s3cret").read().decode()
    assert _get(base + "/look/preview.jpg?id=pod", "s3cret").read()[:2] == b"\xff\xd8"
    _get(base + "/look/change", "s3cret", data=urlencode({"id": "pod", "item": item["id"], "place": "top right", "size": "medium"}).encode())
    assert [(i["place"], i["size"]) for i in overlays.items(tmp_path, "pod")] == [("top right", "medium")]
    _get(base + "/look/change", "s3cret", data=urlencode({"id": "pod", "item": item["id"], "place": "x;y", "size": "medium"}).encode())
    assert overlays.items(tmp_path, "pod")[0]["place"] == "top right"
    assert overlays.items(tmp_path, campaigns.OWN_ID) == [] and "my own clips" in _get(f"{base}/look?id={campaigns.OWN_ID}", "s3cret").read().decode()
    _get(base + "/look/remove", "s3cret", data=urlencode({"id": "pod", "item": item["id"]}).encode())
    assert overlays.items(tmp_path, "pod") == []
    _send(base, "/look/add?id=pod&name=logo.png", logo)
    _get(base + "/campaigns/delete", "s3cret", data=b"id=pod")
    assert not [f for f in (tmp_path / "overlays").rglob("*") if f.is_file()]  # a new campaign with that name starts clean


CAPTION = "OneState \u2013 The game\nRedeem code: ONESTATE19 - get cash\n#OneState #rp"


def test_a_caption_with_several_lines_stays_one_caption(tmp_path):
    form = {"name": "OneState", "program_url": "https://whop.com/x", "rate": "2", "approved_captions": CAPTION.replace("\n", "\r\n"), "own_words": "on",
            "paid_label": "on"}
    assert len(campaigns.from_form(form, ["tiktok"]).approved_captions) == 3
    camp = campaigns.from_form({**form, "one_caption": "on"}, ["tiktok"])
    assert camp.approved_captions == [CAPTION] and camp.own_words
    values = {"approved_captions": camp.approved_captions, "own_words": True}
    page = dashboard._campaign_form(values, editing=True, open_form=True)
    assert 'name="one_caption" checked' in page and 'name="own_words" checked' in page
    said = " ".join(dashboard.campaign_checklist(camp))
    assert "#ad disclosure" not in said and "word for word" in said and "paid-partnership" in said


def test_a_made_clip_gets_the_banner_the_whole_caption_and_opening_words(tmp_path, monkeypatch):
    from tests.test_smart_cuts import _answers, _moment, _wordless_run
    seen = {}

    def fake(video, out, start, end, fmt, captions, frame=None, music=None, grade="", over=None):
        seen.update(over=over, captions=captions)
        out.parent.mkdir(exist_ok=True)
        out.write_bytes(b"v")
        return out
    monkeypatch.setattr(media, "render", fake)
    real = campaigns.save

    def with_caption(data_dir, camp):
        camp.approved_captions, camp.own_words = [CAPTION], True
        real(data_dir, camp)
        _add(tmp_path, _green_banner(tmp_path))
    monkeypatch.setattr(campaigns, "save", with_caption)
    conn, made = _wordless_run(tmp_path, monkeypatch, _answers({"clips": [_moment(9.7, 17.8)]}, {"clips": []}))
    row = conn.execute("SELECT title, description FROM clips").fetchone()
    assert made == 1 and row["title"] == CAPTION.split("\n")[0] and row["description"] == CAPTION
    assert seen["over"][0]["name"] == "banner.mp4" and "Wait" in seen["captions"]



@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_same_banner_is_not_added_twice(tmp_path):
    logo = _logo(tmp_path)
    _add(tmp_path, logo)
    with pytest.raises(manual.UploadError, match="already added"):
        _add(tmp_path, logo)
    assert len(overlays.items(tmp_path, "pod")) == 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_empty_space_around_a_banner_does_not_make_it_tiny(tmp_path):
    """A small code that slides 200px, in a big see-through picture (how OneState sends theirs)."""
    file = tmp_path / "code.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=black@0:s=1920x1080:r=30:d=2,format=rgba", "-f", "lavfi",
                    "-i", "color=red:s=400x120:r=30:d=2", "-filter_complex", "[0][1]overlay=x='660+100*t':y=480:format=auto,format=argb",
                    "-c:v", "qtrle", str(file)], check=True)
    item = _add(tmp_path, file)
    x, y, w, h = item["crop"]
    assert 640 <= x <= 660 and 465 <= y <= 480 and 590 <= w <= 640 and 118 <= h <= 150  # all of the slide, none of the rest
    assert (item["place"], item["size"]) == ("bottom", "large")
    left, top, wide, high = overlays.box(item)
    assert wide == 900 and top + high == overlays.BOTTOM_EDGE and left == 90
    # one added before this fix is put right by itself
    saved = overlays._folder(tmp_path, "pod") / "items.json"
    saved.write_text(saved.read_text().replace('"crop"', '"was"'))
    assert overlays.items(tmp_path, "pod")[0]["crop"] == item["crop"]
    jpg = tmp_path / "p.jpg"
    jpg.write_bytes(overlays.preview(tmp_path, "pod", tmp_path / "work"))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(jpg), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    red = [i // 3 % 540 for i in range(0, len(raw), 3) if raw[i] > 180 and raw[i + 1] < 70 and raw[i + 2] < 70]
    assert max(red) - min(red) > 250  # was about 95
