# Clip Engine

A fully automated clipping business. It finds long videos, cuts the best moments into Shorts, posts them to **YouTube, TikTok and Instagram Reels**, and learns from views and earnings what to make next.

## Phone posting mode (free, the default)

Any platform without an automatic posting connection is posted by you from your phone. The engine still finds the moments, cuts, frames and captions the clip, writes the title, hashtags, required tags and #ad, and picks a time. Approved clips appear under **Ready to post** on the dashboard, with a **Download video** button, **Copy** buttons for the title and caption, and per-app tips. Post in the app, which also lets you add a trending sound, then paste the post's link into the box. The link joins your Whop links, and its public view count feeds the strategy. Clips nobody posts within 7 days are dropped.

A platform switches to automatic posting as soon as its connection (Ayrshare or a direct API key) is added in Railway.

## Easy setup (about 15 minutes, all from a phone)

1. **Ayrshare** (ayrshare.com): sign up on a plan that includes API access and video. Connect your YouTube, TikTok and Instagram accounts in their app, then copy your API key. Ayrshare is already approved by all three platforms, so no developer apps or platform reviews are needed.
2. **Claude API key**: console.anthropic.com → API Keys.
3. **Campaigns**: join 1–3 clipping campaigns (e.g. on Whop), then add each one on the dashboard with **Add a campaign**: name, campaign link, pay per 1,000 views, the creator's channel links, required caption tags, the creator's rules and which platforms it pays for. Campaigns can be edited, paused or deleted there too.
4. **Railway**: deploy this repo, add a volume at `/data`, generate a domain, and set only these variables: `ANTHROPIC_API_KEY`, `AYRSHARE_API_KEY`, `PUBLIC_BASE_URL`, `DASHBOARD_PASSWORD`, `DATA_DIR=/data`.

That's it. The direct YouTube, TikTok and Instagram connections described further down are optional. They save Ayrshare's fee, but each needs a developer app and a platform review.

## Getting started checklist

Until setup is finished, the top of the dashboard shows a checklist (Claude key, Connect YouTube, first campaign, first approved clip). It names the next step and puts its button right there, so you never have to hunt through Settings.

## Platform rules the engine follows

Checked October 2026; the details are in `clip_engine/policy.py`.

- **Original angle:** every caption opens with the channel's own take (why the moment matters, context, or a question), not just a summary. YouTube, Instagram and TikTok all demote plain reposts.
- **No look-alike uploads:** Claude sees the last 30 days of titles, and any new clip whose title nearly repeats one is dropped. Near-identical uploads count as mass-produced content on YouTube.
- **Hashtags:** at most 5 (Instagram's cap since December 2025), all specific to the clip. Generic tags such as #fyp, #viral, #reels and #explore are removed.
- **No watermarks:** campaign sources from TikTok, Instagram or Facebook are refused. Their videos carry the app's logo, which TikTok and Instagram treat as unoriginal.
- **Disclosure:** campaign clips carry #ad and TikTok's branded-content setting. YouTube uploads state that the video contains no AI-generated or altered footage.
- **Pace:** review mode, the gradual start and daily caps keep new accounts from looking like spam.

What the engine can't do for you: Instagram leaves accounts that **mostly** repost others' work out of recommendations, so post some original content of your own on each account as well. On YouTube, campaign clips are uploaded with **Includes paid promotion** switched on (`paidProductPlacementDetails`). If YouTube doesn't confirm the label for a Short, the dashboard lists it with a link to its Studio page so you can tick it by hand.

## How it works

Every 5 minutes the scheduler checks what needs doing:

| When | What |
|---|---|
| Every 3 hours | **Produce:** pick a campaign or topic, get the newest source video, transcribe it, have Claude pick and score the best moments, render them, and queue a post on every platform. |
| Every 5 minutes | **Publish:** post every queued clip whose scheduled time has arrived, within each platform's daily limit. Failed posts retry 3 times, then send an alert. |
| Every hour | **Score:** once a clip has been live for 48 hours, add up its views across platforms and update the strategy. Also refreshes view counts and sends new links to submit. |

### What it learns

Each clip records the choices behind it: **campaign or topic, format, clip length, title style and posting time**. Once the views come in, each choice gets a score. In campaign mode the score is estimated money earned (views × that campaign's pay rate), plus a value for subscribers. The next clip is planned with Thompson sampling, which mostly repeats what earns the most while still testing new options.

### What makes the clips perform

- **Rides current trends:** every 12 hours, for each campaign's niche, Claude searches the web for what's trending on Shorts, TikTok and Reels (hashtags, phrases, title formats, hot topics) and reads Google's daily trending searches. Titles, hooks and 3–5 hashtags per clip use that language when it honestly fits. The dashboard shows the latest trends.
- **Music:** put tracks the company is **licensed** to use in monetized social videos (for example from an Epidemic Sound or Artlist subscription) in `/data/music`. The engine mixes one under the speech, ducking it whenever someone talks, and learns which tracks, or no music, earn the most. With `TIKTOK_AUTO_MUSIC=1`, clips without a bed get TikTok's own licensed recommended music. Trending songs themselves can't be used: they're copyrighted and get clips muted or claimed, and the posting APIs can't attach in-app sounds. The dashboard lists trending sounds so you can add licensed equivalents. Campaigns that ban added music set `"allow_music": false`.
- **Learns from its own results:** once 8 clips have been scored, Claude sees the channel's best and worst clips (real titles, hooks and view counts) every time it picks new moments.
- **Quality filter:** Claude scores every moment from 1 to 10 for watch-through and shares. Anything under 6 is never posted.
- **Most-replayed moments:** for YouTube videos, the engine reads the "most replayed" graph and transcribes the minutes around the top peaks, anywhere in a 3-hour podcast. Claude is told which lines viewers rewatch most.
- **Loud moments:** the transcript flags lines where the speaker gets louder than usual (laughing, shouting, excitement), since Claude can't hear the audio.
- **Framing:** two-person shows get a stacked layout, with each speaker zoomed to head-and-shoulders in their own half and captions on the seam. Single speakers get a crop that follows their face and jumps with camera cuts. With no clear faces, it falls back to the full frame over a blurred fill.
- **Word-by-word captions:** the spoken word is highlighted, since most viewers watch on mute.
- **Hook text:** a 2–6 word hook is on screen for the first 3 seconds.
- **Tight edits:** each cut starts on the first spoken word and ends just after the last, so there's no dead air.
- **Loudness:** audio is normalized to −14 LUFS.

## Source modes

- **Campaign mode** (the main one): clips the newest videos of creators who pay per view through clipping programs such as Whop Content Rewards. Joining a program gives you the right to repost that creator's content. You add each campaign to `CAMPAIGNS_JSON`; the format is at the top of `clip_engine/campaigns.py`. Every post credits the creator, includes the campaign's required tags and carries a paid-promotion disclosure: **#ad** in the caption, plus TikTok's branded-content label. The FTC requires this disclosure.
- **Archive mode** (off by default; set `ARCHIVE_MODE=1` to use it when no campaign is live): clips public-domain films from curated Internet Archive collections (Prelinger, feature films, US government films, NASA). Archive licenses elsewhere are set by uploaders and often wrong, so those aren't used. Accepted licenses are public domain, CC0, CC BY and CC BY-SA.

Whop has no API for submitting clips, so new post links go to `DIGEST_WEBHOOK_URL` (a Discord or Slack channel) and appear on the dashboard, ready to paste. Programs that track views by connecting your accounts need no submission step.

## Review mode and gradual start

- **Review mode** is on by default. New clips appear on the dashboard under "Waiting for your approval", with a video preview, the hook, the caption and a tick box for each account. Untick any account you don't want that clip on, then tap **Approve**; nothing posts until you do.
- **Post new clips to** (Settings) sets which accounts every new clip is made for. A campaign's own platform list still applies, so a clip only goes where the campaign pays and you've ticked. **Reject** deletes the clip. Turn review mode off under Settings once you trust the output.
- **Gradual start** protects new accounts from looking like spam: up to 4 automatic clips a day in the first week, then `MAX_CLIPS_PER_DAY` (6). Videos you add yourself have no daily limit. It can be switched off under Settings.
- Clip-making runs in the background, so scheduled posts go out on time even during a long transcription. A 10-minute video needs about 0.9 GB of memory and a few minutes of CPU.

## Videos a campaign gives you

Some campaigns hand clippers a source video to download (a Drive or Dropbox file, a download button) instead of a channel to watch. On the dashboard, under **Add your own video**, pick the campaign and either **upload the file from your phone** (up to `MAX_UPLOAD_MB`, default 10000, as long as there is space; a file over 1 GB lands on the server's own disk, set by `BIG_UPLOAD_DIR`, and only a smaller 1440-line copy is kept on the volume, so a small volume is enough) or **paste its link**. Your video is clipped before anything the engine finds on its own, credited to the creator name you give (or the campaign), with the campaign's tags and #ad. Clip-making starts by itself as soon as the upload or link is in (resuming the engine if it was paused); there is nothing else to tap. Uploaded files are deleted once their clips are made. Links go through yt-dlp, so YouTube, public Drive and Dropbox links work; private links don't, so upload those instead.

**Hashtags to copy:** after you tap **Post it**, the post card has a **Hashtags** box right under the Share button, with **Copy hashtags** and **Copy caption + hashtags**. A campaign's own go in **Hashtags to add** when you edit it (only if its rules allow extra ones; at most 5 in all, `#ad` included). They go in what you copy, not in the saved caption.

**Finding clips:** Home shows the clip that needs you and the newest others under it; **Clips** shows all of them, named by their big words, and says why when there are none. Asking for a new version keeps the old clip until the new one is made.

**Only good clips:** every short is graded out of 100 before it is made (start, holds you, payoff). The score needed is under **Settings** (75 to start with, `MIN_SCORE`; 0 turns this off). Each moment is first cut as a small story (hook, something new every few seconds, a turn, a payoff), if needed from several pieces and with a flash of the payoff at the start. Below the score it is cut again, up to twice, and graded anew; if it is still too low it isn't made and the next best moment is tried. So you may get fewer clips than you asked for, and a note says how close the others came. Videos mixed from several files of your own are always made. The judge isn't told the score that is needed.

**Videos in another language, and films:** words that our caption letters can't show (Japanese, for example) are put in English by Claude, which also reads any English subtitles printed on the picture; a line it can't make out is left out. To use exact words, send the text of an `.srt` or `.vtt` file as `subtitles` with `POST /manual-video/upload`. A wide picture with no face to follow is cropped to fill the phone screen (or to 4:5, or square) around what matters in each shot, and a shot that needs its full width is shown whole.

**Several videos and photos, made into one or more new videos:** under **Add your own video** you can pick many files at once, videos and photos (`.jpg`, `.png`, `.webp`), choose **Combine them into new videos**, say **How many different clips?** you want (1 to 4) and, under **Options**, **Length** (how long each one should be). Claude looks at one frame of each file (and, for a single combined video with no Title typed, also writes its caption), splits them into that many different videos (each file used in at most one), puts each in the order that tells the clearest story (strongest shot first), writes each a short truthful caption describing what is shown, and leaves out clearly unusable files (blurry, near-duplicate, another app's watermark). If Claude isn't available the files are split evenly in the order picked and captioned "<Title> 1", "<Title> 2". Each video is 1080x1920: every piece is fitted over a blurred copy of itself, photos get a slow zoom (3 seconds each), videos keep their whole length and their own sound, and the pieces are cut together back to back. If a video's material adds up to more than the chosen length, each piece is shortened from its start in proportion, and the last pieces are dropped if that is still not enough; with too little for 15 seconds, photos are held longer (up to 5 seconds each) and a very short set simply stays short. So give the engine enough files: about 6 to 10 photos or short clips per video. Each finished video is posted whole as its own clip, with the campaign's approved caption if it has one (in turn), otherwise Claude's caption (or the Title you typed when there is one video), with the campaign's tags and #ad or its disclosure line. Never more than 4 videos per upload, and never more clips than today's limit allows. The only Claude call is the planning one (one small image per file). Only use photos and footage the campaign supplies or the company owns. Up to 30 files per upload; an upload that never finishes is cleaned up after 24 hours. Choose **Clip each video separately** to cut each video into clips as before (videos only).

**Clip status:** the **Clip status** button at the top of the dashboard opens a page listing every clip, newest first, with when it was made and, for each app (YouTube, TikTok, Instagram), its status, when it was posted or scheduled, its views and a link to open the post. Times are Eastern.

**Do this next:** the top of the dashboard always shows the single next thing to do, with big buttons, in this order: a link whose submit window is open (**Copy the link and open the campaign**, then **I submitted it**); a clip to check (the video, **Yes, post it** / **No, delete it**); a clip to post by hand (**Share to TikTok** hands the video straight to the app through the phone's share menu with the caption already copied, then **Paste my TikTok link** reads the copied post link and saves it; phones that can't share files download it instead); clips being made; or All done with Add a video. Each button leads straight to the next step. The upload form remembers the last campaign on that phone.

**Phone layout:** the main page is short: the to-do bar, Pause and Make clips now, **Add a video** (campaign, files, how many clips, Upload; the rest under More options), **Your clips** and **Links to submit**. Each clip card says what it needs and has **Open** plus **Delete** (not posted yet) or **Remove from list** (posted; the posts stay up). A clip's own page has everything for it: watch, approve, download, the checklist, the caption to copy, the link box for each app, the YouTube time and Post now. The lists by step (approval, ready to post, posting automatically, post again), Campaigns, earnings, trends and Settings are under **More**. Links whose submit window closed show **Post again** and **Remove** instead of Submitted.

**Submit deadlines and the posting checklist:** a campaign can say how soon a link must be submitted after posting (**Submit within**, minutes) and how long posts must stay up (**Keep posts up for**, days). Each link under **Links to submit** then shows **Submit by 2:45pm ET, 12 min left** (or that the window closed, with a pointer to Post again), a Copy link button, an Open campaign page button and its own Mark submitted. The to-do bar shows the first deadline, and saving a post's link tells you its deadline straight away. Every clip under Ready to post, and on its own page, shows a **Before you post** checklist built from the campaign's rules (disclosure line, no added sound, no paid-partnership switch or boosting, visible likes, the submit window, how long to keep it up).

**Your clips:** the dashboard has a **Your clips** section listing every clip from the last 14 days that is still waiting, approved or posted, grouped by campaign. Tap **Open** on a clip for its own page: the video player, the caption, where it goes and its status, and the buttons that fit its state (**Approve** with the YouTube time, **Reject**, **Delete**, **Download**, **Post again**, **Delete video**). While clips are being made the section says so.

**Uploads survive restarts and crashes:** the video being clipped is also kept as "in flight"; if the server restarts mid-run (a deploy) or the clip-making process dies (for example out of memory), it goes back to the front of the queue on start-up or at the next 5-minute check and is clipped again, up to 3 times, and its files are then deleted. A single video chosen with **Combine** is cut into clips instead, since there is nothing to combine it with. Don't deploy while a run is going: check the logs first.

**Watching, approving, downloading and deleting clips:** each upload has a **Let me watch each clip before it can post** tick box (on by default), so its clips wait under **Waiting for your approval** whatever the global Review setting says. Every clip there has a video player, **Download**, **Approve**, **Reject** and **Delete** (both remove it). Approved clips can still be downloaded and **Deleted** before they post, under **Ready to post** (TikTok, Instagram) and **Posting automatically** (YouTube). Delete never touches a post that already went out. A clip that was posted and is kept for reposting has **Delete video** under **Post a clip again**, which removes its saved video for good (the record of what was posted stays).

**Posting a clip again:** only clips that actually went out are listed, and every Post again button asks for confirmation first (on YouTube the clip goes up publicly within 5 minutes). A posted campaign clip's video is kept for 14 days. The dashboard's **Post a clip again** list has a **Post again on TikTok / Instagram / YouTube** button for each; it puts the clip back under **Ready to post** (or, for YouTube, posts it within 5 minutes). Use it when a campaign's submit window was missed (some only take a post submitted within 30 minutes, so post, copy the link, submit it on the campaign page first, then save the link in the dashboard) or a post was lost. Leave the earlier post up, since campaigns can reject removed posts. Each clip can be posted at most 5 times in total. Clips that were rejected, skipped or never posted are deleted at once. Older databases are migrated automatically on start-up (the posts table no longer allows only one post per clip and account; only one *open* post at a time).

**Skipping rating cards and logos:** videos like game trailers open with a rating card and close with logos, which make a bad first or last second. In **Skip at the start** and **Skip at the end** (when adding or editing a campaign) put the seconds to cut from every source video. Clips never start before the skipped start or run past the skipped end, and a clip that would be left under 5 seconds is dropped. It doesn't apply to videos you build from several files, which you control yourself.

**Campaigns that want the disclosure on its own line** (for example "the first hashtag, alone on the line right after the caption, then up to 3 more"): type that hashtag (`#Ad`) in **Disclosure on its own line** when adding the campaign. Each post's caption is then exactly: the clip's caption text (no tags or mentions of its own), a line with only `#Ad`, and a line with at most 3 related hashtags. No credit line, link or `#Shorts` is added. Put the campaign's wording rules (for example "no made-up facts, stats or dates; don't copy other clippers' captions") in **Creator's rules** so Claude follows them when writing the caption.

**Campaigns that ban paid promotion or added sound:** untick **Use the apps' own paid-promotion switch** when adding the campaign if its rules say "paid promotion or ads of any kind" is a ban (the caption's `#Ad` is then the disclosure). YouTube uploads are then not marked as paid promotion, and the hand-posting tips for TikTok and Instagram tell you not to switch on Branded content / Paid partnership or boost the post. Untick **Background music allowed** and the tips also tell you not to add a sound. From any one uploaded video the engine makes the number of clips you ask for (**How many different clips?**, 1 to 4, on the Add form; 2 if you don't choose). Claude is told to return that many distinct moments, taking the next best ones if only one stands out, and fewer are made if the video doesn't have that many different moments, never more than 4 (Claude is told to return at least 2 distinct moments, taking the next best ones if only one stands out; never more than 4, because campaigns often treat the same footage posted more than 5 times as spam). Every clip must be **different footage**: the engine never makes two clips that share more than half a second of the video (Claude is told so, and the code enforces it). The clips of one run are scheduled **3 hours apart** through the day, never between 11pm and 8am Eastern, so there is something to post all day: the first at the clip's best time, the rest after it. The dashboard shows each clip's time under Ready to post and Posting automatically. **You choose the YouTube time:** the approval card and the Posting automatically list have a date-time box (Eastern time) for each YouTube clip, with **Set time**; a time in the past means now, and the engine posts within 5 minutes of the time you pick (it checks every 5 minutes).

**Silent or speechless footage:** when a video has no speech to read (a product reel, b-roll) and the campaign has approved captions, the engine cuts it along the shot changes instead: back-to-back clips of 10-58 seconds that end on a cut, taken evenly across the video, framed vertically, with no burned-in words or hook text, and no Claude call. Without approved captions, a speechless video is skipped because there is no caption to write.

## Phone alerts

Set `DIGEST_WEBHOOK_URL` to a Discord channel webhook (free; the Discord app gives push notifications). Within 5 minutes the engine messages you once when new clips are waiting for approval, and once when a clip you post by hand (TikTok, or Instagram until it's connected) reaches its posting time. Once an hour it also sends the new post links to paste into Whop. Use a Discord server owned by the company so it can be handed over.

## Making clips, and knowing what happened

**Make clips now** starts a run within about 10 seconds (and resumes the engine if it was paused). A status line under the button says what is happening: making clips, how many were made, or the plain reason none were (no new video, today's limit reached, no speech and no approved captions). While a run is going the page refreshes itself so new clips appear at the top. A video you upload gets all of today's remaining clips, and if a run fails part-way your upload is kept and retried (up to 3 times).

## Keeping Railway costs down

Railway bills memory and CPU by the minute, so the always-on part is kept small:

- Clips are made in a **separate process** (`python -m clip_engine produce`), so Whisper's memory (up to 3 GB; about 1.7 GB peak seen in November 2026) is released when it finishes. The always-on part (dashboard and scheduler) uses about 50 MB, down from about 800 MB.
- The always-on part doesn't load the Anthropic library (about 45 MB), Whisper or OpenCV: only the clip-making process does (checked by a test).
- Once a day (never during a clip run) leftover files are deleted: uploads nothing is waiting for (for example from an interrupted run), old work folders, and rendered clips no clip points to. Only files older than a day are touched.
- Without `ANTHROPIC_API_KEY`, no clips are made at all, so nothing is downloaded or transcribed for nothing.
- The heavy clip-making process is only started when there is something to clip: a video you added, or a live campaign with a channel to watch, and room under today's limit. With no campaign the engine idles instead of clipping archive films.
- Videos with no audio track skip transcription, and speechless footage is cut without a Claude call.
- Railway's sleep mode was tried in November 2026 and turned off: the hourly cron wake-up didn't reliably wake the service, which risked missed posts, and with the service idling at 100 MB it would have saved well under $1 a month. The engine still supports it (it keeps itself awake while making clips) if a reliable wake-up is added later.

## Dashboard

Open `PUBLIC_BASE_URL` in a browser and sign in with any username and `DASHBOARD_PASSWORD`. It shows:

- estimated earnings and views, per campaign
- links waiting to be submitted, with a "Mark all submitted" button
- what the strategy has learned
- recent clips with per-platform views
- recent errors
- **Pause/Resume** and **Make clips now** buttons

Rendered clips are served at `/media/<random token>.mp4` (Instagram fetches them from there) and deleted once they're posted everywhere.

## Deploy (Railway)

1. Create a Railway project called **clip-engine** and deploy this repo. The `Dockerfile` installs ffmpeg and a JavaScript runtime for yt-dlp.
2. Add a **volume** mounted at `/data`.
3. **Generate a domain** under Settings → Networking, and put it in `PUBLIC_BASE_URL`.
4. Set the variables from `.env.example`. Any platform without credentials is simply skipped.

## One-time platform setup

Use company accounts for all of these so the business can be transferred to a buyer.

**YouTube** (works from a phone browser; no computer or script)
1. Create the channel as a **Brand Account** under the company Google account.
2. In Google Cloud Console (console.cloud.google.com, same Google account): create a project, then **APIs & Services → Library** and enable **YouTube Data API v3** and **YouTube Analytics API**.
3. **OAuth consent screen** (Google Auth Platform): choose **External**. For the app's links, use your dashboard address as the home page and `<dashboard address>/privacy` as the privacy policy. Add your Google account as a test user, then **publish the app to production**. While it's in Testing mode, the login token expires every 7 days.
4. **Credentials → Create credentials → OAuth client ID → Web application.** Under *Authorized redirect URIs* add `<dashboard address>/oauth/youtube/callback` exactly.
5. Copy the client ID and secret into Railway Variables as `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET`.
6. On the dashboard, under Settings → **YouTube connection**, tap **Connect YouTube**, sign in as the channel's account and allow access. Google warns that the app is unverified (it's your own app); choose Advanced → continue.
7. **Automatic YouTube posting is switched off for good** (`YOUTUBE_AUTO_POSTING = False` in `clip_engine/youtube.py`); every YouTube clip is posted by hand like TikTok and Instagram, and the connection is only used to read views. The old steps below only apply if that constant is turned back on in code. Tap **Test a YouTube upload** on the dashboard. It uploads a 3-second unlisted video and reports whether Google forced it private. Delete the test video in YouTube Studio afterwards. Google's current documentation says uploads from unverified projects are not restricted to private, so you may not need an audit. If the test says uploads are kept private, apply with the **YouTube API Services - Audit and Quota Extension Form** (https://support.google.com/youtube/contact/yt_api_form). If it passes, tap **Turn automatic posting on**. If Google ever keeps an automatic upload private, the engine switches YouTube back to phone posting and shows a warning.

**TikTok**
1. On developers.tiktok.com, create an app with the **Content Posting API** (Direct Post), and request the scopes `video.publish` and `video.list`.
2. Authorize your TikTok account once to get a refresh token. Tokens are then refreshed automatically.
3. Submit the app for **audit**. Until it passes, posts are private (`TIKTOK_PRIVACY=SELF_ONLY`).

**Instagram**
1. Switch the Instagram account to a **professional** (Business or Creator) account.
2. On developers.facebook.com, create an app using **Instagram API with Instagram Login**, with `instagram_business_basic` and `instagram_business_content_publish`.
3. Generate a long-lived token and put it and the account's user ID into Railway. The engine refreshes the token weekly.
4. Submit for **App Review** to post on accounts other than the app's testers.

## Security

See `SECURITY.md` for where each secret lives, how to rotate it and what to do after an incident. The dashboard's YouTube card has a **Disconnect and cancel login** button.

## Run locally

```bash
pip install -r requirements.txt          # also needs ffmpeg installed
cp .env.example .env                     # fill in values, then export them
python -m clip_engine run                # dashboard + scheduler
python -m clip_engine produce            # one production cycle
python -m clip_engine publish            # post whatever is due
python -m clip_engine report             # strategy, earnings, links to submit
python -m pytest                         # tests
```

## Costs

- **Claude API:** 2–3 calls per production cycle, a few cents each.
- **Railway:** one worker with about 2 GB of RAM (Whisper and ffmpeg), plus a 10 GB volume.
- **Platform APIs:** free within their limits.

## Built for watch-through (viral-clip rules)

- Short clips are 15-25 s or 25-35 s; the engine learns which gets finished more.
- Claude is told to start on the peak line (no intro), end when the payoff lands, and prefer moments that cause a
  reaction (laugh, shock, hype, curiosity) without exaggerating beyond the footage or breaking campaign rules.
- Captions use wide side margins so they stay off the screen edges and TikTok/Reels buttons.
- YouTube watch-through (average % of the clip watched) is read hourly and shown on each clip's Clip status.
  TikTok and Instagram don't give this to apps; read it in each app's analytics.

## Your own instructions for a clip

- **Before:** the Add a video form (and the link form) has **Special instructions**, e.g. "use the part where he laughs,
  keep it under 20 seconds, no intro". Up to 600 characters. Claude is told to follow them when choosing the moments
  (or, for photos and several videos, the order and split), as long as they don't break the campaign's rules.
- **After:** every clip waiting for approval has **Not good**, then **Make a new one**. Say what should be different; that clip is deleted and
  one new version is made from the same video, with your words added. To make this possible an upload that is set to
  "Let me watch each clip" is kept for **3 days** (`manual.REDO_DAYS`) and then deleted by the daily cleanup; after that the
  button says to upload the video again. Redo makes one new clip each time and still shows it for approval.
- **Length:** the Add a video forms have **How long should each clip be?** (10-20, 15-25, 25-35 or 35-58 seconds; the default
  lets the engine test lengths itself). A chosen length replaces the tested one for that upload (and caps a combined
  video's length). **Not good**, then **Make a new one** has the same picker, and "Keep the same length" is the default.
- **Videos with no talking (silent or music only):** now work on every campaign. The engine cuts along the shot changes
  (`moments.visual_windows`) and captions each clip one of two ways: **your own captions** (type them in *Caption for videos
  with no talking*, one per line; it makes no more clips than captions you wrote) or **auto** (leave it empty: Claude looks at one
  frame of each clip and writes a plain, factual caption from what it sees, no claims or hashtags; it follows your special
  instructions; if Claude fails, the caption is the video's title with a number). Campaigns with approved captions still use
  those. The length picker does not apply to these cuts, which follow the shot changes (up to 58 s). Captions from pictures
  alone can be wrong, so keep "Let me watch each clip" ticked.
- **Saving a finished clip to the gallery:** a web page cannot choose where a download goes (phones put it in Downloads).
  Each clip's page has **Share or save to Google Photos**, which opens the phone's Share list so you can pick Photos
  or Save to device. If the phone can't share files it downloads to Downloads, as the plain **Download** button does.
- **Stepping through waiting clips:** the "Do this next" card (clips to approve, and clips to post by hand) has
  **‹ Previous / 2 of 5 / Next ›** links when more than one clip is waiting (`/?n=2`). Approving, skipping or posting a
  clip returns to the first one.

## Campaigns on the front page, deleting them, and clips with no campaign

- Under **Who is it for?** on the Add page, **Type a name** picks a campaign by name or starts a new one, and **Edit** opens the chosen one.
  Campaign pages (Content Rewards) open in their own tab.
- **Every campaign can be deleted**, including one set in the `CAMPAIGNS_JSON` Railway variable: it is hidden for good
  (`removed-campaigns.json` on the volume) because the dashboard can't edit a Railway variable. Past clips stay.
- **My own clips (no campaign)** is a built-in choice in the campaign list on the upload and link forms (`campaigns.OWN`,
  never saved). Its clips have no paid-clip line or `#ad`, no paid-partnership advice, no link to submit, are not counted in
  earnings and are deleted after posting (there is nothing to resubmit). Credit is added only if you type a creator's name.
  It works even when no campaign exists. If you post paid or sponsored content, use a real campaign so the disclosure stays.
- **Link box next to the file chooser:** the Add form has **or paste a link** right under **Choose file**
  (one button, **Make clips**: a file wins if both are filled). The separate "Paste a link instead" form is gone.
  YouTube, Google Drive, Vimeo and direct links are accepted; TikTok, Instagram and Facebook links are refused on purpose
  (their videos carry a watermark, which campaigns and the platforms penalise). YouTube may block the server's download.

## Layout: five tabs at the bottom of the phone screen

The dashboard shows one section at a time, with a bar at the bottom: **Home** (the Do this next card and what clip-making is doing), **Add** (Add a video: file or link, campaign, length, instructions), **Clips** (your clips), **Links** (links to submit) and **More** (campaigns, earnings, trends, what's working, problems, settings).
Red numbers on Clips and Links count what needs you. A link to a section in another tab switches to it first (`/#settings`,
`/?edit=ID#campaign-form`). Removed as duplicates: the "Go to" shortcut row (the tabs replace it) and the Recent clips table. Without JavaScript every section shows in one long page.

## Simpler Add form and Home (easier to use)

- The **Add** tab asks only three things: **1. Video** (choose a file, or paste a link), **2. Campaign** and
  **3. How many different clips?**, then one big **Make clips** button. Everything else is folded under
  **Options (length, instructions, caption...)**: Length, Instructions, Caption for videos with no talking, Creator and Title,
  *combine several files or clip each*, and *Let me watch each clip*. There is now one Length picker (it also sets the
  length of combined videos); the second "combined video length" picker is gone.
- **Home** no longer repeats the red tab numbers as a row of buttons: it only flags what the tabs can't say (links due by a
  deadline, YouTube labels to tick).
- Tapping a link to a section switches tabs without reloading the page.
- **Each thing appears once.** The folded *Lists by step* (waiting for approval, ready to post, posting automatically,
  post a clip again) is gone: every clip is on the **Clips** list (tap its name) and everything you do with a clip is on
  its own page (approve, reject, redo, share, caption, post link, set a time, post again, delete). **Approve all N** sits
  at the bottom of the Clips list. The Home **Clip status** button is gone (`/status` still works for old links), and each
  clip page now shows views per app.
- **Clip page:** the caption and Download button appear once (inside *Post it* while the clip is waiting to be posted), and
  *Where it goes* lists only apps that aren't already shown as a *Post it on ...* card.
- **More tab:** one **Earnings** card (the per-campaign table only appears with more than one campaign; *posts queued*
  is gone). *What's working* and *Recent problems* only appear when they have something to show. Settings drops the
  *Posting* line unless a platform posts automatically, and the YouTube connection (only used to read views now) is folded
  under **YouTube view counts (optional)**. *Getting started* no longer asks you to connect YouTube.

## One-screen decisions (easier to use on a phone)

- **Home:** the clip and its **Delete** / **Post it** buttons fit on one phone screen (Delete asks first). **Pause** and
  **Look for new clips now** moved to the bottom of More so they aren't hit by mistake; while paused, Home says so and shows
  **Resume**.
- **Clips:** each row is a picture, the name and what it needs; tapping anywhere on it opens the clip. Clips that need you
  come before posted ones. Pictures load only when on screen. Delete and *Remove from list* are on the clip's own page.
- **Posting is the same two steps everywhere** (Home and the clip page): *1. Share*, *2. Paste my link* (one tap reads the
  copied link). *Type the link instead* is the fallback when the phone blocks the clipboard.
- **More:** folded boxes (Campaigns, Earnings with the total in its title, Trending, Settings) instead of one long page.
- All buttons are at least 44px tall.

## Talk to it (voice mode) and the three-tap Add screen

This replaces the Add form described above. The Add tab shows **1. Your video**, **2. Who is it for?**, **3. How many clips do you want?**
and **Make clips**. Ideas, **Tap and talk**, length and captions come after it. Everything else is optional, under **Want something special?**.

- **Tap and talk** uses the browser's own speech recognition (`SpeechRecognition`; Chrome on Android, Safari on iPhone). It is
  free and needs no account. The phone's browser company turns the speech into text (Chrome sends the sound to Google); this
  app only gets the text. Browsers without it hide the button, and the keyboard's microphone does the same job. It is also in
  **Not good**, then **Make a new one**.
- `manual.understand()` reads the sentence (spoken or typed) with plain rules, no AI cost: number of clips, length, campaign
  name, a link, "the caption should say ...". It fills in the form and says back what it understood. The whole sentence also
  goes to Claude as instructions, so nothing is lost if a part isn't recognised.
- The page no longer refreshes itself while a video is picked, a link is pasted or words are waiting to be sent.

## How moments are chosen and cut

1. **Listen and measure.** Speech is transcribed; loudness and movement are measured every half second. Videos over
   `MAX_TRANSCRIBE_MINUTES` are heard around their loudest parts and any time you mention ("at 1:20"), not just the start.
2. **Pick.** A talking video (40+ words a minute) is picked from its words, with marks for loud, most replayed and
   loud-but-wordless parts (laughter, cheering). Anything else (silent, music, gameplay with a few remarks) is picked from
   about 36 still pictures spread over the video, plus its shot changes and liveliest stretches (`ai.pick_visual`). Your
   instructions are followed in both.
3. **Second look** (`ai.check_clips`). Claude sees five frames and the exact words of each rough cut, tightens the start and end
   (at most 8 seconds), scores it again and drops weak ones. A few spare moments are asked for so there is a choice.
4. **Cut.** Starts and ends sit on words or shot changes. Quiet pauses over 0.9 seconds are cut out of talking clips; loud
   ones (a laugh) stay. A few stray words "heard" over music are never burned in as captions.
5. **Say why.** Each clip stores one plain sentence on why it was picked (`clips.why`), shown where you decide.

If Claude can't be reached for the pictures, the liveliest stretches are used instead of even slices. **Cost:** each video now
uses one extra Claude call, and videos without talking use Claude too; both send pictures.

Fixed at the same time: Redo of a silent video made the same clip again; a redone clip with a similar title was dropped as a
repeat and the upload deleted; rejected clips used up the daily limit; a clip could end on a sliver of the next word; a good
moment that ran too long was thrown away instead of trimmed.

## Make it look like another clip (example clips)

On the Add tab, **Make it look like another clip** takes an example: a video file or a link (optional).

- `example.study` measures the example and shows Claude 12 frames of it, once. The result is a small set of settings: words on
  screen (color, size, place, how many, capitals), headline box, framing, picture color, pace, length and the kind of moment.
- **Only the style is used.** The example's footage, words and music never go into a clip, Claude is told not to repeat its words,
  names or claims, and the file is deleted after it is studied. Links are opened without any login. Do not use an example to
  imitate a brand's logo or a person's identity.
- What wins, in order: campaign rules, what you asked for (words or a chosen length), then the example.
- Not copied: fonts, stickers, transitions, zoom effects, sound effects and music.
- The last styles are remembered (`example_looks`); **Same style as last time** uses the newest. Redo keeps a clip's style.
- If a link won't open, the page says so before anything is made. It does not apply when files are mixed into one video.

## Versions

The live server runs **Python 3.11** (see `Dockerfile`). Run the tests with 3.11 before going live: newer Pythons accept code that
3.11 can't start.

## Views the engine can't read

A post whose views can't be read is left out of what the engine learns (it used to count as 0 views) and is tried again for up to
14 days. The last count that was read stays on screen.

## When something goes wrong

- **Claude can't be used** (`ai.trouble`): no credit or a bad key stops automatic runs until **Try again** is tapped (or a new
  video is added); when Claude is busy it retries in about an hour. Neither counts as a failed try, so the video is never deleted.
- **A video that fails by itself** is tried 3 times, then removed, and the page says so.
- Progress is shown as Step 1 to 4 on Home. If fewer clips are made than asked for, the page says why.
- Clips from one video never repeat each other's footage, also after a Redo, and each of them can be redone.
- The screen stays on during an upload and leaving the page asks first. A full disk is reported before the file is saved.
- **Who is it for?** has no default when there is more than one choice, because the wrong campaign means the wrong #ad label.

## Four tabs, one place to decide

This replaces the five-tab layout above.

- Tabs are **Home, Add, Clips, More**. Links waiting to be submitted sit on top of Clips when there are any, and Home asks for each.
- Tapping a clip that needs you opens it on Home (`/?show=<clip id>`), so every clip is approved and posted the same way. Its own
  page (**Caption, download and more**) keeps the rest.
- Posting fits one screen: share, then paste the link. A link from the wrong app or site is refused with what to do instead.
- Posted clips show their views in the list, and the most watched one is marked **Your best**.
- `clip_engine/icon.png` (drawn for this app, no outside license) is the icon for Chrome's **Add to Home screen**.

## Uploads that survive a bad connection, and the new look

- A video starts uploading the moment it is picked, in pieces that grow from 2 to 32 MB (`POST /manual-video/part`). A dropped
  connection waits and carries on. If the page is closed part-way, choosing the same video again within a day carries on where it
  stopped (the phone keeps a fingerprint of the video, not the video). A bar above the tabs shows how far it is. Pieces that are never finished are deleted by the daily cleanup.
- **Who is it for?** and **What do you want?** are buttons to tap; talking and typing still work.
- Words on the clips use Montserrat ExtraBold, shipped in `clip_engine/fonts/` with its license (SIL OFL 1.1), and each group pops in.
- Colours, corners and shadows are set once at the top of `PAGE` in `clip_engine/dashboard.py`, for light and dark phones.

## How clips open

`OPENING_RULES` in `clip_engine/ai.py` is the one place that says how a clip should open. It is used when picking moments from
talking videos, from silent videos, and in the final check, which looks at two frames from the first 2 seconds:

- the most striking picture first, with words that match it; the topic clear at once; then a gap that makes people stay;
- 3 to 5 easy words on screen, no vague teases, nothing the clip doesn't show. Campaign rules and your instructions always win.

The ideas are common short-video practice, written in our own words after studying a public tutorial. None of its text is copied.

## Banners and logos on clips

**More, Campaigns, Banner and logo** (`/look?id=<campaign>`) holds up to 5 pictures or moving banners per campaign (`clip_engine/overlays.py`,
files in `DATA_DIR/overlays/`), so a promo code's banner only goes on that campaign's clips. *My own clips* has its own set.

- png, jpg, webp, gif, mp4, mov and webm. See-through parts are kept and a green background is removed. Short ones repeat to the end.
- They are laid on after cropping, so they are never cut off, and the words move out of their way. The page shows a sample.
- Only new clips get them. A program with one banner per promo code needs one campaign per code.
- **Approved captions** can be one caption with several lines, and can allow the app's own opening words on the video.

## Many clips, choosing and turning down

- **How many:** up to `manual.MAX_VIDEOS` (50) clips from one video, with no daily limit on videos you add. A long video is searched in equal
  stretches (`moments.parts`) so clips come from all of it, and the second look takes 8 cuts at a time. If the server restarts halfway, only the
  clips still missing are made. Fewer are made when the video doesn't have that many different moments. Speech is heard in full up to
  `MAX_TRANSCRIBE_MINUTES` (60); beyond that, the loudest parts are.
- **Hooks** (`clip_engine/hooks.py`): each clip comes with up to three. Tap another, type your own, or turn them down (with a reason or none) for three
  new ones. The clip's first 3 seconds are kept without a hook (`clips/head-<id>.mp4`), so a change takes seconds and leaves any voice alone.
- **Caption:** can be changed on the clip's page until it is posted (`pipeline.change_caption`). Campaigns with approved captions only take those, word for
  word; other paid campaigns get their required tags and ad label put back if they were left out.
- **Turning down:** a clip, its hooks and its narration can each be turned down with a reason. Reasons for clips (`clips.reject_why`) go into every
  later choice through `pipeline.track_record`; reasons for narration go into later scripts through `narrate.lessons`.
- **Check your clips** (`/quick`) lists every waiting clip on one page to keep or turn down one after another.
- **Rule check** (`clip_engine/checks.py`): each campaign clip is measured (frame rate, sound, banner or logo, required caption words), and Claude compares
  stills, caption and voice with the campaign's rules. It warns and never blocks, and it can miss things: the owner decides.
- **First 5 seconds:** the same check judges the start of every clip, your own included, and says what would fix a weak one. In a before-and-after the
  before is kept to `media.BEFORE_SEC` (4) seconds, so the change comes before people leave.
- **Sharpness:** a source video under `checks.MIN_SIDE` (700) pixels across gets a warning.
- **60 FPS:** when the video has it, the clip keeps it. A 30 FPS video is never faked up to 60.

## Last touches and the score

Just before a Short is made, Claude looks at the exact cut (`ai.finish`, one more call per clip) and adds what the paid clipping apps add:

- **Score out of 100**: 45% start, 35% how well it holds, 20% payoff. The best clip is shown first. It is Claude's guess, not a promise of views.
- **Quick zooms** on the big moments, at least 3 seconds apart (not in the two-person layout). Words, banners and logos don't move.
- **Strong words in green** in the captions, and every "um" and "uh" cut out of talking clips (not with an example clip whose pace is slow).
- **A better hook** when the first one is weak; the old one stays as another choice.
- **A call to action** for the last 2.5 seconds, only when the campaign allows added words and the clip is 8 seconds or longer. It never uses a code or an offer that isn't in the rules.

If this step fails, the clip is made without it.

Every short made for a paid campaign also shows **#Ad** on the left for its first 5 seconds (`campaigns.on_screen_label`), and a clip whose caption
doesn't say it is an ad gets a warning. Content Rewards asks for both: https://contentrewards.com/ftc-compliance. Your own clips get neither,
and a campaign that allows no added words on the video gets only the warning.

## Narration

On a clip that hasn't been posted, **Add narration** puts a voice over it (`clip_engine/narrate.py`, `clip_engine/speech.py`): one of four computer
voices or the owner's own recording. The words can be typed, spoken, or written by Claude from stills of the clip; nothing is added until the
owner taps **Add it to the clip**.

- Runs on this server in its own process (`python -m clip_engine narrate <clip> <write|make|hook|hooks>`). The voice (about 95 MB) downloads on first use.
- The clip's own sound drops while the voice talks, and the words show as captions in time with it.
- The clip without narration is kept until its video is deleted, so narration can be changed or taken off.
- Campaign clips need **A voice over the video is allowed** ticked on the campaign. It is off by default.
- Clips with a computer voice remind the owner to turn on the app's AI-generated label.
- Needs `espeak-ng` and `ffmpeg` installed (the Dockerfile does it).
