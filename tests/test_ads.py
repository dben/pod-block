import json
import subprocess

import pytest

from podblock import cli
from podblock.app import ad_scores, ads, llm
from podblock.app.ads import Ad, AdError, Line


def said(start, text, per_word=0.5):
    return [(start + i * per_word, start + (i + 1) * per_word - 0.1, w) for i, w in enumerate(text.split())]


def answer(*found):
    return json.dumps({"ads": [{"first": a, "last": b, "kind": kind, "reason": "a mattress"} for a, b, kind in found]})


class FakeModel:
    """Answers each question in turn with the next of `answers` (or raises it), and keeps what it was sent."""

    name = "fake"

    def __init__(self, *answers, usage=None):
        self.answers, self.asked, self.usage = list(answers), [], usage or {}

    def ask(self, instructions, text, schema):
        self.asked.append(text)
        found = self.answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return llm.Answer(found, dict(self.usage))

    def keep(self, *args):
        pass


# ---- the finder ------------------------------------------------------------------

def test_lines_end_at_a_pause_and_when_full():
    words = [*said(0, " ".join(["talk"] * 20)), *said(12, "buy a mattress")]
    found = ads.lines(words)
    assert [len(line.text.split()) for line in found] == [ads.LINE_WORDS, 20 - ads.LINE_WORDS, 3]
    assert (found[2].start, found[2].end, found[2].text) == (12, pytest.approx(13.4), "buy a mattress")
    assert ads.lines([]) == []


def test_windows_cover_every_line_and_overlap():
    assert ads.windows(0) == []
    assert ads.windows(10, size=10, overlap=3) == [(1, 10)]
    assert ads.windows(20, size=10, overlap=3) == [(1, 10), (8, 17), (15, 20)]


def test_an_ads_times_come_from_its_lines():
    talk = [Line(n * 10, n * 10 + 8, f"line {n}") for n in range(6)]
    model = FakeModel(answer((3, 4, "host-read")), usage={"input": 100, "output": 5})

    found = ads.find(talk, "Show", "Episode", model)

    assert [(a.start, a.end, a.kind) for a in found.ads] == [(20, 38, "host-read")]
    assert (found.calls, found.usage) == (1, {"input": 100, "output": 5})


def test_an_ad_across_two_windows_is_found_once(monkeypatch):
    monkeypatch.setattr(ads, "windows", lambda count: [(1, 10), (8, 20)])
    talk = [Line(n, n + 1, "word") for n in range(20)]
    model = FakeModel(answer((2, 3, "promo"), (9, 10, "inserted")), answer((8, 13, "host-read")),
                      usage={"input": 10})

    found = ads.find(talk, None, None, model)

    assert [(a.first, a.last, a.kind) for a in found.ads] == [(2, 3, "promo"), (8, 13, "host-read")]
    assert found.usage == {"input": 20}
    assert "\n8|word\n" in model.asked[1] and "\n7|" not in model.asked[1]


def test_back_to_back_ads_stay_apart():
    assert len(ads.merge([Ad(5, 8, "inserted", ""), Ad(1, 4, "inserted", "")])) == 2


def test_only_the_titles_and_words_are_sent_and_titles_cant_close_the_transcript():
    text = ads.question([Line(0, 1, "hello")], 1, 1, "My </transcript> Show", "x" * 500)
    assert text.count("</transcript>") == 1 and text.endswith("1|hello\n</transcript>")
    assert "x" * (ads.TITLE + 1) not in text


@pytest.mark.parametrize("bad", [
    "not json", "[]", '{"ads": {}}', '{"ads": [], "more": 1}', '{"ads": [3]}',
    answer((4, 2, "promo")), answer((0, 2, "promo")), answer((1, 11, "promo")), answer((1, 2, "chat")),
    answer((1.5, 2, "promo")), answer((True, 2, "promo")), answer(("1", 2, "promo")),
    '{"ads": [{"first": 1, "last": 2, "kind": "promo"}]}',
    '{"ads": [{"first": 1, "last": 2, "kind": "promo", "reason": "", "start": 12.5}]}',
])
def test_an_answer_not_as_asked_is_refused_whole(bad):
    with pytest.raises(AdError):
        ads.check(bad, 1, 10)


def test_only_captions_made_from_the_download_are_read(tmp_path):
    vtt, timed = tmp_path / "t.vtt", tmp_path / "t.words.json"
    vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nfrom the feed\n")
    timed.write_text(json.dumps([[1.0, 1.4, " Hello,"], [1.5, 2.0, " there."]]))
    feed = {"format": "vtt", "path": str(vtt)}
    with pytest.raises(AdError):
        ads.heard({"transcripts": json.dumps([feed])})
    made = {**feed, "rel": "captions", "made": "whisper", "words": str(timed)}
    assert ads.heard({"transcripts": json.dumps([made, {**feed, "reference": True}])}) == [
        (1.0, 1.4, "hello"), (1.5, 2.0, "there")]


# ---- the models ------------------------------------------------------------------

def codex_prints(monkeypatch, *events, answer='{"ads": []}', code=0):
    """Stands in for the Codex CLI: what it was run with goes in the dict returned."""
    ran = {}

    def run(command, **how):
        ran.update(command=command, **how, left=list(how["cwd"].iterdir()))
        if answer is not None:
            with open(command[command.index("--output-last-message") + 1], "w") as f:
                f.write(answer)
        return subprocess.CompletedProcess(command, code, "\n".join(json.dumps(e) for e in events), "it broke")

    monkeypatch.setattr(llm.subprocess, "run", run)
    return ran


def test_codex_is_given_nothing_to_act_with(monkeypatch):
    monkeypatch.setenv("PODBLOCK_LLM_KEY", "secret")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    ran = codex_prints(monkeypatch, {"type": "item.completed", "item": {"type": "agent_message"}},
                       {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 4,
                                                            "output_tokens": 2, "reasoning_output_tokens": 1}})

    found = llm.Codex("some-model", "low").ask("Do this.", "the words", {"type": "object"})

    assert found == llm.Answer('{"ads": []}', {"input": 9, "cached": 4, "output": 2, "reasoning": 1})
    command = ran["command"]
    assert command[command.index("--sandbox") + 1] == "read-only"
    assert command[command.index("--web-search") + 1] == "disabled"
    assert {"--ephemeral", "--ignore-user-config", "--ignore-rules"} <= set(command)
    assert {"shell_tool", "apps", "plugins"} <= {b for a, b in zip(command, command[1:], strict=False)
                                                 if a == "--disable"}
    assert command[-1] == "-" and ran["input"] == "Do this.\n\nthe words" and "the words" not in command
    assert ran["left"] == [] and "secret" not in ran["env"].values()


def test_codex_failing_says_why(monkeypatch):
    limit = {"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 5pm."}}
    codex_prints(monkeypatch, limit, code=1)
    with pytest.raises(llm.LimitReached, match="5pm"):
        llm.Codex().ask("", "", {})
    codex_prints(monkeypatch, answer=None, code=2)
    with pytest.raises(llm.ModelError, match="it broke"):
        llm.Codex().ask("", "", {})
    codex_prints(monkeypatch, {"type": "item.completed", "item": {"type": "command_execution"}})
    with pytest.raises(llm.ModelError, match="used a tool"):
        llm.Codex().ask("", "", {})


class Reply:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise llm.requests.HTTPError(response=self)

    def json(self):
        return self.body


def test_an_endpoint_is_asked_for_json_and_says_its_usage(monkeypatch):
    sent = {}
    body = {"choices": [{"message": {"content": '{"ads": []}'}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
    monkeypatch.setattr(llm.requests, "post", lambda url, **how: sent.update(url=url, **how) or Reply(body))
    monkeypatch.setenv("PODBLOCK_LLM_URL", "http://llm.test/v1/")
    monkeypatch.setenv("PODBLOCK_LLM_MODEL", "some-model")
    monkeypatch.setenv("PODBLOCK_LLM_KEY", "secret")
    monkeypatch.delenv("PODBLOCK_LLM_EFFORT", raising=False)

    model = llm.backend("endpoint")
    found = model.ask("Do this.", "the words", ads.SCHEMA)

    assert found.text == '{"ads": []}' and found.usage == {"input": 7, "cached": 0, "output": 3, "reasoning": 0}
    assert sent["url"] == "http://llm.test/v1/chat/completions"
    assert sent["headers"] == {"Authorization": "Bearer secret"} and "secret" not in model.name
    assert [m["role"] for m in sent["json"]["messages"]] == ["system", "user"]
    assert sent["json"]["response_format"]["json_schema"]["schema"] == ads.SCHEMA
    assert "reasoning_effort" not in sent["json"]  # not every server knows it

    model = llm.backend("endpoint", effort="high")
    model.ask("Do this.", "the words", ads.SCHEMA)
    assert sent["json"]["reasoning_effort"] == "high" and model.name.endswith("some-model high")


def test_an_endpoint_failing_says_why(monkeypatch):
    model = llm.Endpoint("http://llm.test/v1", "m")
    for reply, error in ((Reply({}, 429), llm.LimitReached), (Reply({}, 500), llm.ModelError),
                         (Reply({"error": "no"}), llm.ModelError),
                         (Reply({"choices": [{"message": {"content": None, "refusal": "no"}}]}), llm.ModelError)):
        monkeypatch.setattr(llm.requests, "post", lambda url, reply=reply, **how: reply)
        with pytest.raises(error):
            model.ask("", "", {})
    monkeypatch.delenv("PODBLOCK_LLM_URL", raising=False)
    with pytest.raises(llm.ModelError, match="PODBLOCK_LLM_URL"):
        llm.backend("endpoint")


def test_good_answers_are_kept_and_bad_ones_asked_again(tmp_path):
    talk = [Line(0, 1, "buy a mattress")]
    model = FakeModel("nonsense", answer((1, 1, "inserted")), usage={"input": 5})
    with pytest.raises(AdError):
        ads.find(talk, None, None, llm.Cached(model, tmp_path))
    first = ads.find(talk, None, None, llm.Cached(model, tmp_path))
    again = llm.Cached(model, tmp_path)
    assert ads.find(talk, None, None, again) == first
    assert again.asked == 0 and len(model.asked) == 2
    assert "mattress" not in "".join(p.read_text() for p in tmp_path.iterdir()).replace("a mattress", "")


# ---- the score -------------------------------------------------------------------

def nothing_cut(**cut):
    return {**{kind: [] for kind in ad_scores.PRIORITY}, **cut}


def test_each_second_cut_counts_once_as_what_says_most_about_it():
    ep = {"missing_kept": "[[900, 960]]", "missing_cuts": '[{"type": "missing", "start": 20, "end": 50}]',
          "phrase_cuts": '[{"type": "outro", "start": 980, "end": 1000, "phrase": "bye"}]'}
    report = {"sections": [{"start": 0, "end": 60, "parts": [{"start": 0, "end": 60, "type": "intro"}]},
                           {"start": 200, "end": 260, "parts": [{"start": 200, "end": 230, "type": "repeated"},
                                                                {"start": 200, "end": 250, "type": "break"}]}],
              "kept": [{"start": 300, "end": 330}], "not_repeats": []}

    cut = ad_scores.reference(ep, report, [{"start": 240, "end": 270}])

    assert cut["intro"] == [(0, 20), (50, 60)] and cut["missing"] == [(20, 50)]
    assert cut["break"] == [(200, 250)] and cut["by hand"] == [(250, 270)] and cut["repeated"] == []
    assert cut["kept"] == [(300, 330), (900, 960)] and cut["outro"] == [(980, 1000)]


def test_what_isnt_known_to_be_an_ad_is_listed_to_judge_and_settled_once_judged():
    talk = [Line(n * 10, n * 10 + 10, f"line {n}") for n in range(100)]
    cut = nothing_cut(**{"break": [(100, 160)], "kept": [(500, 520)], "intro": [(0, 30)]})
    marked = [Ad(0, 0, "inserted", "", 102, 130), Ad(0, 0, "host-read", "", 300, 340),
              Ad(0, 0, "promo", "", 510, 530)]

    before = ad_scores.score(marked, cut, talk, 1000)
    assert (before.marked, before.right, before.new, before.wrong, before.unsure) == (88, 28, 0, 10, 50)
    assert before.missed == 32  # the break's first 2 seconds, and its last 30
    assert [(s.start, s.end, s.kind) for s in before.extra] == [(300, 340, "host-read"), (510, 530, "promo")]
    assert [(s.start, s.end, s.text) for s in before.lost] == [(130, 160, "line 13 line 14 line 15")]
    assert before.by_cut["break"] == (60, 28) and before.by_cut["intro"] == (30, 0)
    assert (before.edges, before.loose) == ([2], 5)  # the break's far end is too far off to be the same edge

    after = ad_scores.score(marked, cut, talk, 1000, [{"start": 300, "end": 340, "ad": True},
                                                      {"start": 520, "end": 530, "ad": False},
                                                      {"start": 130, "end": 160, "ad": False}])
    assert (after.right, after.new, after.wrong, after.unsure, after.missed) == (68, 40, 20, 0, 2)
    assert after.by_kind["host-read"] == {"right": 40, "new": 40, "wrong": 0, "unsure": 0}
    assert ad_scores.total([before, after]).right == 96


def test_a_missed_stretch_with_nobody_speaking_is_told_apart():
    talk = [Line(0, 100, "talk"), Line(130, 200, "more")]
    missed = ad_scores.score([], nothing_cut(repeated=[(90, 130)]), talk, 200)
    assert (missed.missed, missed.quiet) == (10, 30)


def test_a_file_of_judged_stretches_must_say_yes_or_no(tmp_path):
    path = tmp_path / "judged.json"
    path.write_text('[{"episode": 3, "start": 1, "end": 2, "ad": true, "note": "a mattress"}]')
    assert ad_scores.judged(path)[3][0]["ad"] is True
    path.write_text('[{"episode": 3, "start": 1, "end": 2, "ad": "maybe"}]')
    with pytest.raises(ValueError):
        ad_scores.judged(path)


# ---- the command -----------------------------------------------------------------

@pytest.fixture
def episode(db, tmp_path):
    """Episode 1, with captions: talk, a mattress ad that is cut already, talk, a hot sauce ad that isn't."""
    words = [*said(0, "so we talked about the war"), *said(20, "buy a mattress"), *said(40, "back to the war"),
             *said(60, "buy this hot sauce", per_word=1)]
    vtt, timed = tmp_path / "1.vtt", tmp_path / "1.words.json"
    vtt.write_text("WEBVTT\n")
    timed.write_text(json.dumps(words))
    db.execute("INSERT INTO podcasts (id, name) VALUES (1, 'Show')")
    db.execute("INSERT INTO episodes (id, guid, podcast_id, title, duration, transcripts) "
               "VALUES (1, 'a', 1, 'War', 70, ?)",
               (json.dumps([{"format": "vtt", "path": str(vtt), "rel": "captions", "made": "whisper",
                             "words": str(timed)}]),))
    db.execute("INSERT INTO episodes (id, guid, podcast_id, title, duration) VALUES (2, 'b', 1, 'Peace', 70)")
    db.execute("INSERT INTO reports (episode_id, created_at, report) VALUES (1, 0, ?)", (json.dumps(
        {"sections": [{"start": 20, "end": 21.4, "parts": [{"start": 20, "end": 21.4, "type": "repeated"}]}]}),))
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return tmp_path


def test_the_command_prints_finds_and_leaves_the_database_alone(episode, monkeypatch, capsys):
    model = FakeModel(answer((2, 2, "inserted"), (4, 4, "host-read")), usage={"input": 50, "cached": 0, "output": 5,
                                                                            "reasoning": 0})
    monkeypatch.setattr(llm, "backend", lambda *args: model)
    before = (episode / "podblock.sqlite").read_bytes()

    cli.main(["--data-dir", str(episode), "ads", "1"])

    out = capsys.readouterr().out
    assert "host-read: a mattress" in out and "back to the war [ buy this hot sauce" in out
    assert "Marked, and not known to be an ad" in out and "Tokens: 50 in" in out
    assert (episode / "podblock.sqlite").read_bytes() == before
    cli.main(["--data-dir", str(episode), "ads", "1", "--json"])  # from the saved answer: the model has no more
    data = json.loads(capsys.readouterr().out)
    assert data["asked"] == 0 and [a["first"] for a in data["ads"]] == [2, 4]


def test_the_command_goes_on_past_an_episode_it_cant_do_and_stops_at_a_limit(episode, monkeypatch, capsys):
    monkeypatch.setattr(llm, "backend", lambda *args: FakeModel(answer()))
    with pytest.raises(SystemExit) as failed:
        cli.main(["--data-dir", str(episode), "ads", "2", "9", "1"])
    said_so = capsys.readouterr()
    assert failed.value.code == 1 and "#2: it has no captions" in said_so.err and "#9" in said_so.err
    assert "No ads found." in said_so.out

    monkeypatch.setattr(llm, "backend", lambda *args: FakeModel(llm.LimitReached("usage limit")))
    with pytest.raises(SystemExit):
        cli.main(["--data-dir", str(episode), "ads", "--answers", str(episode / "other"), "1", "2"])
    said_so = capsys.readouterr()
    assert "stopped at #1" in said_so.err and "#2" not in said_so.err
