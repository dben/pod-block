# pod-block web app

The web app follows feeds, cuts the repeats the detector finds out of the
episodes you pick, and serves the cut episodes as private podcast feeds.
This file covers what it does, how it's built, and what could come next.
`README.md` is the getting-started guide, `HOW-IT-WORKS.md` covers the
detector, and `CLI.md` the command line.

## Contents

- [Settings](#settings)
- [Features](#features)
  - [Podcasts and feeds](#podcasts-and-feeds)
  - [The episode list](#the-episode-list)
  - [Processing an episode](#processing-an-episode)
  - [The episode page](#the-episode-page)
  - [The timeline editor](#the-timeline-editor)
  - [Chapters and transcripts](#chapters-and-transcripts)
  - [Captions](#captions)
  - [Captions with OpenRouter](#captions-with-openrouter)
  - [A Whisper of your own](#a-whisper-of-your-own)
  - [Intro and outro phrases](#intro-and-outro-phrases)
  - [Missing from the transcript](#missing-from-the-transcript)
  - [Ads found by reading](#ads-found-by-reading)
  - [Filters](#filters)
  - [Private feeds](#private-feeds)
  - [Grabs](#grabs)
  - [Retention](#retention)
  - [On demand](#on-demand)
  - [Show settings](#show-settings)
  - [Users and logins](#users-and-logins)
  - [The API and podcast requests](#the-api-and-podcast-requests)
  - [Jobs, Downloads and Timings pages](#jobs-downloads-and-timings-pages)
- [Design](#design)
  - [Decisions](#decisions)
  - [Stack](#stack)
  - [How it fits together](#how-it-fits-together)
  - [Code layout](#code-layout)
  - [Data model](#data-model)
  - [Routes](#routes)
  - [Look and feel](#look-and-feel)
  - [Writing](#writing)
- [Future features](#future-features)

## Settings

Two paths, each its own volume in Kubernetes:

| Env var | Default | Holds |
| --- | --- | --- |
| `PODBLOCK_DATA_DIR` | `./podblock-data` | `podblock.sqlite` and fingerprints (small; back this up) |
| `PODBLOCK_MEDIA_DIR` | `$PODBLOCK_DATA_DIR/media` | original and cut episode audio (large, can be lost) |

Others:

| Env var | What |
| --- | --- |
| `PODBLOCK_API_KEY` | fixed login key; when unset, one is made on first start, its hash stored, and the key printed to the log once |
| `PODBLOCK_SECRET_KEY` | signs session cookies; made and stored on first start when unset |
| `PODBLOCK_SECURE_COOKIES` | `true` to send the session cookie over HTTPS only; set it behind TLS |
| `PODBLOCK_PUBLIC_URL` | base URL for links in the private feed, e.g. `https://pods.example.com`; falls back to the address the request came to |
| `PODBLOCK_WORKERS` | threads running jobs (default 1). Fingerprinting takes about 0.3 GB and one core per thread |
| `PODBLOCK_WHISPER_URL`, `PODBLOCK_WHISPER_MODEL` | an OpenAI-compatible server's address, up to `/v1`, and the Whisper to ask it for; with both, downloads without a timed transcript get captions (see [A Whisper of your own](#a-whisper-of-your-own)). OpenRouter can be used instead, from the Account page |
| `PODBLOCK_WHISPER_KEY` | its key, if it needs one |
| `PODBLOCK_CAPTION_WORKERS` | captions jobs at once (default 1) |
| `PODBLOCK_LLM` | the language model that reads captions for ads: `chatgpt`, `endpoint`, `codex` or `none`. Unset, it is `endpoint` once the two below are set, else `chatgpt`, which does nothing until the admin signs in (see [Ads found by reading](#ads-found-by-reading)) |
| `PODBLOCK_LLM_URL`, `PODBLOCK_LLM_MODEL` | an OpenAI-compatible server's address, up to `/v1`, and the model to ask there. For `codex` and `chatgpt`, the model is optional; set, it overrides the one picked on the Account page |
| `PODBLOCK_LLM_KEY` | its key, if it needs one |
| `PODBLOCK_LLM_EFFORT` | how hard the model should think, e.g. `low`. Optional; set, it overrides the level picked on the Account page. An OpenAI-compatible server is sent it as `reasoning_effort`, and only when it is set |
| `PODBLOCK_JOBS` | where jobs run: `process` (default, a `podblock worker` that `serve` starts), `threads` (inside `serve`) or `none` (run `podblock worker` yourself; only one may run) |
| `FORWARDED_ALLOW_IPS` | Uvicorn's own: which proxies to trust for `X-Forwarded-*` headers; set it to the ingress's address range |

The image (`Dockerfile`) is `python:3.12-slim` plus ffmpeg, runs as uid
1000, and starts `podblock serve --host 0.0.0.0 --port 8000`. The database
runs in WAL mode so pages can read while the worker writes. For running it
on Kubernetes, with backups and upgrades, see `deployment/README.md`.

## Features

### Podcasts and feeds

- **Adding.** Add a feed by RSS URL, or search Apple's podcast directory
  from the same box. The app fetches the feed and stores the show's
  metadata (title, author, description, artwork, link, language,
  categories, explicit flag) and every episode. Feeds over 64 MB, and pages
  that aren't RSS, are refused with a reason.
- **Home page.** A card per podcast, with how much has been cut and its
  ready and cleaned-up counts. Under the heading, a small bar shows how much
  of the media volume the downloads take, with the free space; for the
  admin it links to the Downloads page.
- **Show page.** A header built from the feed: artwork (also blurred behind
  the header), author, title, episode count, categories, description (three
  lines, then "More"), Subscribe, Refresh and Website, when the feed was
  last checked, the last error, and how much has been cut.
- **Tabs.** Below the header: Episodes, Private feed, Filters and Settings
  (`?tab=`). Links land on the tabs with `#tabs`, so a phone needn't scroll
  past the header again. Only the open tab is rendered.
- **Refreshing.** By hand, and in the background when due (every 60 minutes
  by default, set per podcast). Refreshes send the last ETag and
  Last-Modified, so an unchanged feed costs one short request.
- **Episodes that leave the feed.** The app keeps its own copy of each
  episode's metadata, including the raw `<item>` XML. An episode that
  leaves the feed is deleted unless it was ever downloaded or the detector
  knows it (fingerprint, block matches or report). Those stay, marked "No
  longer in feed", and lose the mark if they return. A refresh that finds
  no episodes at all deletes nothing.
- **Feeds that move.** A permanent redirect (301 or 308) or
  `itunes:new-feed-url` updates the stored address, unless another podcast
  has it already.
- **New show defaults.** The home page and directory use these when adding
  a feed for the first time. With just repeat detection, automatic downloads
  start immediately. If a transcriber is configured, the admin must first
  save an automatic option on the home page. This applies to everyone.
  Audio may go to a paid transcriber. Model checks also send the captions
  and titles to the model. Re-adding a show preserves its settings.
- **Automatic downloads.** The initial batch takes up to four recent
  episodes with audio, skipping processing filters. Later refreshes queue
  at most five new episodes each. Manual mode leaves the choice to you.
- **Removing.** The admin's, at the foot of Settings. It asks first and says
  what happens: episodes never downloaded are deleted; downloaded ones, and
  the blocks learned from the show, stay (blocks may be ads other shows
  share). The podcast is hidden and no longer refreshed; adding the same
  feed again brings it back.

### The episode list

- **Rows.** Artwork, title, date, length, season and episode number,
  trailer and bonus badges, and two lines of show notes as plain text.
  Newest first, or oldest first if set per podcast. 50 at a time, with the
  next 50 loading as "Load more" scrolls into view (a plain link without
  JavaScript). Search by title as you type.
- **States.** Each row shows where its episode is: Queued, what it is doing
  ("Downloading 45%", "Fingerprinting", "Cutting"), Ready with the cut
  length, Failed, or Cleaned up with the date. A row being processed
  refreshes itself every 3 seconds.
- **Lists.** Three tabs: All, Archived, and Filtered (when a filter hides
  anything). Downloaded, Grabbed and Cleaned up are toggles beside them
  that narrow whichever tab is open, alone or together, so "archived and
  downloaded" is one view. Each click moves a toggle on: off, then only
  those episodes, then none of them ("Not cleaned up"), then off again.
  Each is in the address (`?view=archived&downloaded=1`,
  `?cleaned=hide`), so the back button and bookmarks work; the old
  `?view=downloaded` and `?view=grabbed` still do. Tab counts follow the
  toggles.
- **Selecting.** Each row's artwork is its checkbox: click it to select,
  shift-click another to select everything in between. While anything is
  selected, a click anywhere on a row toggles it too. Esc clears. On touch
  screens, tap the artwork or press and hold a row; while selecting, a tap
  toggles and a second press and hold selects the range since the last one.
- **The selection bar.** It rises while anything is selected, with the
  count, select-all, Download, Keep, Archive (or Unarchive) and Clear.
  Archiving is per user and takes the rows out without a page load, with
  Undo in the toast; the Archived tab brings episodes back.
- **Row buttons.** A download button ("Download and cut", or "Download
  again" once cleaned up or after a failure); a spinner takes its place
  while queued or running, and a tick once ready. Its menu has "Process
  again", Keep and "Archive this and older".

### Processing an episode

- **The job.** Downloading an episode queues a job: download, fingerprint,
  compare with nearby episodes, build the report, render the cut audio.
  Episodes already ready or queued are skipped; "Process again" redoes a
  ready one, reusing its download.
- **Companions.** When the show has fewer than 4 fingerprinted episodes,
  the job takes the episodes after the chosen one until it has 4, then
  older ones if the feed runs out. They are fingerprinted first and
  compared as one group, then each is reported and rendered like a chosen
  one. If the job fails or is cancelled, companions not yet ready go back
  to rest quietly.
- **One job per episode.** However many workers there are, only one job
  works on an episode at a time. A running job holds its episode and the
  ones it took along (`episodes.held_by`); a job asked for one of those
  meanwhile (a re-cut, say) waits in the queue until it is let go, and the
  other workers take the next job instead. An episode has at most one job
  waiting. The episode's state can't decide this, as a job moves it back
  and forth as it goes.
- **What's cut.** Every section the report lists, every section cut by
  hand, and the cuts from phrases, from the transcript check and from ads
  found by reading. Up to 4 seconds of new audio between two repeats is cut with them (set per
  podcast, 0 to 120 seconds), so a cut never leaves a scrap of sound
  between two others, and a new ad between two known ones goes too.
- **Cut audio.** It keeps the source format (MP3, AAC in M4A, Opus, Vorbis;
  anything else becomes MP3) at the nearest standard bitrate, with a 40 ms
  fade either side of each join. Tags and cover art are copied. Kept
  stretches under a second between two cuts go too.
- **Re-cuts.** An ad or phrase change uses the saved repeat report. A
  transcript comparison or a change to known repeats refreshes that report
  without learning more blocks. A background job checks older episodes of
  the show against newly learned blocks. Only matches need another scan.
  The last successful cut stays in the feeds during an update. If the
  stretches kept and chapters are unchanged, the audio file stays as it is.

### The episode page

- **Layout.** The status (queued and running ones update themselves), a
  player and a download for the cut file, and how much was cut, with the
  show notes beside it (below it on a phone). The timeline runs across the
  full width below.
- **Captions under the player.** An episode with a timed transcript (its
  feed's, or captions pod-block made) shows it under the
  player as it plays, moved to fit the cut: the line being said, and the
  one before it, dimmed. Each line names who says it when the transcript
  does. The Captions button hides them, and the browser remembers that.
- **Transcript card.** Below the timeline, folded. Opening it loads the
  same captions in paragraphs by voice; on a ready episode each
  paragraph's time plays from there.

### The timeline editor

- **What it shows.** For a ready episode, the whole episode: the waveform,
  each cut section drawn on it in its type's colour, the bumpers around ad
  breaks as darker bands, a time ruler, and a strip above with the whole
  episode and a box for the part in view (drag it to move). Zoom with −,
  Fit and +, or ctrl/⌘ and the wheel. Below it, a card per section with
  the same controls.
- **Waveform.** Worked out once on the server (loudness in dB, ten values a
  second) and saved under `media/peaks/`, so the browser never decodes the
  audio. The canvas only ever covers what is in view, so zooming into a
  long episode stays smooth.
- **Labels.** Two rows above the waveform: a dropdown where there is room,
  a small icon for the type where there isn't (click it to zoom in), else
  nothing; the selected section gets room first. Play buttons sit under
  each section when there is room. The cards always have it all.
- **Phones.** The same timeline, horizontal and fitted to the screen, with
  the cards below. Vertical was ruled out: dragging to mark a section and
  dragging to scroll the page would fight.
- **Playing.** Click the waveform to play the original from that point, or
  a section's play button (under it, or on its card) to play from two
  seconds before it to its end, where playback stops. While it plays, both
  of its buttons turn to Pause; pressing one again pauses, and the next
  press plays on from there. The main play button and the space bar play on
  with no end. "Skip cuts" jumps over everything that would be cut, unsaved
  changes included, to hear the joins.
- **Changing a section.** Set it to Intro, Outro or Keep (this show), to
  Not a repeat (every show), or back to how it was found (see
  [Decisions](#decisions) for which blocks take it). Other ready episodes
  the blocks play in are cut again: this show's, or every show's for Not a
  repeat. Keep on an ad break keeps its bumpers too, so the break stays.
- **Custom sections.** Sections of this show's own types, and blocks marked
  by hand, show a "Custom (this show)" pill. Remove puts a section back as
  it was found; Delete deletes a block marked by hand. Kept sections stay
  on the timeline, in grey, and aren't cut.
- **Not a repeat.** These matches aren't on the timeline, since they aren't
  part of the episode's cuts. When an episode has any, a collapsed "Not a
  repeat" list under the sections shows them, each with "Cut again". A
  section set to Not a repeat moves there at once, with Undo, before it is
  saved.
- **Adding a section.** Drag across the waveform (even over a section
  already there), or on a phone tap "Add section" at the player's place.
  Drag its edges, or type times and nudge them a second at a time or set
  them to the player's place. Choose to cut it here only, or to catch it in
  this show's other episodes too (saved as a Local, Intro or Outro block of
  this show, and its other ready episodes are checked again). Hand-cut
  sections can be put back.
- **Cuts from phrases, transcripts and reading.** Shown as Intro (phrase),
  Outro (phrase), Not in transcript, and the kind of ad with "(read)"; see
  the sections on each below.
- **Saving.** Nothing is written until Save, in a bar that counts the
  unsaved changes; Discard puts it all back, and leaving the page asks
  first. Saving queues an `edit` job; the episode page shows it working and
  reloads when done. The old cut file is served until the new one replaces
  it. Episodes whose cut would come out the same aren't cut again.

### Chapters and transcripts

Chapters and transcripts are moved to fit the cut
(`podblock/app/chapters.py`).

- **Reading them.** The first time an episode is cut, its chapters are
  read: the feed's `podcast:chapters` JSON, else its inline
  `psc:chapters`, else the ones in the audio file. Its timed transcripts
  (`podcast:transcript` as WebVTT, SRT or JSON) are saved under
  `media/transcripts/`. Transcripts with no times (HTML, plain text) are
  left out.
- **Moving them.** A time in a kept stretch moves back by everything cut
  before it; a time inside a cut moves to the join; a chapter or cue left
  with nothing (a sponsor chapter, an ad read) goes.
- **Chapters at the joins.** Each join gets a chapter saying what was cut
  and how much: "1:32 ad break cut", or, inside a chapter of the source's,
  "Interview (after 1:32 ad break cut)". An episode with no chapters of its
  own gets a "Start" chapter before its first cut. The chapters are written
  into the cut file (ID3 chapters in MP3, chapters in M4A and Ogg) and
  served beside it. Episodes cut before this get chapters in their feed at
  once, worked out from their report, and in the file when next cut.

### Captions

With a transcriber, an episode left with no timed transcript gets a
`captions` job as soon as the publisher’s transcripts have been checked, alongside fingerprinting (`podblock/app/captions.py`). That is
[OpenRouter](#captions-with-openrouter), or
[a Whisper of your own](#a-whisper-of-your-own).

- The job sends the download in pieces of up to 5 minutes, split where it is
  quietest (`podblock/app/transcriber.py`), and asks a busy transcriber again.
- Each piece's answer is kept under `caption-pieces` in the data folder until
  the episode's captions are saved. A job cut short by a restart carries on
  from the piece it was on, and so does Retry after a failure, for a week.
- What comes back is saved as WebVTT, `rel="captions"`, among the episode's
  transcripts, so it is shifted and served like a feed's own.
- It names its episode in its payload rather than holding it, so the
  episode stays ready and editable meanwhile. Captions jobs take worker
  threads of their own (`PODBLOCK_CAPTION_WORKERS`).
- "Keep new episodes out of the feeds until their captions are done" (on for the
  automatic transcript option without model checks) holds each new episode from its first cut
  until its captions are made, and until any cut they bring about is. Captions
  that fail or are cancelled let it in without them, and so do 24 hours. An
  episode that needs none, as its feed's transcript will do, isn't held, nor
  is one that was already out. The web app shows it throughout, marked Held
  for captions.
- Each word's time is saved beside the captions too, for intro and outro
  phrases.

### Captions with OpenRouter

The admin's Account page takes an [OpenRouter](https://openrouter.ai) API key,
and captions are then made with a hosted Whisper
(`podblock/app/openrouter.py`, `podblock/app/transcriber.py`).

- **Which is used.** OpenRouter, once there is a key. Where
  `PODBLOCK_WHISPER_URL` is set too, the card has a menu to go back to that
  server and keep the key.
- **The model.** Whisper Large V3 Turbo to begin with: the cheapest, and as
  good at when words are said. The card lists OpenRouter's other Whispers.
- **Who runs it.** OpenRouter passes the audio to another company. DeepInfra is
  asked first: in tests with turbo it cost least and timed words best, where
  others sometimes started a word with the music before it. OpenRouter picks
  another if it is down or doesn't have the model.
- **Where the key is kept.** In `openrouter.json` in the data folder, which
  only the app's user can read. Leave it out of backups others can read. Set a
  limit on the key at OpenRouter to cap what it can spend.

### A Whisper of your own

Any server with OpenAI's transcription API will do, such as
[speaches](https://speaches.ai), and other apps can use the same one.

```sh
docker run -d --name whisper --network pods -v whisper-models:/home/ubuntu/.cache/huggingface/hub \
  ghcr.io/speaches-ai/speaches:latest-cpu
# once: speaches only uses models it has been told to fetch
docker exec whisper curl -X POST localhost:8000/v1/models/deepdml/faster-whisper-large-v3-turbo-ct2
```

| pod-block | |
| --- | --- |
| `PODBLOCK_WHISPER_URL` | `http://whisper:8000/v1` |
| `PODBLOCK_WHISPER_MODEL` | `deepdml/faster-whisper-large-v3-turbo-ct2` |

To share it with [Silo](https://github.com/Silo-Server/silo-server), add it
there under AI Services as a speech-to-text provider, with the same address
and model.

- It is sent up to 5 minutes at a time, so another app waits for a piece and
  not for a whole episode.
- Leave `PODBLOCK_CAPTION_WORKERS` at 1, unless it has cores to spare.

### Intro and outro phrases

A podcast can list phrases that end its intro and phrases that begin its
outro (`podblock/app/phrases.py`), in its Settings tab.

- An episode with a timed transcript is searched for them each time it is
  cut, ignoring case and punctuation.
- An intro phrase heard in the first third cuts from the start through its
  first hearing. An outro phrase heard in the last third cuts from its last
  hearing to the end. Hearings under 20 seconds apart count as one, so a
  chant repeated is cut whole.
- A phrase between slashes is a regular expression over the same
  lower-case words, matching whole words and at most 30 at a time.
- Captions place the cut between words. A feed's transcript, timed by cue,
  places it by where the words fall in their cue.
- Captions arrive after the first cut, so hearing a phrase in them queues
  the episode to be cut again. Saving new phrases queues the ready episodes
  they cut differently.
- The timeline shows these cuts as Intro (phrase) and Outro (phrase),
  changed only through the phrases.

### Missing from the transcript

Shows with inserted ads usually make their feed's transcript before the
ads go in (`podblock/app/missing.py`).

- **When it runs.** With the transcriber set, a show whose feed has
  transcripts has each download transcribed too. A checkbox in its
  settings turns this off; it shows only when the feed lists transcripts
  (in its newest 20 items) or the check was turned on.
- **What's cut.** The two transcripts are lined up word for word. Speech
  heard with nothing for it in the feed's transcript, or audio that runs on
  much longer than the transcript does between the same two words, is cut
  when it lasts 20 s or more.
- **Breaks.** A break found from bumpers that is mostly what the transcript
  has is dropped, but only once the transcript is known to leave ads out.
- **Serving.** The download's captions are served in place of the feed's
  transcript, whose times run behind after each ad. The feed's stays on
  the episode to check against.
- **On the timeline.** These cuts show as Not in transcript, each with
  Don't cut this, kept for that episode. Chapters call them ad breaks.

### Ads found by reading

A fingerprint finds an ad once it has played before, so a new ad, or one
the host words afresh each week, is missed. A language model can find those
by reading the captions (`podblock/app/reading.py`, `podblock/app/ad_job.py`).

- **Turning it on.** New shows inherit the admin’s choice. With a model (ChatGPT signed
  in to, or `PODBLOCK_LLM_*` set) and a transcriber, a show's settings have "Cut ads a
  language model finds in the captions". From then on each new download is
  read. Episodes downloaded before aren't, unless you press "Read them all"
  there, or "Read for ads" on an episode's page.
- **What is sent.** The show's name, the episode's title and the words of
  its captions, as numbered lines. No addresses, notes, users or audio.
- **When it runs.** The episode is cut and ready first. Then an `ads` job
  reads its captions, made from the download even when the feed has a
  transcript, as the feed's can leave the ads out. What it finds is saved on
  the episode, which is queued to be cut again. Later cuts use the saved
  finds and ask nothing. The job has a thread of its own, so downloads and
  cutting don't wait for it.
- **What's cut.** Inserted ads, ads the host reads, promos for other shows
  and the show's own plugs. "Leave in promos…" leaves the last two. Ads
  back to back (under 10 seconds apart, with nothing said between) are cut
  with the gap between them. An ad starts at its first word, so music
  before it can stay in, unless another cut covers it.
- **Too much.** When over 25% of an episode is marked, or one ad over 5
  minutes, none of that answer is cut. The episode's page says so, and the
  timeline shows what was marked in grey. In the 10 episodes this was tried
  on, the most was 12%, and the longest ad 2 minutes 23 seconds.
- **On the timeline.** Each shows its kind and the model's reason, with
  Don't cut this. That holds when the episode is cut or read again, even if
  the ad's edges come out a little different.
- **When it fails.** The episode stays out with its usual cuts. It is tried
  again after 5 minutes, 30 minutes, 2, 8, 24 and 48 hours, then given up;
  the episode's page says why, with Read again. A used-up allowance stops
  every episode for an hour at a time.
- **Holding new episodes.** An app may fetch an episode before its ads are
  out. "Keep new episodes out of the feeds until they've been read" (on with
  automatic model checks) holds each new one until it has been read and cut, or for 3 hours
  from its first cut, whichever is sooner. Giving up or cancelling lets it
  out too. Only new episodes are held, never one that was already out.
- **Another download.** Finds belong to the file they were made from. When a
  download turns out to be a different file, they go with the kept ones, and
  it is read again. An answer that arrives about a replaced file is dropped.
- **Saved answers.** The model's answers are kept under `ad-answers` in the
  data folder, so a job cut short doesn't pay for the same question twice.
  Read again asks afresh.
- **The models.** `chatgpt` is the admin's ChatGPT plan (next section).
  `endpoint` is any OpenAI-compatible server. `codex` is the
  [Codex CLI](https://github.com/openai/codex), installed and signed in where
  the worker runs; the image doesn't have it. `podblock ads` tries any of them
  on episodes you choose and cuts nothing (see [`CLI.md`](CLI.md)).

### Signing in with ChatGPT

The admin's Account page signs in to ChatGPT, so that reading captions uses
that account's plan, with no API key (`podblock/app/chatgpt.py`). It is
OpenAI's [Sign in with ChatGPT for open-source
apps](https://developers.openai.com/siwc/token-sharing-open-source), which is
in preview and may change.

- **Coming back.** ChatGPT sends the browser to 127.0.0.1 and nowhere else.
  Opened at `http://localhost` or `http://127.0.0.1`, pod-block gets it
  there. Opened anywhere else, the browser ends on a page that can't load, and
  its address is pasted into the Account page, within 15 minutes.
- **What it allows.** Asking models on the plan, and seeing the account's name
  and email address. Your chats aren't part of it. Questions are sent with no
  tools, and with storing them turned off.
- **Whose plan.** One account for the whole pod-block. Any user can turn
  reading on for a show, and it all counts against that plan. ChatGPT's
  [usage settings](https://chatgpt.com/settings/usage) show it. At the plan's
  limit, reading stops for an hour at a time.
- **The model.** The account's newest Luna to begin with, a light model, as
  finding ads doesn't take a bigger one. The Account page has the rest.
- **Reasoning.** How hard the model thinks: low to begin with. The Account
  page lists the levels the model has, or low, medium and high if OpenAI
  doesn't say. Higher ones use more of the plan. A model without the level
  picked uses low.
- **Where it's kept.** In `chatgpt.json` in the data folder, which only the
  app's user can read. Anyone with that file can use the plan through it, so
  leave it out of backups others can read; without it, you sign in again.
- **When it ends.** It is renewed as it's used. A month unused, or
  disconnected in ChatGPT, it ends: the Account page says so, and episodes
  waiting to be read are tried again once you sign in.
- **Signing out.** Has OpenAI end the sign-in and deletes the tokens. Nothing
  more is read until you sign in again.

### Filters

- **What a filter is.** A regular expression matched anywhere in an
  episode's title, ignoring case, for one podcast or for all of them. It
  hides matching episodes from your lists (and from the counts on the home
  page); a Filtered tab lists them. Bad patterns, and ones that match every
  title, are refused. The Filters tab says how many of the podcast's
  episodes each filter matches.
- **Filter from processing.** Hides a filter's episodes from everyone and
  keeps them out of finding repeats. It's for compilation, "best of" and
  rewind episodes, which replay whole earlier episodes and would otherwise
  look like one long repeat. Such episodes never download on their own,
  are never taken along as comparison episodes, and are never compared
  with. Downloading one by hand still works: it is cut using repeats found
  elsewhere, and nothing is learned from it.
- **Unlearning.** When an episode the detector already learned from is
  filtered from processing, an `unlearn` job forgets what it taught. Every
  block not typed by hand that, leaving filtered episodes out, plays in
  fewer than two episodes is deleted, and the ready episodes that played
  one are cut again. Its comparison records go too, so taking the filter
  away lets it be compared afresh.
- **Who sees what.** Your filters are yours; anyone sees everyone's filters
  from processing, with who added them. Only the owner or the admin
  removes a filter.

### Private feeds

- **Each podcast's feed.** Each user gets a feed of each podcast, at
  `/p/<token>/feed.xml` with a random token of their own (128 bits,
  URL-safe), made the first time they open the show page. It lists ready
  episodes with their cut audio on disk, newest first, except the ones that
  user archived or that a filter hides from them. The Private feed tab
  shows the address with Copy and a QR code (made on the server with
  `segno`).
- **The omni feed.** Each user also gets one at the same kind of address:
  every ready episode of the podcasts on their home page, newest first,
  without the ones they archived or filtered. Its channel is pod-block's
  own ("Pod Block Omni Feed", the logo in `static/omni.jpg` as artwork,
  `itunes:block` and `podcast:locked`). Each item has the show's name
  before its title ("Show: Episode"), the show as `itunes:author`, and the
  show's artwork when the episode has none. Guids are the store's, which
  are unique across shows. The "Omni feed" button on the home page opens
  its address and QR code.
- **By download date.** Each feed, the omni feed too, has a second address,
  `downloaded.xml` in place of `feed.xml`, with the same episodes newest
  downloaded first. Apps sort by `pubDate`, so there each item's `pubDate`
  is when its episode was downloaded and first cut (`ready_at`). The feed
  panel has a switch, "By release date" or "By download date", that picks
  which address and QR code it shows.
- **What changes in the XML.** A feed keeps the show's channel and each
  episode's `<item>` as the source had them (`podblock/app/private_feeds.py`),
  with these changes:
  - the enclosure points at the cut file with its length and type, and
    `itunes:duration` is the cut length;
  - `podcast:chapters` and `podcast:transcript` point at our copies, moved
    to fit the cut; the source's chapters, other transcripts and soundbites
    go, as their times no longer fit;
  - every other link to the uncut audio goes (`media:content` for audio,
    `podcast:alternateEnclosure`), since some apps play those instead;
  - `itunes:new-feed-url` goes, as it would send apps back to the source;
  - `atom:link rel="self"` points at the private feed, and `itunes:block`
    asks directories not to list it;
  - items with no artwork get the show's;
  - every feed says what made it (`generator`) and when it last changed
    (`lastBuildDate`, the newest processing time, so the ETag holds steady
    between changes).

  Namespace prefixes are kept as the source wrote them, and guids stay the
  source's.
- **Audio and extras.** Each episode's audio is at `/p/<token>/<key>.<ext>`,
  where the token is the feed's own, so each fetch says whose it is (see
  [Grabs](#grabs)), and the key is the one its files are named by. Its
  chapters are at `/p/<token>/<key>.chapters.json`, and its transcripts at
  `/p/<token>/<key>.transcript.<vtt|srt|json>`. Byte ranges, `HEAD`, `ETag`
  and caching headers come with the audio; the feed itself answers
  `If-None-Match` with 304. Audio links from before feeds carried their own
  token used the podcast's (`podcasts.public_token`); those still work, and
  count for nobody.
- **New address.** "Make a new address" gives your own feed, or your omni
  feed, a new token after a confirmation. The old address stops working at
  once, and so do the audio links that came through it.
- **Not found.** Unknown tokens, and podcasts removed in the app, get a
  plain "Not found" that says nothing more.
- **Links.** Feed links use `PODBLOCK_PUBLIC_URL`, else the address the
  request came to. Behind a proxy, set one or the other
  (`FORWARDED_ALLOW_IPS`), or links will point at the inside address.

### Grabs

A grab is a user getting an episode (`podblock/app/grabs.py`, table
`grabs`).

- **Through a feed.** Every time a user's podcast app fetches an episode
  through their private feed or omni feed, it counts toward a grab by that
  user. Apps fetch audio in pieces, some stream while a download runs
  alongside, and a seek is another request; so a hit within 10 minutes of
  the last one, or one that starts partway into the file, adds to the grab
  before it. A `HEAD`, and the chapters and transcripts, count for nothing.
- **On the page.** Playing an episode on its page counts once its player has
  played the longer of 5 minutes and 5% of it (or 90% of an episode shorter
  than 5 minutes); seeks don't add to the time. The timeline's player is
  for editing and doesn't count. The page's Download button counts too.
- **Where they show.** Each row in the episode list, and the episode page,
  shows "Grabbed" (with "×2" and so on) for your own grabs, with when you
  last did in its tooltip. The Grabbed toggle lists the episodes you
  grabbed. The Users page counts each user's grabs.

### Retention

- **The clock.** Downloads are cleaned up a set time after the episode was
  last processed (made ready, processed again, or cut again after timeline
  changes) or grabbed by anyone, whichever is later (default 7 days, set
  per podcast; 0 keeps them for good).
  Downloads that never became ready (failed jobs, companions of a cancelled
  one) go on the same clock.
- **What goes.** The download, cut file, waveform and the feed's
  transcripts (and the next download looks for chapters and transcripts
  again). The episode's metadata, report, hand-cut sections and the ads found
  by reading stay.
  Captions pod-block made stay a year longer, with their word times, so the next download doesn't need transcribing
  again. The episode shows as "Cleaned up" with the date and leaves the
  private feed, unless the show keeps cleaned-up episodes in the feed (see
  [On demand](#on-demand)).
- **Download again.** It brings a cleaned-up episode back, cut the same
  way, as long as the new file is the old one byte for byte (by SHA-256). A
  show that puts its ads in as each download is made sends a different file
  each time, and everything after a changed ad moves. Then the episode is
  worked on afresh: it is fingerprinted and compared again, its hand-cut
  sections, kept stretches and the ads read in it go, and it is transcribed again
  (`podblock/app/processing.py`).
- **Episodes nobody wants.** Once everyone who has the podcast on their home
  page has archived an episode or filters it out, its files go a day after
  it was last processed or grabbed (the day leaves time to play one
  downloaded from the Archived tab), even if the podcast keeps downloads for good. Kept
  episodes still stay, and a podcast nobody has on their home page is left
  to the normal clock. Leftover downloads of such episodes go at once. The
  check runs every minute in the background (`podblock/app/retention.py`).
- **Keep.** Per user; it stops an episode from being cleaned up while
  anyone keeps it. It's in each row's menu, in the selection bar, and on
  the episode page. Kept and ready episodes keep their fingerprints too.
- **Where it shows.** Ready rows say "Cleaned up in 5 days"; the episode
  page gives the date, with Keep beside it. Cleaned-up episodes show dimmed
  in the list, under the Downloaded toggle (everything downloaded at some
  point), and on their own under the Cleaned up toggle. A note above the
  list counts them, with "Show them" and "Archive them all";
  the home page has an "Archive N cleaned-up episodes" button across your
  podcasts.
- **The detector's clean-up.** Once a day: fingerprints no longer in use go
  after 30 days, blocks not heard in 90 days (unless typed by hand),
  bumpers after a year. Fingerprints of ready and kept episodes are marked
  fresh first, since the detector ages them by file time. Audio the CLI
  downloaded is left alone.

### On demand

With "Leave cleaned-up episodes in the feed" on in a show's settings
(`podcasts.on_demand`), its cleaned-up episodes stay in private feeds and
the omni feed while they still have captions pod-block made
(a year after clean-up). Their items carry the last cut's length and
duration, with no chapters or transcripts until they're cut again.

When a podcast app fetches one, it is queued to be downloaded and cut again
("Fetched through a private feed"), and the request waits up to 40 seconds
for it. The saved captions mean it isn't transcribed again. If it's ready
in time the app gets the audio; if not, a 503 with `Retry-After: 60`, and
the next try waits again. While it is being cut it stays in the feed. A
`HEAD` queues it without waiting. A show without a transcriber has no
captions, so nothing stays.

### Show settings

The Settings tab, shared by everyone who follows the show:

| Setting | Default |
| --- | --- |
| Clean up downloads after | 7 days (0 keeps them for good) |
| Check for new episodes every | hour (15 minutes to a week) |
| Combine repeats less than | 4 seconds apart (0 to 120) |
| Longest ad break | 8 minutes |
| List episodes | newest first |
| Download new episodes as they appear | from New show defaults |
| Leave cleaned-up episodes in the feed | off (see [On demand](#on-demand)) |
| Cut what the feed's transcript leaves out | on when the feed has transcripts and a transcriber is set |
| Keep new episodes out of the feeds until their captions are done | on for automatic transcripts without model checks, shown when a transcriber is set (see [Captions](#captions)) |
| Cut ads a language model finds in the captions | on for automatic model checks, shown when there is a model and a transcriber (see [Ads found by reading](#ads-found-by-reading)) |
| Of those, leave in promos for other shows and the show's own plugs | off |
| Keep new episodes out of the feeds until they've been read | on for automatic model checks |

Below them, the show's intro and outro phrases, and for the admin, Remove
podcast.

### Users and logins

- **Logging in.** Every page needs a login, apart from `/healthz` and the
  private feeds and their audio under `/p/`. The login page sets a signed,
  HTTP-only session cookie (30 days). Scripts can send
  `Authorization: Bearer <key>` instead.
- **The admin.** User name `admin`, and the API key as password, from
  `PODBLOCK_API_KEY` or made on first start and printed to the log (the
  label changes to "API key" when you type `admin`). `podblock api-key`
  makes a new key and logs everyone out.
- **Everyone else.** A user name and password. Passwords are stored as
  scrypt hashes; names are 1 to 40 letters, digits, dots, dashes or
  underscores, kept in lower case.
- **The Users page.** The admin's. It adds a user with a password, sets a
  new password for one, or removes one (after a confirmation). Removing a
  user deletes their archived and kept flags, podcast picks, own filters
  and feeds; jobs and timeline changes they made stay. The list shows how
  many podcasts each has picked, their grabs, and when they last logged in.
- **The Account page.** Users change their own password there. A new
  password, whether they set it or the admin did, ends the user's other
  sessions; the session that changed it carries on.
- **Home pages.** Each user picks the podcasts on theirs: "My podcasts"
  lists them, "All podcasts" lists every one with Subscribe and
  Unsubscribe, and the show page has the same button. Adding a feed puts it
  on the adder's page, even if someone else added it first. The admin
  starts with every podcast. Removing a podcast takes it off everyone's
  page.

### The API and podcast requests

Other apps can find and add podcasts through `/api/v1`. The
[Silo plugin](silo-plugin/README.md) does.

- **The key.** The admin makes one on the Account page, under API key for
  apps. It's shown once; only its hash is kept. Reset key replaces it, and
  the old one stops working. It opens the API and nothing else, and the
  admin's own key doesn't open the API.
- **Calls.** They send `Authorization: Bearer <key>`. Errors come back as
  `{"error": "..."}`. `country` is a two-letter code, `us` when left out.

| Call | Answer |
| --- | --- |
| `GET /status` | `{"app": "pod-block", "api": 1}` |
| `GET /charts` | the charts: `key` and `title` |
| `GET /charts/{key}?country=&limit=` | Apple's most popular podcasts, each with its `status` here |
| `GET /search?q=&country=` | podcasts by name, the same way |
| `GET /podcasts?requester=` | every podcast followed, or those one person requested |
| `POST /podcasts` | adds one. JSON: `apple_id` or `url`, and optionally `country` and `requested_by` (`id`, `name`). 201 when it's new, 200 when it was here |

```sh
curl https://pod-block.example.com/api/v1/podcasts \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"apple_id": 1200361736}'
```

- **Status.** `added` (nothing downloaded yet), `processing`, `available`
  (an episode is ready) or `removed` (requested once, no longer followed).
  It's null for a podcast that was never here.
- **Requests.** A request adds the podcast straight away and puts it on the
  admin's home page. Its page says who requested it. Episodes download as
  they do for any podcast: when someone picks them, or with "Download new
  episodes" on.
- **Charts** are Apple's, kept for 3 hours, and for longer while Apple
  doesn't answer.

### Jobs, Downloads and Timings pages

- **Jobs.** For everyone, with a count in the nav. It shows running, queued
  and recent jobs with their step, progress bar and errors, and lets you
  cancel or retry. Cancelling stops a running job between steps or
  mid-download. Jobs left running when the worker stops go back in the
  queue when it starts again, unless they were being cancelled.
- **Downloads** (`/downloads`, admin). Every episode with audio on disk,
  from every podcast (removed ones too), with the size of its download and
  cut file. At the top: the total, the originals and cut files apart, and
  the media volume's free space with a bar of how much pod-block takes.
  Sort by size, newest or podcast.
  - Delete one, or select several as in the episode list: the download, cut
    file and waveform go, and a ready episode becomes cleaned up, as
    retention does it, so it can be downloaded again and cut the same way.
    Episodes being processed are left alone.
  - Reprocess in the selection bar downloads and cuts the selected again.
  - With a transcriber set, Transcribe queues captions for the selected even
    if they have a transcript: the new captions replace it, the feed's
    included, and its files go.
- **Timings** (`/timings`, admin, linked from Jobs). Each job times its steps
  (`podblock/timing.py`, saved by `podblock/app/timings.py` into the
  `timings` table, kept 90 days):
  - download, fingerprint, finding repeats and each of its parts (loading
    fingerprints, comparing pairs, storing new blocks, rescans, splitting
    and dropping blocks, bumpers, reports, and the wait for another job's
    repeats), cut and waveform;
  - for captions: transcribing;
  - for reading: asking the model, with the tokens used.

  Only steps that finish are kept, and only a job that finishes gets a row
  for the whole of it. Re-cuts are saved as kind `recut`. The page sums them
  up per kind of job over 7, 30 or 90 days (runs, median, slowest 10%, time
  per hour of audio, total) and lists the latest jobs step by step;
  `/timings.csv` has every row.

## Design

### Decisions

| Topic | Decision |
| --- | --- |
| Database | One database for the detector and the app: the app's tables and columns go in `podblock.sqlite` beside the detector's. If we move off SQLite, both move to the same host together. |
| Marking blocks | Intro, Outro and Keep on the timeline are the podcast's own type for the block (`podcast_types`), used in that podcast's episodes only; other podcasts keep the block's own type. Removing one goes back to that. Not a repeat (`ignored`) changes the block itself, for every podcast, as `podblock type` does. They are stored as overrides, since a copy of the block would match twice and count twice against the cap on common hashes. |
| Intro and outro marks | Marking a section Intro types only its last block, and Outro only its first: the report runs those to the ends anyway, and a section's other blocks are often ads that also play in mid-roll breaks. Keep and Not a repeat type every block in the section, and its bumpers. |
| Block types | `show` (Local in the app): a block checked only against its own podcast's episodes, never other feeds'. In the app it is only for sections marked by hand and saved as blocks; those are always of one podcast, and can be deleted. `kept`: a podcast's own type, never cut there. `ignored`: a false positive, never cut anywhere; reports list where one plays (`not_repeats`) so it can be undone. Every section a report lists is cut. |
| Old hand types | Intros, outros and Local blocks typed by hand before podcasts had their own types went back to automatic when the store was upgraded. False positives stayed. |
| Short repeats | Sections under 15 seconds aren't cut (`report.MIN_SECTION_SEC`; the CLI's `--min-section`), unless they are ad breaks, intros, outros, show blocks or blocks typed by hand. Short blocks are still stored, since bumpers are short and are how breaks are found. |
| Comparison episodes | When a show has fewer than 4 fingerprinted episodes, a download also pulls the episodes published after the chosen one, nearest first, and older ones only when it reaches the newest episode. These are fully processed too: shows often run in parts, so they are likely next anyway. |
| Downloads | By hand, apart from the comparison episodes above and podcasts set to download new episodes on their own. |
| Retention | Counts from when an episode was last processed or grabbed, not its publish date. A keep pin stops the clock. An episode everyone with the podcast has archived or filtered goes early, whatever the retention setting. |
| Users | Built for a few users. The admin logs in with the API key and adds the others, with user names and passwords. Feeds, downloads, processing, blocks and podcast settings are shared, and any user can add a feed, download and edit timelines. Removing a podcast is the admin's, since it changes things for everyone. Archived, kept, filters, which podcasts are on the home page, and private feeds are per user. |
| Grabs | A grab is a user getting an episode: through their private feed or omni feed, by playing it in its page's player (not the timeline's), or with its Download button. Hits within 10 minutes of the last one, or starting partway into the file, are the same grab, since apps stream and download at once and seek with byte ranges. A play on the page counts after the longer of 5 minutes and 5% of the episode (90% of one shorter than that). |
| Keeping it generic | No real feed URLs, show names or audio in the repo, its history or its tests. Real feeds for trying things by hand live in the environment variable `PODBLOCK_TEST_FEEDS` (space-separated), set in the cloud environment's settings. The README's screenshots come from made-up shows (`docs/screenshots/make/`). |

### Stack

| Part | Pick | Why |
| --- | --- | --- |
| Web framework | FastAPI on Uvicorn | typed, async where it helps (streaming files), plain sync code where it doesn't; easy to grow a JSON API next to the pages |
| Pages | Jinja2 templates, HTMX for partial updates, Alpine.js for small bits of client state | server-rendered, no Node build step; JS libraries are copied into `podblock/web/static/vendor/` so the container needs no CDN |
| Timeline and player | `static/timeline.js`, no library | a canvas over the part in view, with waveform data worked out on the server |
| Styling | hand-written CSS with custom properties | dark by default, mobile first, no build step |
| Database | `podblock.sqlite`, through `sqlite3` as the detector's `Store` does | one file on a volume; the app's tables are added by numbered steps in `podblock/app/db.py` |
| Background work | a worker process, `podblock worker`, that `serve` starts and restarts; inside it, threads (`PODBLOCK_WORKERS`, default 1) take jobs from a table in the database, more (`PODBLOCK_CAPTION_WORKERS`, default 1) take captions jobs, one reads captions for ads, and one more refreshes feeds and cleans up | survives restarts, needs no broker; a crash or memory spike in a job can't take the pages down; the two share only the database, so the worker can move to its own container later |
| Audio cutting | `podblock/cut.py`: one ffmpeg decodes to raw samples, Python drops the cut stretches and fades each join, a second ffmpeg encodes | flat memory whatever the length, cuts on the exact sample, real fades; one decode and one encode |

### How it fits together

```
browser ──login──▶ management UI (FastAPI + Jinja + HTMX)     ── podblock serve
                        │  writes jobs, then SIGUSR1 ─────────────────┐
                        ▼                                             ▼
                   jobs table ◀── worker threads: download, fingerprint, detect,   ── podblock worker
                        │                         render cut audio, apply edits       (a child of serve)
                        │         refresh thread: refresh feeds
                        │         retention:      expire old downloads
podcast app ──no login, secret path──▶ /p/<user's feed token>/feed.xml
                                       /p/<user's feed token>/<episode key>.mp3
```

**The worker process.**

- Jobs, feed refreshes and clean-up run in a process of their own,
  `podblock worker`, which `serve` starts as its child
  (`podblock/app/worker.py`). A crash or a memory spike while
  fingerprinting can't take the pages down.
- If the worker dies, `serve` starts it again, waiting a second, then twice
  as long each time it dies soon after starting (up to a minute). The Jobs
  page says so meanwhile, and jobs it was running go back in the queue.
  Stopping `serve` stops it, and a worker whose `serve` is gone (killed
  outright) stops within two seconds.
- The two share only the database. After queuing a job a page sends the
  worker SIGUSR1 so it starts at once; it also looks every 5 seconds. The
  worker tells `serve` over a pipe when it is ready for that signal, as one
  sent sooner would kill it.
- Only one worker may run on a database (a lock file, `worker.lock`, beside
  it), since on starting it puts jobs left running back in the queue. Feed
  refreshes, which the pages run too, and database upgrades take a lock
  file each, so they happen one at a time across both
  (`podblock/app/locks.py`).
- `PODBLOCK_JOBS=threads` runs the worker in `serve`'s own process instead;
  `none` runs none, for a `podblock worker` you start yourself (another
  container in the same pod, say, sharing the volumes).

**Data and files.**

- The worker is the only thing that writes to the detector's tables. The UI
  queues small jobs for block edits, so the store's in-memory hash index
  never goes stale behind its back.
- Cut audio is rendered to a file once, after detection and again after each
  edit. Serving a plain file gives podcast apps what they expect: a fixed
  `Content-Length`, byte ranges for seeking, and an enclosure length that is
  right. Cutting on the fly would break all three.
- The original download is kept beside the cut file for as long as the
  episode is kept, so the timeline can play any part of it and edits can
  re-render without downloading again.
- The app keeps its audio in its own columns and under the media folder.
  The detector's `prune` deletes whatever `episodes.audio_path` points at,
  so the app never puts its files there.

### Code layout

Three layers, each importing only the ones below it
(`tests/test_layers.py` checks this):

| Layer | Where | What |
| --- | --- | --- |
| Web app | `podblock/web/` | `app.py` puts the FastAPI app together; `routes/` has one module per part of the site, each parsing a request, calling the app and rendering; `deps.py` is what routes ask for (the database, the user); `templating.py`, `templates/` and `static/` are the pages |
| App | `podblock/app/` | everything else the app does, with no HTTP in it: following feeds (`following.py`), podcast requests (`podcast_requests.py`), Apple's directory (`directory.py`), the job queue (`jobs.py`) and what the jobs do (`processing.py`, `captions.py`, `ad_job.py`), the states episodes and jobs move through (`states.py`), the worker process that runs them (`worker.py`), private feeds (`private_feeds.py`), users, filters, grabs, retention, and the database's tables and transactions (`db.py`) |
| Detector | `podblock/*.py` | fingerprinting, matching, the block store, reports and cutting; the command line (`cli.py`) starts all three |

The worker process imports only the app and the detector, so it runs
without the web app's extras.

### Data model

The app's tables and columns, added by migrations 1 to 25 in
`podblock/app/db.py`, beside the detector's (see "Data" in `HOW-IT-WORKS.md`):

```
settings: app_schema, api_key_hash, auth_epoch, secret_key,  -- rows beside the detector's own
          app_key_hash, app_key_made_at                      -- the API key for apps

users          + session_version,                            -- goes up on a new password, ending other sessions
                 last_login_at, omni_token
user_episodes(user_id, episode_id, archived, kept)
user_podcasts(user_id, podcast_id, added_at)                 -- the podcasts on each user's home page
user_feeds(user_id, podcast_id, token, created_at)           -- each user's private feed of each podcast
episode_filters(id, user_id, podcast_id, pattern, processing, created_at)  -- podcast_id NULL: every podcast
grabs(id, user_id, episode_id, via, first_at, last_at, hits)  -- via: feed, omni, app or download

podcasts  + author, description, image_url, link, language, categories (JSON), explicit,
            channel_xml,                                     -- raw <channel> minus items
            followed, refresh_minutes, feed_etag, feed_last_modified,
            last_refreshed_at, last_error, added_at,
            public_token,                                    -- guards audio links
            retention_days, auto_download, fill_gaps, max_break, sort_oldest,
            on_demand,                                       -- cleaned-up episodes stay in feeds (private_feeds.py)
            intro_phrases, outro_phrases,                    -- JSON lists (phrases.py)
            transcript_check,                                -- NULL: on when its feed has transcripts
            read_ads, leave_promos, hold_for_ads,            -- ads found by reading (reading.py)
            hold_for_captions,                               -- new episodes wait for them (captions.py)
            apple_id                                         -- its number in Apple's directory, when known
podcast_requests(requester, podcast_id, name, requested_at)  -- who asked for it through the API
episodes  + pub_ts, summary, image_url, link, audio_type, audio_length, feed_duration,
            season, episode_number, episode_type, explicit,
            item_xml,                                        -- raw <item>
            in_feed, ever_downloaded, skip_processing,
            state, state_note,                               -- NULL, queued, running, ready, failed, expired
            original_path, original_sha,                     -- the download, and its SHA-256
            cut_path, cut_type, cut_duration, cut_bytes, processed_at,
            cut_spec,                                        -- the stretches kept in the cut file
            peaks_path,                                      -- the waveform
            source_chapters, transcripts,                    -- the source's, as found when first cut
            cut_chapters,                                    -- the chapters written into the cut file
            held_by,                                         -- the running job working on it
            phrase_cuts,                                     -- the intro and outro its phrases cut, as last cut
            missing_cuts,                                    -- what its feed's transcript leaves out, as last cut
            missing_kept,                                    -- those kept on the timeline, as spans
            ads_found,                                       -- the ads read in it, and the file they're from
            ads_cut, ads_kept,                               -- those as last cut, and the spans kept
            ads_check, ads_note, ads_tries, ads_next_at,     -- waiting, done, too much or failed; why; when next
            ads_hold_until,                                  -- out of the feeds until then, or until it's read
            captions_hold_until,                             -- or until it has captions
            ready_at, expired_at                             -- the retention clock

jobs(id, kind, episode_id, state, step, progress, error, cancel_requested, attempts,
     requested_by, created_at, started_at, finished_at, payload)
edits(id, episode_id, start, end, created_by, created_at)    -- sections cut by hand, this episode only
timings(id, job_id, kind, step, episode_id, seconds, audio, count, detail, at)  -- how long each step took
```

Connections get a `REGEXP` function (`db.connect`), so filters run in SQL.

Audio lives under the media folder: `original/<key>.<ext>` and
`cut/<key>.<ext>`, where the key is the first 16 hex digits of the guid's
SHA-1. Fingerprints stay under the data folder, named as the CLI names them,
so episodes the CLI fingerprinted are reused.

Guids are unique across the whole store. If two shows use the same guid,
the second show's copy is stored under `feed URL#guid`.

Episode rows from feeds have no fingerprint until downloaded; the detector
only looks at fingerprinted ones, so they don't affect it.

### Routes

| Route | Login | What |
| --- | --- | --- |
| `GET /login`, `POST /login`, `POST /logout` | no | session |
| `GET /healthz` | no | probe |
| `GET /p/{token}/feed.xml` | no | a private feed or an omni feed |
| `GET /p/{token}/downloaded.xml` | no | the same feed, newest downloaded first |
| `GET /p/{token}/{key}.{ext}` | no | cut audio, with byte ranges; counts toward a grab |
| `GET /p/{token}/{key}.chapters.json` | no | its chapters, moved to fit the cut |
| `GET /p/{token}/{key}.transcript.{vtt,srt,json}` | no | its transcript, moved to fit the cut |
| `GET /` (`?view=all`) | yes | your podcasts, or every podcast with Subscribe |
| `POST /new-show-defaults` | admin | choose `manual`, `local`, `captions` or `ads` as the `mode` |
| `POST /podcasts` | yes | add a feed (send `use_defaults=true` to apply new show defaults) |
| `GET /podcasts/{id}?view=&q=&page=&tab=` | yes | show header and a tab: episodes (`view` = active, archived, downloaded, grabbed or filtered), `feed`, `filters` or `settings`; `partial=1` gives only the rows |
| `POST /podcasts/{id}/refresh` | yes | refresh now |
| `POST /podcasts/{id}/episodes` | yes | `action` on `ids`: archive, unarchive, archive_older, download, reprocess, keep, unkeep or archive_expired; JSON when asked |
| `POST /podcasts/{id}/settings` | yes | clean-up days, refresh interval, gap, auto-download, `sort` (newest or oldest), the transcript check, waiting for captions, ads found by reading |
| `POST /podcasts/{id}/read-ads` | yes | read its downloaded episodes that never were |
| `POST /podcasts/{id}/subscribe` | yes | `on` = true or false: put it on your home page or take it off |
| `POST /podcasts/{id}/feed-token` | yes | new address for your own private feed |
| `POST /podcasts/{id}/phrases` | yes | the show's `intro` and `outro` phrases, one a line; queues the episodes they cut differently |
| `POST /podcasts/{id}/filters` | yes | add a filter: `pattern`, `scope` (podcast or all), `processing` |
| `POST /podcasts/{id}/remove` | admin | stop following |
| `POST /filters/{id}/remove` | owner or admin | remove a filter |
| `POST /omni-token` | yes | new address for your omni feed |
| `POST /episodes/archive-expired` | yes | archive every cleaned-up episode of your podcasts |
| `GET /episodes/{id}` | yes | episode page and timeline |
| `GET /episodes/{id}/row`, `/status` | yes | pieces of pages that poll while an episode is processed |
| `GET /episodes/{id}/audio[?download=1]` | yes | cut audio, with byte ranges; a download counts as a grab |
| `GET /episodes/{id}/captions.vtt` | yes | the episode's transcript as WebVTT, moved to fit the cut, for the page's player |
| `GET /episodes/{id}/transcript` | yes | the Transcript card's paragraphs, loaded when it's opened |
| `POST /episodes/{id}/played` | yes | the page's player played enough to count as a grab |
| `GET /episodes/{id}/original` | yes | original audio, with byte ranges |
| `GET /episodes/{id}/peaks` | yes | the waveform, made on first ask |
| `POST /episodes/{id}/edits` | yes | save timeline changes (JSON: `types`, `add`, `remove`, `delete`, `missing`, `ads`); queues an edit job |
| `POST /episodes/{id}/read-ads` | yes | have the model read it for ads, again if it did before |
| `POST /episodes/{id}/process` | yes | queue it, or process it again |
| `POST /episodes/{id}/keep` | yes | keep it or stop keeping it |
| `GET /jobs`, `POST /jobs/{id}/cancel`, `POST /jobs/{id}/retry` | yes | job queue |
| `GET /account`, `POST /account/password` | yes | change your own password |
| `POST /account/app-key`, `POST /account/app-key/remove` | admin | make or reset the API key for apps; remove it |
| `/api/v1/...` | API key for apps | see [The API and podcast requests](#the-api-and-podcast-requests) |
| `POST /chatgpt/start`, `GET /auth/callback`, `POST /chatgpt/finish` | admin; the callback no | sign in with ChatGPT: off to it, back from it, and back with the `address` pasted. The callback goes by the sign-in's secret `state` |
| `POST /openrouter/connect`, `POST /openrouter/settings`, `POST /openrouter/disconnect` | admin | check and keep an OpenRouter `key`; the `model` for captions and whether to `use` it; forget the key |
| `POST /chatgpt/model`, `POST /chatgpt/sign-out` | admin | the `model` to ask and its `effort`; sign out |
| `GET /users`, `POST /users` | admin | list users; add one (`username`, `password`) |
| `POST /users/{id}/password`, `POST /users/{id}/remove` | admin | new password; remove |
| `GET /downloads?sort=` | admin | every download on disk, with sizes |
| `GET /timings?days=`, `GET /timings.csv?days=` | admin | how long each step of the jobs takes; every timing as CSV |
| `POST /downloads/delete` | admin | delete the files of `ids` |
| `POST /downloads/reprocess` | admin | download and cut `ids` again |
| `POST /downloads/transcribe` | admin | transcribe `ids` again, replacing any transcript they have |

### Look and feel

- Dark theme, built on CSS custom properties so a light theme can follow.
- Mobile first: a bottom tab bar on phones, touch targets of at least
  44 px, inputs at 16 px so iOS doesn't zoom, no hover-only controls.
- Pages work without JavaScript where it costs little: adding, refreshing,
  paging, searching and archiving all work as plain forms and links. The
  timeline needs it.

### Writing

Labels and hints are short and plain, so a page can be scanned.

- Cut text that says what the page already shows: a Downloads page doesn't
  need a line saying it lists downloads.
- Say what to do, not how it works inside. Why podcast apps sort by date,
  or how rewind episodes upset finding repeats, belongs here, not on screen.
- Put what matters first. A warning starts with "Caution:", rather than
  sitting in the middle of a paragraph.
- Prefer a label to a sentence, with scope in brackets: "Keep (this show)",
  "Custom (this show)". A count goes in a badge ("3 users"), not a sentence.
- Keep a hint only for a fact the label can't carry ("0 keeps them
  forever."), or for a pending change with a wide effect ("Won't be cut in
  any show"). Anything longer goes in a tooltip.
- Buttons name the action ("Delete", "Cut again"), and a pending change
  can be taken back with Undo.

## Future features

Grouped by where they'd land. Each is still to do.

**Finding repeats**

- Find bumpers that end up inside ad blocks. In one test show the stings
  around its breaks were stored as the edges of longer ad blocks rather than
  as short blocks of their own, so they never became bumpers, and breaks
  with new ads in them weren't spanned. (Bumpers played before a short
  notice, and closing and opening stings back to back, are handled.) Ideas:
  cut blocks where the same short piece keeps turning up at their edges;
  look for short repeats just inside the ends of known ads; let the user
  mark a bumper on the timeline (a Bumper type that splits it out of its
  block).
- Use the captions' words to name ad blocks, and to find repeats that
  differ in sound but not in words. Today the words are only used for
  phrases, the transcript check and ads found by reading.
- When one episode of a job's group repeats from end to end (an unfiltered
  rewind, say), the whole job fails, the other episodes with it. It could
  fail that one episode and carry on with the rest.

**The timeline**

- Move the edges of a section the detector found (today only sections
  added by hand can be dragged; for the rest, mark the extra by hand, or
  Keep it and mark the right span).
- Join two particular sections (the per-podcast gap setting joins every
  pair that close). In a test show, a new ad played between two known ones
  at about 23:00 to 24:00 and was left in.
- A per-podcast choice of which section types to cut.
- Show the captions' text on the timeline.
- A "this was a repeat" button in the page's player that sends the spot
  back as a section cut by hand.

**Feeds and listening**

- Just-in-time streaming of episodes not yet downloaded: a quick pass and a
  stream that starts before the podcast app gives up.
- OPML import and export.
- Filters on show notes as well as titles, and a page listing all of your
  filters across podcasts.
- Push or webhook notice when an episode is ready.
- Cache and shrink artwork on our side. Pages load each show's and
  episode's artwork straight from the feed's host, lazily, and some feeds
  use 3000 px images.
- Run feed refreshes as jobs, so they show on the Jobs page.

**Accounts and security**

- Let the admin hand out admin rights, and give the admin a password of its
  own beside the API key.
- CSRF tokens on forms. For now the session cookie is `SameSite=Lax`, which
  keeps other sites from posting with it.

**Running it**

- Run each job in a child process of the worker, so cancelling can stop
  fingerprinting too (today it stops only between steps or mid-download),
  and a memory spike in one job can't take the other threads' jobs down
  with it.
- Postgres, and the worker as its own Deployment, so the web side can run
  more than one replica.
- A Helm chart, if the kustomize example isn't enough.
