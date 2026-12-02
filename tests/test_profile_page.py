from datetime import datetime, timedelta, timezone

from models import BookshelfEntry, ReadingProgress, UserProfile, utcnow

from tests.test_community import add_book, post, sign_in


def shelve(session, owner, book, progress, **fields):
    entry = BookshelfEntry(owner_id=owner.id, book_id=book.id, reading_progress=progress, **fields)
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return entry


def befriend(client, user, other_client, other):
    client.put(f"/community/follows/{other.id}")
    other_client.put(f"/community/follows/{user.id}")


# --- Finish dates ------------------------------------------------------------------------------


def test_finishing_a_book_records_when(client, session, user):
    book = add_book(session)
    entry = shelve(session, user, book, ReadingProgress.HALFWAY)
    assert entry.finished_at is None

    client.patch(f"/library/{entry.id}", json={"reading_progress": "done"})
    session.refresh(entry)
    assert entry.finished_at is not None and utcnow() - entry.finished_at < timedelta(minutes=1)


def test_moving_a_book_back_off_done_clears_the_date(client, session, user):
    entry = shelve(session, user, add_book(session), ReadingProgress.DONE)
    assert entry.finished_at is not None

    client.patch(f"/library/{entry.id}", json={"reading_progress": "halfway"})
    session.refresh(entry)
    assert entry.finished_at is None


def test_a_finish_date_survives_other_edits(client, session, user):
    entry = shelve(session, user, add_book(session), ReadingProgress.DONE)
    stamped = entry.finished_at
    client.patch(f"/library/{entry.id}", json={"reading_progress": "done"})
    session.refresh(entry)
    assert entry.finished_at == stamped


# --- Reading goal --------------------------------------------------------------------------------


def test_a_goal_counts_books_finished_this_year(client, session, user):
    this_year = utcnow().year
    shelve(session, user, add_book(session, "/works/OL1W", "Dune"), ReadingProgress.DONE)
    shelve(session, user, add_book(session, "/works/OL2W", "Emma"), ReadingProgress.DONE)
    last_year = shelve(session, user, add_book(session, "/works/OL3W", "Ulysses"), ReadingProgress.DONE)
    last_year.finished_at = datetime(this_year - 1, 6, 1, tzinfo=timezone.utc)
    session.commit()
    shelve(session, user, add_book(session, "/works/OL4W", "Beloved"), ReadingProgress.HALFWAY)

    assert client.put("/profile/goal", json={"target": 30}).status_code == 204
    goal = client.get("/community/profiles/me").json()["goal"]
    assert goal == {"year": this_year, "target": 30, "finished": 2}


def test_a_goal_can_be_cleared_and_must_be_sensible(client):
    client.put("/profile/goal", json={"target": 12})
    client.put("/profile/goal", json={"target": None})
    assert client.get("/community/profiles/me").json()["goal"]["target"] is None
    assert client.put("/profile/goal", json={"target": 0}).status_code == 422
    assert client.put("/profile/goal", json={"target": 501}).status_code == 422


def test_last_years_goal_does_not_carry_over(client, session, user):
    client.put("/profile/goal", json={"target": 20})
    profile = session.get(UserProfile, user.id)
    profile.reading_goal_year = utcnow().year - 1
    session.commit()
    assert client.get("/community/profiles/me").json()["goal"]["target"] is None


def test_setting_a_goal_keeps_the_rest_of_the_profile(client):
    client.put("/profile", json={"name": "Ada Reader", "username": "ada", "bio": "Slow reader"})
    client.put("/profile/goal", json={"target": 5})
    profile = client.get("/profile").json()
    assert (profile["name"], profile["bio"]) == ("Ada Reader", "Slow reader")


# --- Currently reading -----------------------------------------------------------------------------


def test_your_own_profile_shows_your_current_book(client, session, user):
    shelve(session, user, add_book(session), ReadingProgress.HALFWAY, progress_percent=40)
    reading = client.get("/community/profiles/me").json()["reading"]
    assert (reading["book_name"], reading["progress_percent"]) == ("Dune", 40)


# The same privacy rule as /community/friends: only friends, and only when shared.
def test_others_see_your_current_book_only_as_friends_who_you_share_with(client, session, user):
    maya, maya_client = sign_in(session, "maya@example.com", "Maya")
    shelve(session, maya, add_book(session), ReadingProgress.HALFWAY)

    assert client.get(f"/community/profiles/{maya.id}").json()["reading"] is None
    maya_client.put("/profile", json={"name": "Maya", "username": "maya", "share_reading": True})
    assert client.get(f"/community/profiles/{maya.id}").json()["reading"] is None  # not friends yet

    befriend(client, user, maya_client, maya)
    assert client.get(f"/community/profiles/{maya.id}").json()["reading"]["book_name"] == "Dune"


# --- Posts and pins ------------------------------------------------------------------------------


def test_a_profile_shows_the_readers_posts_newest_first(client, session):
    maya, maya_client = sign_in(session, "maya@example.com", "Maya")
    for n in range(3):
        post(maya_client, text=f"Post {n}")

    page = client.get(f"/community/profiles/{maya.id}").json()
    assert [p["text"] for p in page["posts"]] == ["Post 2", "Post 1", "Post 0"]
    assert page["post_count"] == 3 and page["pinned"] == [] and page["is_me"] is False
    assert page["reader"]["name"] == "Maya"


def test_pinned_posts_go_on_top_newest_pin_first(client):
    ids = [post(client, text=f"Post {n}").json()["id"] for n in range(4)]
    client.put(f"/community/posts/{ids[0]}/pin")
    client.put(f"/community/posts/{ids[2]}/pin")

    page = client.get("/community/profiles/me").json()
    assert [p["text"] for p in page["pinned"]] == ["Post 2", "Post 0"]
    assert all(p["pinned"] for p in page["pinned"])
    assert [p["text"] for p in page["posts"]] == ["Post 3", "Post 1"]


def test_at_most_three_posts_can_be_pinned(client):
    ids = [post(client, text=f"Post {n}").json()["id"] for n in range(4)]
    for post_id in ids[:3]:
        assert client.put(f"/community/posts/{post_id}/pin").status_code == 200
    assert client.put(f"/community/posts/{ids[3]}/pin").status_code == 409
    # Pinning one that is already pinned is fine, and unpinning frees a place.
    assert client.put(f"/community/posts/{ids[0]}/pin").status_code == 200
    assert client.delete(f"/community/posts/{ids[0]}/pin").json()["pinned"] is False
    assert client.put(f"/community/posts/{ids[3]}/pin").status_code == 200


def test_only_your_own_posts_can_be_pinned(client, session):
    _, maya_client = sign_in(session, "maya@example.com", "Maya")
    theirs = post(maya_client).json()["id"]
    assert client.put(f"/community/posts/{theirs}/pin").status_code == 403
    assert client.delete(f"/community/posts/{theirs}/pin").status_code == 403


def test_more_posts_page_back_and_skip_pinned_ones(client):
    ids = [post(client, text=f"Post {n}").json()["id"] for n in range(5)]
    client.put(f"/community/posts/{ids[4]}/pin")
    me = client.get("/community/profiles/me").json()["reader"]["id"]

    first = client.get(f"/community/profiles/{me}/posts", params={"limit": 2}).json()
    assert [p["text"] for p in first] == ["Post 3", "Post 2"]
    rest = client.get(f"/community/profiles/{me}/posts", params={"before": first[-1]["id"]}).json()
    assert [p["text"] for p in rest] == ["Post 1", "Post 0"]


def test_the_feed_says_whether_a_post_is_pinned(client):
    post_id = post(client).json()["id"]
    client.put(f"/community/posts/{post_id}/pin")
    assert client.get("/community/feed").json()[0]["pinned"] is True


def test_an_unknown_reader_has_no_profile(client):
    assert client.get("/community/profiles/0195ffff-0000-7000-8000-000000000000").status_code == 404


def test_profiles_need_a_signed_in_user(anon_client):
    assert anon_client.get("/community/profiles/me").status_code == 401
    assert anon_client.put("/profile/goal", json={"target": 3}).status_code == 401
