"""One place to decide and post, four tabs, and a clip list that shows views."""
import urllib.request

import pytest

from clip_engine import dashboard, db, pipeline
from clip_engine.config import Settings
from tests.test_manual import _campaign, _get, server  # noqa: F401  (server is a fixture)


def _clip(conn, title, status, file=None, token=None, views=None):
    cid = conn.execute("INSERT INTO clips (source_identifier, campaign_id, start_sec, end_sec, title, description, tags, arms, file_path,"
                       " media_token) VALUES ('s', 'pod', 0, 30, ?, 'd', '[]', '{}', ?, ?)", (title, file, token)).lastrowid
    pid = conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at, posted_at, views, url) VALUES (?, 'tiktok', ?,"
                       " datetime('now'), datetime('now'), ?, 'https://tiktok.com/1')", (cid, status, views)).lastrowid
    conn.commit()
    return cid, pid


def _home(base, path="/"):
    return _get(base + path, "s3cret").read().decode().split('id="tab-add"')[0]


def test_tapping_a_clip_that_needs_you_opens_it_on_home(server, tmp_path):  # noqa: F811
    base, conn = server
    _campaign(tmp_path)
    (tmp_path / "clips").mkdir(exist_ok=True)
    ids = []
    for n, status in enumerate(("review", "review", "ready")):
        f = tmp_path / "clips" / (str(n) * 32 + ".mp4")
        f.write_bytes(b"v")
        ids.append(_clip(conn, f"Clip {n}", status, str(f), str(n) * 32)[0])
    page = _get(base + "/", "s3cret").read().decode()
    assert all(f'href="/?show={i}#next"' in page for i in ids)
    home = _home(base, f"/?show={ids[1]}")
    assert "Clip 1" in home and "2 of 2" in home and f'href="/clip/{ids[1]}"' in home
    home = _home(base, f"/?show={ids[2]}")
    assert "Post this clip on TikTok" in home and "2" * 32 in home  # shown although two others wait to be checked
    assert "Clip 0" in _home(base, "/?show=999") and "Clip 0" in _home(base, "/?show=x")


def test_links_sit_on_top_of_clips_only_when_there_are_some(server, tmp_path):  # noqa: F811
    base, conn = server
    _campaign(tmp_path)
    assert 'id="links"' not in _get(base + "/", "s3cret").read().decode()
    _clip(conn, "Out there", "posted")
    page = _get(base + "/", "s3cret").read().decode()
    assert page.index('id="tab-clips"') < page.index('id="links"') < page.index('id="clips"')
    assert "Submit your TikTok link now" in _home(base)  # Home asks for it too, even with no deadline


def test_the_clip_list_shows_views_and_marks_the_best(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    for title, views in (("Small", 40), ("Big", 1950), ("New", None)):
        _clip(conn, title, "posted", views=views)
    page = dashboard._library(conn, Settings(data_dir=tmp_path))
    assert "1,950 views" in page and page.count("Your best") == 1 and "40 views" in page and "Posted</span> on TikTok" in page


def test_a_link_from_the_wrong_app_is_caught(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    _, pid = _clip(conn, "t", "ready")
    for wrong in ("https://whop.com/campaign", "https://nottiktok.com/x"):
        with pytest.raises(ValueError, match="isn't a TikTok link"):
            pipeline.save_manual_post(conn, pid, wrong)
    pipeline.save_manual_post(conn, pid, "https://vm.tiktok.com/ZMabc/")
    assert conn.execute("SELECT status FROM posts").fetchone()[0] == "posted"


def test_the_home_screen_icon_needs_no_login(server):  # noqa: F811
    base, _ = server
    assert urllib.request.urlopen(base + "/icon.png").read(4) == b"\x89PNG"
