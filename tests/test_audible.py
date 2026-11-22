"""Connecting an Audible account and importing its library.

Amazon and Audible are never called: the two network seams in audible_link
(`register_device`, `deregister_device`) and the library fetch (`fetch_items`) are faked."""

import asyncio
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from sqlmodel import select

import audible_link
import worker
from models import AudibleAccount, AudibleLink, BookshelfEntry, Scan

DUNE = {"key": "/works/OL893414W", "title": "Dune", "author_key": ["OL79034A"], "author_name": ["Frank Herbert"], "cover_i": 11481354, "first_publish_year": 1965}
HOBBIT = {"key": "/works/OL262758W", "title": "The Hobbit", "author_key": ["OL26320A"], "author_name": ["J.R.R. Tolkien"], "cover_i": 1}

LIBRARY = [
    {"asin": "B000A", "title": "Dune", "authors": [{"name": "Frank Herbert"}], "narrators": [{"name": "Scott Brick"}], "content_delivery_type": "SinglePartBook", "is_finished": True},
    {"asin": "B000B", "title": "The Hobbit", "authors": [{"name": "J. R. R. Tolkien"}], "narrators": [{"name": "Andy Serkis"}], "content_delivery_type": "MultiPartBook", "percent_complete": 42.5},
    {"asin": "B000C", "title": "Some Podcast", "authors": [], "content_delivery_type": "PodcastParent"},
    {"asin": "B000D", "title": "Dune: Part 2 of 3", "authors": [{"name": "Frank Herbert"}], "content_delivery_type": "AudioPart"},
]


class FakeAmazon:
    """Plays Amazon's device registration and the Audible library."""

    def __init__(self):
        self.registrations: list[dict] = []
        self.deregistered: list[str] = []
        self.items = list(LIBRARY)
        self.fetches = 0

    def register(self, code, verifier, domain, serial, with_username=False):
        self.registrations.append({"code": code, "verifier": verifier, "domain": domain, "serial": serial})
        return {
            "adp_token": "{enc:ZmFrZQ==}{key:ZmFrZQ==}{iv:ZmFrZQ==}{name:QURQVG9rZW5FbmNyeXB0aW9uS2V5}{serial:Mg==}",
            "device_private_key": "-----BEGIN RSA PRIVATE KEY-----\nZmFrZQ==\n-----END RSA PRIVATE KEY-----\n",
            "access_token": f"Atna|access-{len(self.registrations)}",
            "refresh_token": f"Atnr|refresh-{len(self.registrations)}",
            "expires": time.time() + 3600,
            "website_cookies": {"session-id": "abc"},
            "store_authentication_cookie": {"cookie": "xyz"},
            "device_info": {"device_name": "Ada's Audible for iPhone", "device_serial_number": serial, "device_type": "A2CZJZGLK2JJVM"},
            "customer_info": {"name": "Ada Reader", "given_name": "Ada", "user_id": "amzn1.account.AAA"},
        }

    def deregister(self, access_token, domain, deregister_all=False, with_username=False):
        self.deregistered.append(access_token)
        return {"response": {"success": {}}}

    def fetch(self, auth):
        self.fetches += 1
        assert auth.access_token.startswith("Atna|")
        return list(self.items)


@pytest.fixture
def amazon(monkeypatch):
    fake = FakeAmazon()
    monkeypatch.setattr(audible_link, "register_device", fake.register)
    monkeypatch.setattr(audible_link, "deregister_device", fake.deregister)
    monkeypatch.setattr(audible_link, "fetch_items", fake.fetch)
    return fake


class NoModel:
    """The worker needs an extractor to exist; an Audible scan must never call it."""

    model = "fake/vision"

    async def extract(self, *args, **kwargs):
        raise AssertionError("the vision model must not run for an Audible import")


def run_worker(scan_id):
    asyncio.run(worker.run_one(scan_id, NoModel()))


def maplanding(login_url: str, code="ANUKd3fakecode") -> str:
    domain = urlparse(login_url).netloc.split("amazon.", 1)[1]
    return f"https://www.amazon.{domain}/ap/maplanding?openid.oa2.authorization_code={code}&openid.assoc_handle=amzn_audible_ios_us"


def connect(client, amazon, country="us"):
    started = client.post("/audible/link/start", json={"country_code": country}).json()
    return client.post("/audible/link/complete", json={"state": started["state"], "redirect_url": maplanding(started["login_url"])}), started


# --- Sign-in ------------------------------------------------------------------------------------


def test_countries_lists_the_audible_marketplaces(client):
    body = client.get("/audible/countries").json()
    assert {"code": "us", "name": "United States"} in body
    assert {"code": "uk", "name": "United Kingdom"} in body


def test_starting_a_link_builds_amazons_sign_in_url_for_an_audible_device(client, session):
    body = client.post("/audible/link/start", json={"country_code": "uk"}).json()
    url = urlparse(body["login_url"])
    query = parse_qs(url.query)
    assert url.netloc == "www.amazon.co.uk" and url.path == "/ap/signin"
    assert query["openid.oa2.response_type"] == ["code"]
    assert query["openid.oa2.code_challenge_method"] == ["S256"]
    assert query["openid.oa2.scope"] == ["device_auth_access"]
    assert query["openid.oa2.client_id"][0].startswith("device:")
    assert query["openid.return_to"] == ["https://www.amazon.co.uk/ap/maplanding"]
    assert body["expires_in"] == 30 * 60

    link = session.get(AudibleLink, body["state"])
    assert link.country_code == "uk" and len(link.device_serial) == 40 and link.code_verifier

    # Starting again replaces the pending sign-in rather than piling them up.
    again = client.post("/audible/link/start", json={"country_code": "us"}).json()
    pending = session.exec(select(AudibleLink)).all()
    assert [p.state for p in pending] == [again["state"]]


def test_an_unknown_marketplace_is_rejected(client):
    assert client.post("/audible/link/start", json={"country_code": "xx"}).status_code == 422


def test_completing_the_link_registers_a_device_and_stores_the_tokens_encrypted(client, session, amazon):
    response, started = connect(client, amazon)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["customer_name"] == "Ada Reader"
    assert body["country_code"] == "us" and body["country"] == "United States"
    assert body["last_import_at"] is None

    link = session.get(AudibleLink, started["state"])
    registration = amazon.registrations[0]
    assert registration["code"] == "ANUKd3fakecode" and registration["domain"] == "com"
    assert link is None  # the pending sign-in is used up

    account = session.exec(select(AudibleAccount)).one()
    assert account.device_serial == registration["serial"]
    assert "refresh" not in account.auth_blob and "Atna" not in account.auth_blob
    auth = audible_link.load_authenticator(account)
    assert auth.refresh_token == "Atnr|refresh-1" and auth.locale.country_code == "us"

    assert client.get("/audible/account").json()["customer_name"] == "Ada Reader"


def test_a_bare_code_is_accepted_in_place_of_the_redirect_url(client, session, amazon):
    started = client.post("/audible/link/start", json={}).json()
    response = client.post("/audible/link/complete", json={"state": started["state"], "redirect_url": "  ANUKd3barecode  "})
    assert response.status_code == 200, response.text
    assert amazon.registrations[0]["code"] == "ANUKd3barecode"


def test_bad_completions_are_explained(client, session, amazon):
    started = client.post("/audible/link/start", json={}).json()
    assert client.post("/audible/link/complete", json={"state": "nope", "redirect_url": maplanding(started["login_url"])}).status_code == 404
    no_code = client.post("/audible/link/complete", json={"state": started["state"], "redirect_url": "https://www.amazon.com/ap/maplanding?foo=bar"})
    assert no_code.status_code == 422 and "no sign-in code" in no_code.json()["detail"]
    assert amazon.registrations == []

    link = session.get(AudibleLink, started["state"])
    link.created_at = link.created_at - timedelta(minutes=31)
    session.add(link)
    session.commit()
    expired = client.post("/audible/link/complete", json={"state": started["state"], "redirect_url": maplanding(started["login_url"])})
    assert expired.status_code == 410
    assert session.get(AudibleLink, started["state"]) is None


def test_amazon_refusing_the_code_is_a_bad_gateway_not_a_crash(client, amazon, monkeypatch):
    def refuse(*args, **kwargs):
        raise Exception({"response": {"error": {"code": "InvalidValue"}}})

    monkeypatch.setattr(audible_link, "register_device", refuse)
    response, _ = connect(client, amazon)
    assert response.status_code == 502
    assert client.get("/audible/account").json() is None


def test_connecting_again_replaces_the_old_device(client, session, amazon):
    connect(client, amazon)
    connect(client, amazon, country="ca")
    accounts = session.exec(select(AudibleAccount)).all()
    assert len(accounts) == 1 and accounts[0].country_code == "ca"
    assert amazon.deregistered == ["Atna|access-1"]


# --- Import -------------------------------------------------------------------------------------


def test_import_needs_a_connected_account(client):
    assert client.post("/audible/import").status_code == 409


def test_import_queues_a_scan_that_the_worker_fills_from_the_library(client, session, amazon, shelf_search):
    shelf_search.by_title["dune"] = [DUNE]
    shelf_search.by_title["the hobbit"] = [HOBBIT]
    connect(client, amazon)

    queued = client.post("/audible/import")
    assert queued.status_code == 202, queued.text
    scan = queued.json()
    assert scan["source"] == "audible" and scan["photos"] == [] and scan["status"] == "queued"
    # Asking again while it is queued hands back the same scan instead of a second one.
    assert client.post("/audible/import").json()["id"] == scan["id"]

    assert worker.claim("w1") == scan["id"]
    run_worker(scan["id"])

    done = client.get(f"/scans/{scan['id']}").json()
    assert done["status"] == "ready" and done["source"] == "audible"
    assert done["meter"] is None  # no model ran, so nothing to meter
    titles = [i["title"] for i in done["items"]]
    assert titles == ["Dune", "The Hobbit"]  # the podcast and the multi-part piece are skipped
    dune, hobbit = done["items"]
    assert dune["match_state"] == "matched" and dune["selected_key"] == DUNE["key"]
    assert "Audible" in dune["notes"] and "Scott Brick" in dune["notes"] and "finished" in dune["notes"]
    assert "42% listened" in hobbit["notes"]
    assert amazon.fetches == 1

    row = session.get(Scan, scan["id"])
    assert row.model == "audible" and row.stats["source"] == "audible" and row.stats["items"] == 4 and row.stats["books"] == 2
    assert client.get("/audible/account").json()["last_import_at"] is not None

    confirmed = client.post(f"/scans/{scan['id']}/confirm", json={}).json()
    assert confirmed["added"] == 2
    assert session.exec(select(BookshelfEntry)).all().__len__() == 2
    summary = next(s for s in client.get("/scans").json() if s["id"] == scan["id"])
    assert summary["source"] == "audible" and summary["photo_count"] == 0 and summary["item_count"] == 2


def test_an_import_whose_account_was_disconnected_fails_cleanly(client, session, amazon):
    connect(client, amazon)
    scan = client.post("/audible/import").json()
    assert client.delete("/audible/account").status_code == 204
    worker.claim("w1")
    run_worker(scan["id"])
    done = client.get(f"/scans/{scan['id']}").json()
    assert done["status"] == "failed" and "no longer connected" in done["error"]
    assert amazon.fetches == 0


def test_disconnecting_deregisters_the_device_and_forgets_the_tokens(client, session, amazon):
    connect(client, amazon)
    assert client.delete("/audible/account").status_code == 204
    assert amazon.deregistered == ["Atna|access-1"]
    assert client.get("/audible/account").json() is None
    assert session.exec(select(AudibleAccount)).all() == []
    assert client.delete("/audible/account").status_code == 404


def test_a_photo_scan_still_reports_its_source(client, photo_storage):
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (120, 90), "navy").save(out, "JPEG")
    scan = client.post("/scans", files=[("photos", ("shelf.jpg", out.getvalue(), "image/jpeg"))]).json()
    assert scan["source"] == "photos"


# --- Listening progress ----------------------------------------------------------------------------


def import_and_confirm(client, amazon, shelf_search):
    shelf_search.by_title["dune"] = [DUNE]
    shelf_search.by_title["the hobbit"] = [HOBBIT]
    connect(client, amazon)
    scan = client.post("/audible/import").json()
    assert worker.claim("w1") == scan["id"]
    run_worker(scan["id"])
    client.post(f"/scans/{scan['id']}/confirm", json={})
    return shelf(client)


def shelf(client):
    return {b["book_name"]: b for b in client.get("/library").json()}


def listened(amazon, title, percent):
    amazon.items = [dict(item, percent_complete=percent) if item["title"] == title else dict(item) for item in amazon.items]


# Confirming an import puts each audiobook on the shelf as far as it has been listened to.
def test_an_import_brings_listening_progress_onto_the_shelf(client, amazon, shelf_search):
    books = import_and_confirm(client, amazon, shelf_search)

    assert books["Dune"]["reading_progress"] == "done" and books["Dune"]["progress_percent"] == 100
    assert books["The Hobbit"]["reading_progress"] == "halfway" and books["The Hobbit"]["progress_percent"] == 42
    assert {b["progress_source"] for b in books.values()} == {"audible"}


def test_syncing_moves_progress_forward_only(client, amazon, shelf_search):
    import_and_confirm(client, amazon, shelf_search)

    listened(amazon, "The Hobbit", 80)
    assert client.post("/audible/sync").json() == {"updated": 1, "linked": 2}
    hobbit = shelf(client)["The Hobbit"]
    assert hobbit["reading_progress"] == "almost_finished" and hobbit["progress_percent"] == 80

    # Audible reporting less (say, a re-listen from the start) never moves a book back.
    listened(amazon, "The Hobbit", 10)
    assert client.post("/audible/sync").json()["updated"] == 0
    assert shelf(client)["The Hobbit"]["progress_percent"] == 80


# What the reader sets themselves wins over Audible, until they clear it.
def test_manual_progress_wins_over_audible_until_cleared(client, amazon, shelf_search):
    hobbit_id = import_and_confirm(client, amazon, shelf_search)["The Hobbit"]["id"]

    mine = client.patch(f"/library/{hobbit_id}", json={"progress_percent": 30}).json()
    assert mine["progress_source"] == "manual" and mine["progress_percent"] == 30
    listened(amazon, "The Hobbit", 90)
    assert client.post("/audible/sync").json()["updated"] == 0
    assert shelf(client)["The Hobbit"]["progress_percent"] == 30

    cleared = client.patch(f"/library/{hobbit_id}", json={"progress_percent": None}).json()
    assert cleared["progress_percent"] is None and cleared["progress_source"] is None and cleared["reading_progress"] == "halfway"
    assert client.post("/audible/sync").json()["updated"] == 1
    hobbit = shelf(client)["The Hobbit"]
    assert hobbit["progress_percent"] == 90 and hobbit["progress_source"] == "audible"


def test_sync_needs_a_connected_account(client):
    assert client.post("/audible/sync").status_code == 409


def test_a_failed_sync_says_audible_refused(client, amazon, shelf_search, monkeypatch):
    import_and_confirm(client, amazon, shelf_search)

    def refuse(auth):
        raise RuntimeError("401 from Audible")

    monkeypatch.setattr(audible_link, "fetch_items", refuse)
    response = client.post("/audible/sync")
    assert response.status_code == 502 and "Audible" in response.json()["detail"]
