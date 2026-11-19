from auth.tokens import create_access_token
from models import User


def sign_in(client, user):
    client.headers["Authorization"] = f"Bearer {create_access_token(user.id)}"


def test_feed_persists_likes_and_comments_across_users(client, session, user):
    assert client.post("/community/posts", json={"text": "   "}).status_code == 422
    assert client.post("/community/posts", json={"text": "hello", "kind": "photo"}).status_code == 422
    post = client.post("/community/posts", json={"text": " A passage ", "kind": "passage"})
    assert post.status_code == 201
    post_id = post.json()["id"]
    assert post.json()["text"] == "A passage"
    assert post.json()["author"]["name"] == "Ada Reader"

    other = User(email="other@example.com", first_name="Other")
    session.add(other)
    session.commit()
    session.refresh(other)
    sign_in(client, other)
    assert client.put(f"/community/posts/{post_id}/like").status_code == 204
    assert client.put(f"/community/posts/{post_id}/like").status_code == 204
    assert client.post(f"/community/posts/{post_id}/comments", json={"text": "Nice!"}).status_code == 201
    post = client.get("/community/posts").json()[0]
    assert (post["likes"], post["comments"], post["liked"]) == (1, 1, True)
    assert client.get(f"/community/posts/{post_id}/comments").json()[0]["author"]["name"] == "Other"
    sign_in(client, user)
    assert client.get("/community/posts").json()[0]["liked"] is False
    assert client.delete(f"/community/posts/{post_id}/like").status_code == 204
    assert client.get("/community/posts").json()[0]["likes"] == 1
    assert client.get("/community/posts/999/comments").status_code == 404


def test_following_and_mutual_friend_requests(client, session, user):
    other = User(email="other@example.com", first_name="Other")
    session.add(other)
    session.commit()
    session.refresh(other)
    path = f"/community/friends/{other.id}"
    assert client.post(f"/community/friends/{user.id}").status_code == 422
    assert client.put("/community/following/999").status_code == 404
    assert client.put(f"/community/following/{other.id}").status_code == 204
    assert client.post(path).status_code == 204
    assert client.post(path).status_code == 409
    assert client.put(path).status_code == 404
    reader = client.get("/community/readers").json()[0]
    assert reader["following"] and reader["friendship"] == "sent"

    sign_in(client, other)
    assert client.get("/community/readers").json()[0]["friendship"] == "received"
    assert client.put(f"/community/friends/{user.id}").status_code == 204
    assert client.get("/community/readers").json()[0]["friendship"] == "friends"
    sign_in(client, user)
    assert client.get("/community/readers").json()[0]["friendship"] == "friends"
    assert client.delete(path).status_code == 204
    assert client.delete(f"/community/following/{other.id}").status_code == 204
    assert client.get("/community/readers").json()[0]["friendship"] == "none"


def test_public_group_membership(client, session):
    assert client.post("/community/groups", json={"name": "  "}).status_code == 422
    group = client.post("/community/groups", json={"name": " Readers "})
    assert group.status_code == 201
    assert group.json()["name"] == "Readers"
    group_id = group.json()["id"]
    assert group.json()["joined"] and group.json()["members"] == 1
    other = User(email="other@example.com")
    session.add(other)
    session.commit()
    session.refresh(other)
    sign_in(client, other)
    path = f"/community/groups/{group_id}/membership"
    assert client.get("/community/groups").json()[0]["joined"] is False
    assert client.put(path).status_code == 204
    assert client.put(path).status_code == 204
    assert client.get("/community/groups").json()[0]["members"] == 2
    assert client.delete(path).status_code == 204
    assert client.get("/community/groups").json()[0]["members"] == 1
    assert client.put("/community/groups/999/membership").status_code == 404


def test_community_uses_saved_profile_without_exposing_email(client, session):
    profile = {"name": "Book Lover", "username": "booklover", "bio": "", "title": "",
               "avatar_tone": "moss", "banner": "#4A6530"}
    assert client.put("/profile", json=profile).status_code == 200
    assert client.post("/community/posts", json={"text": "Hi"}).status_code == 201
    other = User(email="other@example.com")
    session.add(other)
    session.commit()
    session.refresh(other)
    sign_in(client, other)
    author = client.get("/community/posts").json()[0]["author"]
    reader = client.get("/community/readers").json()[0]
    assert author["name"] == reader["name"] == "Book Lover"
    assert author["username"] == reader["username"] == "booklover"
    assert author["avatar_tone"] == "moss"
    assert "email" not in author and "email" not in reader


def test_community_requires_authentication(anon_client):
    assert anon_client.get("/community/posts").status_code == 401
    assert anon_client.get("/community/readers").status_code == 401
    assert anon_client.get("/community/groups").status_code == 401
