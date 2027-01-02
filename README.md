# pod-block

Podcasts with the repeats cut out. pod-block follows your podcast feeds,
finds the audio that plays in more than one episode (intros, outros, ad
reads, promos, theme music, and the short stings around ad breaks), cuts it
out of the episodes you pick, and gives you a private feed of the cut
episodes for any podcast app.

Everything it learns goes into one database shared by every feed. An ad
heard on one show is cut from the next show that runs it, and an ad break
marked by the show's usual stings is cut whole, even when the ads in it are
new.

![An episode's timeline: the intro, a section cut by hand, two ad breaks, a repeated theme, an ad read the feed's transcript leaves out, and an outro cut at a phrase](docs/screenshots/timeline.png)

## Install

### Docker

```sh
docker run -d --name pod-block -p 8000:8000 \
  -v pb-data:/data -v pb-media:/media \
  ghcr.io/dben/pod-block:latest
docker logs pod-block   # the login key, printed once on first start
```

Open <http://localhost:8000> and log in as `admin`, with the key as the
password.

`pb-data` holds the database (small; back it up) and `pb-media` the audio
(large; it can be downloaded again).

### Kubernetes

[`deployment/`](deployment/) has an example to copy: a namespace, two
volumes, the Deployment, a Service and an Ingress. Change the lines marked
`CHANGE` (the address and the storage), then:

```sh
kubectl apply -k deployment/
kubectl logs -n pod-block deploy/pod-block | grep -A2 "API key"
```

[`deployment/README.md`](deployment/README.md) covers the login key,
storage, backups, upgrades and keeping the management pages private.

### From source

Needs Python 3.10+ and `ffmpeg` on the `PATH`.

```sh
pip install -e '.[web]'
podblock serve          # http://127.0.0.1:8000; prints a login key on first start
```

### Reaching it from your podcast app

Podcast apps often fetch feeds from their own servers, so for private feeds
to work pod-block has to be reachable from the internet. Put it behind
HTTPS and set:

| Setting | Value |
| --- | --- |
| `PODBLOCK_PUBLIC_URL` | the address apps use, e.g. `https://pods.example.com` |
| `PODBLOCK_SECURE_COOKIES` | `true`, so the login cookie only travels over HTTPS |

With Docker, pass them as `-e PODBLOCK_PUBLIC_URL=…`. "Settings" in
[`WEBAPP.md`](WEBAPP.md) lists the rest.

## Using it

### 1. Add a podcast

Paste a feed address into the box on the home page, or type a show's name to
search Apple's podcast directory. Each podcast gets a card with how many
episodes are ready and how much has been cut. The bar under the heading
shows how much space downloads take.

![Home page: three podcasts, each with its ready count and minutes cut, and the storage bar](docs/screenshots/home.png)

### 2. Choose how to remove ads

With local repeat detection, adding a show starts up to four recent episodes
and downloads future releases automatically. Copy the address from the
show’s **Private feed** tab into your podcast app.

With a transcriber connected, the admin first chooses **New show defaults**
on the home page. Choose **Automatic · repeats, transcripts and model ad checks**
to use all three on new shows. This can use credits for audio transcription
and model requests. The choice applies to shows added by anyone. Existing
shows keep their settings.

To download older episodes or use manual downloads, follow these steps.

Open a show and pick episodes. Click an episode's artwork to select it, and
shift-click another to select everything between. On a phone, tap the
artwork or press and hold a row. Then press **Download** in the bar at the
bottom, or use the download button on a single row.

The first download of a new show takes longest. pod-block needs four
episodes of a show to compare, so it brings the next few along and cuts
those too.

Each row shows where its episode is: queued, downloading, cutting, ready
with the time removed, or cleaned up. Above the list:

- **All**, **Archived** and **Filtered** are the lists. Archive episodes
  you're done with to clear them out of the way.
- **Downloaded** and **Grabbed** narrow whichever list is open, to episodes
  downloaded at some point, or ones you've had through your feed or played
  here. Turn on both for episodes that are both.
- **Search titles** filters as you type.

**Keep**, in a row's menu or the selection bar, stops an episode from being
cleaned up.

![A show's episode list with two episodes selected, the selection bar at the bottom, and rows marked Ready, Kept, Grabbed and Cleaned up](docs/screenshots/podcast.png)

### 3. Check the cuts

Open an episode to see its timeline. Each cut section is drawn in its type's
colour, with a card below it saying why it's cut: a repeat heard in other
episodes, an ad break found from the stings around it, speech the feed's
transcript doesn't have, an ad found by reading the captions, or an intro or outro phrase. Click the waveform to play from there, or a
section's play button to hear it with two seconds of lead-in. **Skip cuts**
plays the episode the way your podcast app will.

Change a section from its menu:

| Choice | Does |
| --- | --- |
| Intro: cut it and everything before | marks the show's theme tune; the cold open goes too (this show) |
| Outro: cut it and everything after | marks the closing tune; the thank-yous and trailers after it go too (this show) |
| Keep (this show) | leaves it in this show's episodes |
| Not a repeat | never cuts it, in any show |

pod-block can't tell an intro from any other jingle, so mark the intro and
outro once per show. They're then found in every episode.

To cut something it missed, drag across the waveform (on a phone, tap **Add
section**). Choose whether to cut it from this episode only or catch it in
the show's other episodes too. Nothing changes until you press **Save and
re-cut**.

<img src="docs/screenshots/phone.png" alt="The same timeline on a phone, with the section cards stacked below" width="300">

[`HOW-IT-WORKS.md`](HOW-IT-WORKS.md) explains each block type and how ad
breaks are found.

### 4. Listen

Each show's **Private feed** tab has your feed's address, with **Copy** and
a QR code to scan into your podcast app. It lists the cut episodes,
leaving out ones you archived or filtered. **By download date** gives a
second address that lists them newest downloaded first, which suits working
through a back catalogue.

The **Omni feed** button on the home page gives one feed of every podcast on
your home page.

Anyone with a feed's address can use it. If one gets out, **Make a new
address**.

![The Private feed tab: the feed address with Copy, the release date and download date switch, and a QR code](docs/screenshots/feed.png)

### 5. Filter episodes

The **Filters** tab hides episodes whose titles match a pattern. Patterns
are regular expressions, matched anywhere in the title and ignoring case,
so `rewind|best of` catches both. A filter covers one podcast or all of
them; hidden episodes move to the Filtered list.

Tick **Filter from processing** for compilations, "best of" and rewind
episodes. These replay whole earlier episodes, so comparing them would
mark everything in them as a repeat. A filter from processing hides its
episodes for everyone and keeps them out of finding repeats. If pod-block
already learned from one, it forgets what that episode taught it. You can
still download one by hand, and it's cut using what was learned elsewhere.

![The Filters tab: a filter from processing for every podcast, a filter for this podcast, and the form to add another](docs/screenshots/filters.png)

### 6. Tune a show

The **Settings** tab is shared by everyone who follows the show.

| Setting | Default | |
| --- | --- | --- |
| Clean up downloads after | 7 days | 0 keeps them for good |
| Check for new episodes every | hour | 15 minutes to a week |
| Combine repeats less than | 4 seconds apart | so a new ad between two known ones goes too |
| Longest ad break | 8 minutes | bumpers further apart don't mark a break |
| List episodes | newest first | |
| Download new episodes as they appear | from New show defaults | |

**Intro and outro phrases** cut by what's said, for shows whose intro isn't
a fixed tune. List phrases that end the intro or start the outro, and
pod-block cuts up to or from them: "this was a production of Podblock
Studios" as an outro phrase cuts the credits that follow it. Write a phrase
between slashes for a regular expression. Phrases need a transcript: the feed's own, or captions
(below).

![The Settings tab: clean-up, refresh, gap and ad break settings, the transcript check, then an outro phrase](docs/screenshots/settings.png)

### 7. Captions (optional)

Downloads whose feed has no timed transcript can get captions, made by a
Whisper. They show under the episode's player, as a feed's own timed
transcript does, and go into your private feed, timed to the cut audio. Pick
one:

| | Set up | |
| --- | --- | --- |
| **OpenRouter** | paste an API key into the Account page, as the admin | Hosted: from about 1 cent an hour of audio. Each episode's whole audio leaves your server. |
| **Your own Whisper** | set `PODBLOCK_WHISPER_URL` and `PODBLOCK_WHISPER_MODEL` | Any server with OpenAI's transcription API, such as [speaches](https://speaches.ai). Other apps can share it: see [`WEBAPP.md`](WEBAPP.md#a-whisper-of-your-own). |

An app can fetch a new episode before its captions are made. **Keep new
episodes out of the feeds until their captions are done**, in a show's
Settings, holds it back until then, for 24 hours at most.

Shows that put their ads in after recording often have a feed transcript
that leaves the ads out. With captions on, pod-block compares the two and
cuts the speech the feed's transcript doesn't have. A checkbox in the show's
Settings turns this off.

![An episode's player with two lines of captions under it](docs/screenshots/captions.png)

### 8. Ads found by reading (optional)

An ad nobody has heard before can't be found by its sound. With captions on,
a language model can find it by reading them.

To use your ChatGPT plan, log in as the admin and press **Continue with
ChatGPT** on the Account page. ChatGPT can only send your browser back to your
own computer, so unless pod-block runs there you end up on a page that won't
load: paste its address into the Account page to finish. Any user can turn
reading on for a show, and it all counts against the plan of the account
signed in to.

Or point pod-block at any OpenAI-compatible server:

| Env var | |
| --- | --- |
| `PODBLOCK_LLM_URL` | its address, up to `/v1` |
| `PODBLOCK_LLM_MODEL` | the model to ask |
| `PODBLOCK_LLM_KEY` | its key, if it needs one |
| `PODBLOCK_LLM_EFFORT` | its reasoning level, e.g. `low`, if it takes one |

Enable model checks in **New show defaults** or turn on **Cut ads a language
model finds in the captions** in an existing show's Settings. Each new download's captions,
with the show's and episode's titles, are sent to the model; an hour of
talk is about 23,000 tokens. Episodes you already have are only read when you
ask.

What it finds is cut on its own and shown on the timeline with the reason,
where **Don't cut this** puts it back. It can take the show's own plugs for
ads; a second setting leaves those and promos in. A third keeps new episodes
out of your feeds until they've been read, for 3 hours at most.
[`WEBAPP.md`](WEBAPP.md#ads-found-by-reading) has the rest.

### Sharing and upkeep

- **Users.** The admin adds people on the Users page, each with a password.
  Everyone picks the podcasts on their own home page and gets their own
  feeds, archive and filters. Downloads, cuts and show settings are shared.
- **Jobs.** The Jobs page shows what's running and queued, with progress,
  and lets you cancel or retry.
- **Downloads.** The admin's Downloads page lists every file on disk with
  its size. Delete one to free space; it can be downloaded again.
- **Clean-up.** Downloads go after the show's clean-up time. An episode
  everyone has archived or filtered goes after a day.

### Podcast requests in Silo (optional)

The [Silo plugin](silo-plugin/README.md) adds a Podcast Requests page to
[Silo](https://github.com/Silo-Server/silo-server). People browse Apple's
charts or search there, and the podcasts they request are added to pod-block.

## Command line

`podblock` also runs on its own, with no web app: point it at feeds or audio
files and it lists what repeats. See [`CLI.md`](CLI.md).

## More

| File | Covers |
| --- | --- |
| [`HOW-IT-WORKS.md`](HOW-IT-WORKS.md) | block types, how repeats and ad breaks are found, speed, the database |
| [`WEBAPP.md`](WEBAPP.md) | the web app in full: settings, features, design, routes |
| [`CLI.md`](CLI.md) | the command line |
| [`silo-plugin/README.md`](silo-plugin/README.md) | podcast requests in Silo |
| [`deployment/README.md`](deployment/README.md) | running on Kubernetes |

The screenshots show made-up podcasts with made-up audio.

## Development

```sh
uv sync --all-extras     # or: pip install -e '.[web,test,dev]', unpinned
uv run pytest -m "not slow"   # about 30 seconds
uv run pytest                 # everything, about 5 minutes: the slow tests cut real audio and start workers
uv run ruff check .
```

`uv.lock` pins the versions CI tests and the image ships; `pyproject.toml`
keeps the ranges. `uv lock --upgrade` updates the pins to releases at least
a week old, and Dependabot does the same weekly. Test helpers are in
`tests/fakes.py`, fixtures in `tests/conftest.py`.
