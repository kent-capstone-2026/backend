"""Barcode scans: photos in, a ready scan out, reviewed and confirmed like any other."""

from io import BytesIO

import pytest
from PIL import Image, ImageDraw
from sqlmodel import func, select

import images
from models import Scan
from scans import barcodes

DUNE = {"key": "/works/OL893414W", "title": "Dune", "author_key": ["OL79034A"], "author_name": ["Frank Herbert"], "cover_i": 11481354, "first_publish_year": 1965}
DUNE_ISBN = "9780306406157"
OTHER_ISBN = "9780140328721"

L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"]
R = ["".join("1" if b == "0" else "0" for b in code) for code in L]
G = [code[::-1] for code in R]
PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def ean13_jpeg(code: str, module=4, height=140) -> bytes:
    bits = "101"
    for digit, kind in zip(code[1:7], PARITY[int(code[0])]):
        bits += (L if kind == "L" else G)[int(digit)]
    bits += "01010" + "".join(R[int(d)] for d in code[7:]) + "101"
    quiet = 12 * module
    img = Image.new("RGB", (len(bits) * module + 2 * quiet, height), "white")
    draw = ImageDraw.Draw(img)
    for i, bit in enumerate(bits):
        if bit == "1":
            draw.rectangle([quiet + i * module, 10, quiet + (i + 1) * module - 1, height - 10], fill="black")
    out = BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def blank_jpeg() -> bytes:
    out = BytesIO()
    Image.new("RGB", (200, 200), "white").save(out, "JPEG")
    return out.getvalue()


def upload(client, *photos):
    files = [("photos", (f"code{i}.jpg", data, "image/jpeg")) for i, data in enumerate(photos)]
    return client.post("/scans/barcode", files=files)


@pytest.fixture
def fake_reader(monkeypatch):
    """Reads ISBNs from a fixed script instead of running zbar: one entry per uploaded photo."""
    script: list[list[str]] = []
    monkeypatch.setattr(barcodes, "read_isbns", lambda data: script.pop(0))
    return script


def test_isbn_checksums():
    assert barcodes.is_isbn(DUNE_ISBN)
    assert barcodes.is_isbn("0306406152")
    assert barcodes.is_isbn("080442957X")
    assert not barcodes.is_isbn("9780306406158")  # bad check digit
    assert not barcodes.is_isbn("9771234567003")  # an ISSN barcode, not a book
    assert not barcodes.is_isbn("4006381333931")  # a grocery EAN
    assert barcodes.to_isbn13("0306406152") == DUNE_ISBN
    assert barcodes.to_isbn13("080442957X") == "9780804429573"


def test_a_barcode_scan_is_ready_for_review_straight_away(client, shelf_search, fake_reader):
    shelf_search.by_isbn[DUNE_ISBN] = [DUNE]
    fake_reader.append([DUNE_ISBN])
    response = upload(client, blank_jpeg())
    assert response.status_code == 201, response.text
    scan = response.json()
    assert scan["status"] == "ready" and scan["source"] == "barcodes" and scan["photos"] == []
    [item] = scan["items"]
    assert item["title"] == "Dune" and item["authors"] == ["Frank Herbert"]
    assert item["isbn"] == DUNE_ISBN and item["match_state"] == "matched"
    assert item["selected_key"] == DUNE["key"] and item["candidates"][0]["score"] == 100


def test_an_unknown_isbn_is_kept_for_the_reviewer_to_fix(client, fake_reader):
    fake_reader.append([OTHER_ISBN])
    [item] = upload(client, blank_jpeg()).json()["items"]
    assert item["match_state"] == "not_found" and item["selected_key"] is None
    assert item["title"] == f"ISBN {OTHER_ISBN}"


def test_the_same_isbn_in_two_photos_is_one_item(client, shelf_search, fake_reader):
    shelf_search.by_isbn[DUNE_ISBN] = [DUNE]
    fake_reader.extend([[DUNE_ISBN, OTHER_ISBN], [DUNE_ISBN]])
    items = upload(client, blank_jpeg(), blank_jpeg()).json()["items"]
    assert [i["isbn"] for i in items] == [DUNE_ISBN, OTHER_ISBN]
    assert [i["photo_index"] for i in items] == [0, 0]


def test_photos_without_a_barcode_are_rejected_and_nothing_is_saved(client, session, fake_reader):
    fake_reader.append([])
    response = upload(client, blank_jpeg())
    assert response.status_code == 422 and "No book barcodes" in response.json()["detail"]
    assert session.exec(select(func.count()).select_from(Scan)).one() == 0


def test_a_barcode_scan_can_be_confirmed(client, session, shelf_search, fake_reader):
    shelf_search.by_isbn[DUNE_ISBN] = [DUNE]
    fake_reader.append([DUNE_ISBN])
    scan = upload(client, blank_jpeg()).json()
    body = client.post(f"/scans/{scan['id']}/confirm", json={}).json()
    assert body["added"] == 1
    assert client.get("/library").json()[0]["book_name"] == "Dune"


def test_upload_validation(client, fake_reader):
    assert client.post("/scans/barcode", files=[("photos", ("x.gif", b"GIF89a", "image/gif"))]).status_code == 415


def test_a_file_that_is_not_a_photo_is_rejected(client):
    pytest.importorskip("pyzbar")
    response = client.post("/scans/barcode", files=[("photos", ("x.jpg", b"not an image", "image/jpeg"))])
    assert response.status_code == 422


def test_zbar_reads_a_rendered_ean13():
    pytest.importorskip("pyzbar")
    assert barcodes.read_isbns(ean13_jpeg(DUNE_ISBN)) == [DUNE_ISBN]
    assert barcodes.read_isbns(blank_jpeg()) == []
    assert images.open_photo(ean13_jpeg(DUNE_ISBN)).width > 0
