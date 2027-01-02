"""Small web dashboard (password protected) plus public clip hosting for Instagram.

GET  /                 dashboard (HTTP basic auth, any username + DASHBOARD_PASSWORD; 5 wrong passwords lock an address out for 15 minutes)
POST /pause, /resume   stop or restart posting and production
POST /run              start a production cycle on the next tick
POST /submitted        mark all pending campaign links as submitted
POST /submitted/one    mark one link as submitted
POST /review/approve, /review/reject, /review/approve-all   decide on clips waiting for review
POST /manual/save, /manual/skip   record (or skip) a clip you posted yourself from your phone
POST /settings/review, /settings/ramp, /settings/youtube-auto, /settings/youtube-test   switch review mode / gradual start on or off
POST /settings/post-to  accounts new clips are made for
POST /labels/done   clear the list of YouTube Shorts waiting for the paid-promotion tick
POST /repost   post a recent campaign clip again on one account
POST /post/schedule   set the time an automatic (YouTube) post goes out
POST /clip/hide   take a posted clip off the Your clips list (its posts stay up)
POST /clip/delete-video   delete a posted clip's saved video so it can't be posted again
POST /clip/delete   delete a clip that has not been posted yet (waiting for approval, ready to post or scheduled)
POST /post/now   send one queued automatic post at the next check instead of its scheduled time
POST /settings/youtube-disconnect   cancel the saved YouTube login at Google and forget it
POST /campaigns/save   add or update a campaign from the form
POST /campaigns/toggle pause or resume one campaign
POST /campaigns/delete remove a campaign added from the dashboard
GET  /media/<t>.mp4    rendered clip, served under an unguessable token
GET  /clip/<id>   one clip: watch it, approve, reject, delete, download
GET  /quick       every clip waiting for a decision, to keep or turn down one after another
POST /clip/hook, /clip/narrate, /clip/caption   change the opening words, the voice or the caption of a clip that isn't posted yet
GET  /health           liveness check for Railway
GET  /privacy          public privacy policy (Google asks for one)
GET  /connect/youtube  start Google sign-in; /oauth/youtube/callback finishes it
"""
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from dataclasses import asdict
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from . import campaigns, checks, db, example, hooks, manual, narrate, overlays, pipeline, policy, strategy, youtube
from .config import Settings
from .speech import VOICES

log = logging.getLogger(__name__)
MEDIA_RE = re.compile(r"^/media/([0-9a-f]{32})\.mp4$")
CLIP_RE = re.compile(r"^/clip/(\d+)$")
# where a form may send you afterwards: this site's own pages only ("/\\evil.com" would leave it)
SAFE_BACK_RE = re.compile(r"^/(?:clip/\d+|quick)?(?:#[a-z-]+)?$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
DIMENSIONS = {"music": "Music", "campaign": "Campaign", "topic": "Topic", "format": "Format", "length": "Clip length",
              "title_style": "Title style", "post_hour": "Posting time"}
PLATFORM_NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram"}
HOURS_ET = {"13": "9am ET", "16": "noon ET", "19": "3pm ET", "22": "6pm ET", "1": "9pm ET"}


def _arm_label(dimension: str, arm: str) -> str:
    if dimension == "post_hour":
        return HOURS_ET.get(arm, f"{arm}:00 UTC")
    if dimension == "length":
        fmt, secs = arm.split(":", 1)
        return f"{fmt} {secs}s"
    return arm.replace("_", " ")

PRIVACY = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport"
content="width=device-width, initial-scale=1"><link rel="icon" type="image/png" sizes="192x192" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png"><title>Clip Engine privacy policy</title>
<style>body{font:16px/1.5 system-ui,sans-serif;max-width:640px;margin:24px auto;padding:0 16px}</style></head><body>
<h1>Clip Engine privacy policy</h1>
<p>Clip Engine is a private tool that its owner uses to publish short video clips to the owner's own YouTube channel.
It is not offered to the public and has no other users.</p>
<h2>What it accesses</h2>
<p>With the owner's permission through Google sign-in, it can upload videos to the owner's YouTube channel and read
that channel's video view and subscriber statistics. It uses these only to publish clips and to measure how they
perform.</p>
<h2>What it stores</h2>
<p>It stores a Google login token on the owner's own server so it can keep working without signing in again, and
the performance numbers it reads. It does not collect information about viewers.</p>
<h2>Sharing</h2>
<p>It does not sell, share or disclose this information to anyone.</p>
<h2>Revoking access</h2>
<p>Access can be removed at any time at <a href="https://myaccount.google.com/permissions">
myaccount.google.com/permissions</a>.</p>
<p>Clip Engine's use of information received from Google APIs adheres to the
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services User Data Policy</a>,
including the Limited Use requirements.</p>
</body></html>"""

STATE_LABELS = {"waiting": "Waiting for your approval", "approved": "Approved", "posted": "Posted"}
POST_STATUS_LABELS = {"review": "waiting for your approval", "ready": "ready to post from your phone",
                      "queued": "scheduled", "posted": "posted", "rejected": "removed", "expired": "removed",
                      "skipped": "skipped", "failed": "failed"}

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" type="image/png" sizes="192x192" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png"><title>Clip Engine</title>
<style>
:root {{ --bg:#eef1f7; --card:#fff; --field:#f4f6fb; --text:#111827; --muted:#5b6478; --line:#dde2ec; --accent:#2f5fe8; --on:#fff; --tint:#e6edff;
  --bad:#c4320a; --good:#067647; --shadow:0 1px 2px rgba(17,24,39,.05), 0 6px 18px rgba(17,24,39,.06); }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0c0f16; --card:#171b25; --field:#10141d; --text:#eceff5; --muted:#a0a9bb; --line:#2b3140; --accent:#86a8ff; --on:#0c1430; --tint:#22305a;
  --bad:#ff8a65; --good:#5fd39a; --shadow:none; }} }}
body {{ margin:0; font:16px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); }}
main {{ max-width:880px; margin:0 auto; padding:16px; }}
h1 {{ font-size:20px; margin:4px 0 12px; }} h2 {{ font-size:15px; margin:0 0 8px; color:var(--muted); font-weight:600; }}
section {{ background:var(--card); border:1px solid transparent; box-shadow:var(--shadow); border-radius:18px; padding:16px; margin:12px 0; overflow-x:auto; }}
.row {{ display:flex; gap:8px; flex-wrap:wrap; align-items:center; }}
.stat {{ flex:1 1 120px; }} .stat b {{ display:block; font-size:22px; }} .stat span {{ color:var(--muted); font-size:13px; }}
table {{ width:100%; border-collapse:collapse; font-size:14px; }} td,th {{ text-align:left; padding:6px 8px; border-top:1px solid var(--line); white-space:nowrap; }}
th {{ color:var(--muted); font-weight:600; border-top:0; }} a {{ color:var(--accent); }}
button {{ font:inherit; font-weight:600; padding:8px 16px; border-radius:12px; border:1px solid var(--line); background:var(--card); color:var(--text); }}
button, a.button {{ min-height:44px; box-sizing:border-box; }}
input[type=file] {{ width:100%; font:inherit; }}
input[type=file]::file-selector-button {{ font:inherit; min-height:44px; padding:8px 14px; margin-right:10px; border-radius:8px;
  border:1px solid var(--line); background:var(--card); color:var(--text); }}
button.primary, a.button.primary {{ background:var(--accent); color:var(--on); border-color:var(--accent); font-weight:700; }}
.bad {{ color:var(--bad); }} .good {{ color:var(--good); }} .muted {{ color:var(--muted); }}
label {{ display:block; margin:10px 0 4px; font-weight:600; font-size:14px; }} label small {{ font-weight:400; color:var(--muted); }}
input[type=text], input[type=url], input[type=date], textarea {{ width:100%; box-sizing:border-box; font:inherit; padding:9px 10px;
  border:1px solid var(--line); border-radius:12px; background:var(--field); color:var(--text); }}
select {{ border:1px solid var(--line); border-radius:12px; background:var(--field); color:var(--text); min-height:44px; }}
textarea {{ min-height:70px; }} .checks label {{ display:inline-flex; gap:6px; font-weight:400; margin-right:14px; }}
.notice {{ border-color:var(--good); }} .error {{ border-color:var(--bad); color:var(--bad); }}
summary {{ cursor:pointer; font-weight:600; color:var(--accent); }} form.inline {{ display:inline; }}
.card {{ padding:10px 0; border-top:1px solid var(--line); }} .card:first-of-type {{ border-top:0; }}
video {{ width:100%; max-width:280px; aspect-ratio:9/16; object-fit:contain; border-radius:10px; background:#000; display:block; margin:8px 0; }}
.desc {{ white-space:pre-wrap; font-size:13px; color:var(--muted); }}
a.button {{ display:inline-block; font-weight:600; padding:10px 16px; border-radius:12px; border:1px solid var(--line); text-decoration:none; }}
video.fit {{ width:auto; max-width:100%; height:42vh; margin:8px auto; }} video.fit.small {{ height:24vh; }}
.talk {{ width:100%; font-size:18px; padding:14px 18px; margin-top:8px; border:2px solid var(--accent); }}
.talk[hidden] {{ display:none; }} .talk.on {{ background:var(--bad); border-color:var(--bad); color:#fff; }}
.pick {{ display:flex; gap:8px; }} .pick > * {{ flex:1; margin:0; text-align:center; font-size:16px; font-weight:600; padding:16px 6px; cursor:pointer;
  border:1px solid transparent; border-radius:14px; background:var(--tint); color:var(--text); }}
.pick b {{ display:block; font-size:26px; line-height:1.3; }} .hide-file {{ position:absolute; width:1px !important; min-width:0; height:1px; padding:0 !important; border:0; opacity:0; overflow:hidden; }}
.hide-file:focus-visible + .pick label {{ outline:3px solid var(--accent); }}
.chip {{ display:inline-flex; align-items:center; gap:6px; margin:0; padding:10px 14px; border:1px solid var(--line); border-radius:22px; background:var(--field); font-weight:600; }}
.chip:has(input:checked) {{ background:var(--tint); border-color:var(--accent); }} .chips {{ display:flex; flex-wrap:wrap; gap:8px; margin:8px 0; }}
.nope {{ margin-top:8px; }} .nope > summary {{ list-style:none; text-align:center; border:1px solid var(--line); border-radius:12px; background:var(--field); padding:14px 18px; font-size:18px; font-weight:600; color:var(--text); }} .nope > summary::-webkit-details-marker {{ display:none; }}
.heads-up {{ border:2px solid #d98200; border-radius:12px; padding:10px 14px; margin:10px 0; }} .heads-up ul {{ margin:6px 0 0; padding-left:20px; }}
.hooks button {{ display:block; width:100%; text-align:left; margin-top:8px; font-size:17px; padding:12px 14px; }} .hooks button[aria-pressed=true] {{ background:var(--tint); border-color:var(--accent); }}
.said {{ font-size:18px; line-height:1.45; border-left:4px solid var(--accent); padding:4px 0 4px 12px; margin:10px 0; white-space:pre-wrap; }}
.pills, .ideas {{ display:flex; flex-wrap:wrap; gap:8px; }} .ideas {{ margin-bottom:8px; }}
#sending {{ position:fixed; left:0; right:0; bottom:calc(66px + env(safe-area-inset-bottom)); z-index:9; text-align:center; padding:8px; font-weight:600; background:var(--accent); color:var(--on); }}
#own-video .other, .typed, .typed .newone, .editone {{ margin-top:10px; }} #own-video .step {{ font-size:18px; font-weight:700; color:var(--text); margin:18px 0 8px; }} .options {{ display:grid; grid-template-columns:1fr 1fr; gap:8px; }} .options > * {{ text-align:center; margin:0; }} .nums button {{ min-width:46px; padding-left:8px; padding-right:8px; }} .ownnum input {{ width:84px; font-size:16px; margin-left:8px; }} .pills button, .ideas button {{ border-radius:22px; background:var(--field); padding:8px 14px; }}
.pills button[aria-pressed=true], .ideas button[aria-pressed=true] {{ background:var(--accent); border-color:var(--accent); color:var(--on); }}
button:disabled {{ opacity:.55; }}
progress {{ width:100%; height:10px; accent-color:var(--accent); }} progress[hidden], select[hidden] {{ display:none; }}
h1.brand {{ display:flex; align-items:center; gap:10px; font-size:22px; font-weight:800; letter-spacing:-.02em; }}
h1.brand img {{ width:32px; height:32px; border-radius:9px; }}
:focus-visible {{ outline:3px solid var(--accent); outline-offset:2px; }}
.two {{ display:flex; gap:8px; }} .two form {{ flex:1; }}
a.clip {{ display:flex; gap:12px; align-items:center; padding:10px 0; border-top:1px solid var(--line); text-decoration:none; color:var(--text); }}
summary + a.clip {{ border-top:0; }} a.clip span {{ flex:1; }} a.clip small {{ display:block; font-size:14px; color:var(--muted); }}
a.clip video, a.clip u {{ width:54px; height:96px; flex:none; margin:0; border-radius:8px; background:#000; pointer-events:none; }}
a.clip em {{ font-style:normal; font-size:22px; color:var(--muted); }}
details.fold {{ background:var(--card); box-shadow:var(--shadow); border-radius:18px; margin:12px 0; padding:0 14px; overflow-x:auto; }}
details.fold > summary {{ padding:14px 0; font-size:16px; color:var(--text); }} details.fold[open] {{ padding-bottom:14px; }}
.tab {{ display:block; }} body.js .tab {{ display:none; }} body.js .tab.on {{ display:block; }}
main {{ padding-bottom:84px; }}
#tabs {{ position:fixed; left:0; right:0; bottom:0; display:flex; background:var(--card); border-top:1px solid var(--line);
  padding-bottom:env(safe-area-inset-bottom); z-index:5; }}
#tabs a {{ flex:1; text-align:center; padding:10px 2px 8px; text-decoration:none; color:var(--muted); font-size:12px; position:relative; }}
#tabs a b {{ display:block; font-size:20px; line-height:1.2; }}
#tabs a.on {{ color:var(--accent); font-weight:700; }}
#tabs i {{ position:absolute; top:4px; left:58%; background:var(--bad); color:#fff; border-radius:10px; font-style:normal;
  font-size:11px; font-weight:700; padding:0 6px; line-height:17px; }}
</style></head><body><main>
<h1 class="brand"><img src="/icon.png" alt="">Clip Engine{state}</h1>
{banner}
<div class="tab on" id="tab-home">
{next}
{home_clips}
{todo}
{start}
{engine_note}
</div>
<div class="tab" id="tab-add">
{own_video}
</div>
<div class="tab" id="tab-clips">
{pending}
{library}
</div>
<div class="tab" id="tab-more">
<details class="fold" id="campaigns"{campaigns_open}><summary>Campaigns</summary>{campaigns}{campaign_form}</details>
<details class="fold" id="earnings"><summary>Earnings: ${earned}</summary><div class="row">
<div class="stat"><b>${earned}</b><span>estimated earnings</span></div>
<div class="stat"><b>{views}</b><span>views</span></div>
<div class="stat"><b>{posted}</b><span>posts live</span></div>
</div>{earnings}</details>
<details class="fold"><summary>Trending now</summary>{trending}</details>
{strategy}
{errors}
<details class="fold" id="settings"><summary>Settings</summary>{settings_html}</details>
<section><div class="row">
<form method="post" action="/run"><button>Look for new clips now</button></form>
<form method="post" action="/{toggle}"><button>{toggle_label}</button></form>
</div><p class="muted">Videos you add start by themselves. Use these only to check your campaigns' own videos early, or to stop everything for a while.</p></section>
</div>
<div id="sending" hidden></div>
<nav id="tabs">
<a href="#tab-home" data-tab="home"><b>&#127968;</b>Home</a>
<a href="#tab-add" data-tab="add"><b>&#10133;</b>Add</a>
<a href="#tab-clips" data-tab="clips"><b>&#127916;</b>Clips{nav_clips}</a>
<a href="#tab-more" data-tab="more"><b>&#9776;</b>More</a>
</nav>
<script>
// One section at a time. A link to something inside another section (or a closed box) switches to it first.
(function () {{
  document.body.classList.add('js');
  var tabs = document.querySelectorAll('.tab'), links = document.querySelectorAll('#tabs a');
  function show(name) {{
    tabs.forEach(function (t) {{ t.classList.toggle('on', t.id === 'tab-' + name); }});
    links.forEach(function (a) {{ a.classList.toggle('on', a.getAttribute('data-tab') === name); }});
  }}
  function openFor(hash) {{
    if (!hash || hash.length < 2) {{ show('home'); return; }}
    if (hash.indexOf('#tab-') === 0) {{ show(hash.slice(5)); return; }}
    var t = document.querySelector(hash);
    if (!t) {{ show('home'); return; }}
    for (var d = t.closest('details'); d; d = d.parentElement.closest('details')) d.open = true;
    var tab = t.closest('.tab'); show(tab ? tab.id.slice(4) : 'home');
    t.scrollIntoView();
  }}
  links.forEach(function (a) {{ a.addEventListener('click', function (ev) {{
    ev.preventDefault(); show(a.getAttribute('data-tab')); history.replaceState(null, '', a.getAttribute('href')); window.scrollTo(0, 0);
  }}); }});
  document.querySelectorAll('a[href^="#"]').forEach(function (a) {{
    if (a.closest('#tabs')) return;
    a.addEventListener('click', function () {{ openFor(a.getAttribute('href')); }});
  }});
  window.addEventListener('hashchange', function () {{ openFor(location.hash); }});
  openFor(location.hash);
  // Clip pictures load only once they are on screen (saves phone data).
  var thumbs = document.querySelectorAll('video[data-src]');
  if (window.IntersectionObserver) {{
    var seen = new IntersectionObserver(function (items) {{ items.forEach(function (i) {{
      if (i.isIntersecting) {{ i.target.src = i.target.getAttribute('data-src'); seen.unobserve(i.target); }}
    }}); }});
    thumbs.forEach(function (v) {{ seen.observe(v); }});
  }}
}})();
</script>
{voice}
</main></body></html>"""

_CSS = PAGE.split("<style>", 1)[1].split("</style>", 1)[0].replace("{{", "{").replace("}}", "}")


CLIP_PAGE = ("""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="icon" type="image/png" sizes="192x192" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png"><title>{title}</title><style>"""
             + PAGE.split("<style>", 1)[1].split("</style>", 1)[0].replace("{{", "{").replace("}}", "}")
             + "</style></head><body><main>{body}</main></body></html>")


def _table(headers: list[str], rows: list[list[str]], empty: str) -> str:
    if not rows:
        return f'<p class="muted">{empty}</p>'
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def _link(url: str | None, text: str) -> str:
    if not url:
        return html.escape(text)
    away = ' target="_blank" rel="noopener"' if url.startswith("http") else ""  # its own tab: close it and you are back here
    return f'<a href="{html.escape(url)}"{away}>{html.escape(text)}</a>'


def _trending(conn) -> str:
    rows = conn.execute("SELECT key, value FROM kv WHERE key LIKE 'trends:%' ORDER BY key").fetchall()
    e = html.escape
    blocks = []
    for r in rows:
        b = json.loads(r["value"])["brief"]
        lines = [f"<p><b>{e(r['key'][7:])}</b></p>"]
        for label, key in (("Hashtags", "hashtags"), ("Phrases", "phrases"), ("Title formats", "title_patterns")):
            if b.get(key):
                lines.append(f"<p><span class=\"muted\">{label}:</span> {e(', '.join(b[key]))}</p>")
        if b.get("notes"):
            lines.append(f"<p><span class=\"muted\">Hot this week:</span> {e(b['notes'])}</p>")
        if b.get("sounds"):
            lines.append(f"<p><span class=\"muted\">Trending sounds</span> (copyrighted; add licensed "
                         f"versions to the music library to use them): {e(', '.join(b['sounds']))}</p>")
        blocks.append("".join(lines))
    return "".join(blocks) or '<p class="muted">Trend research runs with the first clip.</p>'


def _campaign_rows(settings: Settings) -> str:
    """One card per campaign (cards fit a phone screen better than a wide table)."""
    e = html.escape
    cards = []
    today = date.today()
    for c in campaigns.load(settings.data_dir):
        if c.ends_on and date.fromisoformat(c.ends_on) < today:
            status = '<span class="muted">ended</span>'
        else:
            status = '<span class="good">live</span>' if c.active else '<span class="bad">paused</span>'
        actions = [f'<a class="button" href="/?edit={e(c.id)}#campaign-form">Edit</a>',
                   f'<form class="inline" method="post" action="/campaigns/toggle"><input type="hidden" name="id" '
                   f'value="{e(c.id)}"><button>{"Pause" if c.active else "Resume"}</button></form>']
        if c.program_url:
            actions.append(f'<a class="button" href="{e(c.program_url)}" target="_blank" rel="noopener">Campaign page &#8599;</a>')
        on_top = len(overlays.items(settings.data_dir, c.id))
        actions.insert(0, f'<a class="button" href="/look?id={e(quote(c.id))}">&#127991; Banner and logo'
                          f'{f" ({on_top})" if on_top else ""}</a>')
        actions.append(f'<form class="inline" method="post" action="/campaigns/delete" onsubmit="return '
                           f'confirm(\'Delete this campaign? Its past clips stay. You can add it again later.\')"><input type="hidden" '
                           f'name="id" value="{e(c.id)}"><button>Delete</button></form>')
        cards.append(f'<div class="card"><div><b>{e(c.name)}</b> &middot; {status}</div>'
                     f'<div class="muted">${c.rate_per_1k_views:,.2f} per 1,000 views &middot; '
                     f'{e(", ".join(PLATFORM_NAMES.get(p, p) for p in c.platforms))}</div>'
                     f'<div class="row" style="margin-top:8px">{" ".join(actions)}</div></div>')
    return ("".join(cards) or '<p class="muted">No campaigns yet. Add the first one below.</p>') + (
        f'<p><a href="/look?id={campaigns.OWN_ID}">Banner and logo for my own clips</a></p>')


LOOK_JS = """<script>
const MOST_MB = """ + str(overlays.MAX_MB) + """;
function addPicture(input, id) {
  const file = input.files[0], note = document.getElementById('look-note');
  if (!file) { return; }
  note.className = 'muted'; note.textContent = 'Adding ' + file.name + '...'; input.disabled = true;
  function stop(why) { note.className = 'bad'; input.disabled = false; input.value = ''; note.textContent = why; }
  if (file.size > MOST_MB * 1048576) { stop(file.name + ' is ' + Math.round(file.size / 1048576) + ' MB. That is too big for a banner or logo (' + MOST_MB + ' MB at most). Is it the right file?'); return; }
  const send = new XMLHttpRequest();  // fetch can't say how far an upload is
  send.open('POST', '/look/add?' + new URLSearchParams({id: id, name: file.name}));
  send.upload.onprogress = function (ev) {
    const part = Math.floor(100 * ev.loaded / ev.total);
    note.textContent = part < 100 ? 'Adding ' + file.name + ': ' + part + '%. Keep this page open.' : 'Almost done. Checking the file...';
  };
  send.onload = function () {
    if (send.status === 200) { location.reload(); return; }
    let why = 'That did not work. Try again.'; try { why = JSON.parse(send.responseText).message; } catch (err) {}
    stop(why);
  };
  send.onerror = function () { stop('No connection. Try again.'); };
  send.send(file);
}
</script>"""


def _look_page(campaign, settings: Settings) -> str:
    """Banner and logo: add a file, tap where it goes, and see it on a sample clip."""
    e = html.escape
    everything = overlays.items(settings.data_dir, campaign.id)
    keep = f'<input type="hidden" name="id" value="{e(campaign.id)}">'
    cards = []
    for i in everything:
        mine = keep + f'<input type="hidden" name="item" value="{i["id"]}">'

        def picks(field: str, options: dict[str, str], other: str) -> str:
            return (f'<form method="post" action="/look/change" class="pills" style="margin-top:8px">{mine}'
                    f'<input type="hidden" name="{other}" value="{i[other]}">' + "".join(
                        f'<button name="{field}" value="{value}" aria-pressed="{"true" if i[field] == value else "false"}">{label}</button>'
                        for value, label in options.items()) + '</form>')
        whole = i["size"] == overlays.WHOLE
        sizes = {**{s: s.capitalize() for s in overlays.SIZES}, **({overlays.WHOLE: "Whole screen"} if i["h"] > i["w"] * 1.5 else {})}
        cards.append(f'<section><b style="overflow-wrap:anywhere">{e(i["name"])}</b>'
                     + (' <span class="muted">green background removed</span>' if i["green"] else "")
                     + ("" if whole else picks("place", overlays.PLACES, "size")) + picks("size", sizes, "place")
                     + f'<form method="post" action="/look/remove" style="margin-top:10px" onsubmit="return confirm(\'Take it off?\')">{mine}'
                       '<button>Remove</button></form></section>')
    stamp = hashlib.sha256(json.dumps(everything).encode()).hexdigest()[:10]  # a new address when something moved
    sample = (f'<section><h2>How it looks</h2><img alt="A sample clip with your banner and logo" style="display:block;margin:0 auto;width:min(100%,270px);'
              f'aspect-ratio:9/16;border-radius:12px" src="/look/preview.jpg?id={e(quote(campaign.id))}&amp;v={stamp}"></section>' if everything else "")
    name = "my own clips" if campaign.personal else campaign.name
    body = (f'<p><a href="/#campaigns">&larr; Back</a></p><h1>Banner and logo</h1><p class="muted">For {e(name)}. They go on every new '
            'clip you make for it. Clips you already made don\'t change.</p>'
            '<section><input type="file" id="look-file" class="hide-file" '
            f'onchange="addPicture(this, {e(json.dumps(campaign.id))})"><div class="pick"><label for="look-file"><b>&#10133;</b>'
            f'{"Add another" if everything else "Add a banner or logo"}</label></div>'
            '<p id="look-note" class="muted" role="status">A picture or a moving banner. A green background is removed for you.</p></section>'
            + sample + "".join(cards)
            + ('<p><a class="button primary" href="/#tab-add">Done. Make clips</a></p>' if everything else "") + LOOK_JS)
    return CLIP_PAGE.replace("{title}", "Banner and logo").replace("{body}", body)


UPLOAD_JS = """<script>
// Remember the campaign picked last time (only on this phone).
document.querySelectorAll('#own-video select[name=campaign]').forEach(function (sel) {
  try { var last = localStorage.getItem('campaign'); if (last && sel.querySelector('option[value="' + last + '"]')) sel.value = last; } catch (err) {}
  sel.addEventListener('change', function () { try { localStorage.setItem('campaign', sel.value); } catch (err) {} });
});
function sendLink(form, btn, link) {
  const body = new URLSearchParams({campaign: form.campaign.value, url: link, creator: form.creator.value,
                                    title: form.title.value, count: form.count.value, notes: form.notes.value,
                                    caption: form.caption.value, seconds: form.seconds.value, example: form.example.value});
  if (form.review.checked) { body.set('review', 'on'); }
  const status = form.querySelector('.status');
  btn.disabled = true; status.textContent = 'Adding the link...';
  fetch('/manual-video/link', {method: 'POST', body: body}).then(function (r) {
    if (r.redirected) { location.href = r.url; return; }
    return r.text().then(function (t) { document.open(); document.write(t); document.close(); });
  }).catch(function () { status.textContent = 'Could not add the link. Try again.'; btn.disabled = false; });
  return false;
}
// What you said or typed fills in the choices for you (how many, how long, which campaign, a link, a caption).
let understood = '', understanding = Promise.resolve();
function understand(form) {
  const text = form.notes.value.trim(), box = form.querySelector('.heard');
  if (text === understood) return understanding;  // may still be on its way
  understood = text;
  if (!text) { box.textContent = ''; return understanding = Promise.resolve(); }
  return understanding = fetch('/understand', {method: 'POST', body: new URLSearchParams({text: text})}).then(r => r.json()).then(got => {
    if (got.count) form.count.value = got.count;
    if (got.seconds) form.seconds.value = got.seconds;
    if (got.campaign) form.campaign.value = got.campaign;
    if (got.url && !form.url.value) { form.url.value = got.url; showLink(form); }
    if (got.caption && !form.caption.value) form.caption.value = got.caption;
    const pick = s => s.options[s.selectedIndex] ? s.options[s.selectedIndex].text : '';
    syncButtons(form);
    box.innerHTML = '<b class="good">&#10003; Got it.</b> ';
    box.append(form.count.value + (form.count.value === '1' ? ' clip' : ' clips')
      + (form.seconds.value ? ', ' + pick(form.seconds) : '') + (form.campaign.value ? ', for ' + pick(form.campaign) + '.' : '. Now choose who it is for.'));
  }).catch(function () { understood = ''; });  // the words still go along as instructions
}
// A video starts uploading the moment it is picked, in small pieces, while you say what you want. A dropped
// connection only costs the last piece: it waits and carries on.
const PIECE = 2 * 1024 * 1024, OWN = '""" + campaigns.OWN_ID + """';
let sending = null, sendTurn = 0;
const pause = ms => new Promise(r => setTimeout(r, ms));
// What has been sent is remembered on this phone, so choosing the same video again carries on where it stopped.
function halves() { try { return JSON.parse(localStorage.getItem('halves')) || {}; } catch (err) { return {}; } }
function setHalf(key, half) {
  if (!key) { return; }
  const all = halves();
  for (const k in all) { if (k === key || Date.now() - all[k].when > 864e5) { delete all[k]; } }
  if (half) { all[key] = half; }
  try { localStorage.setItem('halves', JSON.stringify(all)); } catch (err) {}
}
async function fileKey(file) {  // the phone can give the same video another name, so go by what is in it
  try {
    const bits = await new Blob([file.slice(0, 65536), file.slice(file.size >> 1, (file.size >> 1) + 65536), file.slice(-65536)]).arrayBuffer();
    return file.size + '-' + Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bits))).slice(0, 12).join('.');
  } catch (err) { return ''; }
}
function sendPiece(url, body, moving) {  // not fetch: it can't say how far a piece is, and a number that stands still looks stuck
  return new Promise((done, fail) => {
    const x = new XMLHttpRequest();
    x.open('POST', url); x.upload.onprogress = e => moving(e.loaded); x.onerror = () => fail(new TypeError('connection'));
    x.onload = () => { try { if (x.status >= 500) { throw 0; } done({status: x.status, got: JSON.parse(x.responseText)}); } catch (err) { fail(new TypeError('server')); } };
    x.send(body);
  });
}
async function sendFile(file, turn, progress, keys) {
  let key = await fileKey(file);
  if (keys.includes(key)) { key = ''; }  // the same video picked twice in one go: each needs its own copy
  keys.push(key);
  const half = key && halves()[key];
  let id = '', at = 0, misses = 0, piece = PIECE;
  if (half) { id = half.id; at = Math.min(half.at, file.size - 1); piece = 1; }  // one byte first: the reply says how much really arrived
  let began = Date.now(), from = at;
  const tell = sent => {
    const gone = Date.now() - began, left = Math.round(gone / Math.max(1, sent - from) * (file.size - sent) / 1000);
    progress(sent / file.size, (left > 5 && gone > 4000 ? 'About ' + (left < 60 ? left + ' seconds' : Math.ceil(left / 60) + ' min') + ' left. ' : '') + 'Uploading');
  };
  while (!id || at < file.size) {
    let body, r, got;
    try { body = await file.slice(at, at + piece).arrayBuffer(); }
    catch (err) { throw new Error('Your phone could not open ' + file.name + '. If it is only in the cloud, save it to your phone first.'); }
    if (turn !== sendTurn) { throw new Error('replaced'); }
    const sent = Date.now();
    try {
      r = await sendPiece('/manual-video/part?' + new URLSearchParams({id: id, offset: at, total: file.size, name: file.name}), body, n => {
        if (piece > 1) { tell(at + n); } });
      got = r.got;
    } catch (err) {
      misses += 1; piece = PIECE;
      if (misses > 30) { throw new Error('The connection keeps dropping. Try again on Wi-Fi.'); }
      progress(at / file.size, 'Connection lost. Waiting to carry on'); await pause(Math.min(1000 * misses, 8000)); continue;
    }
    if (r.status !== 200) { throw new Error(got.message); }
    if (got.size > at) { misses = 0; } else if (++misses > 30) { throw new Error('The upload got stuck. Choose the video again.'); }
    if (piece === 1) { piece = PIECE; began = Date.now(); from = got.size; }
    id = got.id; at = got.size; setHalf(key, id && {id: id, at: at, size: file.size, name: file.name, when: Date.now()});
    // A pause after every piece wastes time: send bigger ones while each still takes only a few seconds.
    if (Date.now() - sent < 4000) { piece = Math.min(piece * 2, 16 * PIECE); }
    tell(at);
  }
  return id;
}
function sendingBar(part) {  // shown on every tab, so you always know it is still going
  const el = document.getElementById('sending');
  el.hidden = part === null;
  if (part !== null) { el.textContent = 'Uploading ' + Math.round(100 * part) + '%. Keep this page open.'; }
}
// A short video can't give many clips: say so before they are made, not after.
let footage = 0;
function measure(files, form) {
  footage = 0;
  const turn = sendTurn, films = files.filter(f => /\\.(mp4|mov|mkv|webm|m4v)$/i.test(f.name)); let sum = 0, left = films.length;
  films.forEach(f => {
    const v = document.createElement('video'), url = URL.createObjectURL(f); v.preload = 'metadata';
    const done = secs => { URL.revokeObjectURL(url); sum += secs; left -= 1; if (!left && turn === sendTurn) { footage = isFinite(sum) ? sum : 0; fits(form); } };
    v.onloadedmetadata = () => done(v.duration); v.onerror = () => done(NaN); v.src = url;
  });
  fits(form);
}
function fits(form) {
  const files = form.file.files.length, asked = +form.count.value, shortest = parseInt(form.seconds.value || '15', 10);
  const mixed = files > 1 && form.mode.value === 'combine', room = mixed ? files : files === 1 && footage ? Math.max(1, Math.floor(footage / shortest)) : Infinity;
  form.querySelector('.fits').textContent = asked <= room ? '' : mixed
    ? 'You picked ' + files + ' files, so I can make up to ' + room + ' different videos. Add more files for ' + asked + '.'
    : 'Your video is ' + Math.round(footage) + ' seconds long. That is enough for ' + (room === 1 ? '1 clip' : 'about ' + room + ' clips') + '. Choose a longer video for ' + asked + '.';
}
function showFiles(form) {
  const files = Array.from(form.file.files), box = form.querySelector('.picked'), bar = form.querySelector('progress');
  const turn = ++sendTurn, name = files.length === 1 ? files[0].name : files.length + ' files';
  form.querySelector('.several').style.display = files.length > 1 ? '' : 'none';
  box.className = 'picked'; box.textContent = ''; bar.hidden = true; sending = null; window.uploading = false; sendingBar(null);
  if (!files.length) { return; }
  const bad = files.find(f => !/\\.(mp4|mov|mkv|webm|m4v|jpe?g|png|webp)$/i.test(f.name));
  if (bad) { form.file.value = ''; box.className = 'picked bad'; box.textContent = bad.name + ' is not a video. Choose another one.'; return; }
  measure(files, form);
  const all = files.reduce((n, f) => n + f.size, 0) || 1;
  let before = 0;
  bar.hidden = false; bar.value = 0; window.uploading = true; keepAwake();
  sending = (async () => {
    const ids = [], keys = [];
    for (const f of files) {
      ids.push(await sendFile(f, turn, (part, word) => { if (turn !== sendTurn) { return; }
        bar.value = (before + part * f.size) / all; box.textContent = word + ' ' + name + ': ' + Math.round(100 * bar.value) + '%'; sendingBar(bar.value); }, keys));
      before += f.size;
    }
    ids.keys = keys;
    return ids;
  })();
  sending.then(() => { if (turn === sendTurn) { box.className = 'picked good'; box.textContent = '\\u2713 ' + name; } },
    err => { if (turn === sendTurn) { box.className = 'picked bad'; box.textContent = err.message; form.file.value = ''; sending = null; } })
    .then(() => { if (turn === sendTurn) { bar.hidden = true; window.uploading = false; sendingBar(null); if (awake) { awake.release(); awake = null; } } });
}
// Buttons instead of a menu and typing
function syncButtons(form) {
  form.querySelectorAll('.pills button[data-id]').forEach(b => b.setAttribute('aria-pressed', b.dataset.id === form.campaign.value));
  const edit = form.querySelector('.editone'), id = form.campaign.value; edit.textContent = '';
  if (id && id !== OWN) {
    const a = document.createElement('a'); a.href = '/?edit=' + encodeURIComponent(id) + '#campaign-form'; a.target = '_blank'; a.dataset.tab = '1';
    a.textContent = 'Edit ' + form.campaign.options[form.campaign.selectedIndex].text; edit.append(a);
  }
  form.querySelectorAll('.nums button').forEach(b => b.setAttribute('aria-pressed', b.dataset.n === form.count.value));
  fits(form);
  form.querySelectorAll('.ideas button').forEach(b => b.setAttribute('aria-pressed', form.notes.value.includes(b.dataset.say)));
}
function typeName(form) { form.querySelector('.typed').hidden = false; form.who.focus(); }
function nameTyped(form) {  // a name we know is picked; anything else can be added
  const plain = t => t.toLowerCase().replace(/[^a-z0-9]/g, ''), said = plain(form.who.value);
  const all = Array.from(form.campaign.options).filter(o => o.value && said.length > 1);
  const hit = all.find(o => plain(o.text) === said) || (o => o.length === 1 ? o[0] : null)(all.filter(o => said.length > 2 && plain(o.text).startsWith(said)));
  form.campaign.value = hit ? hit.value : ''; form.querySelector('.newone').hidden = !!hit || said.length < 2;
  syncButtons(form);
}
function newCampaign(form) {
  const said = form.who.value.trim(), add = document.querySelector('#campaign-form form');
  if (add.id.value) { window.open('/#campaign-form', '_blank'); return; }  // that form is busy editing another one
  add[/^https?:/i.test(said) ? 'program_url' : 'name'].value = said; location.hash = '#campaign-form';
}
function howMany(btn) { btn.form.count.value = btn.dataset.n; syncButtons(btn.form); }
function pickFor(btn) { btn.form.campaign.value = btn.dataset.id; syncButtons(btn.form); }
function idea(btn) {
  const box = btn.form.notes, say = btn.dataset.say;
  box.value = (box.value.includes(say) ? box.value.replace(say, '') : box.value + ' ' + say).replace(/ +/g, ' ').trim();
  syncButtons(btn.form); understand(btn.form);
}
function showLink(form) {
  const link = form.url.value.trim(), box = form.querySelector('.linknote');
  form.url.style.display = '';
  box.textContent = /tiktok\\.com|instagram\\.com|facebook\\.com|fb\\.watch/i.test(link)
    ? 'This link can\u2019t be used: its video has a watermark. Choose the video file instead.'
    : /youtube\\.com|youtu\\.be/i.test(link) ? 'YouTube often blocks this. If it doesn\u2019t work, choose the video file instead.' : '';
}
function pasteVideo(form) {
  form.url.style.display = '';
  if (!(navigator.clipboard && navigator.clipboard.readText)) { form.url.focus(); return; }
  navigator.clipboard.readText().then(function (t) {
    const m = (t || '').match(/https?:\\/\\/\\S+/);
    if (m) { form.url.value = m[0]; showLink(form); }
    else { form.querySelector('.linknote').textContent = 'Copy the video\u2019s link first, then tap Paste a link again.'; }
  }).catch(function () { form.url.focus(); });
}
// An example clip: sent on its own as soon as it is picked, so a link that doesn't open is known straight away.
let exampling = Promise.resolve(true), exampleTurn = 0;
function setExample(form, request) {
  const note = form.querySelector('.examplenote'), turn = ++exampleTurn;
  form.example.value = ''; note.className = 'examplenote muted'; note.textContent = 'Opening your example...'; window.uploading = true;
  exampling = request.then(r => r.json().then(got => { if (!r.ok) { throw new Error(got.message); } if (turn !== exampleTurn) { return exampling; } form.example.value = got.example;
      note.className = 'examplenote good'; note.textContent = '\\u2713 Example ready. Your clips will have a style like it.'; return true; }))
    .catch(err => { if (turn !== exampleTurn) { return exampling; } note.className = 'examplenote bad'; note.textContent = err instanceof TypeError || err instanceof SyntaxError ? 'The example did not arrive. Try again.' : err.message; return false; })
    .then(ok => { if (turn === exampleTurn) { window.uploading = false; } return ok; });
}
function exampleFile(input) {
  const file = input.files[0];
  if (file) { setExample(input.form, fetch('/example/upload?' + new URLSearchParams({name: file.name}), {method: 'POST', body: file})); }
}
function exampleLink(form) {
  const link = form.examplelink.value.trim();
  if (/^https?:\\/\\/\\S+$/.test(link)) { setExample(form, fetch('/example/link', {method: 'POST', body: new URLSearchParams({url: link})})); }
}
function pasteExample(form) {
  const box = form.examplelink; box.style.display = '';
  if (!(navigator.clipboard && navigator.clipboard.readText)) { box.focus(); return; }
  navigator.clipboard.readText().then(t => { const m = (t || '').match(/https?:\\/\\/\\S+/);
    if (m) { box.value = m[0]; exampleLink(form); } else { form.querySelector('.examplenote').textContent = 'Copy the example\\u2019s link first, then tap here again.'; }
  }).catch(() => box.focus());
}
function sameExample(form, on) {
  form.example.value = on ? 'last' : ''; form.querySelector('.examplenote').textContent = '';
}
function sendVideo(form, btn) {
  if (window.listening) { window.listening.stop(); }
  btn.disabled = true;
  understand(form).then(() => exampling).then(function (ok) {
    btn.disabled = false;
    if (ok) { submitVideo(form, btn); return; }
    exampling = Promise.resolve(true);
    form.querySelector('.status').textContent = 'The example didn\\u2019t work. Try another one, or tap Make clips again to go on without it.';
  });
  return false;
}
// Keep the screen on while a video is sent (a locked phone stops the upload), and ask before leaving.
let awake = null;
function keepAwake() { if (navigator.wakeLock) { navigator.wakeLock.request('screen').then(l => { awake = l; }).catch(() => {}); } }
document.addEventListener('visibilitychange', () => { if (window.uploading && document.visibilityState === 'visible') keepAwake(); });
// Another page opens in its own tab while a video is being sent, so the upload is not lost.
document.addEventListener('click', e => {
  const a = e.target.closest('a[href]');
  if (a && a.origin === location.origin && !a.hasAttribute('download') && (a.pathname !== location.pathname || a.search !== location.search)) {
    if (window.uploading) { a.target = '_blank'; } else if (a.target === '_blank' && !a.dataset.tab) { a.removeAttribute('target'); }
  }
}, true);
document.addEventListener('DOMContentLoaded', () => {
  const box = document.querySelector('#own-video .picked'), last = Object.values(halves()).sort((x, y) => y.when - x.when)[0];
  if (box && last && !box.textContent && Date.now() - last.when < 864e5) {
    box.className = 'picked'; box.textContent = (last.at < last.size ? 'Your last video stopped at ' + Math.floor(100 * last.at / last.size) + '%.' : 'Your last video is all sent, but no clips were started.')
      + ' Choose it again and it carries on from there.';
  }
});
window.addEventListener('beforeunload', e => { if (window.uploading) { e.preventDefault(); e.returnValue = ''; } });
async function submitVideo(form, btn) {
  const status = form.querySelector('.status'), files = Array.from(form.file.files), link = form.url.value.trim();
  if (!files.length && !link) { alert('First choose a video, or paste a link.'); return; }
  if (!form.campaign.value) { form.querySelector('.who').scrollIntoView({block: 'center'}); alert('Who is it for? Tap a name.'); return; }
  if (!files.length) { sendLink(form, btn, link); return; }
  const combine = form.mode.value === 'combine', batch = Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
  btn.disabled = true; status.textContent = window.uploading ? 'Your clips start as soon as the upload is done. Stay on this page.' : 'Starting...';
  try {
    const ids = await sending;
    let reply = {};
    for (let i = 0; i < files.length; i++) {
      const q = new URLSearchParams({campaign: form.campaign.value, creator: form.creator.value, title: form.title.value, length: '',
        count: form.count.value, notes: form.notes.value, caption: form.caption.value, seconds: form.seconds.value, example: form.example.value,
        review: form.review.checked ? '1' : '', name: files[i].name, uploaded: ids[i], total: files[i].size,
        batch: combine && (files.length > 1 || /\\.(jpe?g|png|webp)$/i.test(files[i].name)) ? batch : '', last: i === files.length - 1 ? '1' : ''});
      const r = await fetch('/manual-video/upload?' + q, {method: 'POST'});
      reply = await r.json();
      if (!r.ok) { if (r.status < 500) { ids.keys.forEach(k => setHalf(k, null)); } throw new Error(reply.message); }
      setHalf(ids.keys[i], null);
    }
    window.uploading = false;
    location.href = '/?notice=' + encodeURIComponent(reply.message || 'Uploaded.');
  } catch (err) {
    btn.disabled = false; status.textContent = err instanceof TypeError ? 'No connection. Tap Make clips again.' : 'Choose the video again, then tap Make clips.';
  }
}
</script>"""


# While clips are being made, reload the page so new clips appear by themselves, but never while
# the owner is typing, uploading or watching a preview.
REFRESH_JS = """<script>
setInterval(function () {
  var el = document.activeElement, busy = el && ['INPUT', 'TEXTAREA', 'SELECT'].indexOf(el.tagName) >= 0;
  var playing = Array.prototype.some.call(document.querySelectorAll('video'), function (v) { return !v.paused; });
  // a video picked, a link pasted or words spoken but not sent yet would be lost
  var unsent = Array.prototype.some.call(document.querySelectorAll('input[type=file], input[type=url]:not([readonly]), textarea:not([readonly])'),
    function (f) { return f.value && f.value !== f.defaultValue; });
  if (!busy && !playing && !unsent && !window.uploading && !window.listening) location.replace(location.pathname + location.search + location.hash);
}, 20000);
</script>"""


# The "Do this next" card: one thing at a time, with big buttons. On a phone, Share hands the video straight to
# TikTok or Instagram (no downloading), with the caption already copied.
OPEN_JS = """<script>
function copyAndOpen(link, page) {
  if (navigator.clipboard) { navigator.clipboard.writeText(link).catch(function () {}); }
  window.open(page, '_blank');
  return false;
}
</script>"""
NEXT_JS = """<script>
var clipFile = null;
function prepareClip(url) {
  fetch(url).then(function (r) { return r.blob(); }).then(function (b) {
    clipFile = new File([b], 'clip.mp4', {type: 'video/mp4'});
    var btn = document.getElementById('share-btn');
    if (btn) { btn.disabled = false; btn.textContent = btn.getAttribute('data-label'); }
  }).catch(function () {
    var btn = document.getElementById('share-btn');
    if (btn) { btn.disabled = false; btn.textContent = btn.getAttribute('data-label'); }
  });
}
function shareClip(captionId, downloadUrl) {
  var text = document.getElementById(captionId).value;
  if (navigator.clipboard) { navigator.clipboard.writeText(text).catch(function () {}); }
  if (clipFile && navigator.canShare && navigator.canShare({files: [clipFile]})) {
    navigator.share({files: [clipFile]}).catch(function () {});
  } else {
    location.href = downloadUrl;  // this phone can't share files: download it instead
  }
  return false;
}
function typeLink(f) { f.querySelector('details').open = true; f.url.focus(); }
function pasteLink(formId) {
  var f = document.getElementById(formId);
  if (!(navigator.clipboard && navigator.clipboard.readText)) { typeLink(f); return false; }
  navigator.clipboard.readText().then(function (t) {
    var m = (t || '').match(/https?:\\/\\/\\S+/);
    if (m) { f.url.value = m[0]; f.submit(); }
    else { alert('First copy the post link: in the app tap Share, then Copy link. Then tap this button again.'); }
  }).catch(function () { typeLink(f); });
  return false;
}
</script>"""

# "Save to my gallery": a web page can't choose where a download goes (phones put it in Downloads), but the phone's
# Share list has Save to device / Google Photos, which puts it in the gallery.
SAVE_JS = """<script>
var saveFile = null;
function prepareSave(url, name) {
  fetch(url).then(function (r) { return r.blob(); }).then(function (b) {
    saveFile = new File([b], name, {type: 'video/mp4'});
  }).catch(function () {});
}
function saveClip(url, name) {
  if (saveFile && navigator.canShare && navigator.canShare({files: [saveFile]})) {
    navigator.share({files: [saveFile]}).catch(function () {});
  } else if (!saveFile) {
    alert('Still getting the video ready. Wait a few seconds and tap again.');
  } else {
    location.href = url + '?download=1';  // this phone can't share files: it goes to Downloads instead
  }
  return false;
}
</script>"""

ICON = (Path(__file__).parent / "icon.png").read_bytes()  # for Add to Home screen
BIG = 'style="font-size:18px;padding:14px 18px;width:100%;margin-top:8px"'


# Talk instead of type: the phone's own speech recognition (free, nothing to install). The button finds the text box
# in its form. Phones without it keep the plain box, where the keyboard's microphone does the same.
TALK = ('<button type="button" class="talk" onclick="talk(this)" hidden>&#127908; Tap and talk</button>'
        '<div class="talknote muted" role="status"></div>')
VOICE_JS = """<script>
(function () {
  var Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
  window.listening = null;
  if (Speech) document.querySelectorAll('.talk').forEach(function (b) { b.hidden = false; b.dataset.label = b.textContent; });
  window.talk = function (btn) {
    if (window.listening) { window.listening.stop(); return; }
    var form = btn.form, box = form.notes, note = btn.nextElementSibling, before = box.value.trim(), heard = '';
    var r = new Speech(), problem = '';
    r.lang = navigator.language || 'en-US'; r.interimResults = true; r.continuous = false;
    r.onresult = function (ev) {
      heard = Array.prototype.map.call(ev.results, function (x) { return x[0].transcript; }).join(' ').trim();
      if (ev.results.length > 1) {  // some phones repeat the whole sentence in every result: keep the longest
        var last = ev.results[ev.results.length - 1][0].transcript.trim(), first = ev.results[0][0].transcript.trim();
        if (last.toLowerCase().indexOf(first.toLowerCase()) === 0) heard = last;
      }
      box.value = (before ? before + ' ' : '') + heard;
    };
    r.onerror = function (ev) {
      problem = ev.error === 'not-allowed' || ev.error === 'service-not-allowed'
        ? 'The microphone is off for this page. Tap the icon left of the web address, then Permissions, and turn on Microphone.'
        : ev.error === 'network' ? 'No internet for the microphone. Try again, or type it.'
        : ev.error === 'aborted' ? '' : 'I didn\u2019t hear anything. Tap and try again.';
    };
    r.onend = function () {
      window.listening = null; btn.classList.remove('on'); btn.textContent = btn.dataset.label;
      note.textContent = problem || (heard ? 'Not right? Fix the words above, or tap to add more.' : 'I didn\u2019t hear anything. Tap and try again.');
      if (heard && window.understand && form.querySelector('.heard')) window.understand(form);
    };
    window.listening = r; btn.classList.add('on'); btn.textContent = '\u25cf Listening... tap when done'; note.textContent = '';
    try { r.start(); } catch (err) { r.onend(); }
  };
})();
</script>"""


def _length_select(blank: str) -> str:
    """The clip-length picker; `blank` is the first option (leave it to the engine, or keep the old length)."""
    return ('<select name="seconds" onchange="if (window.fits && this.form.count) fits(this.form)" style="width:100%;font:inherit;padding:9px"><option value="">' + blank + '</option>'
            + "".join(f'<option value="{k}">{v}</option>' for k, v in manual.LENGTH_CHOICES.items()) + '</select>')


CLIP_WHY = ("Boring start", "Not exciting enough", "Wrong part of the video", "Hard to follow", "Too long", "Too short", "Looks bad")


def _chips(names) -> str:
    """What is wrong, to tap. All of it is optional: none ticked means it just isn't good enough."""
    return '<div class="chips">' + "".join(
        f'<label class="chip"><input type="checkbox" name="why" value="{html.escape(value)}"> {html.escape(text)}</label>' for value, text in names) + '</div>'


def _reject_form(clip_id: int, back: str = "/") -> str:
    """Turn a clip down: say why (or don't), then have a new one made or just delete it."""
    return (f'<details class="nope"><summary>&#128078; Not good</summary><form method="post" action="/clip/redo">'
            f'<input type="hidden" name="id" value="{clip_id}"><input type="hidden" name="back" value="{html.escape(back)}">'
            f'<p style="margin:10px 0 0"><b>What is wrong with it?</b> <span class="muted">Tap any, or none. I learn from it.</span></p>{_chips((w, w) for w in CLIP_WHY)}'
            f'<textarea name="notes" rows="2" maxlength="1500" placeholder="Or say what to change: start at the funny part"></textarea>{TALK}'
            f'<label>Length of the new one</label>{_length_select("Keep the same length")}'
            f'<button class="primary" {BIG}>&#128260; Make a new one</button>'
            f'<button formaction="/review/reject" {BIG}>&#128465; Just delete it</button></form></details>')


def _heads_up(c: dict) -> str:
    """What the rule check found on a campaign clip. It warns; the owner decides."""
    got = checks.info(c)
    if got.get("problems"):
        return ('<div class="heads-up" role="note"><b>&#9888;&#65039; Look at this before you post</b><ul>'
                + "".join(f"<li>{html.escape(p)}</li>" for p in got["problems"]) + "</ul></div>")
    return '<p class="good">&#10003; I checked the start, the picture and any campaign rules, and found no problems.</p>' if got.get("looked") else ""


def _short_rules(campaign) -> str:
    """The two or three rules that matter while posting, in a few words."""
    if campaign is None:
        return ""
    rules = []
    if not campaign.allow_music:
        rules.append("Don't add music")
    rules.append("Don't turn on Paid partnership" if not campaign.paid_label else "Turn on Paid partnership")
    rules.append("Keep it public")
    return " &middot; ".join(rules) + "."


def _pager(pick: int, total: int) -> str:
    """Previous / Next links to look through the clips waiting for you (nothing for a single clip)."""
    if total < 2:
        return ""
    prev = (f'<a class="button" href="/?n={pick}#next">&#8249; Previous</a>' if pick > 0
            else '<span class="button muted" style="opacity:.4">&#8249; Previous</span>')
    nxt = (f'<a class="button" href="/?n={pick + 2}#next">Next &#8250;</a>' if pick < total - 1
           else '<span class="button muted" style="opacity:.4">Next &#8250;</span>')
    return (f'<div class="row" style="justify-content:space-between;align-items:center;margin:8px 0">{prev}'
            f'<b>{pick + 1} of {total}</b>{nxt}</div>')


OPTIONS_JS = """<script>
function shareLink(btn, path) {
  var link = location.origin + path;
  if (navigator.share) { navigator.share({url: link}).catch(function () {}); return false; }
  if (navigator.clipboard) { navigator.clipboard.writeText(link).then(function () { btn.textContent = 'Link copied'; }, function () { prompt('Copy this link:', link); }); }
  else { prompt('Copy this link:', link); }
  return false;
}
function shareVideo(btn, path) {  // the phone only shares right after a tap, so a slow video asks for a second one
  var label = btn.dataset.label = btn.dataset.label || btn.textContent;
  function give() {
    if (!(navigator.canShare && navigator.canShare({files: [btn.file]}))) { btn.textContent = label; location.href = path + '?download=1'; return; }
    navigator.share({files: [btn.file]}).then(function () { btn.textContent = label; }, function (err) {
      btn.textContent = err && err.name === 'NotAllowedError' ? 'Ready. Tap again to share' : label; });
  }
  if (btn.file) { give(); return false; }
  btn.disabled = true; btn.textContent = 'Getting the video ready...';
  fetch(path).then(function (r) { if (!r.ok) { throw 0; } return r.blob(); }).then(function (b) {
    btn.disabled = false; btn.file = new File([b], 'clip.mp4', {type: 'video/mp4'}); give();
  }).catch(function () { btn.disabled = false; btn.textContent = 'No connection. Tap to try again'; });
  return false;
}
</script>"""


def _share_link_button(token: str) -> str:
    return f'<button type="button" onclick="return shareLink(this, \'/media/{token}.mp4\')">&#128279; Share a link</button>'


def _campaign_button(camp) -> str:
    """The campaign's own page, only for clips made for a campaign that has one. Never opened by itself."""
    if camp is None or camp.personal or not camp.program_url:
        return ""
    word = "Content Rewards" if "whop.com" in camp.program_url else "Campaign page"
    return f'<a class="button" href="{html.escape(camp.program_url)}" target="_blank" rel="noopener">&#128176; {word}</a>'


def _options(c: dict, camp, share: bool = True) -> str:
    """What else you can do with a finished clip. The link is the clip's own secret address: whoever has it can watch."""
    token = html.escape(c["media_token"] or "")
    return ('<p style="margin:14px 0 6px"><b>Or choose what to do with it</b></p><div class="options">'
            f'<a class="button" href="/media/{token}.mp4?download=1" download="clip-{c["id"]}.mp4">&#11015; Download</a>'
            + (f'<button type="button" onclick="return shareVideo(this, \'/media/{token}.mp4\')">&#128228; Share the video</button>' if share else "")
            + _share_link_button(token) + _campaign_button(camp) + '</div>' + OPTIONS_JS)


def _why(c: dict) -> str:
    """Why the engine picked this moment, in one plain sentence (nothing for clips made before it was recorded)."""
    return _score(c) + (f'<br><span class="muted">&#128161; {html.escape(c["why"])}</span>' if c.get("why") else "")


def _score(c: dict) -> str:
    """The grade Claude gave the cut. A guess that helps to choose, not a promise of views."""
    got = json.loads(c.get("grades") or "{}")
    return (f'<br><b>&#11088; {got["score"]}/100</b> <span class="muted">Start {got["start"]} &middot; Holds you {got["hold"]} &middot; Payoff {got["payoff"]} '
            '(my best guess)</span>') if got else ""


def _details_link(clip_id: int) -> str:
    return f'<p style="margin:12px 0 0"><a class="button" href="/clip/{clip_id}">Change the hook, voice or caption</a></p>'


def _link_step(p: dict, back: str) -> str:
    """Step 2 of posting by hand: hand over the post's link (one tap from the clipboard, or typed), or skip the app."""
    name = html.escape(PLATFORM_NAMES.get(p["platform"], p["platform"]))
    keep = f'<input type="hidden" name="id" value="{p["id"]}"><input type="hidden" name="back" value="{back}">'
    form = f'link-form-{p["id"]}'
    return (f'<form id="{form}" method="post" action="/manual/save">{keep}'
            f'<button type="button" {BIG} onclick="return pasteLink(\'{form}\')">2. Paste my {name} link</button>'
            f'<p class="muted">After posting: in {name} tap <b>Share</b>, <b>Copy link</b>, then come back and tap this.</p>'
            f'<details><summary>Something else</summary><label>Type the link</label><div class="row">'
            f'<input type="url" name="url" required placeholder="Paste your {name} post link" style="flex:1 1 200px">'
            f'<button>Save link</button></div><button style="margin-top:12px" formnovalidate formaction="/manual/skip">Not posting on '
            f'{name}</button></details></form>')


def _next_task(conn, settings: Settings, pick: int = 0, show: int = 0) -> str:
    """The single next thing to do, with big buttons. `pick` is which waiting clip to show (0 is the first); `show`
    is the id of a clip tapped in the list."""
    e = html.escape
    camps = campaigns.by_id(campaigns.load(settings.data_dir))

    def card(title: str, body: str) -> str:
        return (f'<section id="next" style="border:2px solid var(--accent)"><h2 style="font-size:20px;color:var(--text)">'
                f'{title}</h2>{body}</section>')

    def submit(p: dict, camp, label: str) -> str:
        name = PLATFORM_NAMES.get(p["platform"], p["platform"])
        return card(f"Submit your {e(name)} link now", (
            (f'<p class="good"><b>{e(label)}</b></p>' if label else "") +
            f'<button class="primary" {BIG} onclick="return copyAndOpen({e(json.dumps(p["url"]))}, '
            f'{e(json.dumps(camp.program_url))})">1. Copy the link and open the campaign</button>'
            f'<p class="muted">On the campaign page tap <b>Submit clip</b>, paste the link, tick the box, submit.</p>'
            f'<form method="post" action="/submitted/one"><input type="hidden" name="id" value="{p["id"]}">'
            f'<input type="hidden" name="back" value="/"><button {BIG}>2. I submitted it &#10003;</button></form>'
            + OPEN_JS))

    waiting, ready = pipeline.awaiting_review(conn), pipeline.ready_to_post(conn)
    chosen = False  # a clip tapped in the list is shown first, whatever else is waiting
    for clips in (waiting, ready):
        at = next((i for i, c in enumerate(clips) if c["id"] == show), None)
        if at is not None:
            pick, chosen = at, True
            waiting, ready = (waiting, []) if clips is waiting else ([], ready)

    # 1. A link that must be submitted soon
    links = [(p, camps.get(p["campaign_id"])) for p in pipeline.pending_submissions(conn)]
    links = [(p, camp, *deadline_label(p, camp)) for p, camp in links if camp and camp.program_url]
    for p, camp, label, open_ in links:
        if label and open_ and not chosen:
            return submit(p, camp, label)

    # 2. A clip to check
    if waiting:
        pick = max(0, min(pick, len(waiting) - 1))
        c = waiting[pick]
        return card("Do you want to post this clip?", (
            _pager(pick, len(waiting)) +
            f'<video class="fit" controls playsinline preload="metadata" '
            f'src="/media/{e(c["media_token"])}.mp4"></video>'
            f'<p style="margin:8px 0"><b>{e(c["title"])}</b>{_why(c)}</p>'
            + _heads_up(c) +
            f'<form method="post" action="/review/approve"><input type="hidden" name="id" value="{c["id"]}">'
            f'<input type="hidden" name="back" value="/"><button class="primary" {BIG}>&#128077; Post it</button></form>'
            + _reject_form(c["id"]) + _details_link(c["id"]) + _options(c, camps.get(c["campaign_id"]))
            + (f'<p style="margin:14px 0 0"><a class="button" href="/quick">&#9889; Check all {len(waiting)} fast</a></p>' if len(waiting) > 1 else "")))

    # 3. A clip to post from the phone
    if ready:
        pick = max(0, min(pick, len(ready) - 1))
        c = ready[pick]
        p = c["posts"][0]
        name = PLATFORM_NAMES.get(p["platform"], p["platform"])
        camp = camps.get(c["campaign_id"])
        video = f'/media/{e(c["media_token"])}.mp4'
        rules = _short_rules(camp)
        caption, tags = campaigns.to_post(c["description"], camp)
        return card(f"Post this clip on {e(name)}", (
            ("" if chosen else _pager(pick, len(ready))) +
            f'<video class="fit small" controls playsinline preload="metadata" src="{video}"></video>'
            f'<textarea id="next-caption" readonly style="display:none">{e(caption)}</textarea>'
            f'<button id="share-btn" class="primary" {BIG} disabled data-label="1. Share to {e(name)}" '
            f'onclick="return shareClip(\'next-caption\', \'{video}?download=1\')">Getting the video ready&hellip;</button>'
            f'<p class="muted">Pick <b>{e(name)}</b>, hold the caption box, tap <b>Paste</b> (it is already copied), then '
            f'<b>Post</b>. {rules}</p>' + _hashtags("next-caption", tags) + COPY_JS
            + _link_step(p, "/") + _options(c, camp, share=False) + _details_link(c["id"])
            + NEXT_JS + f'<script>prepareClip("{video}");</script>'))

    # 4. A link with no deadline
    for p, camp, label, open_ in links:
        if not label:
            return submit(p, camp, "")

    # 5. Clips being made, or nothing to do
    if (pipeline.status(conn) or {}).get("state") == "running":
        return card("Making your clips&hellip;", '<p>This takes 5 to 20 minutes. You can close this page and come back.</p>')
    scheduled = len(pipeline.scheduled_posts(conn))
    later = (f'<p class="muted">YouTube will post {scheduled} clip{"s" if scheduled > 1 else ""} by itself.</p>'
             if scheduled else "")
    return card("All done &#10003;", f'<p>{"Nothing to do right now." if pipeline.clip_library(conn) else "You have no clips right now. Add a video to make some."}</p>{later}'
                f'<a class="button primary" {BIG} href="#own-video">Add a video</a>')


def _badge(n: int) -> str:
    return f"<i>{n}</i>" if n else ""


def _todo(conn, settings: Settings) -> str:
    """Only what the tab badges can't say: a submit deadline and YouTube labels to tick (empty when there's neither)."""
    items = []
    links = len(pipeline.pending_submissions(conn))
    if links:
        camps = campaigns.by_id(campaigns.load(settings.data_dir))
        soonest = next((label for label, ok in (deadline_label(p, camps.get(p["campaign_id"]))
                                                for p in pipeline.pending_submissions(conn)) if label and ok), "")
        if soonest:
            items.append(f'<a class="button" href="#links"><b>{links}</b> link{"s" if links > 1 else ""} to submit'
                         f' &middot; {html.escape(soonest.split(",")[0])}</a>')
    labels = len(youtube.label_todo(conn))
    if labels:
        items.append(f'<a class="button" href="#labels"><b>{labels}</b> YouTube label{"s" if labels > 1 else ""} to tick</a>')
    return f'<section id="todo"><div class="row">{"".join(items)}</div></section>' if items else ""


def start_now(conn, settings: Settings, first: str) -> str:
    """After you hand over a video: start making clips straight away (resuming if paused) and say so,
    or say why it can't start yet. `first` is what was saved, e.g. "Video uploaded."."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return f"{first} Clips start once your Claude API key is added (step 1 of Getting started)."
    reason = pipeline.nothing_to_do(conn, settings)
    if reason:
        return f"{first} {reason}"
    db.put(conn, "paused", "0")  # handing over a video means you want clips
    db.put(conn, "run_now", "1")
    return (f"{first} Making clips now, nothing else to tap. They appear at the top of this page in 5 to 20 "
            "minutes; you can leave and come back.")


def _label_todo(conn) -> str:
    """YouTube Shorts where YouTube didn't confirm the paid-promotion label, each a link to its Studio page."""
    todo = youtube.label_todo(conn)
    if not todo:
        return ""
    links = "".join(f'<li>{_link(youtube.studio_link(v), "Open Short " + html.escape(v) + " in YouTube Studio")}</li>'
                    for v in todo)
    return (f'<div class="notice" id="labels"><b>Tick "Includes paid promotion" on {len(todo)} YouTube '
            f'Short{"s" if len(todo) > 1 else ""}</b><p class="muted">YouTube didn\'t take the label automatically '
            f'for these. Open each one, tap Show more (or Details), tick <b>Includes paid promotion</b>, and Save.</p>'
            f'<ul>{links}</ul><form method="post" action="/labels/done"><button>Done, I ticked them</button></form></div>')


def _status(conn) -> str:
    """One line under the buttons saying what clip-making is doing or why it made nothing."""
    s = pipeline.status(conn)
    if db.get(conn, "run_now") == "1" and db.get(conn, "paused") != "1" and (s or {}).get("state") != "running":  # else its real step
        s = {"state": "running", "text": "Starting now."}
    if not s:
        return ""
    css = {"running": "", "done": "good", "failed": "bad"}.get(s["state"], "muted")
    return (f'<div id="status" class="{css}" style="margin-top:10px">{html.escape(s["text"])}</div>'
            + ('<form method="post" action="/run" style="margin-top:8px"><button class="primary">Try again</button></form>'
               if s["state"] == "failed" else "")
            + (REFRESH_JS if s["state"] == "running" else ""))


def _engine_note(conn, paused: bool) -> str:
    """Home's last box: what clip-making is doing, and Resume when everything is paused (Pause itself is under More)."""
    status = _status(conn)
    if paused:
        status = ('<p><b class="bad">Paused.</b> No clips are being made.</p><form method="post" action="/resume">'
                  f'<button class="primary">Resume</button></form>{status}')
    return f'<section>{status}</section>' if status else ""


def _own_video(conn, settings: Settings) -> str:
    """Add a video: pick the campaign, the file(s) and how many clips; everything else is under More options."""
    live = campaigns.live(campaigns.load(settings.data_dir)) + [campaigns.OWN]  # always: your own clips need no campaign
    e = html.escape
    options = "".join(f'<option value="{e(c.id)}">{e(c.name)}</option>' for c in live)
    if len(live) > 1:  # never guess: a wrong campaign means the wrong #ad label and the wrong place to submit
        options = '<option value="">Tap to choose</option>' + options
    waiting = manual.queue(conn)
    queue_html = ""
    if waiting:
        queue_html = ('<div class="muted" style="margin:8px 0">Waiting to be clipped: '
                      + "; ".join(e(w.get("title") or (f"{len(w['files'])} files" if w.get("kind") == "project" else w["ref"][-40:]))
                                  for w in waiting) + '</div>')
    few = len(live) <= 6  # a tap on a name beats opening a menu
    pills = "".join(f'<button type="button" data-id="{e(c.id)}" aria-pressed="{"true" if len(live) == 1 else "false"}" onclick="pickFor(this)">'
                    f'{"My own clips" if c.personal else e(c.name)}</button>' for c in live) if few else ""
    typed = ('<button type="button" class="other" onclick="typeName(this.form)">&#9998; Type a name</button>'
             '<div class="typed" hidden><input type="text" name="who" maxlength="120" autocomplete="off" '
             'placeholder="Type or paste the name, or its page link" oninput="nameTyped(this.form)">'
             '<button type="button" class="newone" onclick="newCampaign(this.form)" hidden>It is new. Add its rules</button></div>'
             '<div class="editone muted"></div>')
    campaign = ('<label class="who step">2. Who is it for? <small>Tap one</small></label>'
                + (f'<div class="pills">{pills}</div>' if few else "") +
                f'<select name="campaign" style="width:100%;font:inherit;padding:11px"{" hidden" if few else ""} onchange="syncButtons(this.form)">{options}</select>' + typed)
    ideas = '<div class="ideas">' + "".join(
        f'<button type="button" data-say="{say}" aria-pressed="false" onclick="idea(this)">{icon} {word}</button>' for icon, word, say in (
            ("&#128514;", "Funny", "Use the funny parts."), ("&#128293;", "Action", "Use the most action."),
            ("&#128558;", "Surprising", "Use the surprising parts."), ("&#128172;", "Best lines", "Use the best things said."))) + '</div>'
    nums = "".join(f'<button type="button" data-n="{n}" aria-pressed="{"true" if n == 2 else "false"}" onclick="howMany(this)">{n}</button>'
                   for n in (1, 2, 3, 5, 10, 20))
    count = ('<label class="step">3. How many clips do you want?</label><div class="pills nums">' + nums + '</div>'
             '<label class="ownnum">Or type a number <input type="number" name="count" inputmode="numeric" min="1" '
             f'max="{manual.MAX_VIDEOS}" value="2" required oninput="syncButtons(this.form)"></label>'
             '<div class="fits bad" role="status"></div>')
    review = ('<label style="margin-top:10px"><input type="checkbox" name="review" checked> Let me watch each clip before '
              'it can post</label>')
    seconds = '<label>Length</label>' + _length_select("Best (the engine decides)")
    caption = ('<label>Caption, only for videos with no talking <small>(one per line; empty = Claude writes '
               'it)</small></label><textarea name="caption" rows="2" maxlength="600"></textarea>')
    names = ('<label>Creator\'s name <small>(credited in the caption)</small></label><input type="text" name="creator">'
             '<label>Title</label><input type="text" name="title">')
    several = ('<div class="checks several" style="display:none;margin-top:10px">'
               '<b>You picked several files:</b><br>'
               '<label><input type="radio" name="mode" value="combine" checked onchange="fits(this.form)"> Mix them into new videos</label><br>'
               '<label><input type="radio" name="mode" value="each" onchange="fits(this.form)"> Clip each video by itself</label><br>'
               '<span class="muted">An example is only used when each video is clipped by itself.</span></div>')
    look = example.last_look(conn)
    again = (f'<label style="margin-top:10px"><input type="checkbox" onchange="sameExample(this.form, this.checked)"> Same style as last '
             f'time <small>({e(look["summary"])})</small></label>' if look else "")
    like = ('<details id="like" style="margin-top:12px"><summary>Make it look like another clip (optional)</summary>'
            '<input type="hidden" name="example"><input type="file" id="example-file" class="hide-file" onchange="exampleFile(this)">'
            '<div class="pick" style="margin-top:8px"><label for="example-file"><b>&#127916;</b>Choose example</label>'
            '<button type="button" onclick="pasteExample(this.form)"><b>&#128279;</b>Paste its link</button></div>'
            '<input type="url" name="examplelink" placeholder="Paste the example\'s link here" inputmode="url" '
            'onchange="exampleLink(this.form)" style="margin-top:8px;display:none">'
            '<div class="examplenote muted" role="status" style="margin-top:6px">I copy its style only: the words on screen, '
            'colors, speed and length. Never its video or music.</div>' + again + '</details>')
    return (
        '<section id="own-video"><h2 style="font-size:20px;color:var(--text)">Make clips from a video</h2>' + queue_html +
        '<form onsubmit="return sendVideo(this, this.querySelector(\'button[type=submit]\'))">'
        '<input type="file" name="file" id="video-file" class="hide-file" multiple onchange="showFiles(this.form)">'
        '<div class="step">1. Your video</div>'
        '<div class="pick"><label for="video-file"><b>&#127909;</b>Choose a video</label>'
        '<button type="button" onclick="pasteVideo(this.form)"><b>&#128279;</b>Paste a link</button></div>'
        '<div class="picked good" role="status" style="margin-top:6px;font-weight:600;overflow-wrap:anywhere"></div>'
        '<progress max="1" value="0" hidden></progress>'
        '<input type="url" name="url" placeholder="Paste the video link here" inputmode="url" oninput="showLink(this.form)" '
        'style="margin-top:8px;display:none"><div class="linknote bad"></div>' + several + campaign + count +
        '<div class="muted status" style="margin:6px 0"></div>'
        f'<button class="primary" type="submit" {BIG}>Make clips</button>'
        '<details class="extra" style="margin-top:14px"><summary>Want something special? (optional)</summary>'
        '<label>Say or tap what you want</label>' + ideas +
        '<textarea name="notes" rows="2" maxlength="1500" oninput="syncButtons(this.form)" onchange="understand(this.form)" '
        'placeholder="Make 3 clips, 20 seconds each. Use the funny parts."></textarea>' + TALK +
        '<div class="heard" role="status" style="margin-top:8px"></div>'
        + seconds + review + caption + names + '</details>' + like + '</form>'
        + UPLOAD_JS + '</section>')


def _campaign_form(values: dict | None, editing: bool, open_form: bool) -> str:
    """Add/edit form. values: the campaign being edited, or what the user just submitted."""
    e = html.escape
    v = values or {}

    def val(key, default=""):
        return e(str(v.get(key, default) or ""))
    platforms = v.get("platforms", list(campaigns.PLATFORMS))
    checks = "".join(f'<label><input type="checkbox" name="platforms" value="{p}"'
                     f'{" checked" if p in platforms else ""}> {PLATFORM_NAMES[p]}</label>' for p in campaigns.PLATFORMS)
    sources = v.get("sources", "")
    if isinstance(sources, list):
        sources = "\n".join(sources)
    captions = v.get("approved_captions", "")
    one_caption = " checked" if v.get("one_caption") == "on" else ""
    if isinstance(captions, list):
        one_caption = " checked" if any("\n" in c for c in captions) else ""
        captions = "\n".join(captions)
    music_checked = " checked" if v.get("allow_music", True) not in (False, "off") else ""
    paid_checked = " checked" if v.get("paid_label", True) not in (False, "off") else ""
    active_checked = " checked" if v.get("active", True) not in (False, "off") else ""
    title = "Edit campaign" if editing else "Add a campaign"
    return f"""<details id="campaign-form"{" open" if open_form else ""} style="margin-top:12px"><summary>{title}</summary>
<form method="post" action="/campaigns/save">
<input type="hidden" name="id" value="{val("id")}">
<label>Name <small>e.g. "Deep Talk Podcast"</small></label><input type="text" name="name" required value="{val("name")}">
<label>Campaign page link <small>the Whop (or other) page with the terms</small></label>
<input type="url" name="program_url" required placeholder="https://whop.com/..." value="{val("program_url")}">
<label>Pay per 1,000 views, in dollars</label><input type="text" name="rate" inputmode="decimal" required placeholder="1.50" value="{val("rate_per_1k_views")}">
<label>Creator's videos <small>channel, playlist, Google Drive or Dropbox links; one per line. Leave empty if the campaign gives you files to download: you upload those under Add your own video</small></label>
<textarea name="sources" placeholder="https://www.youtube.com/@creator/videos">{e(sources)}</textarea>
<label>Approved captions <small>only if the campaign supplies them: one per line. The engine uses one exactly as written and adds nothing else to it (no hashtags, links or credit lines)</small></label>
<textarea name="approved_captions" placeholder="first look at the new drone @brand #ad">{e(captions)}</textarea>
<label><input type="checkbox" name="one_caption"{one_caption}> The box above is one caption with several lines</label>
<label><input type="checkbox" name="allow_narration"{" checked" if v.get("allow_narration") in (True, "on") else ""}> A voice over the video is allowed (check its rules first)</label>
<label><input type="checkbox" name="own_words"{" checked" if not v or v.get("own_words") in (True, "on") else ""}> Start with a big hook on the screen <small>the first 3 seconds; it helps people stop and watch. Untick it if the campaign says no added words</small></label>
<label>Disclosure on its own line <small>only if the campaign says the #Ad must sit alone on the line right after the caption, as the first hashtag; type it here, e.g. #Ad. The engine then writes: caption, that line, then at most 2 related hashtags, with no credit or other lines</small></label>
<input type="text" name="disclosure_line" placeholder="#Ad" value="{val("disclosure_line")}">
<label>Required in every caption <small>tags or @mentions the campaign asks for</small></label>
<input type="text" name="caption_required" placeholder="@creator #creatorclips" value="{val("caption_required")}">
<label>Hashtags to add <small>only if the rules allow extra ones: they go under the caption you copy when you post. At most 5 in all, #ad included</small></label>
<input type="text" name="hashtags" placeholder="#GameName #Studio" value="{e(" ".join(v["hashtags"]) if isinstance(v.get("hashtags"), list) else val("hashtags"))}">
<label>Creator's rules <small>anything clips must or mustn't do</small></label>
<textarea name="rules" placeholder="No sponsor segments. Keep it family friendly.">{val("rules")}</textarea>
<label>What the content is about <small>used to research what's trending</small></label>
<input type="text" name="niche" placeholder="business and money podcast" value="{val("niche")}">
<label>Platforms it pays for</label><div class="checks">{checks}</div>
<label>Options</label><div class="checks">
<label><input type="checkbox" name="allow_music"{music_checked}> Background music allowed</label>
<label>Skip at the start <small>seconds cut from the start of every video: rating cards, studio intros. 0 for none</small></label>
<input type="text" name="trim_start" inputmode="decimal" placeholder="0" value="{val("trim_start") if v.get("trim_start") else ""}">
<label>Skip at the end <small>seconds cut from the end of every video: logos, end cards. 0 for none</small></label>
<input type="text" name="trim_end" inputmode="decimal" placeholder="0" value="{val("trim_end") if v.get("trim_end") else ""}">
<label>Submit within <small>minutes after posting the campaign accepts a link (e.g. 30); 0 for no limit. The dashboard then shows a deadline for each link</small></label>
<input type="text" name="submit_within_minutes" inputmode="numeric" placeholder="0" value="{val("submit_within_minutes") if v.get("submit_within_minutes") else ""}">
<label>Keep posts up for <small>days the campaign requires a post to stay live (e.g. 30); 0 if not stated</small></label>
<input type="text" name="keep_live_days" inputmode="numeric" placeholder="0" value="{val("keep_live_days") if v.get("keep_live_days") else ""}">
<label><input type="checkbox" name="paid_label"{paid_checked}> Use the apps' own paid-promotion switch <small>(untick if the campaign bans "paid promotion or ads of any kind"; the caption's #Ad is then the disclosure)</small></label>
<label><input type="checkbox" name="active"{active_checked}> Live</label></div>
<label>End date <small>optional</small></label><input type="date" name="ends_on" value="{val("ends_on")}">
<div class="row" style="margin-top:14px"><button class="primary">Save campaign</button>
{'<a href="/#campaigns">Cancel</a>' if editing else ""}</div>
</form></details>"""


def _platform_checks(platforms: list[str], checked: list[str] | None = None) -> str:
    """A tick box per account, all ticked unless `checked` says otherwise."""
    checked = platforms if checked is None else checked
    return "".join(f'<label><input type="checkbox" name="platforms" value="{p}"{" checked" if p in checked else ""}> '
                   f'{html.escape(PLATFORM_NAMES.get(p, p))}</label>' for p in platforms)


def deadline_label(post: dict, campaign, now: datetime | None = None) -> tuple[str, bool]:
    """("Submit by 2:45pm ET, 12 min left", still open) for a campaign with a submit window, else ("", True)."""
    limit = getattr(campaign, "submit_within_minutes", 0)
    got = pipeline.submit_deadline(post.get("posted_at"), limit, now)
    if not got:
        return "", True
    deadline, left = got
    at = deadline.astimezone(ZoneInfo(pipeline.LOCAL_ZONE)).strftime("%-I:%M%p").replace("AM", "am").replace("PM", "pm")
    if left > 0:
        return f"Submit by {at} ET, {left} min left", True
    return f"Too late to submit: the {limit}-minute window closed at {at} ET.", False


def _submissions(pending: list[dict], settings: Settings, conn=None) -> str:
    """The posted links still to be submitted to their campaign, each with its deadline and buttons: Submitted
    while the window is open; Post again and Remove once it has closed."""
    e = html.escape
    camps = campaigns.by_id(campaigns.load(settings.data_dir))
    again = {c["id"]: c["platforms"] for c in pipeline.repostable(conn)} if conn is not None else {}
    cards = []
    for p in pending:
        camp = camps.get(p["campaign_id"])
        label, open_ = deadline_label(p, camp)
        when = f'<div class="{"good" if open_ else "bad"}"><b>{e(label)}</b></div>' if label else ""
        copy = (f'<button type="button" class="primary" {BIG} onclick="return copyAndOpen({e(json.dumps(p["url"]))}, '
                f'{e(json.dumps(camp.program_url))})">1. Copy the link and open the campaign</button>' if camp and camp.program_url else
                f'<input type="text" id="link-{p["id"]}" readonly value="{e(p["url"])}"><button type="button" {BIG} '
                f'onclick="copyText(\'link-{p["id"]}\', this)">1. Copy the link</button>')
        cards.append(
            f'<div class="card"><b>{e(p["title"])}</b>'
            f'<div class="muted">{e(camp.name if camp else p["campaign_id"])} &middot; '
            f'{e(PLATFORM_NAMES.get(p["platform"], p["platform"]))}</div>{when}'
            + (copy + f'<form method="post" action="/submitted/one"><input type="hidden" name="id" value="{p["id"]}">'
               f'<input type="hidden" name="back" value="/#links"><button {BIG}>2. I submitted it &#10003;</button></form>'
               if open_ else
               '<div class="row" style="margin-top:6px">'
               + (f'<form class="inline" method="post" action="/repost" onsubmit="return confirm({_again_question(p["platform"])})">'
                  f'<input type="hidden" name="id" value="{p["clip_id"]}"><input type="hidden" name="platform" '
                  f'value="{e(p["platform"])}"><button class="primary">Post again on '
                  f'{e(PLATFORM_NAMES.get(p["platform"], p["platform"]))}</button></form>'
                  if p["platform"] in again.get(p["clip_id"], []) else "")
               + f'<form class="inline" method="post" action="/submitted/one"><input type="hidden" name="id" value="{p["id"]}">'
                 f'<input type="hidden" name="back" value="/#links"><button>Remove</button></form></div>'
                 '<div class="muted" style="font-size:13px">Remove only takes it off this list; the post stays up.</div>')
            + '</div>')
    return "".join(cards) + OPEN_JS + COPY_JS


def campaign_checklist(campaign) -> list[str]:
    """The campaign's posting rules as a short checklist for posting by hand."""
    if campaign is None:
        return []
    items = []
    if campaign.disclosure_line:
        items.append(f"{campaign.disclosure_line} sits alone on the line right after the caption text (the copied "
                     "caption already has it).")
    elif not campaign.approved_captions or all("#ad" in c.lower() for c in campaign.approved_captions):
        items.append("Keep the #ad disclosure in the caption (the copied caption already has it).")
    if campaign.approved_captions:
        items.append("Don't change the caption: the campaign wants it word for word.")
    if not campaign.allow_music:
        items.append("Don't add any other sound or music." if campaign.allow_narration else "Don't add any sound or music.")
    items.append("Don't switch on Paid partnership, Branded content or any ad option, and don't boost the post."
                 if not campaign.paid_label else "Switch on the app's paid-partnership label.")
    items.append("Everyone can view the post, and likes are visible.")
    if campaign.submit_within_minutes:
        items.append(f"Submit the link on the campaign page within {campaign.submit_within_minutes} minutes of posting.")
    if campaign.keep_live_days:
        items.append(f"Don't delete the post for {campaign.keep_live_days} days.")
    return items


def _checklist_html(campaign) -> str:
    items = campaign_checklist(campaign)
    if not items:
        return ""
    return ('<div class="checks" style="flex-direction:column;align-items:flex-start;margin:8px 0">'
            '<b>Before you post</b>'
            + "".join(f'<label><input type="checkbox"> {html.escape(i)}</label>' for i in items) + '</div>')


def _clip_href(c: dict) -> str:
    """A clip that needs you opens on Home, where every clip is decided and posted the same way; others open their page."""
    needs = not c.get("redone") and (c["state"] == "waiting" or any(p["status"] == "ready" for p in c["posts"]))
    return f'/?show={c["id"]}#next' if needs and c["has_video"] else f'/clip/{c["id"]}'


def _clip_needs(c: dict) -> str:
    """One line saying what a clip is waiting for."""
    if c.get("redone"):
        return "<b>A new version is being made.</b> This one stays until it is ready"
    if c["state"] == "waiting":
        return '<b class="bad">Needs your approval</b>'
    if c["state"] == "approved":
        parts = []
        for p in c["posts"]:
            name = PLATFORM_NAMES.get(p["platform"], p["platform"])
            if p["status"] == "ready":
                parts.append(f"<b>Post it on {name}</b>")
            elif p["status"] == "queued":
                when = post_time_label(p["scheduled_at"])
                parts.append(f"{name} posts {'within 5 minutes' if when == 'now' else 'at ' + html.escape(when)}")
        return " &middot; ".join(parts) or "Approved"
    views = [p["views"] for p in c["posts"] if p["status"] == "posted" and p.get("views")]
    if views:
        return f'<span class="good"><b>{sum(views):,} views</b></span>{" &#11088; Your best" if c.get("best") else ""}'
    done = sorted({PLATFORM_NAMES.get(p["platform"], p["platform"]) for p in c["posts"] if p["status"] == "posted"})
    return '<span class="good">Posted</span> on ' + ", ".join(done)


def _hide_form(clip_id: int) -> str:
    return (f'<form class="inline" method="post" action="/clip/hide" onsubmit="return confirm(\'Take this clip off the list? '
            f'Its posts stay up.\')"><input type="hidden" name="id" value="{clip_id}"><input type="hidden" name="back" '
            f'value="/#clips"><button>Remove from list</button></form>')


def _clip_meta(c: dict) -> str:
    return f'{c["seconds"]:.0f}s &middot; {STATE_LABELS[c["state"]]}'


def _clip_row(c: dict) -> str:
    """One clip in a list: its picture, its big words (a campaign's own caption is the same on every clip) and what it waits for."""
    e = html.escape
    return (f'<a class="clip" href="{_clip_href(c)}">'
            + (f'<video muted playsinline preload="metadata" data-src="/media/{e(c["media_token"])}.mp4#t=0.5"></video>'
               if c["has_video"] and c["media_token"] else '<u></u>')
            + f'<span><b>{e(c.get("hook_text") or c["title"])}</b><small>{_clip_needs(c)} &middot; {c["seconds"]:.0f}s</small></span><em>&#8250;</em></a>')


def _home_clips(conn, shown: int | None = None) -> str:
    """Home: your newest clips that can still be posted, so nobody has to look for them. The one in the big box isn't repeated."""
    clips = [c for c in pipeline.clip_library(conn) if c["has_video"] and c["state"] != "posted" and c["id"] != shown]
    if not clips:
        return ""
    more = f'<a class="button" {BIG} href="#clips">See all my clips</a>' if len(clips) > 4 else ""
    return f'<section id="home-clips"><h2>{"More clips" if shown else "Your clips"} ({len(clips)})</h2>{"".join(map(_clip_row, clips[:4]))}{more}</section>'


def _library(conn, settings: Settings) -> str:
    """Your clips: every recent clip, grouped by campaign. Tap one to open its own page."""
    clips = pipeline.clip_library(conn)
    running = (pipeline.status(conn) or {}).get("state") == "running"
    e = html.escape
    if not clips and not running:  # never a blank page: say there are none, and why
        why = (pipeline.status(conn) or {}).get("text", "")
        return (f'<section id="clips"><h2>Your clips</h2><p><b>No clips here right now.</b></p>{f"<p>{e(why)}</p>" if why else ""}'
                f'<p class="muted">New clips show up here and on Home by themselves.</p><a class="button primary" {BIG} href="#own-video">Add a video</a></section>')
    names = {c.id: c.name for c in campaigns.load(settings.data_dir)}
    groups: dict[str, list[dict]] = {}
    for c in clips:
        groups.setdefault(c["campaign_id"] or "", []).append(c)
    def seen(c: dict) -> int:
        return sum(p["views"] or 0 for p in c["posts"] if p["status"] == "posted")
    watched = sorted((c for c in clips if seen(c)), key=seen)
    if len(watched) > 1 and seen(watched[-1]) > seen(watched[-2]):
        watched[-1]["best"] = True
    blocks = []
    for campaign_id, items in groups.items():
        items.sort(key=lambda c: c["state"] == "posted")  # what still needs you comes first
        blocks.append(f'<details open><summary>{e(names.get(campaign_id, campaign_id or "Other clips"))} '
                      f'({len(items)})</summary>{"".join(map(_clip_row, items))}</details>')
    working = ('<p class="muted"><b>Making clips now.</b> New ones appear here in a few minutes; this page refreshes by '
               'itself.</p>' if running else "")
    waiting = sum(c["state"] == "waiting" for c in clips)
    approve_all = ('<form method="post" action="/review/approve-all" style="margin-top:10px" onsubmit="return '
                   f'confirm(\'Approve all {waiting} clips without watching them?\')"><input type="hidden" name="back" '
                   f'value="/#clips"><button>Approve all {waiting}</button></form>' if waiting > 1 else "")
    return f'<section id="clips"><h2>Your clips</h2>{working}{"".join(blocks)}{approve_all}</section>'


def _hashtags(caption_id: str, tags: list[str]) -> str:
    """Right under the Share button: the hashtags to copy, and the whole caption again in case the hashtags replaced it."""
    if not tags:
        return ""
    return (f'<div class="card" style="margin-top:10px"><b>Hashtags</b><textarea id="{caption_id}-tags" readonly rows="2" '
            f'style="margin-top:6px">{html.escape(" ".join(tags))}</textarea><div class="row">'
            f'<button type="button" onclick="copyText(\'{caption_id}-tags\', this)">Copy hashtags</button>'
            f'<button type="button" onclick="copyText(\'{caption_id}\', this)">Copy caption + hashtags</button></div>'
            '<p class="muted">Share already copies both for you. Use these if the paste comes up empty.</p></div>')


def _posting_tools(c: dict, camp) -> str:
    """On a clip's page: the caption and a link box for each app you post to by hand, and the time box for
    each automatic (YouTube) post."""
    e = html.escape
    ready = [p for p in c["posts"] if p["status"] == "ready"]
    queued = [p for p in c["posts"] if p["status"] == "queued"]
    if not ready and not queued:
        return ""
    out = []
    caption, tags = campaigns.to_post(c["description"], camp)
    back = f'<input type="hidden" name="back" value="/clip/{c["id"]}">'
    if ready and c["has_video"]:
        video = f'/media/{e(c["media_token"] or "")}.mp4'
        first = PLATFORM_NAMES.get(ready[0]["platform"], ready[0]["platform"])
        # Share hands the video straight to the app (no file picker); Download is the fallback.
        out.append(f'<button id="share-btn" class="primary" {BIG} disabled data-label="1. Share the video to {e(first)}" '
                   f'onclick="return shareClip(\'caption-{c["id"]}\', \'{video}?download=1\')">Getting the video ready&hellip;</button>'
                   f'<p class="muted">Tap it, then pick the app in the list that opens. You never have to find the file. '
                   f'The caption is copied for you.</p>'
                   f'<div class="row"><a class="button" href="{video}?download=1" download="clip-{c["id"]}.mp4">'
                   f'Download instead</a></div>' + NEXT_JS + f'<script>prepareClip("{video}");</script>')
    if any(p["platform"] == "youtube" for p in ready):
        out.append(f'<label>Title <small>for YouTube</small></label><div class="row"><input type="text" id="title-{c["id"]}" '
                   f'readonly value="{e(c["title"])}" style="flex:1 1 200px"><button type="button" '
                   f'onclick="copyText(\'title-{c["id"]}\', this)">Copy</button></div>')
    if ready:
        out.append(f'<label>Caption</label><textarea id="caption-{c["id"]}" readonly>{e(caption)}</textarea>'
                   + (_hashtags(f'caption-{c["id"]}', tags) or f'<div class="row"><button type="button" '
                      f'onclick="copyText(\'caption-{c["id"]}\', this)">Copy caption</button></div>'))
    for p in ready:
        name = PLATFORM_NAMES.get(p["platform"], p["platform"])
        out.append(
            f'<div class="card"><b>Post it on {e(name)}</b>{_link_step(p, "/clip/" + str(c["id"]))}'
            f'<details style="margin-top:8px"><summary>How to post on {e(name)}</summary>'
            f'<p class="muted">{e(app_tip(p["platform"], camp))}</p></details></div>')
    for p in queued:
        name = PLATFORM_NAMES.get(p["platform"], p["platform"])
        out.append(
            f'<div class="card"><b>{e(name)} posts it by itself</b>'
            f'<form method="post" action="/post/schedule" style="margin-top:6px"><input type="hidden" name="id" value="{p["id"]}">'
            f'{back}<label>Posts at <small>(Eastern time)</small></label><div class="row">{_time_box("at", p["scheduled_at"])}'
            f'<button class="primary">Set time</button></div></form>'
            f'<form method="post" action="/post/now" style="margin-top:6px"><input type="hidden" name="id" value="{p["id"]}">'
            f'{back}<button>Post now</button></form></div>')
    return '<section><h2>Post it</h2>' + "".join(out) + '</section>'


def et_text(utc_text: str | None) -> str:
    """A UTC timestamp from the database as Eastern time, e.g. "Nov 18, 9:15am ET"."""
    if not utc_text:
        return ""
    when = datetime.fromisoformat(utc_text).replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/New_York"))
    return when.strftime("%b %-d, %-I:%M%p").replace("AM", "am").replace("PM", "pm") + " ET"


def status_page(conn, settings: Settings) -> str:
    """Every clip in order, newest first: when it was made, and for each app its status, when it was posted and its
    views. Reads the same data the rest of the dashboard uses; nothing here changes anything."""
    e = html.escape
    names = {c.id: c.name for c in campaigns.load(settings.data_dir)}
    rows = conn.execute(
        "SELECT c.id, c.title, c.campaign_id, c.created_at FROM clips c ORDER BY c.id DESC LIMIT 200").fetchall()
    try:
        watched = json.loads(db.get(conn, "retention", "{}"))
    except ValueError:
        watched = {}
    out = []
    for c in rows:
        posts = conn.execute(
            "SELECT platform, status, scheduled_at, posted_at, views, url, external_id FROM posts WHERE clip_id = ? ORDER BY platform",
            (c["id"],)).fetchall()
        lines = []
        for p in posts:
            name = PLATFORM_NAMES.get(p["platform"], p["platform"])
            label = {"review": "waiting for your approval", "ready": "ready to post by hand",
                     "queued": "scheduled", "posted": "posted", "rejected": "removed", "expired": "expired",
                     "skipped": "skipped", "failed": "failed"}.get(p["status"], p["status"])
            when = ""
            if p["status"] == "posted" and p["posted_at"]:
                when = f' on {e(et_text(p["posted_at"]))}'
            elif p["status"] == "queued" and p["scheduled_at"]:
                when = f' for {e(et_text(p["scheduled_at"]))}'  # the same date format as the rest of the page
            views = f' &middot; {p["views"]:,} views' if p["status"] == "posted" and p["views"] is not None else ""
            link = f' &middot; {_link(p["url"], "open")}' if p["url"] else ""
            pct = watched.get(p["external_id"]) if p["status"] == "posted" and p["external_id"] else None
            kept = f' &middot; people watched {pct:g}% of it' if pct else ""
            lines.append(f'<li><b>{e(name)}</b>: {e(label)}{when}{views}{kept}{link}</li>')
        out.append(
            f'<div class="card"><b>{e(c["title"])}</b>'
            f'<div class="muted">{e(names.get(c["campaign_id"], c["campaign_id"] or ""))} &middot; made '
            f'{e(et_text(c["created_at"]))}</div>'
            f'<ul style="margin:6px 0 0 18px;padding:0">{"".join(lines) or "<li>no posts yet</li>"}</ul>'
            f'<div class="row" style="margin-top:6px"><a class="button" href="/clip/{c["id"]}">Open</a></div></div>')
    body = "".join(out) or '<p class="muted">No clips yet.</p>'
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width, initial-scale=1"><link rel="icon" type="image/png" sizes="192x192" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png"><title>Clip status</title><style>{_CSS}</style></head><body><main>'
            f'<p><a href="/">&larr; Back to the dashboard</a></p><h1>Clip status</h1>'
            f'<p class="muted">Every clip, newest first. Times are Eastern. Open a clip to act on it.</p>{body}'
            f'</main></body></html>')


NARRATE_JS = """<script>
(function () {
  var form = document.getElementById('narrate'); if (!form) return;
  var box = form.notes, note = form.querySelector('.fit'), most = +form.dataset.most, rec = null, video = document.querySelector('video');
  window.countWords = function () {
    var n = (box.value.match(/\\S+/g) || []).length;
    note.textContent = n + ' of about ' + most + ' words'; note.className = 'fit ' + (n > most * 1.15 ? 'bad' : 'muted');
  };
  box.addEventListener('input', window.countWords); setInterval(window.countWords, 1000); window.countWords();
  window.pickVoice = function (btn) {
    form.voice.value = btn.dataset.voice;
    form.querySelectorAll('[data-voice]').forEach(function (b) { b.setAttribute('aria-pressed', b === btn); });
    form.querySelector('.mine').hidden = btn.dataset.voice !== 'me'; form.querySelector('.script').hidden = btn.dataset.voice === 'me';
  };
  window.record = function (btn) {
    var say = form.querySelector('.recnote');
    if (rec) { rec.stop(); return; }
    if (!navigator.mediaDevices || !window.MediaRecorder) { say.textContent = 'This browser can\\u2019t record. Open this page in Chrome.'; return; }
    navigator.mediaDevices.getUserMedia({audio: {echoCancellation: true, noiseSuppression: true}}).then(function (mic) {
      var parts = [], timer; rec = new MediaRecorder(mic);
      rec.ondataavailable = function (ev) { if (ev.data.size) parts.push(ev.data); };
      rec.onstop = function () {
        clearTimeout(timer); mic.getTracks().forEach(function (t) { t.stop(); }); window.listening = null;
        video.pause(); video.muted = false; btn.textContent = 'Record again'; btn.classList.remove('on');
        var sound = new Blob(parts, {type: rec.mimeType}), play = form.querySelector('audio'); rec = null;
        play.src = URL.createObjectURL(sound); play.hidden = false; say.textContent = 'Saving...';
        fetch('/clip/voice?id=' + document.getElementById('id_').value, {method: 'POST', body: sound}).then(function (r) { return r.json().then(function (got) {
          if (!r.ok) throw new Error(got.message); say.textContent = 'Saved. Listen to it, then tap Add it to the clip.'; form.dataset.recorded = '1'; }); })
          .catch(function (err) { say.textContent = err instanceof TypeError ? 'No connection. Record it again.' : err.message; });
      };
      video.muted = true; video.currentTime = 0; video.play(); rec.start(); window.listening = rec;
      btn.classList.add('on'); btn.textContent = '\\u25cf Recording... tap when done'; say.textContent = 'Talk while the clip plays.';
      timer = setTimeout(function () { if (rec) rec.stop(); }, +form.dataset.seconds * 1000);
    }).catch(function () { say.textContent = 'The microphone is off for this page. Tap the icon left of the web address, then Permissions, and turn on Microphone.'; });
  };
})();
</script>"""


def _working(section: str, title: str, words: str) -> str:
    return (f'<section id="{section}">{title}<p role="status">{words}&hellip; This takes about a minute. The page updates by itself.</p>'
            f'<script>setTimeout(function () {{ location.replace(location.pathname + "#{section}"); location.reload(); }}, 5000);</script></section>')


def _caption(c: dict, camp, problem: str, shown: bool = False) -> str:
    """The words posted with the clip, to change until it is posted. shown: Post it already has them on the page."""
    e, title = html.escape, '<h2 style="font-size:20px;color:var(--text)">Caption</h2>'
    if c["state"] not in ("waiting", "approved") or any(p["status"] == "posted" for p in c["posts"]):
        return f'<section><h2>Caption</h2><div style="white-space:pre-wrap">{e(c["description"])}</div></section>'
    head = f'<form method="post" action="/clip/caption"><input type="hidden" name="id" value="{c["id"]}">'
    alert = f'<p class="bad" role="alert">{e(problem)}</p>' if problem else ""
    fixed = camp.approved_captions if camp else []
    if fixed:
        body = "" if shown else f'<div style="white-space:pre-wrap">{e(c["description"])}</div>'
        others = [x for x in fixed if x != c["description"]]
        if shown and not others and not problem:
            return ""
        if others:
            body += (f'<details style="margin-top:10px"><summary>Use another approved caption</summary>{head}<div class="hooks">'
                     + "".join(f'<button name="text" value="{e(x)}">{e(x)}</button>' for x in others) + '</div></form></details>')
        return f'<section id="caption">{title}{alert}{body}<p class="muted">This campaign only allows its own captions.</p></section>'
    note = '<p class="muted">The tags and the ad label this campaign needs are added for you if you leave them out.</p>' if camp and not camp.personal else ""
    if shown:
        title = f'<details{" open" if problem else ""}><summary>&#9998; Change the caption</summary>'
    return (f'<section id="caption">{title}{alert}{head}<textarea name="text" rows="6" maxlength="{pipeline.CAPTION_MAX}" required>{e(c["description"])}</textarea>'
            f'{note}<button style="margin-top:8px">Save caption</button></form>{"</details>" if shown else ""}</section>')


def _hook(conn, c: dict, camp, problem: str) -> str:
    """The big words in the first 3 seconds: tap another one, type your own, or have new ones written."""
    if not c["has_video"] or c["state"] not in ("waiting", "approved") or any(p["status"] == "posted" for p in c["posts"]):
        return ""
    e = html.escape
    title = '<h2 style="font-size:20px;color:var(--text)">Hook: the big words at the start</h2>'
    if not campaigns.hooks_allowed(camp):
        return (f'<section id="hook">{title}<p>It is turned off for this campaign. If its rules allow your own words on the video, open the campaign and '
                f'tick <b>Start with a big hook on the screen</b>. New clips will have it.</p>'
                f'<a class="button" href="/?edit={e(quote(camp.id))}#campaign-form">Open the campaign</a></section>')
    got = hooks.info(conn, c["id"])
    if got["state"] in ("setting", "writing"):
        return _working("hook", title, "Putting it on the clip" if got["state"] == "setting" else "Writing new ones")
    if not hooks.can_change(conn, c["id"]):
        return ""  # made before hooks could be changed
    problem = problem or (got["message"] if got["state"] == "failed" else "")
    now, hid = c["hook_text"] or "", f'<input type="hidden" name="id" value="{c["id"]}">'
    choices = "".join(f'<button name="text" value="{e(o)}" aria-pressed="{"true" if o == now else "false"}">{"&#10003; " if o == now else ""}{e(o)}</button>'
                      for o in dict.fromkeys(filter(None, [now, *got["options"]])))
    return (f'<section id="hook">{title}<p class="muted">They show for 3 seconds. Tap the one you like best.</p>'
            + (f'<p class="bad" role="alert">{e(problem)}</p>' if problem else "")
            + f'<form method="post" action="/clip/hook" class="hooks">{hid}<input type="hidden" name="do" value="hook">{choices}</form>'
            f'<form method="post" action="/clip/hook" style="margin-top:12px">{hid}<input type="hidden" name="do" value="hook"><label>Or type your own</label>'
            f'<input type="text" name="text" maxlength="{hooks.MAX_HOOK}" required placeholder="3 to 5 words"><button style="margin-top:8px">Use mine</button></form>'
            f'<details class="nope"><summary>&#128078; None of these</summary><form method="post" action="/clip/hook">{hid}<input type="hidden" name="do" value="hooks">'
            f'<p style="margin:10px 0 0"><b>What is wrong with them?</b> <span class="muted">Tap any, or none.</span></p>{_chips((w, w) for w in hooks.WHY.values())}'
            f'<textarea name="text" rows="2" maxlength="300" placeholder="Or say what you want"></textarea>'
            f'<button class="primary" {BIG}>&#10024; Write 3 new ones</button></form></details></section>')


def _narration(conn, c: dict, camp, problem: str) -> str:
    """On a clip that hasn't gone out yet: have a voice say something over it."""
    if not c["has_video"] or c["state"] not in ("waiting", "approved") or any(p["status"] == "posted" for p in c["posts"]):
        return ""
    e = html.escape
    title = '<h2 style="font-size:20px;color:var(--text)">Narration</h2>'
    got = narrate.info(conn, c["id"])
    if c["campaign_id"] and not (camp and narrate.allowed(camp)):
        return ('<details class="fold" id="narration"><summary>&#127908; Add narration</summary><p>Narration is off for this campaign, because '
                'some campaigns don\'t allow added sound. Read its rules first. If a voice is allowed, open the campaign, tick '
                '<b>A voice over the video is allowed</b> and save.</p>'
                + (f'<a class="button" href="/?edit={e(quote(camp.id))}#campaign-form">Open the campaign</a>' if camp else "") + '</details>')
    if got["state"] in ("writing", "making"):
        return _working("narration", title, "Writing the words" if got["state"] == "writing" else "Adding the voice")
    path = conn.execute("SELECT file_path FROM clips WHERE id = ?", (c["id"],)).fetchone()["file_path"]
    try:
        seconds = narrate.media.duration(Path(path))
    except Exception:
        return ""
    problem = problem or (got["message"] if got["state"] == "failed" else "")
    done = got["state"] == "done"
    voice = got["voice"] or next(iter(VOICES))
    mine = voice == narrate.ME
    voices = "".join(f'<button type="button" data-voice="{k}" aria-pressed="{"true" if k == voice else "false"}" onclick="pickVoice(this)">{e(name)}</button>'
                     for k, name in [*VOICES.items(), (narrate.ME, "&#127908; My own voice")]).replace("&amp;#", "&#")
    label = ('<p class="muted">When you post it, turn on the app\'s <b>AI-generated</b> label, because a computer made this voice.</p>'
             if narrate.computer_voice(got) else "")
    form = (
        f'<form id="narrate" method="post" action="/clip/narrate" data-most="{narrate.word_limit(seconds)}" data-seconds="{seconds:.1f}">'
        f'<input type="hidden" name="id" id="id_" value="{c["id"]}"><input type="hidden" name="voice" value="{voice}">'
        f'<label>Who talks?</label><div class="pills">{voices}</div>'
        f'<div class="script"{" hidden" if mine else ""}><label>What should it say?</label>'
        f'<textarea name="notes" rows="4" maxlength="{narrate.MAX_SCRIPT}" placeholder="Type the words, or tap Write it for me.">{e(got["script"])}</textarea>'
        f'<div class="fit muted"></div>{TALK}<button name="do" value="write" style="margin-top:8px">&#10024; Write it for me</button>'
        '<p class="muted">You can type what it is about first. Check that every word is true before you add it.</p></div>'
        f'<div class="mine"{"" if mine else " hidden"}><button type="button" onclick="record(this)" style="margin-top:10px">&#127908; Tap and record</button>'
        '<p class="recnote muted" role="status">The clip plays without sound while you talk.</p><audio controls hidden style="width:100%"></audio></div>'
        f'<label style="margin-top:10px"><input type="checkbox" name="words"{" checked" if got["words"] else ""}> Show the words on the clip</label>'
        f'<button class="primary" name="do" value="make" {BIG}>{"Change it" if done else "Add it to the clip"}</button></form>')
    alert = f'<p class="bad" role="alert">{e(problem)}</p>' if problem else ""
    hid = f'<input type="hidden" name="id" value="{c["id"]}">'

    def no(summary: str, ask: str, button: str, skip: tuple = ()) -> str:
        return (f'<details class="nope"><summary>&#128078; {summary}</summary><form method="post" action="/clip/narrate">{hid}'
                f'<p style="margin:10px 0 0"><b>{ask}</b> <span class="muted">Tap any, or none.</span></p>{_chips((k, w) for k, w in narrate.WHY.items() if k not in skip)}'
                f'<textarea name="notes" rows="2" maxlength="300" placeholder="Or say what to change"></textarea>'
                f'<button class="primary" name="do" value="reject" {BIG}>{button}</button></form></details>')
    if got["state"] == "written" and got["fresh"] and got["script"]:
        return (f'<section id="narration">{title}<p><b>Here is what I would say. Do you like it?</b></p><div class="said">{e(got["script"])}</div>{alert}'
                f'<form method="post" action="/clip/narrate">{hid}<input type="hidden" name="voice" value="{next(iter(VOICES)) if mine else voice}">'
                f'<input type="hidden" name="words" value="on"><input type="hidden" name="notes" value="{e(got["script"])}">'
                f'<button class="primary" name="do" value="make" {BIG}>&#128077; Yes, add this voice</button></form>'
                + no("No, write another", "Why not?", "&#10024; Write a new one", ("voice",)) +
                f'<details style="margin-top:12px"{" open" if problem else ""}><summary>&#9998; Change the words or pick another voice</summary>{form}</details></section>' + NARRATE_JS)
    if done:
        off = (f'<form method="post" action="/clip/narrate" style="margin-top:8px"><input type="hidden" name="id" value="{c["id"]}">'
               '<button name="do" value="off">Take it off</button></form>')
        decide = "" if got["ok"] else (
            f'<p><b>Do you like how it sounds?</b></p><form method="post" action="/clip/narrate">{hid}<button class="primary" name="do" value="keep" {BIG}>&#128077; Keep it</button></form>'
            + (no("No, make a new one", "Why not?", "&#128260; Make a new one") if not mine else ""))
        return (f'<section id="narration">{title}<p class="good">The voice is on. Play the clip above to hear it.</p>{label}{alert}{decide}'
                f'<details style="margin-top:12px"{" open" if problem else ""}><summary>&#9998; Change it myself</summary>{form}</details>{off}</section>' + NARRATE_JS)
    return (f'<details class="fold" id="narration"{" open" if problem or got["state"] else ""}><summary>&#127908; Add narration</summary>'
            f'{alert}{"" if problem or not got["message"] else "<p><b>" + e(got["message"]) + "</b></p>"}{form}</details>' + NARRATE_JS)


QUICK_JS = """<script>
(function () {
  var see = new IntersectionObserver(function (all) { all.forEach(function (one) {
    var v = one.target;
    if (one.isIntersecting && !v.src) { v.src = v.dataset.src; } else if (!one.isIntersecting && !v.paused) { v.pause(); } }); }, {rootMargin: '400px'});
  document.querySelectorAll('video[data-src]').forEach(function (v) { see.observe(v); });
  function left() {
    var n = document.querySelectorAll('.one').length;
    document.getElementById('left').textContent = n ? n + (n === 1 ? ' clip' : ' clips') + ' left to check' : 'All done!';
    document.getElementById('done').hidden = n > 0;
  }
  document.addEventListener('submit', function (ev) {
    var form = ev.target, card = form.closest('.one'), btn = ev.submitter; if (!card) return;
    ev.preventDefault();
    var to = btn && btn.getAttribute('formaction') || form.getAttribute('action'), say = card.querySelector('.say');
    card.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
    fetch(to, {method: 'POST', body: new URLSearchParams(new FormData(form))}).then(function (r) {
      if (!r.ok) throw 0;
      var told = new URL(r.url).searchParams.get('notice') || '';
      if (to === '/clip/redo' && told.indexOf('Got it') !== 0) { throw told || 'That did not work. Try again.'; }
      var note = document.createElement('p'); note.className = 'good';
      note.textContent = to === '/review/approve' ? '\\u2713 Kept. It is on Home, ready to post.' : to === '/clip/redo' ? 'A new one is being made.' : 'Deleted.';
      card.replaceWith(note); left();
    }).catch(function (err) {
      say.textContent = typeof err === 'string' ? err : 'No connection. Try again.';
      card.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
    });
  });
  left();
})();
</script>"""


def _quick_page(conn, settings: Settings) -> str:
    """Every clip waiting for a decision, one under the other, so many can be kept or turned down quickly."""
    e, names = html.escape, {c.id: c.name for c in campaigns.load(settings.data_dir)}
    cards = "".join(
        f'<section class="one"><video class="fit" controls playsinline preload="metadata" data-src="/media/{e(c["media_token"] or "")}.mp4#t=0.1"></video>'
        f'<p style="margin:8px 0"><b>{e(c["title"])}</b><br><span class="muted">{e(names.get(c["campaign_id"], ""))} &middot; {c["seconds"]:.0f} seconds</span>{_why(c)}</p>'
        f'{_heads_up(c)}<p class="bad say" role="alert"></p>'
        f'<form method="post" action="/review/approve"><input type="hidden" name="id" value="{c["id"]}"><input type="hidden" name="back" value="/quick">'
        f'<button class="primary" {BIG}>&#128077; Keep it</button></form>{_reject_form(c["id"], "/quick")}'
        f'<p style="margin:10px 0 0"><a href="/clip/{c["id"]}" target="_blank" rel="noopener">Change the hook, voice or caption</a></p></section>'
        for c in pipeline.awaiting_review(conn))
    return CLIP_PAGE.replace("{title}", "Check your clips").replace("{body}", (
        '<p><a href="/">&larr; Home</a></p><h1>Check your clips</h1><p id="left" role="status" style="font-weight:700"></p>' + cards
        + '<p id="done" hidden><a class="button primary" href="/">Go to Home to post them</a></p>' + QUICK_JS + VOICE_JS))


def _clip_page(conn, settings: Settings, clip_id: int, problem: str = "", where_: str = "") -> str | None:
    """The page of one clip: the video, its caption, where it goes, and what you can do with it."""
    c = pipeline.clip_detail(conn, clip_id)
    if c is None:
        return None
    e = html.escape
    camp = next((x for x in campaigns.load(settings.data_dir) if x.id == c["campaign_id"]), None)
    name = camp.name if camp else (c["campaign_id"] or "")
    auto = pipeline.auto_platforms(conn)
    token = e(c["media_token"] or "")
    video = (f'<video class="fit" controls playsinline preload="metadata" '
             f'src="/media/{token}.mp4"></video>' if c["has_video"] else
             '<p class="muted">This clip\'s video has been removed.</p>')
    where = []
    for p in c["posts"]:
        if p["status"] in ("ready", "review"):
            continue  # the "Post it on ..." card, or the "Post to" boxes, already say so
        label = POST_STATUS_LABELS.get(p["status"], p["status"])
        when = f' &middot; {e(post_time_label(p["scheduled_at"]))}' if p["status"] == "queued" else ""
        link = f' &middot; {_link(p["url"], "open the post")}' if p["status"] == "posted" and p["url"] else ""
        views = f' &middot; {p["views"]:,} views' if p["status"] == "posted" and p.get("views") is not None else ""
        where.append(f'<li><b>{e(PLATFORM_NAMES.get(p["platform"], p["platform"]))}</b>: {e(label)}{when}{views}{link}</li>')
    actions = []
    if c["has_video"]:
        actions.append(f'<button type="button" onclick="return saveClip(\'/media/{token}.mp4\', \'clip-{c["id"]}.mp4\')">'
                       f'&#128228; Share or save to Google Photos</button>' + SAVE_JS
                       + f'<script>prepareSave("/media/{token}.mp4", "clip-{c["id"]}.mp4");</script>')
        if not any(p["status"] == "ready" for p in c["posts"]):  # Post it already has "Download instead"
            actions.append(f'<a class="button" href="/media/{token}.mp4?download=1" download="clip-{c["id"]}.mp4">Download</a>')
        actions.append(_share_link_button(token) + OPTIONS_JS)
    actions.append(_campaign_button(camp))
    review = [p for p in c["posts"] if p["status"] == "review"]
    decide = ""
    if review:
        platforms = [p["platform"] for p in review]
        first = min(p["scheduled_at"] for p in review)
        times = "".join(f'<label>{e(PLATFORM_NAMES.get(p, p))} posts at <small>(Eastern time)</small></label>'
                        + _time_box("at", first) for p in platforms if p in auto)
        decide = (
            f'<section><h2 style="font-size:20px;color:var(--text)">Do you want to post this clip?</h2>{_why(c)}{_heads_up(c)}<form method="post" action="/review/approve"><input type="hidden" name="id" value="{c["id"]}">'
            f'<input type="hidden" name="choose" value="1"><input type="hidden" name="back" value="/clip/{c["id"]}">'
            f'<div class="checks"><b>Post to:</b> {_platform_checks(platforms)}</div>{times}'
            f'<div class="row" style="margin-top:8px"><button class="primary" {BIG}>&#128077; Yes, post it</button></div></form>'
            f'{_reject_form(c["id"], back="/#clips")}</section>')
    if c["state"] == "approved":
        actions.append(_delete_form(c["id"], back="/#clips"))
    posting = _posting_tools(c, camp)
    if c["state"] == "posted":
        actions.append(_hide_form(c["id"]))
    if c["state"] == "posted" and c["has_video"]:
        again = next((x for x in pipeline.repostable(conn) if x["id"] == c["id"]), None)
        for p in (again or {}).get("platforms", []):
            actions.append(f'<form class="inline" method="post" action="/repost" onsubmit="return confirm({_again_question(p)})">'
                           f'<input type="hidden" name="id" '
                           f'value="{c["id"]}"><input type="hidden" name="platform" value="{p}"><input type="hidden" '
                           f'name="back" value="/clip/{c["id"]}"><button>Post again on '
                           f'{e(PLATFORM_NAMES.get(p, p))}</button></form>')
        actions.append(f'<form class="inline" method="post" action="/clip/delete-video" onsubmit="return confirm(\'Delete '
                       f'this video for good? You will not be able to post it again.\')"><input type="hidden" name="id" '
                       f'value="{c["id"]}"><input type="hidden" name="back" value="/#clips"><button>Delete video</button></form>')
    return (CLIP_PAGE.replace("{title}", e(c["title"])).replace("{body}", (
        f'<p><a href="/#clips">&larr; Back to Your clips</a></p><h1>{e(c["title"])}</h1>'
        f'<div class="muted">{e(name)} &middot; {_clip_meta(c)}</div>'
        f'<section>{video}</section>{"" if review else _heads_up(c)}{_hook(conn, c, camp, problem if "hook" in where_ else "")}{_narration(conn, c, camp, problem if not where_ else "")}{_caption(c, camp, problem if where_ == "caption" else "", bool(posting))}{decide}'
        + (f'<section><h2>Where it goes</h2><ul>{"".join(where)}</ul></section>' if where else "")
        + (f'<details class="fold"><summary>Rules for this campaign</summary>{_checklist_html(camp)}</details>' if camp and c["state"] == "approved" else "")
        + posting +
        f'<section><h2>What do you want to do with it?</h2><div class="row">{"".join(actions)}</div></section>' + COPY_JS + VOICE_JS)))


def local_input(scheduled_at: str | None, now: datetime | None = None) -> str:
    """A UTC timestamp from the database as the Eastern-time value a date-time box wants ("2026-11-17T15:30")."""
    now = now or datetime.now(timezone.utc)
    when = datetime.fromisoformat(scheduled_at).replace(tzinfo=timezone.utc) if scheduled_at else now
    return max(when, now).astimezone(ZoneInfo(pipeline.LOCAL_ZONE)).strftime("%Y-%m-%dT%H:%M")


def _time_box(name: str, scheduled_at: str | None) -> str:
    return (f'<input type="datetime-local" name="{name}" value="{local_input(scheduled_at)}" required '
            f'style="font:inherit;padding:9px">')


def _delete_form(clip_id: int, back: str = "") -> str:
    keep = f'<input type="hidden" name="back" value="{html.escape(back)}">' if back else ""
    return (f'<form class="inline" method="post" action="/clip/delete" onsubmit="return confirm(\'Delete this clip? '
            f'It will not be posted.\')"><input type="hidden" name="id" value="{clip_id}">{keep}<button>Delete</button></form>')


def _again_question(platform: str) -> str:
    """The are-you-sure for Post again, as a quoted JavaScript string for an onsubmit attribute."""
    name = PLATFORM_NAMES.get(platform, platform)
    text = (f"Post this clip again on {name}? It goes up publicly within 5 minutes." if platform == "youtube" else
            f"Post this clip again on {name}? It goes back under Ready to post.")
    return html.escape(json.dumps(text))


COPY_JS = """<script>
function copyText(id, btn) {
  const el = document.getElementById(id);
  const done = () => { const t = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => btn.textContent = t, 1500); };
  if (navigator.clipboard) { navigator.clipboard.writeText(el.value).then(done, () => { el.select(); document.execCommand('copy'); done(); }); }
  else { el.select(); document.execCommand('copy'); done(); }
}
</script>"""

APP_TIPS = {
    "youtube": "YouTube app: + → Short → upload the video, paste the title, then paste the caption as the description.",
    "tiktok": "TikTok app: + → Upload → pick the video. {sound}, then paste the caption. {label}",
    "instagram": "Instagram app: + → Reel → pick the video. {sound}, then paste the caption. {label}",
}
SOUND_OK = "Add a trending sound if you like, keeping it quiet under the speech"
SOUND_NO = "Don't add any sound or music: the campaign wants the original audio only"
LABEL_ON = "If it's a paid campaign, switch on Content disclosure → Paid partnership (TikTok) or add the Paid partnership label (Instagram)."
LABEL_OFF = ("Don't switch on any paid-partnership, branded-content or ad option for this campaign, and don't boost "
             "the post: it bans paid promotion, and the #Ad in the caption is the disclosure. Keep likes visible.")


def app_tip(platform: str, campaign: "campaigns.Campaign | None") -> str:
    """How to post by hand on one app, following the campaign's rules about sound and paid-promotion switches."""
    tip = APP_TIPS.get(platform, "")
    return tip.format(sound=SOUND_OK if campaign is None or campaign.allow_music else SOUND_NO,
                      label=LABEL_ON if campaign is None or campaign.paid_label else LABEL_OFF)


def post_time_label(scheduled_at: str | None, now: datetime | None = None) -> str:
    """'now', or e.g. 'Tue 3:00pm ET' for a UTC timestamp from the database."""
    if not scheduled_at:
        return ""
    when = datetime.fromisoformat(scheduled_at).replace(tzinfo=timezone.utc)
    if when <= (now or datetime.now(timezone.utc)):
        return "now"
    local = when.astimezone(ZoneInfo("America/New_York"))
    return local.strftime("%a %-I:%M%p").replace("AM", "am").replace("PM", "pm") + " ET"


def _youtube_card(conn, settings: Settings) -> str:
    e = html.escape
    connected = bool(youtube.stored_token(conn, settings))
    if not (settings.youtube_client_id and settings.youtube_client_secret):
        body = ('<div class="muted">To connect: in Railway Variables add <code>YOUTUBE_CLIENT_ID</code> and '
                '<code>YOUTUBE_CLIENT_SECRET</code> from Google Cloud, with this redirect address: '
                f'<code>{e(youtube.redirect_uri(settings))}</code></div>')
        status = '<span class="muted">not set up</span>'
    elif not connected:
        status = '<span class="bad">not connected</span>'
        body = '<div class="row" style="margin-top:8px"><a class="button" href="/connect/youtube">Connect YouTube</a></div>'
    else:
        status = '<span class="good">connected</span>'
        lock = db.get(conn, "youtube_private_lock")
        lock_html = (f'<div class="error" style="padding:8px;border:1px solid;border-radius:8px;margin:8px 0">Google '
                     f'kept an automatic upload private (video {e(lock)}), so automatic YouTube posting was switched '
                     f'off. Post YouTube from your phone and request Google\'s audit.</div>' if lock else "")
        result = db.get(conn, "youtube_test_result")
        result_html = f'<div class="muted">Last test: {e(result)}</div>' if result else ""
        body = (f'{lock_html}<div class="muted">YouTube clips are posted by hand from your phone; nothing is '
                f'uploaded automatically. The connection is only used to read views.</div>{result_html}'
                f'<div class="row" style="margin-top:8px">'
                f'<a class="button" href="/connect/youtube">Reconnect</a>'
                f'<form class="inline" method="post" action="/settings/youtube-disconnect" '
                f'onsubmit="return confirm(\'Cancel the YouTube login? Reading views stops until you reconnect.\')">'
                f'<button>Disconnect and cancel login</button></form></div>'
                f'<div class="muted" style="margin-top:6px">Disconnect cancels the saved login at Google; use it if '
                f'you think someone else got hold of it.</div>')
    return f'<div class="card"><b>YouTube connection:</b> {status}{body}</div>'


def setup_steps(conn, settings: Settings) -> list[tuple[str, bool, str]]:
    """(step, done, how to do it) for everything needed before clips go out."""
    decided = conn.execute("SELECT 1 FROM posts WHERE status != 'review' LIMIT 1").fetchone() is not None
    return [
        ("Add your Claude API key", bool(os.environ.get("ANTHROPIC_API_KEY")),
         "Create a key at console.anthropic.com (API Keys) and set a monthly spending limit. In Railway, open "
         "clip-engine, Variables, and add it as ANTHROPIC_API_KEY."),
        ("Add a campaign", bool(campaigns.load(settings.data_dir)),
         'Join a clipping campaign (for example on Whop), then fill in <a href="#campaigns">Add a campaign</a>.'),
        ("Approve your first clip", decided,
         '<form class="inline" method="post" action="/run"><button>Make clips now</button></form> '
         "then open each new clip under Clips and approve the best ones. The first clips take about 15 minutes."),
    ]


def _getting_started(conn, settings: Settings) -> str:
    steps = setup_steps(conn, settings)
    done = sum(1 for _, ok, _ in steps if ok)
    if done == len(steps):
        return ""
    items, shown_next = [], False
    for name, ok, how in steps:
        if ok:
            items.append(f'<li class="good">&#10003; {html.escape(name)}</li>')
        elif not shown_next:
            shown_next = True
            # how is trusted markup written above, never user input
            items.append(f'<li><b>Next: {html.escape(name)}</b><div style="margin:6px 0">{how}</div></li>')
        else:
            items.append(f'<li class="muted">{html.escape(name)}</li>')
    return (f'<section id="start"><h2>Getting started: {done} of {len(steps)} done</h2>'
            f'<ol style="margin:0;padding-left:20px">{"".join(items)}</ol></section>')


def _settings(conn, settings: Settings) -> str:
    auto = pipeline.auto_platforms(conn)
    modes = ", ".join(f"{name}: {'automatic' if key in auto else 'from your phone'}"
                      for key, name in PLATFORM_NAMES.items())
    review_on = pipeline.review_mode(conn)
    bar = pipeline.min_score(conn)
    scores = "".join(f'<option value="{n}"{" selected" if n == bar else ""}>{n or "Make them all"}</option>' for n in sorted({0, 60, 65, 70, 75, 80, bar}))
    ramp_on = db.get(conn, "ramp", "on") == "on"
    limit = pipeline.daily_clip_limit(conn, settings)
    posting = (f'<div class="card"><b>Posting:</b> {html.escape(modes)}<div class="muted">A platform switches to '
               f'automatic when its posting connection is added in Railway.</div></div>' if auto else "")
    return (
        f'<div class="card"><b>Post new clips to:</b><form method="post" action="/settings/post-to">'
        f'<div class="checks" style="margin-top:6px">{_platform_checks(list(PLATFORM_NAMES), pipeline.post_to(conn))}</div>'
        f'<button style="margin-top:8px">Save</button></form>'
        f'<div class="muted">Every new clip is made for each ticked account (if its campaign pays there). You can '
        f'still untick an account on a single clip before approving it.</div></div>'
        + posting +
        f'<div class="card"><b>Review clips before posting:</b> '
        f'{"<span class=good>on</span>" if review_on else "<span class=bad>off</span>"}'
        f'<div class="muted">On: every new clip waits for you to approve it. Off: new clips skip that step and go '
        f'straight to posting.</div>'
        f'<form method="post" action="/settings/review" style="margin-top:8px"><button>'
        f'{"Turn off" if review_on else "Turn on"}</button></form></div>'
        f'<div class="card"><b>Only make clips that score at least:</b><form method="post" action="/settings/score" style="margin-top:8px">'
        f'<select name="score" style="font:inherit;padding:9px">{scores}</select> <button>Save</button></form>'
        f'<div class="muted">Each clip gets a score out of 100 before it is made. A low one is cut again to make it better. If it is still too low, '
        f'it is not made, so you may get fewer clips than you asked for. The score is my best guess, not a promise of views.</div></div>'
        f'<div class="card"><b>Gradual start:</b> {"on" if ramp_on else "off"} &middot; up to {limit} automatic clips today'
        f'<div class="muted">Only for clips the app makes by itself from a creator\'s channel: 4 a day in week 1, '
        f'then {settings.max_clips_per_day}. Videos you add have no daily limit.</div>'
        f'<form method="post" action="/settings/ramp" style="margin-top:8px"><button>'
        f'{"Turn off" if ramp_on else "Turn on"}</button></form></div>'
        f'<details class="card"><summary>YouTube view counts (optional)</summary>{_youtube_card(conn, settings)}</details>')


def render(conn, settings: Settings, notice: str = "", error: str = "", form_values: dict | None = None,
           edit_id: str = "", pick: int = 0, show: int = 0) -> str:
    e = html.escape
    paused = db.get(conn, "paused") == "1"
    earn = pipeline.earnings(conn, settings)
    totals = conn.execute(
        "SELECT COALESCE(SUM(views), 0) AS views, SUM(status = 'posted') AS posted"
        " FROM posts").fetchone()
    pending = pipeline.pending_submissions(conn)
    pending_html = _label_todo(conn) + (_submissions(pending, settings, conn) if pending else "")
    if len(pending) > 1:
        pending_html += '<form method="post" action="/submitted" style="margin-top:10px"><button>Mark all submitted</button></form>'
    board = strategy.leaderboard(conn)
    errors = conn.execute("SELECT platform, error, scheduled_at FROM posts WHERE error IS NOT NULL"
                          " ORDER BY id DESC LIMIT 8").fetchall()
    if edit_id and form_values is None:
        match = next((c for c in campaigns.load(settings.data_dir) if c.id == edit_id), None)
        form_values = asdict(match) if match else None
    banner = ""
    if notice:
        banner = f'<section class="notice">{e(notice)}</section>'
    if error:
        banner = f'<section class="error">{e(error)}</section>'
    task = _next_task(conn, settings, pick, show)
    shown = re.search(r'href="/clip/(\d+)"', task)  # the clip in the big box
    return PAGE.format(
        banner=banner,
        start=_getting_started(conn, settings),
        library=_library(conn, settings),
        settings_html=_settings(conn, settings),
        campaigns=_campaign_rows(settings),
        own_video=_own_video(conn, settings),
        campaign_form=_campaign_form(form_values, editing=bool(form_values and form_values.get("id")),
                                     open_form=bool(form_values) or not campaigns.load(settings.data_dir)),
        engine_note=_engine_note(conn, paused), voice=VOICE_JS,
        campaigns_open=" open" if form_values or not campaigns.load(settings.data_dir) else "",
        todo=_todo(conn, settings),
        nav_clips=_badge(len(pipeline.awaiting_review(conn)) + sum(len(c['posts']) for c in pipeline.ready_to_post(conn)) + len(pending)),
        next=task, home_clips=_home_clips(conn, int(shown[1]) if shown else None),
        state=' <span class="bad">&middot; paused</span>' if paused else "",
        earned=f"{sum(r['estimated_usd'] for r in earn):,.2f}", views=f"{totals['views']:,}",
        posted=totals["posted"] or 0,
        toggle="resume" if paused else "pause", toggle_label="Resume" if paused else "Pause",
        pending=f'<section id="links"><h2>Links to submit</h2>{pending_html}</section>' if pending_html else "",
        trending=_trending(conn),
        # the per-campaign table only when there is more than one campaign to compare
        earnings=_table(["Campaign", "Clips", "Posts", "Views", "Est. $"],
                        [[e(r["campaign"]), str(r["clips"]), str(r["posts"]), f"{r['views']:,}",
                          f"{r['estimated_usd']:,.2f}"] for r in earn], "") if len(earn) > 1 else "",
        strategy=('<details class="fold"><summary>What\'s working</summary><p class="muted">Higher score = more views and earnings.</p>' + _table(
            ["Choice", "Option", "Tried", "Score"],
            [[e(DIMENSIONS.get(r["dimension"], r["dimension"])), e(_arm_label(r["dimension"], r["arm"])),
              str(r["n"]), f"{r['mean']:.2f}"] for r in board], "") + '</details>') if board else "",
        errors=(f'<details class="fold"><summary>Recent problems ({len(errors)})</summary>' + _table(
            ["Platform", "Error", "When"],
            [[e(r["platform"]), e((r["error"] or "")[:160]), e(r["scheduled_at"])] for r in errors], "")
            + '</details>') if errors else "",
    )


MAX_BAD_PASSWORDS = 5
LOCKOUT_SECONDS = 15 * 60


class LoginThrottle:
    """Locks an address out for 15 minutes after 5 different wrong passwords, so the password can't
    be guessed. The same wrong password counts once: after a password change, browsers keep
    resending the old one with every request, and that shouldn't lock the owner out."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._failures: dict[str, dict[str, float]] = {}  # address -> hash of wrong password -> when
        self._lock = threading.Lock()

    def _recent(self, client: str) -> dict[str, float]:
        cutoff = self._clock() - LOCKOUT_SECONDS
        return {h: t for h, t in self._failures.get(client, {}).items() if t > cutoff}

    def blocked(self, client: str) -> bool:
        with self._lock:
            return len(self._recent(client)) >= MAX_BAD_PASSWORDS

    def fail(self, client: str, password: str) -> None:
        digest = hashlib.sha256(password.encode()).hexdigest()
        with self._lock:
            self._failures[client] = {**self._recent(client), digest: self._clock()}

    def reset(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)


def make_handler(settings: Settings, throttle: LoginThrottle | None = None):
    media_dir = settings.data_dir / "clips"
    throttle = throttle or LoginThrottle()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def _client(self) -> str:
            # Railway's proxy appends the real address last; earlier entries can be forged.
            forwarded = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            return forwarded or self.client_address[0]

        def _authorized(self) -> bool:
            self._locked = False
            if not settings.dashboard_password:
                return False
            client = self._client()
            if throttle.blocked(client):
                self._locked = True
                return False
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                return False
            try:
                _, _, password = base64.b64decode(header[6:]).decode().partition(":")
            except Exception:
                return False
            if hmac.compare_digest(password, settings.dashboard_password):
                throttle.reset(client)
                return True
            throttle.fail(client, password)
            return False

        def _deny(self) -> None:
            if self._locked:
                self.send_response(429)
                self.send_header("Retry-After", str(LOCKOUT_SECONDS))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="clip-engine"')
            self.end_headers()

        def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, b"ok", "text/plain")
            if self.path == "/icon.png":  # nothing secret: phones fetch it without the login
                return self._send(200, ICON, "image/png")
            url = urlsplit(self.path)
            if url.path == "/privacy":
                return self._send(200, PRIVACY.encode())
            if url.path in ("/connect/youtube", "/oauth/youtube/callback"):
                return self._youtube_oauth(url)
            match = MEDIA_RE.match(url.path)
            if match:
                path = media_dir / f"{match.group(1)}.mp4"
                if not path.exists():
                    return self._send(404, b"not found", "text/plain")
                return self._send_video(path, download="download=1" in url.query)
            if url.path == "/status":
                if not self._authorized():
                    return self._deny()
                conn = db.connect(settings.db_path)
                try:
                    return self._send(200, status_page(conn, settings).encode())
                finally:
                    conn.close()
            if url.path == "/quick":
                if not self._authorized():
                    return self._deny()
                conn = db.connect(settings.db_path)
                try:
                    return self._send(200, _quick_page(conn, settings).encode())
                finally:
                    conn.close()
            clip = CLIP_RE.match(url.path)
            if clip:
                if not self._authorized():
                    return self._deny()
                conn = db.connect(settings.db_path)
                try:
                    page = _clip_page(conn, settings, int(clip.group(1)), parse_qs(url.query).get("problem", [""])[0][:300],
                                      parse_qs(url.query).get("at", [""])[0])
                finally:
                    conn.close()
                if page is None:
                    return self._send(404, CLIP_PAGE.replace("{title}", "Clip").replace("{body}", (
                        '<p><a href="/#clips">&larr; Back to Your clips</a></p><h1>That clip is not here any more</h1>'
                        '<p class="muted">It was rejected, deleted or has expired.</p>')).encode())
                return self._send(200, page.encode())
            if url.path not in ("/", "/look", "/look/preview.jpg"):
                return self._send(404, b"not found", "text/plain")
            if not self._authorized():
                return self._deny()
            if url.path != "/":
                return self._look(url)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                pick = max(0, int(query.get("n", "1")) - 1)  # "n" counts from 1 in the address
            except ValueError:
                pick = 0
            show = query.get("show", "")
            self._page(notice=query.get("notice", ""), error=query.get("error", ""), edit_id=query.get("edit", ""),
                       pick=pick, show=int(show) if show.isdecimal() and len(show) < 12 else 0)

        def _youtube_disconnect(self, conn) -> None:
            """Cancel the saved login at Google, forget it and stop automatic YouTube posting."""
            token = youtube.stored_token(conn, settings)
            try:
                cancelled = youtube.revoke(token)
            except Exception:
                log.exception("YouTube token revoke failed")
                cancelled = False
            db.put(conn, "youtube_refresh_token", "")
            db.put(conn, "youtube_auto", "off")
            db.put(conn, "youtube_test_result", "")  # a new login gets tested again
            msg = ("YouTube disconnected and the login cancelled at Google." if cancelled else
                   "YouTube disconnected here, but Google didn't confirm the cancel. Also remove Clip Engine at "
                   "myaccount.google.com/permissions.")
            if settings.youtube_refresh_token:
                msg += " Delete the YOUTUBE_REFRESH_TOKEN variable in Railway too."
            return self._redirect("/?" + urlencode({"notice": msg}))

        def _youtube_test(self, conn) -> None:
            """Upload a tiny unlisted video and report whether Google kept it private."""
            token = youtube.stored_token(conn, settings)
            if not token:
                return self._redirect("/?" + urlencode({"error": "Connect YouTube first."}))
            try:
                result = youtube.YouTube(youtube.effective_settings(conn, settings)).test_upload(
                    settings.work_dir / "yt-test")
            except Exception as exc:
                db.put(conn, "youtube_test_result", f"failed: {exc}")
                return self._redirect("/?" + urlencode({"error": f"The test upload failed: {exc}"}))
            if result["locked"]:
                msg = ("Google kept the test video private, so API uploads stay private until Google approves the "
                       "project. Post YouTube from your phone and request the audit.")
                db.put(conn, "youtube_test_result", "uploads are kept private (audit needed)")
                return self._redirect("/?" + urlencode({"error": msg}))
            db.put(conn, "youtube_test_result", f"uploads are not locked (status: {result['applied']})")
            return self._redirect("/?" + urlencode({"notice": f"Test passed: the video was uploaded as "
                                                              f"{result['applied']}, not forced private. You can turn "
                                                              f"automatic YouTube posting on. Delete the test video in "
                                                              f"YouTube Studio."}))

        def _youtube_oauth(self, url) -> None:
            """Sign in with Google from the dashboard, so no computer or script is needed."""
            if not self._authorized():
                return self._deny()
            if not (settings.youtube_client_id and settings.youtube_client_secret and settings.public_base_url):
                return self._redirect("/?" + urlencode({"error": "Add YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET and "
                                                                   "PUBLIC_BASE_URL in Railway first."}))
            conn = db.connect(settings.db_path)
            try:
                if url.path == "/connect/youtube":
                    state = secrets.token_urlsafe(24)
                    db.put(conn, "youtube_oauth_state", state)
                    return self._redirect(youtube.authorize_url(settings, state), code=302)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                expected = db.get(conn, "youtube_oauth_state", "")
                db.put(conn, "youtube_oauth_state", "")  # one use only
                if not expected or not hmac.compare_digest(query.get("state", ""), expected):
                    return self._redirect("/?" + urlencode({"error": "That sign-in link expired. Tap Connect YouTube again."}))
                if "code" not in query:
                    return self._redirect("/?" + urlencode({"error": f"Google didn't connect the account "
                                                                     f"({query.get('error', 'cancelled')})."}))
                try:
                    token = youtube.exchange_code(settings, query["code"])
                except Exception as exc:
                    return self._redirect("/?" + urlencode({"error": f"Google sign-in failed: {exc}"}))
                db.put(conn, "youtube_refresh_token", token)
                return self._redirect("/?" + urlencode({"notice": "YouTube connected. Clips still post from your phone "
                                                                  "until you turn automatic posting on."}))
            finally:
                conn.close()

        def _send_video(self, path, download: bool = False) -> None:
            """Serve a clip, honouring byte ranges (iPhones won't play video without them)."""
            size = path.stat().st_size
            start, end = 0, size - 1
            match = RANGE_RE.match(self.headers.get("Range", ""))
            if match and size:
                if match.group(1):
                    start = int(match.group(1))
                    end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
                elif match.group(2):  # "bytes=-N": the last N bytes
                    start = max(0, size - int(match.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            if download:
                self.send_header("Content-Disposition", 'attachment; filename="clip.mp4"')
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    remaining = end - start + 1
                    while remaining > 0 and (chunk := f.read(min(1024 * 1024, remaining))):
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True  # the viewer stopped or skipped the video: nothing went wrong

        def _page(self, **kwargs) -> None:
            conn = db.connect(settings.db_path)
            try:
                self._send(200, render(conn, settings, **kwargs).encode())
            finally:
                conn.close()

        def _same_origin(self) -> bool:
            """Reject form posts from other websites (the browser sends the saved password with them)."""
            source = self.headers.get("Origin") or self.headers.get("Referer") or ""
            return bool(source) and urlsplit(source).netloc == self.headers.get("Host", "")

        def _form(self) -> dict[str, list[str]]:
            if getattr(self, "_form_cache", None) is None:  # the body can only be read once per request
                length = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
                self._form_cache = parse_qs(self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True)
            return self._form_cache

        def _redirect(self, location: str, code: int = 303) -> None:
            self.send_response(code)
            self.send_header("Location", location)
            self.end_headers()

        def do_POST(self):
            self._form_cache = None
            if not self._authorized():
                return self._deny()
            if not self._same_origin():
                return self._send(403, b"forbidden", "text/plain")
            if self.path.startswith("/campaigns/"):
                return self._campaign_action()
            if self.path.startswith("/look/"):
                return self._look_action()
            if self.path.startswith("/clip/voice?"):
                return self._take_voice()
            if self.path.startswith("/example/"):
                return self._take_example()
            if self.path.startswith("/manual-video/part?"):
                return self._take_part()
            if self.path.startswith("/manual-video/upload"):
                return self._upload_video()
            conn = db.connect(settings.db_path)
            try:
                if self.path == "/pause":
                    db.put(conn, "paused", "1")
                elif self.path == "/resume":
                    db.put(conn, "paused", "0")
                elif self.path == "/run":
                    if not os.environ.get("ANTHROPIC_API_KEY"):
                        return self._page(error="Add your Claude API key first (step 1 of Getting started).")
                    reason = pipeline.nothing_to_do(conn, settings)
                    if reason:
                        return self._page(error=reason)
                    was_paused = db.get(conn, "paused") == "1"
                    db.put(conn, "paused", "0")  # asking for clips means run
                    db.put(conn, "run_now", "1")
                    return self._redirect("/?" + urlencode({"notice": (
                        "Resumed. " if was_paused else "") + "Making clips now. They appear at the top of this "
                        "page in 5 to 20 minutes; you can leave and come back."}))
                elif self.path == "/submitted/one":
                    pipeline.mark_submitted(conn, [int(self._form().get("id", ["0"])[0] or 0)])
                elif self.path == "/submitted":
                    pipeline.mark_submitted(conn, [p["id"] for p in pipeline.pending_submissions(conn)])
                elif self.path == "/review/approve":
                    form = self._form()
                    clip_id = int(form.get("id", ["0"])[0] or 0)
                    # Unticked boxes aren't sent, so "choose" marks a form that had them.
                    chosen = form.get("platforms", []) if "choose" in form else None
                    if chosen == []:
                        return self._page(error="Tick at least one account to post to, or tap Reject.")
                    at = None
                    if form.get("at", [""])[0]:
                        try:
                            at = pipeline.parse_local_time(form["at"][0])
                        except ValueError as exc:
                            return self._page(error=str(exc))
                    pipeline.approve(conn, clip_id, chosen, at)
                elif self.path == "/post/schedule":
                    form = self._form()
                    try:
                        when = pipeline.parse_local_time(form.get("at", [""])[0])
                    except ValueError as exc:
                        return self._page(error=str(exc))
                    pipeline.reschedule(conn, int(form.get("id", ["0"])[0] or 0), when)
                    label = post_time_label(when)
                    back = form.get("back", [""])[0]
                    if back.startswith("/clip/") and SAFE_BACK_RE.match(back):
                        return self._redirect(back)  # set from a clip's page: stay on it
                    return self._redirect("/?" + urlencode({"notice": (
                        "It will post within 5 minutes." if label == "now" else f"It will post at {label}.")}) + "#clips")
                elif self.path == "/clip/hide":
                    pipeline.hide_clip(conn, int(self._form().get("id", ["0"])[0] or 0))
                elif self.path == "/clip/delete-video":
                    pipeline.delete_clip_video(conn, int(self._form().get("id", ["0"])[0] or 0))
                elif self.path == "/clip/delete":
                    pipeline.delete_clip(conn, int(self._form().get("id", ["0"])[0] or 0))
                elif self.path == "/clip/narrate":
                    raw = self._form()
                    form = {k: v[0] for k, v in raw.items()}
                    clip_id, do = int(form.get("id", "0") or 0), form.get("do", "")
                    problem = ""
                    try:
                        if do == "off":
                            narrate.take_off(conn, settings, clip_id)
                        elif do == "keep":
                            narrate.keep(conn, clip_id)
                        elif do == "reject" and (os.environ.get("ANTHROPIC_API_KEY") or raw.get("why") == ["voice"]):
                            narrate.reject(conn, settings, clip_id, raw.get("why", []), form.get("notes", ""))
                        elif do in ("write", "reject") and not os.environ.get("ANTHROPIC_API_KEY"):
                            problem = "Add your Claude API key first, or write the words yourself."
                        else:
                            narrate.ask(conn, settings, clip_id, "write" if do == "write" else "make", form.get("notes", ""),
                                        form.get("voice", ""), "words" in form)
                    except narrate.NarrationError as exc:
                        problem = str(exc)
                    return self._redirect(f"/clip/{clip_id}" + (f"?{urlencode({'problem': problem})}" if problem else "") + "#narration")
                elif self.path == "/clip/caption":
                    form = self._form()
                    clip_id = int(form.get("id", ["0"])[0] or 0)
                    problem = pipeline.change_caption(conn, settings, clip_id, form.get("text", [""])[0])
                    return self._redirect(f"/clip/{clip_id}" + (f"?{urlencode({'problem': problem, 'at': 'caption'})}" if problem else "") + "#caption")
                elif self.path == "/clip/hook":
                    raw = self._form()
                    clip_id, do = int(raw.get("id", ["0"])[0] or 0), raw.get("do", [""])[0]
                    problem = ""
                    try:
                        if do == "hooks" and not os.environ.get("ANTHROPIC_API_KEY"):
                            problem = "Add your Claude API key first, or type your own words."
                        else:
                            hooks.ask(conn, settings, clip_id, "hooks" if do == "hooks" else "hook", raw.get("text", [""])[0], raw.get("why", []))
                    except narrate.NarrationError as exc:
                        problem = str(exc)
                    return self._redirect(f"/clip/{clip_id}" + (f"?{urlencode({'problem': problem, 'at': 'hook'})}" if problem else "") + "#hook")
                elif self.path == "/clip/redo":
                    form = self._form()
                    said = ". ".join([*form.get("why", []), *filter(str.strip, form.get("notes", []))])
                    if not said and not form.get("seconds", [""])[0]:
                        said = narrate.NOT_GOOD + ". Make a better one"
                    note = pipeline.redo(conn, int(form.get("id", ["0"])[0] or 0), said,
                                         form.get("seconds", [""])[0])
                    if note.startswith("Got it"):
                        note = start_now(conn, settings, note)
                    return self._redirect("/?" + urlencode({"notice": note}))
                elif self.path == "/review/reject":
                    form = self._form()
                    pipeline.reject(conn, int(form.get("id", ["0"])[0] or 0), ". ".join([*form.get("why", []), *filter(str.strip, form.get("notes", []))]))
                elif self.path == "/understand":
                    names = {c.id: c.name for c in campaigns.live(campaigns.load(settings.data_dir)) + [campaigns.OWN]}
                    got = manual.understand(self._form().get("text", [""])[0], names)
                    return self._send(200, json.dumps(got).encode(), "application/json")
                elif self.path == "/manual-video/link":
                    return self._add_video_link(conn)
                elif self.path == "/settings/post-to":
                    chosen = self._form().get("platforms", [])
                    if not chosen:
                        return self._page(error="Tick at least one account to post to.")
                    pipeline.set_post_to(conn, chosen)
                elif self.path == "/settings/score":
                    score = self._form().get("score", [""])[0]
                    if not re.fullmatch(r"\d{1,3}", score) or int(score) > 100:
                        return self._page(error="Pick a score from the list.")
                    db.put(conn, "min_score", score)
                    return self._redirect("/?" + urlencode({"notice": f"Saved. Only clips that score {score} or more are made." if int(score) else "Saved. Every clip is made."}))
                elif self.path in ("/manual/save", "/manual/skip"):
                    form = self._form()
                    post_id = int(form.get("id", ["0"])[0] or 0)
                    if self.path == "/manual/skip":
                        pipeline.skip_manual_post(conn, post_id)
                    else:
                        try:
                            pipeline.save_manual_post(conn, post_id, form.get("url", [""])[0])
                        except ValueError as exc:
                            return self._page(error=str(exc))
                        saved = next((p for p in pipeline.pending_submissions(conn) if p["id"] == post_id), None)
                        camp = campaigns.by_id(campaigns.load(settings.data_dir)).get(saved["campaign_id"]) if saved else None
                        label, _ = deadline_label(saved, camp) if saved else ("", True)
                        if label:
                            return self._redirect("/?" + urlencode({"notice": (
                                f"Link saved. Now submit it on the campaign page: {label}.")}) + "#next")
                elif self.path == "/labels/done":
                    youtube.clear_label_todo(conn)
                elif self.path == "/repost":
                    form = self._form()
                    try:
                        pipeline.repost(conn, int(form.get("id", ["0"])[0] or 0), form.get("platform", [""])[0])
                    except ValueError as exc:
                        return self._page(error=str(exc))
                    return self._redirect(f"/clip/{int(form.get('id', ['0'])[0] or 0)}")  # its page has what you need next
                elif self.path == "/post/now":
                    pipeline.post_now(conn, int(self._form().get("id", ["0"])[0] or 0))
                elif self.path == "/review/approve-all":
                    for c in pipeline.awaiting_review(conn):
                        pipeline.approve(conn, c["id"])
                elif self.path == "/settings/review":
                    db.put(conn, "review_mode", "off" if pipeline.review_mode(conn) else "on")
                elif self.path == "/settings/youtube-auto":
                    turning_on = not youtube.auto_posting_on(conn)
                    db.put(conn, "youtube_auto", "on" if turning_on else "off")
                    if turning_on:
                        db.put(conn, "youtube_private_lock", "")
                elif self.path == "/settings/youtube-test":
                    return self._youtube_test(conn)
                elif self.path == "/settings/youtube-disconnect":
                    return self._youtube_disconnect(conn)
                elif self.path == "/settings/ramp":
                    db.put(conn, "ramp", "off" if db.get(conn, "ramp", "on") == "on" else "on")
                else:
                    return self._send(404, b"not found", "text/plain")
            finally:
                conn.close()
            back = self._form().get("back", [""])[0]  # a page's own buttons send you back to it
            self._redirect(back if SAFE_BACK_RE.match(back) else "/")

        def _live_campaign(self, campaign_id: str):
            return campaigns.by_id(campaigns.live(campaigns.load(settings.data_dir)) + [campaigns.OWN]).get(campaign_id)

        def _add_video_link(self, conn) -> None:
            form = {k: v[0] for k, v in self._form().items()}
            try:
                if self._live_campaign(form.get("campaign", "")) is None:
                    raise manual.UploadError("Pick one of your live campaigns.")
                url = manual.clean_link(form.get("url", ""))
                if policy.watermarked(url):
                    raise manual.UploadError("TikTok, Instagram and Facebook videos carry the app's watermark. "
                                             "Use the original file or a YouTube link.")
            except manual.UploadError as exc:
                return self._page(error=str(exc))
            manual.add(conn, {"kind": "url", "ref": url, "campaign_id": form["campaign"],
                              "creator": manual.clean_text(form.get("creator", "")),
                              "title": manual.clean_text(form.get("title", "")),
                              "count": manual.clean_count(form.get("count", "")),
                              "notes": manual.clean_notes(form.get("notes", "")),
                              "seconds": manual.clean_seconds(form.get("seconds", "")),
                              "caption": manual.clean_captions(form.get("caption", "")),
                              "review": form.get("review") == "on",
                              **example.for_item(conn, settings.data_dir, form.get("example", ""))})
            return self._redirect("/?" + urlencode({"notice": start_now(conn, settings, "Video added.")}))

        def _take_voice(self) -> None:
            """Your own voice for a clip (the raw body), kept until you tap Add it."""
            code, reply = 200, {}
            try:
                clip_id = int(parse_qs(urlsplit(self.path).query).get("id", ["0"])[0])
                conn = db.connect(settings.db_path)
                try:
                    if pipeline.clip_detail(conn, clip_id) is None:
                        raise narrate.NarrationError("That clip is gone.")
                finally:
                    conn.close()
                narrate.save_recording(self.rfile, int(self.headers.get("Content-Length") or 0), settings, clip_id)
            except narrate.NarrationError as exc:
                code, reply = 400, {"message": str(exc)}
            except Exception:
                log.exception("recording failed")
                code, reply = 500, {"message": "The recording did not arrive. Try again."}
            self._send(code, json.dumps(reply).encode(), "application/json")
            self.close_connection = code != 200  # leftover body bytes must not be read as a new request

        def _look_campaign(self, campaign_id: str):
            return next((c for c in [*campaigns.load(settings.data_dir), campaigns.OWN] if c.id == campaign_id), None)

        def _look(self, url) -> None:
            """The page for a campaign's banner and logo, and its sample picture."""
            campaign = self._look_campaign(parse_qs(url.query).get("id", [""])[0])
            if campaign is None:
                return self._send(404, b"no such campaign", "text/plain")
            if url.path == "/look":
                return self._send(200, _look_page(campaign, settings).encode())
            try:
                self._send(200, overlays.preview(settings.data_dir, campaign.id, settings.work_dir), "image/jpeg")
            except Exception:
                log.exception("no preview")
                self._send(500, b"no preview", "text/plain")

        def _look_action(self) -> None:
            """Add (the file is the raw body), move or remove something on top of a campaign's clips."""
            url = urlsplit(self.path)
            if url.path == "/look/add":
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                code, reply = 200, {}
                try:
                    if self._look_campaign(q.get("id", "")) is None:
                        raise manual.UploadError("That campaign is gone.")
                    overlays.add(self.rfile, int(self.headers.get("Content-Length") or 0), q.get("name", ""), settings.data_dir, q["id"])
                except manual.UploadError as exc:
                    code, reply = 400, {"message": str(exc)}
                except Exception:
                    log.exception("overlay failed")
                    code, reply = 500, {"message": "The file did not arrive. Try again."}
                self._send(code, json.dumps(reply).encode(), "application/json")
                self.close_connection = code != 200  # leftover body bytes must not be read as a new request
                return
            form = {k: v[0] for k, v in self._form().items()}
            campaign = self._look_campaign(form.get("id", ""))
            if campaign is None:
                return self._send(404, b"no such campaign", "text/plain")
            if url.path == "/look/change":
                overlays.change(settings.data_dir, campaign.id, form.get("item", ""), form.get("place", ""), form.get("size", ""))
            elif url.path == "/look/remove":
                overlays.remove(settings.data_dir, campaign.id, form.get("item", ""))
            else:
                return self._send(404, b"not found", "text/plain")
            self._redirect("/look?" + urlencode({"id": campaign.id}))

        def _take_example(self) -> None:
            """A clip whose style to copy, as a file (the raw body) or a link. Replies with its id for the form."""
            code, reply = 200, {}
            try:
                if self.path.startswith("/example/upload"):
                    name = parse_qs(urlsplit(self.path).query).get("name", [""])[0]
                    length = int(self.headers.get("Content-Length") or 0)
                    reply["example"] = example.from_file(self.rfile, length, name, settings.data_dir)
                else:
                    reply["example"] = example.from_link(self._form().get("url", [""])[0], settings.data_dir)
            except manual.UploadError as exc:
                code, reply = 400, {"message": str(exc)}
            except Exception:
                log.exception("example failed")
                code, reply = 500, {"message": "The example did not arrive. Try again."}
            self._send(code, json.dumps(reply).encode(), "application/json")
            self.close_connection = code != 200  # leftover body bytes must not be read as a new request

        def _take_part(self) -> None:
            """One piece of a video (the raw body). Replies with its id and how much has arrived."""
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            code, reply = 200, {}
            try:
                part_id, size = manual.save_part(
                    self.rfile, int(self.headers.get("Content-Length") or 0), q.get("id", ""), int(q.get("offset", "0")),
                    int(q.get("total", "0")), q.get("name", ""), settings.data_dir)
                reply = {"id": part_id, "size": size}
            except (manual.UploadError, ValueError) as exc:
                code, reply = 400, {"message": str(exc) if isinstance(exc, manual.UploadError) else "Choose the video again."}
            except Exception:
                log.exception("a piece of a video failed")
                code, reply = 500, {"message": "The upload failed. Try again."}
            self._send(code, json.dumps(reply).encode(), "application/json")
            self.close_connection = code != 200

        def _upload_video(self) -> None:
            """The video arrives as the raw request body, so a big file streams to disk, not memory."""
            query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}

            def reply(code: int, message: str) -> None:
                self._send(code, json.dumps({"message": message}).encode(), "application/json")
                # an error reply sent before the body was read: don't let the leftover bytes be misread as a new request
                self.close_connection = code != 200

            try:
                if self._live_campaign(query.get("campaign", "")) is None:
                    raise manual.UploadError("Pick one of your live campaigns.")
                batch = manual.clean_batch_id(query.get("batch", ""))
                if not batch and manual.is_image(query.get("name", "")):
                    raise manual.UploadError("Photos have to be made into a video. Choose Make one video from all of "
                                             "them.")
                length = int(self.headers.get("Content-Length") or 0)
                if query.get("uploaded"):  # it already arrived, piece by piece
                    path = manual.finish_parts(query["uploaded"], int(query.get("total") or 0), settings.data_dir)
                else:
                    path = manual.save_upload(self.rfile, length, query.get("name", ""), settings.data_dir)
            except manual.UploadError as exc:
                return reply(400, str(exc))
            except Exception:
                log.exception("video upload failed")
                return reply(500, "The upload failed. Try again.")
            conn = db.connect(settings.db_path)
            try:
                if batch:
                    try:
                        manual.add_to_batch(conn, batch, path)
                        if query.get("last") == "1":
                            count = manual.finish_batch(conn, batch, {
                                "campaign_id": query["campaign"], "creator": manual.clean_text(query.get("creator", "")),
                                "title": manual.clean_text(query.get("title", "")),
                                "length": manual.clean_length(query.get("length", "")),
                                "count": manual.clean_count(query.get("count", "")),
                                "notes": manual.clean_notes(query.get("notes", "")),
                                "subtitles": manual.clean_subtitles(query.get("subtitles", "")),
                                "seconds": manual.clean_seconds(query.get("seconds", "")),
                                "caption": manual.clean_captions(query.get("caption", "")),
                                "review": query.get("review") == "1",
                                **example.for_item(conn, settings.data_dir, query.get("example", ""))})
                            queued = manual.queue(conn)[-1]
                            if queued["kind"] == "file":  # a single video is cut into clips, not combined
                                clips = queued["count"]
                                made = f"cut into {clips} clip{'s' if clips > 1 else ''}"
                            else:
                                videos = queued["count"]
                                made = "made into " + ("one video" if videos == 1 else f"{videos} different videos")
                            return reply(200, start_now(conn, settings, f"{count} file{'s' if count > 1 else ''} "
                                                                        f"uploaded and will be {made}."))
                    except manual.UploadError as exc:
                        return reply(400, str(exc))
                    return reply(200, "File added.")
                manual.add(conn, {"kind": "file", "ref": str(path), "campaign_id": query["campaign"],
                                  "creator": manual.clean_text(query.get("creator", "")),
                                  "title": manual.clean_text(query.get("title", "")) or Path(query["name"]).stem[:60],
                                  "count": manual.clean_count(query.get("count", "")),
                                  "notes": manual.clean_notes(query.get("notes", "")),
                                  "subtitles": manual.clean_subtitles(query.get("subtitles", "")),
                                  "seconds": manual.clean_seconds(query.get("seconds", "")),
                                  "caption": manual.clean_captions(query.get("caption", "")),
                                  "review": query.get("review") == "1",
                                  **example.for_item(conn, settings.data_dir, query.get("example", ""))})
                message = start_now(conn, settings, "Video uploaded.")
            finally:
                conn.close()
            reply(200, message)

        def _campaign_action(self) -> None:
            raw = self._form()
            form = {k: v[0] for k, v in raw.items()}
            by_id = {c.id: c for c in campaigns.load(settings.data_dir)}
            if self.path == "/campaigns/save":
                try:
                    campaign = campaigns.from_form(form, raw.get("platforms", []))
                except campaigns.CampaignError as exc:
                    values = {**form, "rate_per_1k_views": form.get("rate", ""), "platforms": raw.get("platforms", []),
                              "allow_music": form.get("allow_music", "off"), "paid_label": form.get("paid_label", "off"), "active": form.get("active", "off")}
                    return self._page(error=str(exc), form_values=values)
                existed = campaign.id in by_id
                campaigns.save(settings.data_dir, campaign)
                done = "updated." if existed else "added."
                if not campaign.sources:
                    done += " Needs a banner or logo? Tap Banner and logo on its card. Then tap Add and choose its video."
                elif not existed:
                    done += " Tap Make clips now to start."
                return self._redirect("/?" + urlencode({"notice": f"Campaign {campaign.name} {done}"}))
            campaign = by_id.get(form.get("id", ""))
            if campaign is None:
                return self._send(404, b"no such campaign", "text/plain")
            if self.path == "/campaigns/toggle":
                campaign.active = not campaign.active
                campaigns.save(settings.data_dir, campaign)
            elif self.path == "/campaigns/delete":
                campaigns.remove(settings.data_dir, campaign.id)
                overlays.remove_all(settings.data_dir, campaign.id)
            else:
                return self._send(404, b"not found", "text/plain")
            self._redirect("/#campaigns")

    return Handler


def start(settings: Settings) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", settings.port), make_handler(settings))
    threading.Thread(target=server.serve_forever, daemon=True, name="dashboard").start()
    log.info("dashboard listening on port %s", settings.port)
    return server
