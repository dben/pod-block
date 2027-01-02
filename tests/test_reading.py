"""Ads found by reading, from a download to the cut, and new episodes held back for that or for their captions: with
real audio, and stand-ins for the transcriber and the language model."""

import json
import shutil
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")

from fastapi.testclient import TestClient

from fakes import URL, FakeWeb, item, rss
from podblock.app import (
    accounts,
    ad_job,
    ads,
    captions,
    chapters,
    following,
    jobs,
    library,
    llm,
    private_feeds,
    processing,
    reading,
    retention,
    transcriber,
    worker,
)
from podblock.app.ads import Ad
from podblock.app.config import Settings
from podblock.app.db import connect
from podblock.feed import parse_feed
from podblock.web.app import create_app

LENGTH = 98  # seconds of each episode (fakes.make_episodes)
LINES = 9  # said in it: one every ten seconds, each four seconds long


def heard(says="word"):
    """What the transcriber makes of an episode: line n starts at (n - 1) * 10 + 1 seconds."""
    return {"language": "en", "duration": LENGTH, "segments": [
        {"words": [[n * 10 + 1 + i, n * 10 + 1.9 + i, f" {says}{n}{w}"] for i, w in enumerate("abcd")]}
        for n in range(LINES)]}


def answer(*found):
    return json.dumps({"ads": [{"first": a, "last": b, "kind": kind, "reason": reason[0] if reason else "a mattress"}
                               for a, b, kind, *reason in found]})


class FakeModel:
    """Answers with `says`, or the next of it when it is a list; raises it when it is an error."""

    name = "fake"

    def __init__(self):
        self.says = answer((3, 4, "host-read"))
        self.asked = []
        self.meanwhile = None  # called while it thinks

    def ask(self, instructions, text, schema):
        self.asked.append(text)
        if self.meanwhile:
            self.meanwhile()
        says = self.says.pop(0) if isinstance(self.says, list) else self.says
        if isinstance(says, Exception):
            raise says
        return llm.Answer(says, {"input": 100, "output": 10})


class Env:
    def __init__(self, tmp_path, monkeypatch, audio_files):
        self.files = dict(audio_files)
        self.web, self.model = FakeWeb(monkeypatch), FakeModel()
        self.items = [item(n) for n in (1, 2)]
        self.web.pages[URL] = rss(*self.items)
        monkeypatch.setattr(processing, "COMPARE_WITH", 1)  # one episode at a time, so nothing repeats
        monkeypatch.setattr(processing, "download", self.download)
        monkeypatch.setattr(chapters, "get", self.get)
        monkeypatch.setattr(transcriber.Endpoint, "transcribe", self.transcribe)
        monkeypatch.setattr(llm, "configured", lambda settings: self.model)
        self.hearing = None  # called while it is transcribed
        self.extras, self.transcribed, self.says = {}, 0, "word"
        self.settings = Settings(data_dir=tmp_path / "data", media_dir=tmp_path / "media", api_key="k",
                                 background=False, whisper_url="http://whisper.test",
                                 whisper_model="w", llm="endpoint",
                                 llm_url="http://llm.test", llm_model="m")
        self.client = TestClient(create_app(self.settings), follow_redirects=False)
        self.client.post("/login", data={"key": "k"})
        self.db = connect(self.settings.db_path)
        self.pod = following.add_podcast(self.db, URL).podcast_id
        self.admin = accounts.admin_id(self.db)
        library.subscribe(self.db, self.admin, self.pod)
        self.id = self.db.execute("SELECT id FROM episodes WHERE guid = 'ep-1'").fetchone()[0]
        self.other = self.db.execute("SELECT id FROM episodes WHERE guid = 'ep-2'").fetchone()[0]

    def download(self, url, dest, progress=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.files[url], dest)
        return dest

    def get(self, url):
        return self.extras[url]  # a KeyError, like a 404, leaves one out

    def transcribe(self, *args, **how):
        self.transcribed += 1
        if self.hearing:
            self.hearing()
        return heard(self.says)

    def turn_on(self, leave_promos=False, hold=False):
        reading.save_settings(self.db, self.pod, True, leave_promos, hold)

    def process(self, ep_id=None):
        jobs.enqueue(self.db, "process", [ep_id or self.id], None, skip_ready=False)
        return self.run()

    def run(self):
        return worker.run_queue(self.settings)

    def ep(self, ep_id=None):
        return self.db.execute("SELECT * FROM episodes WHERE id = ?", (ep_id or self.id,)).fetchone()

    def set(self, **values):
        self.db.execute(f"UPDATE episodes SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                        (*values.values(), self.id))
        self.db.commit()

    def cut(self, ep_id=None):
        """What is cut of an episode: the stretches not kept, in whole seconds."""
        ep, at, gone = self.ep(ep_id), 0.0, []
        for a, b in [*json.loads(ep["cut_spec"]), [ep["duration"], ep["duration"]]]:
            if a - at > 1:
                gone.append((round(at), round(a)))
            at = b
        return gone

    def jobs(self, kind):
        return self.db.execute("SELECT * FROM jobs WHERE kind = ? ORDER BY id", (kind,)).fetchall()

    def feeds(self):
        """The guids in the show's feed, and in the omni feed."""
        anon = TestClient(self.client.app)
        tokens = (private_feeds.feed_token(self.db, self.admin, self.pod),
                  private_feeds.omni_token(self.db, self.admin))
        return [[e.guid.split("/")[-1] for e in parse_feed(anon.get(f"/p/{t}/{name}").content, "x").episodes]
                for t in tokens for name in ("feed.xml", "downloaded.xml")]

    def page(self):
        return self.client.get(f"/episodes/{self.id}").text

    def timeline(self):
        return processing.timeline(self.db, self.id, library.report(self.db, self.id))["ads"]

    def keep(self, start, end, on=True):
        res = self.client.post(f"/episodes/{self.id}/edits", json={"ads": [{"start": start, "end": end, "keep": on}]})
        assert res.status_code == 200, res.text
        self.run()


@pytest.fixture
def env(tmp_path, monkeypatch, audio_files):
    made = Env(tmp_path, monkeypatch, audio_files)
    yield made
    made.db.close()


# ---- what is cut ------------------------------------------------------------------------

def test_nothing_is_read_for_a_show_that_has_it_off_or_with_no_model_set(env):
    env.process()
    assert env.cut() == [] and env.ep()["ads_check"] is None and not env.jobs("ads")
    assert "read_ads" in env.client.get(f"/podcasts/{env.pod}?tab=settings").text

    env.turn_on()
    env.settings.llm = None
    env.process(env.other)
    assert env.ep(env.other)["ads_check"] is None and not env.jobs("ads") and not env.model.asked
    assert ad_job.due(env.db, env.settings) == []


def test_a_download_is_cut_then_read_and_cut_again_without_its_ads(env):
    env.turn_on()
    seen = {}

    def meanwhile():  # the episode is ready while the model thinks, and the database can be written to
        seen["state"] = env.ep()["state"]
        other = connect(env.settings.db_path)
        other.execute("PRAGMA busy_timeout = 100")
        other.execute("UPDATE users SET username = username")
        other.commit()
        other.close()

    env.model.meanwhile = meanwhile
    env.process()

    assert seen["state"] == "ready"
    assert env.cut() == [(21, 35)]  # lines 3 and 4
    ep = env.ep()
    assert ep["state"] == "ready" and ep["ads_check"] == "done"
    assert [j["state"] for j in env.jobs("ads")] == ["done"]
    assert [c["title"] for c in json.loads(ep["cut_chapters"])] == ["Start", "14 sec ad break cut"]
    assert "word2" not in chapters.transcript(ep, "vtt") and "word4" in chapters.transcript(ep, "vtt")
    assert env.timeline() == [{"id": "a0", "type": "ad", "kind": "host-read", "title": "Host's ad",
                               "reason": "a mattress", "start": 21.0, "end": 34.9, "kept": False, "refused": False}]
    page = env.page()
    assert "in 1 section" in page and "Read for ads: 1 ad found." in page
    sent = env.model.asked[0]
    assert "Podcast: Example Show\nEpisode: Episode 1\n" in sent and "http" not in sent and "token" not in sent


def test_cutting_it_again_uses_the_same_finds_and_asks_nothing(env):
    env.turn_on()
    env.process()
    env.process()
    assert env.cut() == [(21, 35)] and len(env.model.asked) == 1 and env.transcribed == 1


def test_a_show_with_a_feed_transcript_gets_captions_to_read(env):
    env.extras["https://example.com/1.vtt"] = b"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nHello there.\n"
    env.web.pages[URL] = rss(item(1, extra='<podcast:transcript url="https://example.com/1.vtt" type="text/vtt"/>'),
                             env.items[1])
    following.refresh(env.db, env.pod)
    env.db.execute("UPDATE podcasts SET transcript_check = 0")
    env.db.commit()
    env.process()
    assert env.transcribed == 0  # the feed's own does

    env.turn_on()
    env.client.post(f"/episodes/{env.id}/read-ads")
    env.run()
    assert env.transcribed == 1 and env.cut() == [(21, 35)]
    assert [t.get("rel") for t in chapters.transcripts(env.ep())] == ["captions"]


def test_promos_and_the_shows_own_plugs_can_be_left_in(env):
    env.turn_on()
    env.model.says = answer((1, 1, "promo"), (3, 3, "host-read"), (5, 5, "self-promotion"), (7, 7, "inserted"))
    env.process()
    assert env.cut() == [(1, 5), (21, 25), (41, 45), (61, 65)]

    form = {"retention_days": 7, "refresh_minutes": 60, "ads_shown": "true", "read_ads": "true"}
    env.client.post(f"/podcasts/{env.pod}/settings", data={**form, "leave_promos": "true"})
    env.run()
    assert env.cut() == [(21, 25), (61, 65)]
    env.client.post(f"/podcasts/{env.pod}/settings", data={**form, "read_ads": ""})
    env.run()
    assert env.cut() == [] and env.timeline() == []
    env.client.post(f"/podcasts/{env.pod}/settings", data=form)
    env.run()
    assert len(env.cut()) == 4 and len(env.model.asked) == 1  # from the finds it had


def test_settings_are_saved_only_where_the_form_shows_them(env):
    form = {"retention_days": 7, "refresh_minutes": 60}
    env.turn_on(hold=True)
    env.client.post(f"/podcasts/{env.pod}/settings", data=form)
    assert tuple(reading._podcast(env.db, env.pod)) == (1, 0, 1)
    env.client.post(f"/podcasts/{env.pod}/settings", data={**form, "ads_shown": "true"})
    assert tuple(reading._podcast(env.db, env.pod)) == (0, 0, 0)
    env.settings.llm = None
    assert "ads_shown" not in env.client.get(f"/podcasts/{env.pod}?tab=settings").text


def test_ads_back_to_back_are_cut_with_what_plays_between_them():
    found = [Ad(3, 4, "inserted", "a", 20, 34), Ad(5, 5, "inserted", "b", 38, 44), Ad(7, 7, "promo", "c", 50, 54),
             Ad(8, 9, "promo", "d", 70, 80)]
    assert reading.joined([]) == []
    assert [(a["start"], a["end"]) for a in reading.joined(found)] == [
        (20, 38), (38, 44),  # a line of the show comes next
        (50, 54), (70, 80)]  # sixteen seconds of something is more than a gap between ads


# ---- an answer past belief ------------------------------------------------------------------

def test_an_answer_marking_too_much_cuts_nothing_and_says_so(env):
    env.turn_on(hold=True)
    env.model.says = answer((1, 3, "inserted"))  # 24 of 98 seconds: just under a quarter
    env.process()
    assert env.cut() == [(1, 25)] and env.ep()["ads_check"] == "done"

    env.model.says = answer((1, 3, "inserted"), (6, 6, "promo"))
    env.client.post(f"/episodes/{env.id}/read-ads")
    env.run()
    assert env.cut() == [] and env.ep()["state"] == "ready" and env.ep()["ads_check"] == "too much"
    page = env.page()
    assert "none of them cut. 28% of the episode was marked as ads, and over 25% is never cut." in page
    assert [(a["refused"], a["kept"]) for a in env.timeline()] == [(True, False)] * 2 and "in 0 sections" in page
    assert env.feeds() == [["ep-1"]] * 4


def test_one_ad_can_only_be_so_long():
    hour = 3600.0
    assert reading.too_much([{"start": 0, "end": 290}], hour) is None
    assert reading.too_much([{"start": 0, "end": 610}], hour) == \
        "10 minutes were marked as one ad, and over 5 is never cut"
    assert reading.too_much([], hour) is None


# ---- keeping one ----------------------------------------------------------------------------

def test_keep_puts_an_ad_back_and_outlasts_cutting_and_reading_it_again(env):
    env.turn_on()
    env.model.says = answer((3, 4, "host-read"), (7, 7, "inserted", "a bank"))
    env.process()
    env.keep(21, 34.9)
    assert env.cut() == [(61, 65)]
    assert [(a["kept"], a["reason"]) for a in env.timeline()] == [(True, "a mattress"), (False, "a bank")]
    env.process()
    assert env.cut() == [(61, 65)]

    env.model.says = answer((3, 5, "host-read"))  # another answer, ending a line later
    env.client.post(f"/episodes/{env.id}/read-ads")
    env.run()
    assert len(env.model.asked) == 2 and env.cut() == []

    env.keep(21, 34.9, on=False)
    assert env.cut() == [(21, 45)]


def test_a_kept_stretch_is_kept_inside_a_much_longer_ad():
    assert reading._less(100, 160, [(98, 150)]) == []
    assert reading._less(100, 240, [(100, 130)]) == [(130, 240)]
    assert reading._less(100, 240, [(150, 180)]) == [(100, 150), (180, 240)]
    assert reading._less(100, 240, [(102, 130)]) == [(130, 240)]  # two seconds at the front aren't worth a cut
    assert reading._less(100, 102, []) == [(100, 102)]


def test_keeping_one_ad_leaves_its_neighbours_keep_alone():
    both = reading.keep([(100, 130)], 129, 160, True)
    assert both == [(100, 130), (129, 160)]
    assert reading.keep(both, 129, 160, False) == [(100, 130)]
    assert reading.keep(both, 101, 131, False) == [(129, 160)]


def test_the_models_words_are_text_wherever_they_are_shown(env):
    env.turn_on()
    nasty = '</script><img src=x onerror="alert(1)">'
    env.model.says = answer((3, 4, "host-read", nasty))
    env.process()
    page = env.page()
    assert "<img src=x" not in page and "</script><img" not in page
    assert env.timeline()[0]["reason"] == nasty
    env.model.says = llm.ModelError(nasty)
    env.client.post(f"/episodes/{env.id}/read-ads")
    env.run()
    assert "&lt;img src=x" in env.page() and "<img src=x" not in env.page() + env.client.get("/jobs").text


# ---- when the model fails -------------------------------------------------------------------

@pytest.mark.parametrize("failure", [llm.ModelError("the server is down"), "not JSON at all",
                                     answer((4, 99, "promo"))])
def test_when_the_model_fails_the_episode_is_out_anyway_and_tried_again_later(env, failure):
    env.turn_on()
    env.model.says = [failure, answer((3, 4, "host-read"))]
    env.process()
    ep = env.ep()
    assert ep["state"] == "ready" and env.cut() == [] and Path(ep["cut_path"]).exists()
    assert (ep["ads_check"], ep["ads_tries"]) == ("waiting", 1)
    assert ep["ads_next_at"] == pytest.approx(time.time() + ad_job.BACKOFF[0], abs=60)
    assert env.jobs("ads")[0]["state"] == "failed" and "tried again in 5 min" in env.jobs("ads")[0]["error"]
    assert "Not read for ads yet." in env.page() and env.feeds() == [["ep-1"]] * 4

    assert ad_job.due(env.db, env.settings) == []  # not yet
    assert ad_job.due(env.db, env.settings, now=ep["ads_next_at"] + 1) == [env.id]
    env.run()
    assert env.cut() == [(21, 35)] and env.ep()["ads_tries"] == 0 and env.ep()["ads_note"] is None


def test_an_error_nobody_foresaw_waits_its_turn_too(env):
    env.turn_on()
    env.model.says = ZeroDivisionError("a bug")
    env.process()
    ep = env.ep()
    assert (ep["state"], ep["ads_check"], ep["ads_tries"]) == ("ready", "waiting", 1)
    assert ep["ads_note"] == "Something went wrong while reading it."
    assert ad_job.due(env.db, env.settings) == []


def test_it_gives_up_after_so_many_tries(env):
    env.turn_on()
    env.model.says = llm.ModelError("the server is down")
    env.process()
    for n, wait in enumerate(ad_job.BACKOFF, start=1):
        ep = env.ep()
        assert (ep["ads_check"], ep["ads_tries"]) == ("waiting", n)
        assert ep["ads_next_at"] == pytest.approx(time.time() + wait, abs=60)
        ad_job.due(env.db, env.settings, now=ep["ads_next_at"] + 1)
        env.run()
    assert env.ep()["ads_check"] == "failed" and len(env.model.asked) == len(ad_job.BACKOFF) + 1
    assert ad_job.due(env.db, env.settings, now=time.time() + 1e7) == []
    assert "Couldn&#39;t be read for ads. The server is down." in env.page().replace("Couldn't", "Couldn&#39;t")

    env.model.says = answer((3, 4, "host-read"))  # Retry, on the jobs page
    env.client.post(f"/jobs/{env.jobs('ads')[-1]['id']}/retry")
    env.run()
    assert env.cut() == [(21, 35)]


def test_an_allowance_used_up_stops_every_episode_for_a_while(env):
    env.turn_on()
    env.model.says = llm.LimitReached("usage limit reached")
    for ep_id in (env.id, env.other):
        jobs.enqueue(env.db, "process", [ep_id], None)
    env.run()
    assert len(env.model.asked) == 1  # the second wasn't tried
    assert env.ep()["ads_next_at"] >= time.time() + ad_job.LIMIT_WAIT - 60
    other = env.ep(env.other)
    assert other["state"] == "ready" and other["ads_check"] == "waiting" and other["ads_tries"] == 0
    assert ad_job.due(env.db, env.settings) == []

    env.db.execute("UPDATE settings SET value = '1' WHERE key = ?", (reading.PAUSED,))  # an hour goes by
    env.db.execute("UPDATE episodes SET ads_next_at = 1 WHERE ads_next_at IS NOT NULL")
    env.db.commit()
    env.model.says = answer((3, 4, "host-read"))
    assert sorted(ad_job.due(env.db, env.settings)) == sorted([env.id, env.other])
    env.run()
    assert (21, 35) in env.cut() and (21, 35) in env.cut(env.other)


def test_reading_it_again_is_tried_later_too_and_the_old_finds_stay_meanwhile(env):
    env.turn_on()
    env.process()
    env.model.says = [llm.ModelError("down"), answer((7, 7, "inserted"))]
    env.client.post(f"/episodes/{env.id}/read-ads")
    env.run()
    assert env.cut() == [(21, 35)] and env.ep()["ads_check"] == "waiting"
    assert ad_job.due(env.db, env.settings, now=env.ep()["ads_next_at"] + 1) == [env.id]
    env.run()
    assert env.cut() == [(61, 65)] and len(env.model.asked) == 3


def test_captions_that_never_come_are_asked_for_only_so_often(env, monkeypatch):
    def fail(*args, **how):
        raise captions.CaptionError("the transcriber failed")

    monkeypatch.setattr(transcriber.Endpoint, "transcribe", fail)
    env.turn_on(hold=True)
    env.process()
    now = time.time()
    for _ in range(20):
        now += 50 * 3600
        ad_job.due(env.db, env.settings, now=now)
        env.run()
    assert env.ep()["ads_check"] == "failed" and len(env.jobs("captions")) == len(ad_job.BACKOFF) + 1
    assert env.ep()["ads_note"] == "It has no captions to read." and env.feeds() == [["ep-1"]] * 4


def test_cancelling_stops_it_until_someone_asks(env):
    env.turn_on(hold=True)
    env.model.meanwhile = lambda: jobs.cancel(env.db, env.jobs("ads")[-1]["id"])
    env.process()
    assert env.jobs("ads")[0]["state"] == "cancelled" and env.ep()["ads_check"] == "failed"
    assert env.cut() == [] and env.feeds() == [["ep-1"]] * 4

    env.model.meanwhile = None
    reading.wait(env.db, [env.id])
    reading.queue(env.db, env.settings, [env.id], None)
    jobs.cancel(env.db, env.jobs("ads")[-1]["id"])  # before it started
    assert ad_job.due(env.db, env.settings) == [] and env.ep()["ads_check"] == "failed"

    env.client.post(f"/episodes/{env.id}/read-ads")
    env.run()
    assert env.cut() == [(21, 35)]


def test_a_read_cut_short_by_a_restart_runs_again(env):
    env.turn_on()
    jobs.enqueue(env.db, "process", [env.id], None)
    for lane in ("jobs", "captions"):
        job = jobs.claim(env.db, **worker.LANES[lane])
        worker.run_job(env.settings, env.db, job)
    assert jobs.claim(env.db, **worker.LANES["ads"])["kind"] == "ads"  # and then the worker dies
    jobs.recover(env.db)
    env.run()
    assert env.cut() == [(21, 35)]


# ---- another download ------------------------------------------------------------------------

def download_again(env, file):
    env.files["https://cdn.example.com/1.mp3"] = env.files[file]
    env.set(ready_at=1, processed_at=1)
    assert retention.expire_due(env.db) == [env.id]
    env.process()


def test_finds_stay_with_the_file_they_were_made_from(env):
    env.turn_on()
    env.process()
    env.keep(21, 34.9)
    download_again(env, "https://cdn.example.com/1.mp3")
    assert len(env.model.asked) == 1 and env.cut() == [] and reading.kept(env.ep())  # the same file

    env.model.says, env.says = llm.ModelError("down"), "other"
    download_again(env, "https://cdn.example.com/2.mp3")
    ep = env.ep()
    assert len(env.model.asked) == 2 and env.transcribed == 2  # another: read afresh
    assert env.cut() == [] and ep["ads_found"] is None and ep["ads_kept"] is None and env.timeline() == []


def test_an_answer_about_a_file_replaced_meanwhile_is_dropped(env):
    env.turn_on()

    def replaced():
        env.model.meanwhile = None
        reading.forget(env.db, env.id)
        env.set(original_sha256="another", ads_check="waiting")

    env.model.meanwhile = replaced
    env.process()
    assert env.ep()["ads_found"] is None and env.ep()["ads_check"] == "waiting" and env.cut() == []


def test_finds_made_while_it_is_being_cut_are_cut_next(env, monkeypatch):
    env.turn_on()
    env.process()
    found = env.ep()["ads_found"]
    env.set(ads_found=None, ads_cut=None, ads_check="waiting", ads_hold_until=time.time() + 1000, cut_spec=None)
    real = processing.cut.render

    def render(*args, **how):
        monkeypatch.setattr(processing.cut, "render", real)
        env.set(ads_found=found, ads_check="done")  # the ads job finishes now
        ad_job._cut_again(env.db, env.id, None)
        return real(*args, **how)

    monkeypatch.setattr(processing.cut, "render", render)
    jobs.enqueue(env.db, "process", [env.id], None, skip_ready=False)
    worker.run_job(env.settings, env.db, jobs.claim(env.db))
    assert env.cut() == [] and env.ep()["ads_hold_until"]  # still held: this cut has the ads in
    env.run()
    assert env.cut() == [(21, 35)] and env.ep()["ads_hold_until"] is None


# ---- what is read ------------------------------------------------------------------------------

def test_turning_it_on_sends_nothing_from_before_until_told_to(env):
    env.process()
    env.process(env.other)
    form = {"retention_days": 7, "refresh_minutes": 60, "ads_shown": "true", "read_ads": "true"}
    env.client.post(f"/podcasts/{env.pod}/settings", data=form)
    env.process()  # nor does cutting one again
    ad_job.due(env.db, env.settings)
    env.run()
    assert not env.model.asked and not env.jobs("ads") and not reading.saved(env.ep())
    assert "Not read for ads, as it was downloaded before" in env.page()

    page = env.client.get(f"/podcasts/{env.pod}?tab=settings").text
    assert "2 episodes downloaded before that was turned on" in page and "(3 min)" in page
    env.client.post(f"/podcasts/{env.pod}/read-ads")
    env.run()
    assert len(env.jobs("ads")) == 2 and (21, 35) in env.cut() and (21, 35) in env.cut(env.other)
    assert "Episodes not read for ads" not in env.client.get(f"/podcasts/{env.pod}?tab=settings").text


def test_turning_it_off_forgets_what_was_waiting(env):
    env.turn_on()
    env.model.says = llm.ModelError("down")
    env.process()
    reading.save_settings(env.db, env.pod, False, False, False)
    assert env.ep()["ads_check"] is None
    assert ad_job.due(env.db, env.settings, now=time.time() + 1e6) == []
    env.client.post(f"/episodes/{env.id}/read-ads")
    assert len(env.jobs("ads")) == 1


# ---- holding new episodes ------------------------------------------------------------------------

def test_a_new_episode_is_held_out_of_the_feeds_until_it_is_read(env):
    env.turn_on(hold=True)
    seen = []
    env.model.meanwhile = lambda: seen.append((env.feeds(), "Held for ads" in env.page()))
    env.process()
    assert seen == [([[]] * 4, True)]
    assert env.feeds() == [["ep-1"]] * 4 and env.ep()["ads_hold_until"] is None and "Held for ads" not in env.page()

    env.client.post(f"/episodes/{env.id}/read-ads")  # one that was out already stays out
    env.run()
    assert seen[1] == ([["ep-1"]] * 4, False)

    env.model.says = answer()
    env.process(env.other)
    assert env.feeds() == [["ep-2", "ep-1"], ["ep-2", "ep-1"]] * 2  # nothing to cut lets it out too


def test_without_the_hold_a_new_episode_is_out_at_once(env):
    env.turn_on()
    seen = []
    env.model.meanwhile = lambda: seen.append(env.feeds())
    env.process()
    assert seen == [[["ep-1"]] * 4]


def test_a_hold_ends_by_itself_whatever_goes_wrong(env, monkeypatch):
    env.turn_on(hold=True)
    env.db.execute("UPDATE podcasts SET on_demand = 1")
    env.db.commit()
    env.model.says = llm.ModelError("down")
    env.process()
    until = env.ep()["ads_hold_until"]
    assert until == pytest.approx(time.time() + reading.HOLD_SEC, abs=60) and env.feeds() == [[]] * 4
    env.process()  # cutting it again doesn't start the clock again
    assert env.ep()["ads_hold_until"] == until and env.feeds() == [[]] * 4
    jobs.enqueue(env.db, "process", [env.id], None, skip_ready=False)
    assert env.feeds() == [[]] * 4  # nor does a show with cleaned-up ones on demand let it out while it's cut
    env.run()

    env.set(ads_hold_until=time.time() - 1)
    assert env.feeds() == [["ep-1"]] * 4 and env.ep()["ads_check"] == "waiting"
    env.set(ads_hold_until=until)
    reading.save_settings(env.db, env.pod, True, False, False)  # so does turning the hold off
    assert env.feeds() == [["ep-1"]] * 4


# ---- holding them for their captions ----------------------------------------------------------------

def test_a_new_episode_is_held_until_its_captions_are_done(env):
    seen = []
    env.hearing = lambda: seen.append((env.feeds(), "Held for captions" in env.page()))
    env.process()
    assert seen == [([["ep-1"]] * 4, False)]  # off by default

    captions.save_hold(env.db, env.pod, True)
    env.process(env.other)
    assert not any("ep-2" in feed for feed in seen[1][0])
    assert env.feeds() == [["ep-2", "ep-1"]] * 4 and env.ep(env.other)["captions_hold_until"] is None

    jobs.enqueue(env.db, "process", [env.id], None, skip_ready=False)  # one that was out stays out
    captions.queue(env.db, env.settings, [env.id], None, force=True)
    env.run()
    assert "ep-1" in seen[2][0][0] and env.ep()["captions_hold_until"] is None


def test_one_held_for_captions_says_so_on_its_page(env):
    captions.save_hold(env.db, env.pod, True)
    seen = []
    env.hearing = lambda: seen.append(env.page())
    env.process()
    assert "Held for captions" in seen[0] and "out of the feeds until its captions are done" in seen[0]
    assert "Held for captions" not in env.page()


def test_captions_that_fail_or_are_cancelled_let_it_in(env):
    captions.save_hold(env.db, env.pod, True)

    def fail():
        raise captions.CaptionError("the transcriber failed")

    env.hearing = fail
    env.process()
    assert env.jobs("captions")[0]["state"] == "failed" and env.feeds() == [["ep-1"]] * 4

    jobs.enqueue(env.db, "process", [env.other], None)
    worker.run_job(env.settings, env.db, jobs.claim(env.db, **worker.LANES["jobs"]))
    captions.let_in(env.db)
    assert not any("ep-2" in feed for feed in env.feeds())  # they're still to come
    jobs.cancel(env.db, env.jobs("captions")[-1]["id"])
    captions.let_in(env.db)  # as the worker does every minute
    assert "ep-2" in env.feeds()[0]


def test_a_hold_for_captions_lasts_through_the_recut_they_bring(env):
    captions.save_hold(env.db, env.pod, True)
    env.db.execute("UPDATE podcasts SET intro_phrases = ?", (json.dumps(["word0d"]),))
    env.db.commit()
    jobs.enqueue(env.db, "process", [env.id], None)
    for lane in ("jobs", "captions"):
        worker.run_job(env.settings, env.db, jobs.claim(env.db, **worker.LANES[lane]))
    assert env.ep()["state"] == "queued" and env.feeds() == [[]] * 4  # captioned, and to be cut again
    env.run()
    assert env.cut() == [(0, 5)] and env.feeds() == [["ep-1"]] * 4


def test_a_hold_for_captions_ends_by_itself_and_with_the_setting(env):
    captions.save_hold(env.db, env.pod, True)
    jobs.enqueue(env.db, "process", [env.id], None)
    worker.run_job(env.settings, env.db, jobs.claim(env.db, **worker.LANES["jobs"]))
    assert env.ep()["captions_hold_until"] == pytest.approx(time.time() + captions.HOLD_SEC, abs=60)
    env.set(captions_hold_until=time.time() - 1)
    assert env.feeds() == [["ep-1"]] * 4
    env.set(captions_hold_until=time.time() + 1000)
    form = {"retention_days": 7, "refresh_minutes": 60}
    env.client.post(f"/podcasts/{env.pod}/settings", data=form)
    assert env.feeds() == [[]] * 4  # a form without the setting leaves it be
    env.client.post(f"/podcasts/{env.pod}/settings", data={**form, "captions_shown": "true"})
    assert env.feeds() == [["ep-1"]] * 4
    env.client.post(f"/podcasts/{env.pod}/settings",
                    data={**form, "captions_shown": "true", "hold_for_captions": "true"})
    assert 'name="hold_for_captions" value="true" checked' in env.client.get(
        f"/podcasts/{env.pod}?tab=settings").text


def test_nothing_waits_for_captions_that_wont_be_made(env):
    captions.save_hold(env.db, env.pod, True)
    env.settings.whisper_url = None
    env.process()
    assert env.feeds() == [["ep-1"]] * 4
    assert "hold_for_captions" in env.client.get(f"/podcasts/{env.pod}?tab=settings").text  # on, so it can be undone


def test_with_both_holds_it_waits_for_both(env):
    captions.save_hold(env.db, env.pod, True)
    env.turn_on(hold=True)
    seen = []
    env.model.meanwhile = lambda: seen.append((env.feeds(), "Held for ads" in env.page()))
    env.process()
    assert seen == [([[]] * 4, True)] and env.feeds() == [["ep-1"]] * 4 and env.cut() == [(21, 35)]


# ---- the settings it runs on ----------------------------------------------------------------------

def test_which_model_is_set_by_the_environment(tmp_path, monkeypatch):
    def settings(**env):
        for name in ("", "_URL", "_MODEL", "_KEY", "_EFFORT"):
            monkeypatch.delenv(f"PODBLOCK_LLM{name}", raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Settings.from_env(data_dir=tmp_path)

    assert settings().llm == "chatgpt" and not llm.ready(settings())  # until someone signs in
    with pytest.raises(llm.ModelError):
        llm.configured(settings())
    url = {"PODBLOCK_LLM_URL": "http://llm.test/v1", "PODBLOCK_LLM_MODEL": "m", "PODBLOCK_LLM_KEY": "secret"}
    found = settings(**{**url, "PODBLOCK_LLM_KEY": "hush"})
    assert found.llm == "endpoint" and llm.configured(found).name == "http://llm.test/v1 m"
    assert llm.configured(settings(**url, PODBLOCK_LLM_EFFORT="high")).name == "http://llm.test/v1 m high"
    assert found.llm_key == "hush" and "hush" not in repr(found)
    assert settings(**url, PODBLOCK_LLM="none").llm is None
    assert llm.configured(settings(PODBLOCK_LLM="codex", PODBLOCK_LLM_EFFORT="low")).name == "codex default low"
    with pytest.raises(ValueError, match="PODBLOCK_LLM should be one of codex, endpoint, chatgpt, none"):
        settings(PODBLOCK_LLM="gpt")


def test_every_kind_of_ad_has_a_name():
    assert set(reading.LABELS) == set(ads.KINDS)


def test_recut_keeps_published_audio_and_respects_retry_time(env):
    env.turn_on()
    env.model.says = [llm.ModelError("offline"), answer()]
    env.process()
    deadline = env.ep()["ads_next_at"]
    jobs.enqueue(env.db, "process", [env.id], None, skip_ready=False, payload='{"recut": true}')
    assert env.feeds() == [["ep-1"]] * 4
    assert private_feeds.ready_episode(env.db, private_feeds.media.key(env.ep()["guid"]))
    env.run()
    assert len(env.model.asked) == 1 and env.ep()["ads_next_at"] == deadline
    assert ad_job.due(env.db, env.settings, now=deadline + 1) == [env.id]


def test_captions_can_start_before_fingerprinting_and_ads_only_render(env, monkeypatch):
    env.turn_on()
    calls = []
    fingerprint = processing.fingerprint_file

    def check(*args):
        calls.append(env.jobs("captions")[0]["state"])
        return fingerprint(*args)

    monkeypatch.setattr(processing, "fingerprint_file", check)
    env.process()
    assert calls == ["queued"]
    assert len(env.jobs("process")) == 1 and len(env.jobs("render")) == 1
    assert env.cut() == [(21, 35)]
