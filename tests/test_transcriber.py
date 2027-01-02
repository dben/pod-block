"""Captions from an OpenAI-compatible server or OpenRouter: the audio sent in pieces, and what comes back put right."""

import base64
import json
import os
import stat
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest

from podblock.app import captions, chapters, jobs, openrouter, phrases, transcriber, worker
from podblock.app.config import Settings

KEY = "sk-or-v1-secret"
TURBO = "openai/whisper-large-v3-turbo"


class Reply:
    def __init__(self, body=None, status=200, headers=None):
        self.body, self.status_code, self.headers = body, status, headers or {}

    def json(self):
        if self.body is None:
            raise ValueError("not json")
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise transcriber.requests.HTTPError(str(self.status_code))


class Ctx:
    def __init__(self):
        self.steps, self.done, self.cancel = [], [], False

    def step(self, text):
        self.steps.append(text)

    def progress(self, fraction):
        if self.cancel:
            raise jobs.Cancelled()
        self.done.append(fraction)


def spoken(text, start=1.0, each=0.5, spaced=False, bare=False):
    """An answer as these servers give one. `bare` words have no punctuation, as OpenAI's own."""
    said = [(start + i * each, start + (i + 1) * each, w) for i, w in enumerate(text.split())]
    return {"language": "english", "text": text, "segments": [{"start": start, "end": said[-1][1], "text": text}],
            "words": [{"start": a, "end": b, "word": (" " if spaced else "") + (w.strip(",.?!") if bare else w)}
                      for a, b, w in said]}


@pytest.fixture
def server(monkeypatch):
    """Answers each request in turn, the last one for good, and keeps what was asked."""
    found = SimpleNamespace(asked=[], answers=[Reply(spoken("Hello there."))])

    def post(url, **how):
        found.asked.append({"url": url, **how})
        answer = found.answers.pop(0) if len(found.answers) > 1 else found.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(transcriber.requests, "post", post)
    return found


@pytest.fixture
def audio(tmp_path):
    """Twenty-five seconds of noise, with silence from 7.5 to 8.5 and from 16 to 17."""
    sound = np.random.default_rng(1).integers(-8000, 8000, 25 * 16000, dtype=np.int16)
    for a, b in ((7.5, 8.5), (16, 17)):
        sound[int(a * 16000):int(b * 16000)] = 0
    path = tmp_path / "episode.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", "16000", "-ac", "1", "-i", "pipe:0", str(path)],
                   input=sound.tobytes(), check=True)
    return path


@pytest.fixture
def short_pieces(monkeypatch):
    monkeypatch.setattr(transcriber, "PIECE_SEC", 10)
    monkeypatch.setattr(transcriber, "SEAM_SEC", 5)


@pytest.fixture
def kept(tmp_path):
    return transcriber.Kept(tmp_path)


# ---- the audio -----------------------------------------------------------------------------------

def test_an_episode_is_split_where_it_is_quiet_and_nothing_is_lost(audio, short_pieces):
    pieces = list(transcriber._pieces(audio))
    assert len(pieces) == 3 and sum(len(p) for _, p in pieces) == 25 * 16000
    assert pieces[0][0] == 0 and 7.5 < pieces[1][0] < 8.5 and 16 < pieces[2][0] < 17
    at = 0
    for start, samples in pieces:
        assert start == at / 16000
        at += len(samples)


def test_audio_as_long_as_a_piece_to_the_sample_is_split_and_what_isnt_audio_says_so(audio, monkeypatch, tmp_path):
    monkeypatch.setattr(transcriber, "PIECE_SEC", 25)
    monkeypatch.setattr(transcriber, "SEAM_SEC", 10)
    assert sum(len(p) for _, p in transcriber._pieces(audio)) == 25 * 16000
    junk = tmp_path / "junk.mp3"
    junk.write_bytes(b"not audio")
    with pytest.raises(captions.CaptionError, match="can't be read"):
        list(transcriber._pieces(junk))


# ---- asking --------------------------------------------------------------------------------------

def test_a_local_server_is_sent_each_piece_and_its_times_are_moved(audio, short_pieces, server, kept):
    ctx = Ctx()
    found = transcriber.Endpoint("http://whisper.test/v1/", "some/model").transcribe(ctx, audio, kept, "en", 25.0)
    assert len(server.asked) == 3
    ask = server.asked[0]
    assert ask["url"] == "http://whisper.test/v1/audio/transcriptions" and ask["headers"] is None
    assert ask["data"] == {"model": "some/model", "response_format": "verbose_json", "temperature": 0,
                           "language": "en", "vad_filter": "true", "timestamp_granularities[]": ["segment", "word"]}
    assert ask["files"]["file"][1][:4] == b"fLaC"
    starts = [s["words"][0][0] for s in found["segments"]]
    assert starts[0] == 1.0 and 8.5 < starts[1] < 9.5 and 17 < starts[2] < 18
    assert found["duration"] == 25.0 and found["language"] == "en"
    assert ctx.steps == ["Transcribing"] and ctx.done[-1] == 1.0


def test_openrouter_is_sent_json_and_told_who_to_ask_first(audio, server, kept):
    found = transcriber.Endpoint(openrouter.API, TURBO, KEY).transcribe(Ctx(), audio, kept, None)
    (ask,) = server.asked
    assert ask["url"] == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert ask["headers"] == {"Authorization": f"Bearer {KEY}"} and "files" not in ask
    sent = ask["json"]
    assert sent["provider"] == {"order": ["deepinfra"]} and sent["input_audio"]["format"] == "flac"
    assert base64.b64decode(sent["input_audio"]["data"])[:4] == b"fLaC"
    assert "vad_filter" not in sent and "language" not in sent
    assert found["language"] == "en"  # it said "english"


def test_other_hosted_servers_arent_sent_a_field_they_refuse(audio, server, kept):
    transcriber.Endpoint("https://api.groq.com/openai/v1", "whisper-large-v3", "k").transcribe(Ctx(), audio, kept)
    assert "vad_filter" not in server.asked[0]["data"]


def test_a_busy_server_is_asked_again(audio, server, kept):
    server.answers = [Reply({"error": {"message": "slow down"}}, 429, {"Retry-After": "0"}),
                      transcriber.requests.ConnectionError("x"), Reply(None, 503), Reply(spoken("Hello."))]
    assert transcriber.Endpoint("http://w/v1", "m").transcribe(Ctx(), audio, kept)["segments"]
    assert len(server.asked) == 4
    server.answers = [Reply(None, 503)]
    with pytest.raises(captions.CaptionError, match="503"):
        transcriber.Endpoint("http://w/v1", "other").transcribe(Ctx(), audio, kept)
    assert len(server.asked) == 4 + transcriber.TRIES


@pytest.mark.parametrize("url, reply, says", [
    (openrouter.API, Reply({}, 401), "add another"),
    (openrouter.API, Reply({}, 402), "out of credit"),
    ("http://w/v1", Reply({"detail": "no such model"}, 404), "no such model"),
    ("http://w/v1", Reply({"error": {"message": "bad\nthing"}}, 400), "bad thing"),
    ("http://w/v1", Reply(None), "isn't a transcription"),
    ("http://w/v1", Reply({"text": "Hello."}), "doesn't say when"),
])
def test_what_asking_again_wont_help_says_why_at_once(audio, server, kept, url, reply, says):
    server.answers = [reply]
    with pytest.raises(captions.CaptionError, match=says) as failed:
        transcriber.Endpoint(url, "m", KEY).transcribe(Ctx(), audio, kept)
    assert len(server.asked) == 1 and KEY not in str(failed.value)


def test_a_cancel_doesnt_wait_for_the_answer(audio, monkeypatch, kept):
    import threading
    answered = threading.Event()
    monkeypatch.setattr(transcriber.requests, "post", lambda *a, **k: answered.wait(30))
    ctx = Ctx()
    ctx.cancel = True
    with pytest.raises(jobs.Cancelled):
        transcriber.Endpoint("http://w/v1", "m").transcribe(ctx, audio, kept)
    answered.set()


# ---- what comes back -------------------------------------------------------------------------------

def heard(answer, start=0.0, length=60.0):
    return [w for s in transcriber._heard(answer, start, length) for w in s["words"]]


def test_words_get_their_spaces_and_punctuation_back():
    text = 'Well, "hello there," she said. It\'s 10% off at acme.com!'
    want = [" Well,", ' "hello', ' there,"', " she", " said.", " It's", " 10%", " off", " at", " acme.com!"]
    for how in ({"bare": True}, {"spaced": True}, {}):
        assert [w for _, _, w in heard(spoken(text, **how))] == want
    assert "".join(w for _, _, w in heard(spoken(text, bare=True))) == f" {text}"


def test_words_run_together_missing_or_unlike_the_text_lose_nothing():
    answer = spoken("Ten percent off. Hello again to you all.")
    answer["words"][2:4] = [{"start": 2.0, "end": 3.0, "word": "offHello"}]
    assert [w for _, _, w in heard(answer)] == [" Ten", " percent", " off. Hello", " again", " to", " you", " all."]
    del answer["words"][3]  # "again"
    assert "".join(w for _, _, w in heard(answer)) == " " + answer["text"]
    answer = {**spoken("one two three"), "text": "x", "segments": []}
    assert [w for _, _, w in heard(answer)] == [" one", " two", " three"]


def test_a_language_without_spaces_gets_none():
    words = [{"start": i, "end": i + 1, "word": w} for i, w in enumerate(["今日", "は", "海", "です"])]
    answer = {"text": "今日は、海です。", "segments": [], "words": words}
    assert "".join(w for _, _, w in heard(answer)).strip() == "今日は、海です。"


def test_a_word_doesnt_start_with_the_music_before_it():
    answer = spoken("Hello and welcome. Call 1-800-555-0199 now.")
    answer["words"][0].update(start=0, end=8.8)
    answer["words"][4].update(start=11, end=15)  # a number takes a while to say
    for w in answer["words"][1:4] + answer["words"][5:]:
        w.update(start=w["start"] + 8, end=w["end"] + 8)
    answer["segments"][0].update(start=0, end=20)
    found = heard(answer)
    assert found[0] == [8.3, 8.8, " Hello"]
    assert found[4][:2] == [11, 15]


def test_words_under_each_segment_none_at_all_and_speech_made_up():
    said = spoken("Hello there.")
    nested = {"text": said["text"], "segments": [{**said["segments"][0], "words": said["words"]}]}
    assert [w for _, _, w in heard(nested, start=100)] == [" Hello", " there."]
    assert heard(nested, start=100)[0][:2] == [101.0, 101.5]
    (only,) = transcriber._heard({"text": "Hi.", "segments": [{"start": 1, "end": 2, "text": " Hi."}]}, 10, 60)
    assert only == {"start": 11.0, "end": 12.0, "text": " Hi.", "words": []}
    music = {"start": 20, "end": 24, "text": " Thanks for watching.", "no_speech_prob": 0.9, "avg_logprob": -1.4}
    said["segments"].append(music)
    said["words"].append({"start": 21, "end": 22, "word": "Thanks"})
    assert [w for _, _, w in heard(said)] == [" Hello", " there."]
    assert transcriber._heard({"text": "", "segments": []}, 0, 60) == []


# ---- which one is used ------------------------------------------------------------------------------

@pytest.fixture
def account(monkeypatch):
    """OpenRouter's side of adding a key."""
    found = SimpleNamespace(key=Reply({"data": {"label": "sk-or-v1-sec...ret"}}), asked=[], models=Reply({"data": [
        {"id": "openai/whisper-1", "name": "OpenAI: Whisper 1", "pricing": {"prompt": "0.0001"}},
        {"id": TURBO, "name": "OpenAI: Whisper Large V3 Turbo", "pricing": {"prompt": "0.00000333"}},
        {"id": "other/stt", "name": "Other", "pricing": {"prompt": "0.1"}}]}))

    def get(url, headers=None, **how):
        found.asked.append((url, headers))
        answer = found.key if url.endswith("/key") else found.models
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(openrouter.requests, "get", get)
    return found


def test_a_key_is_checked_and_kept_in_a_file_of_its_own(account, tmp_path):
    openrouter.connect(tmp_path, f" {KEY}\n")
    assert account.asked[0] == (f"{openrouter.API}/key", {"Authorization": f"Bearer {KEY}"})
    found = openrouter.status(tmp_path)
    assert found["connected"] and found["captions"] and found["model"] == TURBO and KEY not in json.dumps(found)
    assert [(m["name"], round(m["hour"], 3)) for m in found["models"]] == [
        ("Whisper Large V3 Turbo", 0.012), ("Whisper 1", 0.36)]  # cheapest first, and only Whispers
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "openrouter.json").stat().st_mode) == 0o600

    assert openrouter.choose(tmp_path, "openai/whisper-1") and not openrouter.choose(tmp_path, "other/stt")
    openrouter.disconnect(tmp_path)
    assert KEY not in (tmp_path / "openrouter.json").read_text() and not openrouter.status(tmp_path)["captions"]
    assert not openrouter.choose(tmp_path, TURBO)
    account.models = Reply(None, 500)
    openrouter.connect(tmp_path, KEY)
    assert openrouter.status(tmp_path)["model"] == "openai/whisper-1"  # still the one picked
    assert openrouter.status(tmp_path)["models"] == openrouter.MODELS


@pytest.mark.parametrize("key, reply, says", [
    (KEY, Reply({"error": {}}, 401), "doesn't accept"),
    (KEY, Reply(None, 500), "500"),
    (KEY, openrouter.requests.ConnectionError("x"), "Couldn't reach"),
    ("two words", None, "isn't an OpenRouter key"),
    ("", None, "isn't an OpenRouter key"),
])
def test_a_key_that_wont_do_isnt_kept(account, tmp_path, key, reply, says):
    account.key = reply
    with pytest.raises(openrouter.KeyRefused, match=says):
        openrouter.connect(tmp_path, key)
    assert not openrouter.status(tmp_path)["connected"]


def test_which_transcriber_is_used(account, tmp_path, monkeypatch):
    for name in ("URL", "MODEL", "KEY"):
        monkeypatch.delenv(f"PODBLOCK_WHISPER_{name}", raising=False)
    settings = Settings.from_env(data_dir=tmp_path)
    assert not transcriber.ready(settings) and transcriber.endpoint(settings) is None
    monkeypatch.setenv("PODBLOCK_WHISPER_URL", "http://whisper:8000/v1/")
    settings = Settings.from_env(data_dir=tmp_path)
    with pytest.raises(captions.CaptionError, match="PODBLOCK_WHISPER_MODEL"):
        transcriber.endpoint(settings)
    monkeypatch.setenv("PODBLOCK_WHISPER_URL", "http://speaches:8000/v1")
    monkeypatch.setenv("PODBLOCK_WHISPER_MODEL", "some/whisper")
    monkeypatch.setenv("PODBLOCK_WHISPER_KEY", "hush")
    settings = Settings.from_env(data_dir=tmp_path)
    found = transcriber.endpoint(settings)
    assert (found.url, found.model, found._key) == ("http://speaches:8000/v1", "some/whisper", "hush")
    assert "hush" not in repr(settings)

    openrouter.connect(tmp_path, KEY)
    assert transcriber.endpoint(settings).openrouter
    openrouter.choose(tmp_path, captions=False)
    assert transcriber.endpoint(settings).url == "http://speaches:8000/v1"
    settings.whisper_url = None
    assert not transcriber.ready(settings)


@pytest.fixture
def job(account, db, tmp_path, audio):
    """Runs the episode's captions job with OpenRouter, and says how it went."""
    openrouter.connect(tmp_path, KEY)
    settings = Settings(data_dir=tmp_path, media_dir=tmp_path / "media")
    db.execute("INSERT INTO podcasts (id, name, language) VALUES (1, 'Show', 'en-US')")
    db.execute("INSERT INTO episodes (id, guid, podcast_id, state, original_path, transcripts, duration) "
               "VALUES (1, 'ep-1', 1, 'ready', ?, '[]', 25)", (str(audio),))
    db.commit()

    def run(force=False):
        captions.queue(db, settings, [1], None, force=force)
        return worker.run_job(settings, db, jobs.claim(db, kinds=(captions.KIND,)))

    return run


def test_a_captions_job_with_openrouter(job, db, server):
    server.answers = [Reply(spoken("Hello there. This is the show, and it has begun.", bare=True))]
    assert job() == "done", db.execute("SELECT error FROM jobs").fetchone()[0]
    ep = db.execute("SELECT * FROM episodes WHERE id = 1").fetchone()
    assert server.asked[0]["json"]["language"] == "en"
    assert "Hello there. This is the\nshow, and it has begun." in chapters.read_file(chapters.transcripts(ep)[0])
    assert phrases.words(ep)[:2] == [(1.0, 1.5, "hello"), (1.5, 2.0, "there")]


# ---- a job cut short ----------------------------------------------------------------------------------

class Killed(BaseException):
    """The container stopping: nothing in the job gets to tidy up after it."""


def test_a_restart_carries_on_from_the_piece_it_was_on(job, db, server, short_pieces, tmp_path, monkeypatch):
    pieces = tmp_path / transcriber.PIECES
    said = [Reply(spoken(f"Piece {n}.")) for n in ("one", "two", "three")]
    ask = transcriber.Endpoint._ask

    def stops(self, *how):
        if len(server.asked) == 2:
            raise Killed
        return ask(self, *how)

    monkeypatch.setattr(transcriber.Endpoint, "_ask", stops)
    server.answers = said[:2]
    with pytest.raises(Killed):
        job()
    assert len(list(pieces.iterdir())) == 2
    assert jobs.recover(db) == 1  # the new container puts it back in the queue

    monkeypatch.setattr(transcriber.Endpoint, "_ask", ask)
    server.answers = said[2:]
    assert job() == "done" and len(server.asked) == 3  # only the third was left
    ep = db.execute("SELECT * FROM episodes WHERE id = 1").fetchone()
    assert [w for _, _, w in phrases.words(ep)] == ["piece", "one", "piece", "two", "piece", "three"]
    starts = [a for a, _, w in phrases.words(ep) if w == "piece"]
    assert starts[0] == 1.0 and 8.5 < starts[1] < 9.5 and 17 < starts[2] < 18
    (row,) = db.execute("SELECT audio FROM timings WHERE step = 'captions.transcribe'").fetchall()
    assert 8 < row["audio"] < 9  # the third piece alone, for the time it took

    assert not list(pieces.iterdir())
    assert job(force=True) == "done" and len(server.asked) == 6  # asked for again on purpose: all of it


def test_a_failed_job_keeps_what_it_has_for_the_next_try(job, server, short_pieces):
    server.answers = [Reply(spoken("One.")), Reply({}, 402)]
    assert job() == "failed" and len(server.asked) == 2
    server.answers = [Reply(spoken("Two."))]
    assert job() == "done" and len(server.asked) == 4


def test_kept_pieces_are_only_for_the_same_question_and_dont_pile_up(audio, server, kept, tmp_path):
    def ask(model="m", language=None):
        transcriber.Endpoint("http://w/v1", model).transcribe(Ctx(), audio, kept, language)
        return len(server.asked)

    assert [ask(), ask(), ask(model="other"), ask(language="fr"), ask()] == [1, 1, 2, 3, 3]
    folder = tmp_path / transcriber.PIECES
    for path in folder.iterdir():
        path.write_text("")  # as a power cut can leave them
    assert ask() == 4

    written = max(path.stat().st_mtime for path in folder.iterdir())
    transcriber.prune(tmp_path, now=written + transcriber.KEEP_SEC - 60)
    assert len(list(folder.iterdir())) == 3
    transcriber.prune(tmp_path, now=written + transcriber.KEEP_SEC)
    assert not list(folder.iterdir())
    transcriber.prune(tmp_path / "nowhere")


# ---- the Account page ---------------------------------------------------------------------------------

@pytest.fixture
def site(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from podblock.web.app import create_app
    settings = Settings(data_dir=tmp_path, media_dir=tmp_path / "media", api_key="k", background=False)
    app = create_app(settings)

    def client(**login):
        made = TestClient(app, follow_redirects=False)
        made.post("/login", data=login or {"username": "admin", "password": "k", "key": "k"})
        return made

    return SimpleNamespace(settings=settings, client=client)


def test_the_admin_adds_a_key_picks_a_model_and_takes_it_out(account, site):
    admin = site.client()
    page = admin.get("/account").text
    assert "sk-or-…" in page and "/downloads/transcribe" not in admin.get("/downloads").text
    account.key = Reply({}, 401)
    admin.post("/openrouter/connect", data={"key": KEY})
    assert "accept that key" in admin.get("/account").text
    account.key = Reply({"data": {"label": "my key"}})
    assert admin.post("/openrouter/connect", data={"key": KEY}).headers["location"] == "/account#openrouter"
    page = admin.get("/account").text
    assert "<strong>my key</strong>" in page and KEY not in page and "(from $0.012 an hour)" in page
    assert 'name="use"' not in page  # nothing else to make them with

    admin.post("/openrouter/settings", data={"model": "openai/whisper-1"})
    assert '<option value="openai/whisper-1" selected>' in admin.get("/account").text
    admin.post("/openrouter/settings", data={"model": "silly"})
    assert "have that model" in admin.get("/account").text

    site.settings.whisper_url, site.settings.whisper_model = "http://whisper:8000/v1", "w"
    assert 'name="use"' in admin.get("/account").text
    admin.post("/openrouter/settings", data={"model": TURBO, "use": "server"})
    assert transcriber.endpoint(site.settings).model == "w"
    admin.post("/openrouter/settings", data={"model": TURBO, "use": "openrouter"})
    assert transcriber.endpoint(site.settings).model == TURBO
    admin.post("/openrouter/disconnect")
    assert "sk-or-…" in admin.get("/account").text and not openrouter.status(site.settings.data_dir)["connected"]


def test_only_the_admin_sees_or_changes_it(account, site):
    from podblock.app import accounts
    from podblock.app.db import connect
    db = connect(site.settings.db_path)
    accounts.create_user(db, "ann", "password1")
    db.close()
    ann = site.client(username="ann", password="password1")
    assert ann.get("/account").status_code == 200 and "OpenRouter" not in ann.get("/account").text
    for path in ("connect", "settings", "disconnect"):
        assert ann.post(f"/openrouter/{path}").status_code == 403
