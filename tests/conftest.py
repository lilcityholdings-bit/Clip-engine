import pytest


@pytest.fixture(autouse=True)
def every_clip_is_made(monkeypatch):
    """Most tests answer for Claude with canned replies that don't grade a cut. tests/test_score_bar.py turns the bar on."""
    monkeypatch.setenv("MIN_SCORE", "0")
