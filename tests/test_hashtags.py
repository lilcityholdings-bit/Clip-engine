"""The hashtags you copy when you post: right under the Share button, and never where a campaign forbids them."""
import pytest

from clip_engine import campaigns, dashboard, db
from clip_engine.config import Settings

FIXED = "#Ad\nPre-order now.\n@sth_game"


def _camp(**more):
    return campaigns.Campaign(**{"id": "sega", "name": "Sega", "program_url": "https://w", "rate_per_1k_views": 1.0, "sources": [],
                                 "approved_captions": [FIXED], **more})


def test_hashtags_go_under_the_caption_and_stay_within_five():
    full, tags = campaigns.to_post(FIXED, _camp(hashtags=["#A", "#B", "#C", "#D", "#E"]))
    assert full == FIXED + "\n#A #B #C #D" and tags == ["#A", "#B", "#C", "#D"]
    assert campaigns.to_post("Hi #a #ad", _camp(hashtags=["#A", "#B"])) == ("Hi #a #ad\n#B", ["#a", "#B"])


def test_nothing_is_added_unless_the_campaign_has_hashtags():
    assert campaigns.to_post(FIXED, _camp()) == (FIXED, [])
    assert campaigns.to_post("Hi\n#Ad\n#One", _camp(hashtags=["#A"], disclosure_line="#Ad")) == ("Hi\n#Ad\n#One", ["#One"])
    assert campaigns.to_post("My clip #Fun", None) == ("My clip #Fun", ["#Fun"])


def test_the_form_keeps_them_and_old_campaigns_still_load(tmp_path):
    form = {"name": "Sega", "program_url": "https://w", "rate": "1", "hashtags": "#SEGA, RGGStudio #fyp #sega"}
    camp = campaigns.from_form(form, ["tiktok"])
    assert camp.hashtags == ["#SEGA", "#RGGStudio"]  # generic ones and repeats are dropped
    assert 'value="#SEGA #RGGStudio"' in dashboard._campaign_form(vars(camp), True, True)
    assert 'value="#SEGA x"' in dashboard._campaign_form({"hashtags": "#SEGA x"}, True, True)  # what was typed, after a mistake
    (tmp_path / "campaigns.json").write_text('[{"id": "a", "name": "A", "program_url": "https://w", "rate_per_1k_views": 1, "sources": []}]')
    assert campaigns.load(tmp_path)[0].hashtags == []


@pytest.mark.parametrize("tags", [["#SEGA", "#RGGStudio"], []])
def test_the_box_shows_after_you_say_post_it(tmp_path, tags):
    campaigns.save(tmp_path, _camp(hashtags=tags))
    conn = db.connect(tmp_path / "x.db")
    (tmp_path / "a.mp4").write_bytes(b"x")
    conn.execute("INSERT INTO sources VALUES ('s','t','c','l','u','x',NULL)")
    conn.execute("INSERT INTO clips (id, source_identifier, campaign_id, start_sec, end_sec, title, description, tags, arms, file_path, media_token)"
                 " VALUES (1, 's', 'sega', 0, 9, '#Ad', ?, '[]', '{}', ?, ?)", (FIXED, str(tmp_path / "a.mp4"), "a" * 32))
    conn.execute("INSERT INTO posts (clip_id, platform, status, scheduled_at) VALUES (1, 'tiktok', 'review', datetime('now'))")
    settings = Settings(data_dir=tmp_path)
    assert "Copy hashtags" not in dashboard.render(conn, settings)  # not before you agree to post it
    conn.execute("UPDATE posts SET status = 'ready'")
    card = dashboard.render(conn, settings).split('id="next"')[1].split("</section>")[0]
    page = dashboard._clip_page(conn, settings, 1)
    for html, box in ((card, "next-caption"), (page, "caption-1")):
        assert ("Copy hashtags" in html) == bool(tags) and "function copyText" in html
        if tags:
            assert html.index('id="share-btn"') < html.index("Copy hashtags") and "@sth_game\n#SEGA #RGGStudio</textarea>" in html
            assert f"copyText('{box}'" in html
    assert conn.execute("SELECT description FROM clips").fetchone()[0] == FIXED  # the saved caption stays word for word
