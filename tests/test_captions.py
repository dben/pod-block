"""Captions pod-block makes: split into cues, saved, and moved to fit the cut."""

import importlib.util
import json
from pathlib import Path

import pytest

from podblock.app import captions, chapters, jobs, transcriber, worker
from podblock.app.config import Settings


def words(start, text, each=0.3):
    return [[round(start + i * each, 3), round(start + (i + 1) * each, 3), f" {w}"]
            for i, w in enumerate(text.split())]


def segment(start, text, each=0.3):
    w = words(start, text, each)
    return {"start": w[0][0], "end": w[-1][1], "text": text, "words": w}


def test_a_caption_ends_at_a_sentence_a_pause_or_two_lines():
    found = captions.cues([
        segment(0, "Welcome back to the show everybody. Today we have a guest."),
        segment(20, "Hi."),  # after a pause, so a caption of its own
        {"start": 30, "end": 34, "text": " No word times here.", "words": []},
        segment(40, " ".join(["word"] * 40), each=0.1),
    ])
    assert [(round(a, 1), round(b, 1), t) for a, b, t in found[:4]] == [
        (0.0, 1.8, "Welcome back to the show everybody."),
        (1.8, 3.3, "Today we have a guest."),
        (20.0, 20.3, "Hi."),
        (30.0, 34.0, "No word times here."),
    ]
    long = found[4:]
    assert len(long) == 3 and all(len(line) <= captions.LINE for _, _, t in long for line in t.split("\n"))
    assert all(b - a <= captions.MAX_SEC for a, b, _ in found)

    split = captions.cues([segment(0, "ask not what your country"), segment(1.5, "can do for you,")])
    assert [t for _, _, t in split] == ["ask not what your country can do for you,"]  # whisper broke it, not a pause

    paused = captions.cues([{"start": 0, "end": 9, "text": "", "words": [[0, 0.5, " Before"], [3, 3.5, " after"]]}])
    assert [t for _, _, t in paused] == ["Before", "after"]


def test_webvtt_escapes_what_would_read_as_markup():
    assert captions.webvtt([(1, 2.5, "A <b> & C")]) == (
        "WEBVTT\n\nNOTE Made by pod-block with Whisper.\n\n00:00:01.000 --> 00:00:02.500\nA &lt;b&gt; &amp; C\n")


# ---- the job, with a stand-in for the transcriber ------------------------------------------

class FakeWhisper:
    def __init__(self):
        self.calls = []
        self.fail = False

    def transcribe(self, endpoint, ctx, audio, kept, language=None, length=None, timer=None):
        self.calls.append({"bytes": audio.read_bytes(), "language": language, "model": endpoint.model})
        if self.fail:
            raise captions.CaptionError("out of memory")
        timer.add("captions.transcribe", 2.0, audio=20.0)
        return {"language": language or "en", "duration": 20.0, "segments": [
            segment(1, "An ad you will hear again."), segment(12, "The show itself starts here.")]}


@pytest.fixture
def whisper(monkeypatch):
    fake = FakeWhisper()
    monkeypatch.setattr(transcriber.Endpoint, "transcribe", lambda *args: fake.transcribe(*args))
    return fake


@pytest.fixture
def setup(db, tmp_path):
    settings = Settings(data_dir=tmp_path, media_dir=tmp_path / "media", whisper_url="http://w/v1",
                        whisper_model="m")
    audio = tmp_path / "media/original/ep.mp3"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"not really audio")
    db.execute("INSERT INTO podcasts (id, name, language) VALUES (1, 'Show', 'en-US')")
    db.execute("INSERT INTO episodes (id, guid, podcast_id, state, original_path, transcripts, cut_spec, cut_duration) "
               "VALUES (1, 'ep-1', 1, 'ready', ?, '[]', '[[0, 1], [11, 20]]', 10)", (str(audio),))
    db.commit()
    return settings


def episode(db):
    return db.execute("SELECT * FROM episodes WHERE id = 1").fetchone()


def test_captions_are_made_once_and_fit_the_cut(db, setup, whisper):
    assert captions.queue(db, setup, [1, 1], None) == [1]
    assert captions.queue(db, setup, [1], None) == []  # one is waiting already
    assert jobs.claim(db, besides=(captions.KIND,)) is None  # the downloads' threads leave it be
    assert jobs.listing(db)["queued"][0]["about_id"] == 1  # the jobs page names its episode

    job = jobs.claim(db, kinds=(captions.KIND,))
    assert worker.run_job(setup, db, job) == "done", db.execute("SELECT error FROM jobs").fetchone()[0]
    assert whisper.calls[0]["bytes"] == b"not really audio"
    assert whisper.calls[0]["language"] == "en"  # the show's language
    assert episode(db)["state"] == "ready"  # in the feeds all along

    saved = chapters.transcripts(episode(db))
    assert [(t["format"], t["rel"], t["language"]) for t in saved] == [("vtt", "captions", "en")]
    shifted = chapters.transcript(episode(db), "vtt")
    assert "An ad" not in shifted  # it played in the cut
    assert "00:00:02.000 --> 00:00:03.500\nThe show itself starts here." in shifted

    assert captions.queue(db, setup, [1], None) == []  # it has its transcript


def test_a_feeds_own_transcript_wins(db, setup):
    db.execute("UPDATE episodes SET transcripts = ? WHERE id = 1", (json.dumps([{"format": "srt", "path": "x"}]),))
    db.commit()
    assert captions.queue(db, setup, [1], None) == []
    assert captions.queue(db, Settings(data_dir=setup.data_dir, media_dir=setup.media_dir), [1], None) == []


def test_a_failed_transcription_fails_the_job(db, setup, whisper):
    whisper.fail = True
    captions.queue(db, setup, [1], None)
    job = jobs.claim(db, kinds=(captions.KIND,))
    assert worker.run_job(setup, db, job) == "failed"
    assert "out of memory" in db.execute("SELECT error FROM jobs").fetchone()[0]
    assert episode(db)["transcripts"] == "[]" and episode(db)["state"] == "ready"
    assert not (setup.media_dir / "transcripts").exists()


def test_a_server_with_no_model_named_says_what_to_set(db, setup, whisper):
    setup.whisper_model = None
    captions.queue(db, setup, [1], None)
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "failed"
    assert "PODBLOCK_WHISPER_MODEL" in db.execute("SELECT error FROM jobs").fetchone()[0] and not whisper.calls


def test_who_spoke_when_in_older_captions_goes_with_them(db, setup, whisper):
    folder = setup.media_dir / "transcripts"
    folder.mkdir()
    files = {k: folder / f"old.{k}" for k in ("path", "words", "speakers")}
    for path in files.values():
        path.write_text("WEBVTT\n")
    db.execute("UPDATE episodes SET transcripts = ? WHERE id = 1", (json.dumps(
        [{"format": "vtt", "made": "whisper", **{k: str(path) for k, path in files.items()}}]),))
    db.commit()
    captions.queue(db, setup, [1], None, force=True)
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"
    assert not any(path.exists() for path in files.values()) and len(list(folder.iterdir())) == 2


def test_captions_keep_each_words_time_and_an_intro_phrase_heard_cuts_again(db, setup, whisper):
    from podblock.app import phrases
    db.execute("UPDATE episodes SET duration = 20 WHERE id = 1")
    db.execute("UPDATE podcasts SET intro_phrases = ? WHERE id = 1", (json.dumps(["You will hear AGAIN"]),))
    db.commit()
    captions.queue(db, setup, [1], None)
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"
    assert phrases.words(episode(db))[:3] == [(1.0, 1.3, "an"), (1.3, 1.6, "ad"), (1.6, 1.9, "you")]
    assert phrases.for_episode(db, episode(db)) == [
        {"type": "intro", "start": 0.0, "end": 3.05, "phrase": "You will hear AGAIN"}]
    queued = db.execute("SELECT kind, episode_id, payload FROM jobs WHERE state = 'queued'").fetchall()
    assert [tuple(r) for r in queued] == [("process", 1, '{"recut": true}')]
    assert episode(db)["state_note"] == "Waiting to be cut again: an intro or outro phrase was heard"


def test_transcribing_again_replaces_the_feeds_transcript_and_earlier_captions(db, setup, whisper, tmp_path):
    feeds = tmp_path / "media/transcripts/feed.srt"
    feeds.parent.mkdir(parents=True)
    feeds.write_text("1\n00:00:01,000 --> 00:00:02,000\nThe feed's own\n")
    db.execute("UPDATE episodes SET transcripts = ? WHERE id = 1",
               (json.dumps([{"format": "srt", "path": str(feeds)}]),))
    db.execute("UPDATE podcasts SET transcript_check = 0")
    db.commit()
    assert captions.queue(db, setup, [1], None) == []  # it has one
    assert captions.queue(db, setup, [1], None, force=True) == [1]
    assert captions.queue(db, setup, [1], None, force=True) == []  # one is waiting already
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"
    (saved,) = chapters.transcripts(episode(db))
    assert saved["made"] == "whisper" and not feeds.exists()
    files = {saved["path"], saved["words"]}

    captions.queue(db, setup, [1], None, force=True)  # again: written over the same files, which stay
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"
    assert [t["path"] for t in chapters.transcripts(episode(db))] == [saved["path"]]
    assert all(Path(f).exists() for f in files) and len(whisper.calls) == 2


def test_a_checked_feed_transcript_is_kept_to_check_and_the_captions_served(db, setup, whisper, tmp_path):
    from podblock.app import missing, phrases
    feeds = tmp_path / "media/transcripts/feed.srt"
    feeds.parent.mkdir(parents=True)
    feeds.write_text("1\n00:00:02,000 --> 00:00:03,500\nThe show itself starts here.\n")
    db.execute("UPDATE episodes SET transcripts = ?, duration = 20 WHERE id = 1",
               (json.dumps([{"format": "srt", "path": str(feeds)}]),))
    db.commit()
    assert missing.enabled(db, setup, 1)  # on by itself: the feed has transcripts
    assert captions.queue(db, setup, [1], None) == [1]
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"

    (served,) = chapters.transcripts(episode(db))
    assert served["made"] == "whisper"  # timed to the download, ads and all
    (_, kept) = chapters.transcripts(episode(db), reference=True)
    assert kept == {"format": "srt", "path": str(feeds), "reference": True} and feeds.exists()
    assert phrases.feed_words(episode(db))[0][2] == "the"
    assert "The feed" not in chapters.captions(episode(db))
    assert phrases.words(episode(db))[0] == (1.0, 1.3, "an")
    queued = db.execute("SELECT kind, episode_id, payload FROM jobs WHERE state = 'queued'").fetchall()
    assert [tuple(r) for r in queued] == [("process", 1, '{"recut": true}')]
    assert captions.queue(db, setup, [1], None) == []  # checked once

    db.execute("UPDATE podcasts SET transcript_check = 0")
    db.commit()
    assert missing.fit(db, setup, episode(db)) is None  # turned off

    from podblock.app import retention
    retention.clear(db, episode(db))
    assert not feeds.exists()  # the feed's goes with the download; fetched again with the next one


def test_captions_outlast_a_clean_up_for_the_next_download(db, setup, whisper, monkeypatch):
    from podblock.app import retention
    from podblock.feed import PODCAST
    assert captions.queue(db, setup, [1], None) == [1]
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"
    (saved,) = chapters.transcripts(episode(db))

    retention.clear(db, episode(db), now=1000.0)
    assert episode(db)["state"] == "expired"
    assert chapters.transcripts(episode(db)) == [saved] and Path(saved["words"]).exists()
    if importlib.util.find_spec("fastapi"):  # with no cut to fit them to, the page leaves them out
        from dataclasses import replace

        from fastapi.testclient import TestClient

        from podblock.web.app import create_app
        client = TestClient(create_app(replace(setup, api_key="k", background=False)), follow_redirects=False)
        client.post("/login", data={"key": "k"})
        page = client.get("/episodes/1")
        assert page.status_code == 200 and "Transcript" not in page.text
        assert client.get("/episodes/1/captions.vtt").status_code == 404

    # Downloaded again, the same file, and its feed has a transcript by now: kept only to check the captions by.
    audio = setup.media_dir / "original/ep.mp3"
    audio.write_bytes(b"not really audio")
    ns = PODCAST.strip("{}")
    db.execute("UPDATE episodes SET state = 'ready', original_path = ?, item_xml = ? WHERE id = 1",
               (str(audio), f'<item xmlns:podcast="{ns}"><podcast:transcript url="https://example.com/t.srt" '
                'type="application/srt"/></item>',))
    db.commit()
    monkeypatch.setattr(chapters, "get", lambda url: b"1\n00:00:01,000 --> 00:00:02,000\nThe feed's own\n")
    chapters.gather(db, episode(db), setup.media.transcripts(episode(db)))
    assert chapters.transcripts(episode(db)) == [saved]
    assert [t["format"] for t in chapters.transcripts(episode(db), reference=True)] == ["vtt", "srt"]
    assert captions.queue(db, setup, [1], None) == []  # nothing to transcribe again
    assert len(whisper.calls) == 1

    retention.clear(db, episode(db), now=1000.0)
    assert chapters.transcripts(episode(db)) == [saved]
    day = retention.DAY
    retention.expire_due(db, now=1000.0 + retention.CAPTIONS_DAYS * day - 1)
    assert chapters.transcripts(episode(db)) == [saved]
    retention.expire_due(db, now=1000.0 + retention.CAPTIONS_DAYS * day)
    assert episode(db)["transcripts"] is None and not list((setup.media_dir / "transcripts").iterdir())


def test_a_different_download_is_transcribed_again(db, setup, whisper):
    from podblock.app import media, processing, retention
    from podblock.store import Store
    db.execute("UPDATE episodes SET original_sha256 = ? WHERE id = 1",
               (media.digest(setup.media_dir / "original/ep.mp3"),))
    db.commit()
    assert captions.queue(db, setup, [1], None) == [1]
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"
    (saved,) = chapters.transcripts(episode(db))
    retention.clear(db, episode(db))

    audio = setup.media_dir / "original/ep.mp3"
    audio.write_bytes(b"not really audio, with another ad in it")  # ads put in as it was downloaded
    db.execute("UPDATE episodes SET state = 'ready', original_path = ? WHERE id = 1", (str(audio),))
    db.commit()
    processing._new_download(db, Store.on(db), 1, audio)
    assert episode(db)["transcripts"] is None
    assert not Path(saved["path"]).exists() and not Path(saved["words"]).exists()
    assert captions.queue(db, setup, [1], None) == [1]
    assert worker.run_job(setup, db, jobs.claim(db, kinds=(captions.KIND,))) == "done"
    assert len(whisper.calls) == 2


def test_the_downloads_page_queues_episodes_to_transcribe_again(db, setup):
    pytest.importorskip("fastapi")
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from podblock.web.app import create_app
    client = TestClient(create_app(replace(setup, api_key="k", background=False)), follow_redirects=False)
    client.post("/login", data={"key": "k"})
    db.execute("UPDATE episodes SET transcripts = '[{\"format\": \"vtt\", \"path\": \"x\"}]' WHERE id = 1")
    db.commit()
    assert 'formaction="/downloads/transcribe"' in client.get("/downloads").text
    res = client.post("/downloads/transcribe", data={"ids": [1, 2]})
    assert res.status_code == 303 and res.headers["location"] == "/downloads"
    (job,) = db.execute("SELECT kind, payload FROM jobs").fetchall()
    assert tuple(job) == (captions.KIND, '{"episode": 1, "force": true}')

    off = TestClient(create_app(replace(setup, api_key="k", background=False, whisper_url=None)))
    off.post("/login", data={"key": "k"})
    assert "/downloads/transcribe" not in off.get("/downloads").text  # no transcriber, no button


def test_captions_jobs_get_as_many_threads_as_asked_for(tmp_path):
    settings = Settings(data_dir=tmp_path, media_dir=tmp_path / "media", caption_workers=3)
    names = [t.name for t in worker.Background(settings, workers=2)._threads]
    assert sum(n.startswith("podblock-captions-") for n in names) == 3
    assert sum(n.startswith("podblock-worker-") for n in names) == 2


def test_a_captions_job_is_timed(db, setup, whisper):
    captions.queue(db, setup, [1], None)
    worker.run_queue(setup)
    rows = {r["step"]: r for r in db.execute("SELECT * FROM timings WHERE kind = 'captions'")}
    assert set(rows) == {"captions.transcribe", "job"} and rows["captions.transcribe"]["audio"] == 20.0
