"""The API other apps use: its key on the Account page, and finding, adding and listing podcasts with it."""

import re

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from fakes import HTML, URL, item, rss
from podblock.app import directory, following, podcast_requests
from podblock.app.config import Settings
from podblock.app.db import connect, transaction
from podblock.web.app import create_app

ANNA = {"id": "silo:7:p1", "name": "Anna"}


@pytest.fixture
def admin(tmp_path, web):
    app = create_app(Settings(data_dir=tmp_path / "data", media_dir=tmp_path / "media", api_key="k",
                              background=False))
    c = TestClient(app, follow_redirects=False)
    c.post("/login", data={"key": "k"})
    c.db_path = tmp_path / "data" / "podblock.sqlite"
    return c


def make_key(admin) -> str:
    page = admin.post("/account/app-key")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    return re.search(r'value="(pb_[^"]+)"', page.text).group(1)


def app_client(admin, key: str) -> TestClient:
    return TestClient(admin.app, headers={"Authorization": f"Bearer {key}"}, follow_redirects=False)


@pytest.fixture
def api(admin):
    return app_client(admin, make_key(admin))


@pytest.fixture(autouse=True)
def fresh_charts(monkeypatch):
    monkeypatch.setattr(directory, "_charts", {})


def set_states(admin, *states):
    db = connect(admin.db_path)
    for n, state in enumerate(states, start=1):
        db.execute("UPDATE episodes SET state = ? WHERE guid = ?", (state, f"ep-{n}"))
    db.commit()
    db.close()


# ---- the key ---------------------------------------------------------------------

def test_the_key_is_shown_once_and_can_be_reset_and_removed(admin):
    assert "Make a key" in admin.get("/account").text
    first = make_key(admin)
    page = admin.get("/account").text
    assert first not in page and "Reset key" in page
    assert app_client(admin, first).get("/api/v1/status").json() == {"app": "pod-block", "api": 1}

    second = make_key(admin)
    assert app_client(admin, first).get("/api/v1/status").status_code == 401
    assert app_client(admin, second).get("/api/v1/status").status_code == 200
    assert admin.get("/", headers=HTML).status_code == 200  # a reset logs nobody out

    admin.post("/account/app-key/remove")
    assert app_client(admin, second).get("/api/v1/status").status_code == 401
    assert "Make a key" in admin.get("/account").text


def test_the_key_opens_the_api_and_nothing_else(admin, api):
    assert api.get("/").status_code == 401
    assert api.post("/account/app-key").status_code == 401
    for c in (admin, app_client(admin, "k"), app_client(admin, ""), TestClient(admin.app)):  # a session, the login key
        res = c.get("/api/v1/podcasts")
        assert res.status_code == 401 and res.json() == {"error": "That API key isn't right."}


def test_only_the_admin_has_the_key(admin):
    admin.post("/users", data={"username": "bob", "password": "bob's password"})
    bob = TestClient(admin.app, follow_redirects=False)
    bob.post("/login", data={"username": "bob", "password": "bob's password"})
    assert "API key for apps" not in bob.get("/account").text
    assert bob.post("/account/app-key").status_code == 403
    assert bob.post("/account/app-key/remove").status_code == 403


# ---- adding ----------------------------------------------------------------------

def test_adding_by_apple_id(admin, api, web, apple):
    web.pages[URL] = rss(item(1), item(2))
    apple.show(11, URL)
    res = api.post("/api/v1/podcasts", json={"apple_id": 11, "requested_by": ANNA})
    assert res.status_code == 201
    pod = res.json()["podcast"]
    assert (pod["name"], pod["apple_id"], pod["episodes"], pod["status"]) == ("Example Show", 11, 2, "added")
    assert "Example Show" in admin.get("/").text  # on the admin's home page
    assert "Requested by Anna" in admin.get(f"/podcasts/{pod['id']}").text

    fetched = len(web.requests)
    again = api.post("/api/v1/podcasts", json={"apple_id": 11, "requested_by": {"id": "silo:8:p1", "name": "Ben"}})
    assert again.status_code == 200 and again.json()["podcast"]["id"] == pod["id"]
    assert len(web.requests) == fetched  # already here: its feed isn't fetched again
    assert "Requested by Anna, Ben" in admin.get(f"/podcasts/{pod['id']}").text


def test_adding_by_address(api, web, apple):
    web.pages[URL] = rss(item(1))
    apple.show(11, URL)
    assert api.post("/api/v1/podcasts", json={"url": URL.replace("https://", "feed://")}).status_code == 201
    link = "https://podcasts.apple.com/us/podcast/example/id11"
    res = api.post("/api/v1/podcasts", json={"url": link})
    assert res.status_code == 200 and res.json()["podcast"]["apple_id"] == 11  # the same show, now known by number


def test_a_show_whose_feed_moved_is_not_added_twice(admin, api, web, apple):
    web.pages[URL] = rss(item(1))
    apple.show(11, URL)
    pod = api.post("/api/v1/podcasts", json={"apple_id": 11}).json()["podcast"]
    db = connect(admin.db_path)
    db.execute("UPDATE podcasts SET feed_url = 'https://new.example.com/feed'")
    db.commit()
    db.close()
    res = api.post("/api/v1/podcasts", json={"apple_id": 11})
    assert res.status_code == 200 and res.json()["podcast"]["id"] == pod["id"]
    assert api.get("/api/v1/search?q=x").json()["results"][0]["status"] == "added"


def test_two_people_adding_a_show_at_once(db, web, monkeypatch):
    web.pages[URL] = rss(item(1))
    first = following.add_podcast(db, URL).podcast_id
    real, seen = podcast_requests._by, []

    def not_there_at_first(*args):
        seen.append(args)
        return None if len(seen) == 1 else real(*args)
    monkeypatch.setattr(podcast_requests, "_by", not_there_at_first)

    def taken(db, url):
        with transaction(db):
            db.execute("INSERT INTO podcasts (name, feed_url) VALUES ('Example Show', ?)", (url,))
    monkeypatch.setattr(following, "add_podcast", taken)
    assert podcast_requests.add(db, url=URL)[0]["id"] == first


def test_what_cannot_be_added(api, web, apple):
    def error(body):
        res = api.post("/api/v1/podcasts", json=body)
        return res.status_code, res.json()["error"]
    assert error({}) == error({"apple_id": 1, "url": URL}) == (422, "Send either apple_id or url.")
    assert error({"url": "not an address"}) == (422, "That isn't a web address.")
    assert error({"apple_id": 99}) == (502, "Couldn't add that podcast: Apple Podcasts has no feed for that show.")
    assert error({"url": URL}) == (502, "Couldn't add that podcast: the server answered 404.")
    assert error({"apple_id": "x"})[0] == error({"apple_id": 1, "country": "../x"})[0] == 422


# ---- listing ---------------------------------------------------------------------

def test_requests_and_how_far_they_have_come(admin, api, web, apple):
    other = "https://example.org/b.rss"
    web.pages[URL] = rss(item(1), item(2))
    web.pages[other] = rss(item(3, guid="other"), title="Other Show")
    apple.show(11, URL)
    apple.show(12, other)
    one = api.post("/api/v1/podcasts", json={"apple_id": 11, "requested_by": ANNA}).json()["podcast"]["id"]
    api.post("/api/v1/podcasts", json={"apple_id": 12})

    def mine():
        return [(p["name"], p["status"]) for p in
                api.get("/api/v1/podcasts", params={"requester": ANNA["id"]}).json()["podcasts"]]
    assert mine() == [("Example Show", "added")]
    assert [p["name"] for p in api.get("/api/v1/podcasts").json()["podcasts"]] == ["Example Show", "Other Show"]
    set_states(admin, "queued")
    assert mine() == [("Example Show", "processing")]
    set_states(admin, "running", "ready")
    assert mine() == [("Example Show", "available")]

    admin.post(f"/podcasts/{one}/remove")
    assert mine() == [("Example Show", "removed")]
    assert [p["name"] for p in api.get("/api/v1/podcasts").json()["podcasts"]] == ["Other Show"]
    assert api.get("/api/v1/search?q=x").json()["results"][0]["status"] is None  # can be asked for again
    assert api.post("/api/v1/podcasts", json={"apple_id": 11, "requested_by": ANNA}).status_code == 201
    assert mine()[0][1] != "removed"


# ---- the directory ---------------------------------------------------------------

def charts(monkeypatch, **answers):
    """Stands in for Apple's charts: what each address, by a word in it, answers with."""
    asked = []

    def get(url, **params):
        asked.append(url)
        answer = next(v for k, v in answers.items() if k in url)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(directory, "_json", get)
    return asked


def test_a_chart_keeps_its_order_and_says_what_is_here(api, web, apple, monkeypatch):
    web.pages[URL] = rss(item(1))
    apple.show(11, URL)
    apple.show(12, "https://example.org/b.rss")
    api.post("/api/v1/podcasts", json={"apple_id": 11})
    asked = charts(monkeypatch, top={"feed": {"results": [{"id": "12"}, {"id": "13"}, {"id": "11"}]}},
                   toppodcasts={"feed": {"entry": {"id": {"attributes": {"im:id": "12"}}}}})

    assert api.get("/api/v1/charts").json()["charts"][0] == {"key": "top", "title": "Popular Podcasts"}
    chart = api.get("/api/v1/charts/top").json()
    assert [(s["name"], s["status"]) for s in chart["results"]] == [("Found 12", None), ("Found 11", "added")]
    api.get("/api/v1/charts/top")
    assert len(asked) == 1  # kept
    assert len(api.get("/api/v1/charts/top?limit=1&country=gb").json()["results"]) == 1
    assert "/gb/" in asked[-1] and apple.calls[-1][1]["country"] == "gb"


def test_a_genre_chart(api, apple, monkeypatch):
    apple.show(12, URL)
    asked = charts(monkeypatch, toppodcasts={"feed": {"entry": {"id": {"attributes": {"im:id": "12"}}}}})
    assert [s["apple_id"] for s in api.get("/api/v1/charts/comedy").json()["results"]] == [12]
    assert "genre=1303" in asked[0]
    assert api.get("/api/v1/charts/nope").status_code == 404
    assert api.get("/api/v1/charts/top?country=u/").status_code == 422


def test_an_old_chart_stands_in_while_apple_is_down(api, apple, monkeypatch):
    apple.show(12, URL)
    charts(monkeypatch, top={"feed": {"results": [{"id": "12"}]}})
    api.get("/api/v1/charts/top")
    charts(monkeypatch, top=directory.DirectoryError("couldn't reach the podcast directory (ConnectionError)"))
    monkeypatch.setattr(directory, "CHART_AGE", 0)
    assert len(api.get("/api/v1/charts/top").json()["results"]) == 1
    res = api.get("/api/v1/charts/top?country=fr")
    assert res.status_code == 502 and res.json()["error"].startswith("Couldn't load the chart: couldn't reach")


def test_apple_gets_a_moment_when_it_refuses(monkeypatch):
    waits, statuses = [], [403, 429, 200]

    class Reply:
        def __init__(self):
            self.status_code = statuses.pop(0)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise directory.requests.HTTPError(response=self)

        def json(self):
            return {"results": []}

    monkeypatch.setattr(directory.requests, "get", lambda *a, **k: Reply())
    monkeypatch.setattr(directory.time, "sleep", waits.append)
    assert directory.search("found") == [] and waits == [1, 3]
    statuses[:] = [403, 403, 403]
    with pytest.raises(directory.DirectoryError, match="answered 403"):
        directory.search("found")


def test_a_chart_that_makes_no_sense(api, monkeypatch):
    charts(monkeypatch, top={"feed": {}})
    assert api.get("/api/v1/charts/top").status_code == 502


def test_search(api, apple):
    apple.show(12, URL)
    res = api.get("/api/v1/search", params={"q": "found", "country": "gb"}).json()["results"]
    assert res == [{"apple_id": 12, "name": "Found 12", "author": "Someone", "genre": "Comedy", "episodes": 12,
                    "image_url": "https://img.example.com/12.jpg", "status": None}]
    assert apple.calls[-1][1]["country"] == "gb"
    assert api.get("/api/v1/search?q=").status_code == 422
