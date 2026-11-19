from io import BytesIO

from PIL import Image

from auth.tokens import create_access_token
from models import User


def settings(username="adareads"):
    return {"name": "Ada Reader", "username": username, "bio": "Nature books", "title": "Nature nerd",
            "avatar_tone": "moss", "banner": "#4E7278"}


def jpeg(size=(512, 512), color="green"):
    output = BytesIO()
    Image.new("RGB", size, color).save(output, "JPEG")
    return output.getvalue()


def test_profile_persists_and_username_is_unique(client, session):
    assert client.put("/profile", json=settings("AdaReads")).status_code == 200
    assert client.get("/profile").json() == {**settings(), "photo": None}
    other = User(email="other@example.com")
    session.add(other)
    session.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(other.id)}"
    assert client.get("/profile").json()["bio"] == ""
    assert client.put("/profile", json=settings("ADAREADS")).status_code == 409
    assert client.put("/profile", json=settings("otherreader")).status_code == 200


def test_photo_validation_and_public_cacheable_image(client, anon_client):
    assert client.put("/profile/photo", files={"photo": ("photo.jpg", jpeg((20, 20)))}).status_code == 422
    photo = client.put("/profile/photo", files={"photo": ("photo.jpg", jpeg())})
    assert photo.status_code == 200
    path = photo.json()["photo"]
    token = client.headers.pop("Authorization")
    response = anon_client.get(path)
    assert response.status_code == 200
    assert "immutable" in response.headers["cache-control"]
    assert Image.open(BytesIO(response.content)).size == (512, 512)
    assert anon_client.get("/profile").status_code == 401
    client.headers["Authorization"] = token
    assert client.delete("/profile/photo").status_code == 204
    assert anon_client.get(path).status_code == 404
