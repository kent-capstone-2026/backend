from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image

import main
from auth import tokens
from models import Book, BookshelfEntry, ReadingProgress, User, UserProfile


def sign_in(session, email, first=None, last=None):
    user = User(email=email, email_verified=True, first_name=first, last_name=last)
    session.add(user)
    session.commit()
    session.refresh(user)
    client = TestClient(main.app)
    client.headers["Authorization"] = f"Bearer {tokens.create_access_token(user.id)}"
    return user, client


def post(client, kind="text", text="Hello, readers", **fields):
    data = {"kind": kind, "text": text, **fields}
    files = data.pop("files", None)
    return client.post("/community/posts", data=data, files=files)


def photo(color="green", size=(2400, 1200)):
    out = BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


def add_book(session, key="/works/OL1W", name="Dune"):
    book = Book(book_name=name, open_library_key=key)
    session.add(book)
    session.commit()
    session.refresh(book)
    return book


# --- Following -----------------------------------------------------------------------------------


def test_following_both_ways_makes_friends(client, user, session):
    maya, maya_client = sign_in(session, "maya@example.com", "Maya", "Okafor")

    followed = client.put(f"/community/follows/{maya.id}").json()
    assert followed["following"] and not followed["follows_you"]
    assert client.put(f"/community/follows/{maya.id}").status_code == 200  # again: no-op
    assert [r["name"] for r in client.get("/community/following").json()] == ["Maya Okafor"]
    assert client.get("/community/friends").json() == []

    maya_client.put(f"/community/follows/{user.id}")
    [friend] = client.get("/community/friends").json()
    assert friend["name"] == "Maya Okafor" and friend["following"] and friend["follows_you"]

    client.delete(f"/community/follows/{maya.id}")
    assert client.get("/community/friends").json() == []
    assert client.get("/community/following").json() == []


def test_you_cant_follow_yourself_or_nobody(client, user):
    assert client.put(f"/community/follows/{user.id}").status_code == 422
    assert client.put("/community/follows/01a20504-3ce2-7dbd-b736-de27bc0d5907").status_code == 404


# What a friend is reading is theirs to share: hidden until they turn sharing on.
def test_friends_show_what_they_are_reading_only_when_they_share_it(client, user, session):
    maya, maya_client = sign_in(session, "maya@example.com", "Maya")
    client.put(f"/community/follows/{maya.id}")
    maya_client.put(f"/community/follows/{user.id}")
    finished, reading = add_book(session, "/works/OL1W", "Dune"), add_book(session, "/works/OL2W", "Piranesi")
    session.add_all([
        BookshelfEntry(owner_id=maya.id, book_id=finished.id, reading_progress=ReadingProgress.DONE),
        BookshelfEntry(owner_id=maya.id, book_id=reading.id, reading_progress=ReadingProgress.HALFWAY, progress_percent=40),
    ])
    session.commit()

    [friend] = client.get("/community/friends").json()
    assert friend["reading_shared"] is False and friend["reading"] is None

    settings = {"name": "Maya", "username": "maya", "share_reading": True}
    assert maya_client.put("/profile", json=settings).status_code == 200
    [friend] = client.get("/community/friends").json()
    assert friend["reading_shared"] is True
    assert friend["reading"]["book_name"] == "Piranesi"
    assert friend["reading"]["reading_progress"] == "halfway" and friend["reading"]["progress_percent"] == 40


# --- Readers and names -------------------------------------------------------------------------


# Other readers see each other's names, so an email address must never stand in for one,
# and searching must never find someone by their email.
def test_readers_never_see_or_find_email_addresses(client, session):
    sign_in(session, "secret.person@example.com")
    sign_in(session, "maya@example.com", "Maya", "Okafor")

    assert client.get("/community/readers", params={"q": "secret"}).json() == []
    assert client.get("/community/readers", params={"q": "example.com"}).json() == []
    names = [r["name"] for r in client.get("/community/readers").json()]
    assert "A reader" in names and not any("@" in n or "secret" in n for n in names)


def test_readers_are_found_by_profile_name_username_or_account_name(client, session):
    ines, _ = sign_in(session, "ines@example.com", "Ines", "Park")
    session.add(UserProfile(user_id=ines.id, name="Ines P.", username="inesreads"))
    sign_in(session, "leo@example.com", "Leo", "Brandt")
    session.commit()

    assert [r["name"] for r in client.get("/community/readers", params={"q": "@inesr"}).json()] == ["Ines P."]
    assert [r["name"] for r in client.get("/community/readers", params={"q": "leo b"}).json()] == ["Leo Brandt"]
    # A profile name hides the account name, so the old one no longer finds her.
    assert client.get("/community/readers", params={"q": "Park"}).json() == []
    # % and _ are literal characters in a search, not wildcards.
    assert client.get("/community/readers", params={"q": "%"}).json() == []


def test_suggestions_leave_out_you_and_readers_you_follow(client, user, session):
    maya, _ = sign_in(session, "maya@example.com", "Maya")
    leo, _ = sign_in(session, "leo@example.com", "Leo")
    client.put(f"/community/follows/{maya.id}")

    assert [r["name"] for r in client.get("/community/readers").json()] == ["Leo"]


# --- Posting ----------------------------------------------------------------------------------


def test_posts_of_each_kind(client, session):
    add_book(session)

    text = post(client, text="  Finally started Dune.  ").json()
    assert text["kind"] == "text" and text["text"] == "Finally started Dune." and text["own"]
    assert text["author"]["name"] == "Ada Reader"

    book = post(client, "book", "Loved it", open_library_key="/works/OL1W", rating="5", spoiler="true").json()
    assert book["book"]["book_name"] == "Dune" and book["rating"] == 5 and book["spoiler"]

    passage = post(client, "passage", "Fear is the mind-killer.", open_library_key="/works/OL1W").json()
    assert passage["book"]["book_name"] == "Dune"

    poll = post(client, "poll", "Read the last page first?", poll_options=["Never", "Always"]).json()
    assert poll["poll"] == {"options": [{"text": "Never", "votes": 0}, {"text": "Always", "votes": 0}], "total": 0, "voted": None}


def test_posts_refuse_what_their_kind_doesnt_allow(client, session):
    add_book(session)
    assert post(client, text="   ").status_code == 422
    assert post(client, "book", "").status_code == 422  # no book
    assert post(client, "book", "", open_library_key="/works/OL404W").status_code == 422  # not imported
    assert post(client, "book", "", open_library_key="/works/OL1W", rating="6").status_code == 422
    assert post(client, "text", "x", rating="4").status_code == 422
    assert post(client, "text", "x", open_library_key="/works/OL1W").status_code == 422
    assert post(client, "poll", "Q?", poll_options=["Only one"]).status_code == 422
    assert post(client, "poll", "Q?", poll_options=["a", "b", "c", "d", "e"]).status_code == 422
    assert post(client, "poll", "Q?", poll_options=["Same", "same"]).status_code == 422
    assert post(client, "text", "x", poll_options=["a", "b"]).status_code == 422
    assert post(client, "photo", "").status_code == 422  # no photos
    assert post(client, "text", "x", files=[("photos", ("a.jpg", photo(), "image/jpeg"))]).status_code == 422
    assert post(client, "text", "x" * 2001).status_code == 422


def test_photo_posts_store_small_photos_anyone_can_load(client, photo_storage):
    created = post(client, "photo", "Rainy Sunday", files=[
        ("photos", ("a.jpg", photo(), "image/jpeg")),
        ("photos", ("b.jpg", photo("blue", (600, 800)), "image/jpeg")),
    ]).json()

    assert [(p["width"], p["height"]) for p in created["photos"]] == [(1600, 800), (600, 800)]
    assert len(photo_storage.blobs) == 2
    anonymous = TestClient(main.app)
    image = anonymous.get(created["photos"][0]["url"])
    assert image.status_code == 200 and "immutable" in image.headers["cache-control"]
    assert Image.open(BytesIO(image.content)).size == (1600, 800)
    assert anonymous.get(f"/community/photos/{created['id']}/7.jpg").status_code == 404

    assert client.delete(f"/community/posts/{created['id']}").status_code == 204
    assert photo_storage.blobs == {}
    assert anonymous.get(created["photos"][0]["url"]).status_code == 404


def test_a_bad_photo_leaves_nothing_behind(client, photo_storage):
    response = post(client, "photo", "", files=[
        ("photos", ("a.jpg", photo(), "image/jpeg")),
        ("photos", ("b.jpg", b"not a photo", "image/jpeg")),
    ])
    assert response.status_code == 422
    assert photo_storage.blobs == {}
    assert client.get("/community/feed").json() == []


def test_only_the_author_can_delete_a_post(client, session):
    _, other = sign_in(session, "maya@example.com", "Maya")
    created = post(client).json()
    assert other.delete(f"/community/posts/{created['id']}").status_code == 403
    assert client.delete(f"/community/posts/{created['id']}").status_code == 204
    assert client.delete(f"/community/posts/{created['id']}").status_code == 404


# --- The feed ------------------------------------------------------------------------------------


def test_the_feed_shows_you_and_readers_you_follow(client, session):
    maya, maya_client = sign_in(session, "maya@example.com", "Maya")
    _, stranger = sign_in(session, "leo@example.com", "Leo")
    post(client, text="Mine")
    post(maya_client, text="Maya's")
    post(stranger, text="A stranger's")

    assert [p["text"] for p in client.get("/community/feed").json()] == ["Mine"]
    client.put(f"/community/follows/{maya.id}")
    assert [p["text"] for p in client.get("/community/feed").json()] == ["Maya's", "Mine"]
    # Searching looks through everyone's posts.
    assert [p["text"] for p in client.get("/community/feed", params={"q": "stranger"}).json()] == ["A stranger's"]


def test_the_feed_pages_newest_first(client):
    for i in range(5):
        post(client, text=f"Post {i}")
    first = client.get("/community/feed", params={"limit": 2}).json()
    second = client.get("/community/feed", params={"limit": 2, "before": first[-1]["id"]}).json()
    rest = client.get("/community/feed", params={"limit": 2, "before": second[-1]["id"]}).json()
    assert [p["text"] for p in first + second + rest] == [f"Post {i}" for i in range(4, -1, -1)]


# --- Likes, votes, comments ---------------------------------------------------------------------


def test_likes_count_once_per_reader(client, session):
    _, other = sign_in(session, "maya@example.com", "Maya")
    created = post(client).json()

    assert client.put(f"/community/posts/{created['id']}/like").json()["likes"] == 1
    assert client.put(f"/community/posts/{created['id']}/like").json()["likes"] == 1
    liked = other.put(f"/community/posts/{created['id']}/like").json()
    assert liked["likes"] == 2 and liked["liked"]
    unliked = client.delete(f"/community/posts/{created['id']}/like").json()
    assert unliked["likes"] == 1 and not unliked["liked"]


def test_poll_votes_can_change_but_count_once(client, session):
    _, other = sign_in(session, "maya@example.com", "Maya")
    poll = post(client, "poll", "Last page first?", poll_options=["Never", "Always"]).json()
    url = f"/community/posts/{poll['id']}/vote"

    client.put(url, json={"option": 0})
    other.put(url, json={"option": 0})
    changed = client.put(url, json={"option": 1}).json()["poll"]
    assert [o["votes"] for o in changed["options"]] == [1, 1]
    assert changed["total"] == 2 and changed["voted"] == 1

    assert client.put(url, json={"option": 2}).status_code == 422
    not_a_poll = post(client).json()
    assert client.put(f"/community/posts/{not_a_poll['id']}/vote", json={"option": 0}).status_code == 422


def test_comments_thread_one_level_deep(client, session):
    _, other = sign_in(session, "maya@example.com", "Maya")
    created = post(client).json()
    url = f"/community/posts/{created['id']}/comments"

    first = other.post(url, json={"text": "Same here"}).json()
    reply = client.post(url, json={"text": "Glad to hear it", "parent_id": first["id"]}).json()
    # A reply to a reply joins the same thread.
    other.post(url, json={"text": "Of course", "parent_id": reply["id"]})

    [thread] = client.get(url).json()
    assert thread["text"] == "Same here" and [r["text"] for r in thread["replies"]] == ["Glad to hear it", "Of course"]
    feed_post = client.get("/community/feed").json()[0]
    assert feed_post["comments"] == 3
    assert feed_post["latest_comment"] == {"author": "Maya", "text": "Of course"}

    assert client.post(url, json={"text": "   "}).status_code == 422
    elsewhere = post(client).json()
    assert client.post(f"/community/posts/{elsewhere['id']}/comments", json={"text": "x", "parent_id": first["id"]}).status_code == 404


# The author of a post may tidy up its comments; nobody else may touch other people's.
def test_who_can_delete_a_comment(client, session):
    _, maya = sign_in(session, "maya@example.com", "Maya")
    _, leo = sign_in(session, "leo@example.com", "Leo")
    mine = post(client).json()
    url = f"/community/posts/{mine['id']}/comments"
    by_maya = maya.post(url, json={"text": "Hi"}).json()
    leo.post(url, json={"text": "Hello", "parent_id": by_maya["id"]})

    assert [c["can_delete"] for c in maya.get(url).json()] == [True]
    assert leo.delete(f"/community/comments/{by_maya['id']}").status_code == 403
    # The post's author removes Maya's comment, and Leo's reply goes with it.
    assert client.delete(f"/community/comments/{by_maya['id']}").status_code == 204
    assert client.get(url).json() == []
    assert client.get("/community/feed").json()[0]["comments"] == 0


def test_community_needs_a_signed_in_reader(anon_client):
    for path in ("/community/feed", "/community/readers", "/community/friends", "/community/following"):
        assert anon_client.get(path).status_code == 401
    assert anon_client.post("/community/posts", data={"kind": "text", "text": "hi"}).status_code == 401
