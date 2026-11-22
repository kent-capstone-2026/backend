from io import BytesIO

from PIL import Image

from auth.tokens import create_access_token
from models import User


def settings(username="adareads"):
    return {"name": "Ada Reader", "username": username, "bio": "Nature books", "title": "Nature nerd", "avatar_tone": "moss", "banner": "#4E7278"}


def jpeg(size=(512, 512), color="green"):
    output = BytesIO()
    Image.new("RGB", size, color).save(output, "JPEG", exif=b"discard this metadata")
    return output.getvalue()


# Settings must survive a fresh request and never be shared between accounts.
def test_profile_is_persistent_and_account_owned(client, session):
    assert client.put("/profile", json=settings()).status_code == 200
    assert client.get("/profile").json() == {**settings(), "share_reading": False, "photo": None}
    other = User(email="other@example.com", first_name="Other")
    session.add(other)
    session.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(other.id)}"
    assert client.get("/profile").json()["bio"] == ""
    assert client.put("/profile", json=settings("otherreader")).status_code == 200
    assert client.get("/profile").json()["username"] == "otherreader"


# Case variants of a username must not let two people claim the same identity.
def test_username_is_case_insensitive_and_unique(client, session):
    assert client.put("/profile", json=settings("AdaReads")).json()["username"] == "adareads"
    other = User(email="other@example.com")
    session.add(other)
    session.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(other.id)}"
    assert client.put("/profile", json=settings("ADAREADS")).status_code == 409
    assert client.get("/profile").json()["username"] == ""


# Uploaded avatars must be bounded crops with metadata removed and independently cacheable URLs.
def test_photo_is_validated_and_replaced(client):
    assert client.put("/profile/photo", files={"photo": ("photo.jpg", b"x" * (256 * 1024 + 1))}).status_code == 413
    assert client.put("/profile/photo", files={"photo": ("photo.jpg", jpeg((1024, 512)))}).status_code == 422
    assert client.put("/profile/photo", files={"photo": ("photo.jpg", b"not an image")}).status_code == 422
    first = client.put("/profile/photo", files={"photo": ("photo.jpg", jpeg())}).json()["photo"]
    headers = client.headers.pop("Authorization")
    image = client.get(first)
    assert image.status_code == 200 and "immutable" in image.headers["cache-control"]
    assert Image.open(BytesIO(image.content)).size == (512, 512)
    assert not Image.open(BytesIO(image.content)).getexif()
    client.headers["Authorization"] = headers
    second = client.put("/profile/photo", files={"photo": ("photo.jpg", jpeg(color="blue"))}).json()["photo"]
    assert second != first and client.get(first).status_code == 404
    assert client.get("/profile").json()["photo"] == second
    assert client.delete("/profile/photo").status_code == 204
    assert client.get(second).status_code == 404


# Pinning must neither move a shelf nor allow another account to change the entry.
def test_favourites_preserve_shelves_and_ownership(client, session):
    book = client.post("/library/custom", json={"book_name": "A Book", "author": "Ada"}).json()
    path = f"/library/{book['id']}"
    pinned = client.patch(path, json={"favourite": True}).json()
    assert pinned["favourite"] and pinned["reading_progress"] == "not_started"
    assert client.patch(path, json={"reading_progress": "done"}).json()["favourite"]
    assert client.get("/library").json()[0]["favourite"]
    other = User(email="other@example.com")
    session.add(other)
    session.commit()
    auth = client.headers["Authorization"]
    client.headers["Authorization"] = f"Bearer {create_access_token(other.id)}"
    assert client.patch(path, json={"favourite": False}).status_code == 404
    assert client.get("/library").json() == []
    client.headers["Authorization"] = auth
    assert client.patch(path, json={"favourite": False}).json()["favourite"] is False
    assert client.patch(path, json={"favourite": True}).status_code == 200
    assert client.delete(path).status_code == 204
    assert client.get("/library").json() == []
