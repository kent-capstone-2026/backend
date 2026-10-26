"""The model conversation: crops are run and returned as images, the list is validated."""

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

import images
from scans.extraction import ExtractionError, Extractor, Photo, parse_from_text

BOOKS = {"books": [{"title": "Dune", "authors": ["Frank Herbert"], "raw_text": "DUNE", "confidence": "high", "source": "read", "kind": "spine", "photo_index": 0, "shelf": 1, "position": 1, "isbn": None, "out_of_frame": False, "notes": None}], "photo_notes": None}


class Item:
    """An output item as the SDK returns it (just enough of it)."""

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def model_dump(self, **_):
        return dict(self.__dict__)


def call(call_id, name, arguments):
    return Item(type="function_call", call_id=call_id, name=name, arguments=json.dumps(arguments) if not isinstance(arguments, str) else arguments)


def message(text):
    return Item(type="message", role="assistant", content=[{"type": "output_text", "text": text}])


class Response:
    def __init__(self, *output, text="", status="completed", cost=0.01):
        self.output = list(output)
        self.output_text = text
        self.status = status
        self.usage = SimpleNamespace(input_tokens=1000, output_tokens=200, output_tokens_details=SimpleNamespace(reasoning_tokens=50), input_tokens_details=None, cost=cost)


class FakeClient:
    def __init__(self, *responses):
        self.scripted = list(responses)
        self.requests = []
        self.responses = self

    async def create(self, **request):
        self.requests.append(request)
        return self.scripted.pop(0)


def photo(width=400, height=300):
    out = BytesIO()
    Image.new("RGB", (width, height), "white").save(out, "JPEG")
    data = out.getvalue()
    return Photo(index=0, original=data, view=data, view_width=width, view_height=height)


def extract(client, **kwargs):
    extractor = Extractor(client, "fake/model", reasoning_effort="low", **kwargs)
    return asyncio.run(extractor.extract([photo()]))


def test_crops_are_returned_as_images_and_the_submission_is_parsed():
    client = FakeClient(
        Response(call("c1", "crop", {"photo_index": 0, "x": 10, "y": 20, "width": 100, "height": 50}), call("c2", "crop", {"photo_index": 0, "x": 0, "y": 0, "width": 400, "height": 300})),
        Response(call("c3", "submit_books", BOOKS)),
    )
    result, stats = extract(client)

    assert [b.title for b in result.books] == ["Dune"]
    assert stats["rounds"] == 2 and stats["crop_calls"] == 2
    assert stats["input_tokens"] == 2000 and stats["reasoning_tokens"] == 100 and stats["cost"] == pytest.approx(0.02)
    # The context figure is the latest round's prompt size, not the running total.
    assert stats["context_tokens"] == 1000
    assert stats["crops"][0] == {"photo_index": 0, "x": 10, "y": 20, "width": 100, "height": 50}

    first, second = client.requests
    assert first["model"] == "fake/model" and first["reasoning"] == {"effort": "low"}
    assert [t["name"] for t in first["tools"]] == ["crop", "report_progress", "submit_books"]
    assert first["input"][0]["content"][1]["type"] == "input_image"
    assert first["input"][0]["content"][1]["image_url"].startswith("data:image/jpeg;base64,")

    # The second request replays the model's calls and answers each with text plus an image.
    types = [item.get("type") for item in second["input"]]
    assert types == [None, "function_call", "function_call", "function_call_output", "function_call_output"]
    answer = second["input"][3]
    assert answer["call_id"] == "c1"
    assert answer["output"][0]["type"] == "input_text" and "x=10" in answer["output"][0]["text"]
    assert answer["output"][1]["type"] == "input_image"
    crop = Image.open(BytesIO(__import__("base64").b64decode(answer["output"][1]["image_url"].split(",", 1)[1])))
    # A 100x50 region is enlarged, keeping its shape.
    assert crop.width > 100 and abs(crop.width / crop.height - 2) < 0.1


def test_a_bad_crop_box_is_reported_back_instead_of_crashing():
    client = FakeClient(
        Response(call("c1", "crop", {"photo_index": 3, "x": 0, "y": 0, "width": 10, "height": 10})),
        Response(call("c2", "crop", {"photo_index": 0, "x": 0, "y": 0, "width": 0, "height": 10})),
        Response(call("c3", "submit_books", BOOKS)),
    )
    result, stats = extract(client)
    assert stats["crop_calls"] == 0
    assert client.requests[1]["input"][-1]["output"].startswith("crop failed")
    assert client.requests[2]["input"][-1]["output"].startswith("crop failed")


def test_an_invalid_submission_is_rejected_and_asked_for_again():
    client = FakeClient(
        Response(call("c1", "submit_books", {"books": [{"authors": []}]})),
        Response(call("c2", "submit_books", BOOKS)),
    )
    result, stats = extract(client)
    assert result.books[0].title == "Dune"
    assert client.requests[1]["input"][-1]["output"].startswith("rejected")


def test_a_model_that_answers_in_prose_is_nudged_to_call_the_tool():
    client = FakeClient(
        Response(message("I can see three books."), text="I can see three books."),
        Response(call("c1", "submit_books", BOOKS)),
    )
    result, stats = extract(client)
    assert stats["nudges"] == 1
    assert client.requests[1]["input"][-1]["role"] == "user"


def test_json_in_prose_still_counts():
    text = "Here you go:\n" + json.dumps(BOOKS)
    client = FakeClient(Response(message(text), text=text))
    result, stats = extract(client)
    assert result.books[0].title == "Dune"
    assert parse_from_text("no json here") is None


def test_giving_up_when_the_model_never_submits():
    client = FakeClient(*[Response(message("hmm"), text="hmm") for _ in range(5)])
    with pytest.raises(ExtractionError):
        extract(client)


def test_an_incomplete_response_is_an_error():
    client = FakeClient(Response(status="incomplete"))
    with pytest.raises(ExtractionError, match="incomplete"):
        extract(client)


def test_provider_order_and_cache_control_go_in_the_request_body():
    client = FakeClient(Response(call("c1", "submit_books", BOOKS)))
    extractor = Extractor(client, "m", provider_order=["anthropic"])
    asyncio.run(extractor.extract([photo()]))
    assert client.requests[0]["extra_body"] == {"cache_control": {"type": "ephemeral"}, "provider": {"order": ["anthropic"], "allow_fallbacks": True}}
    assert "reasoning" not in client.requests[0]

    client = FakeClient(Response(call("c1", "submit_books", BOOKS)))
    asyncio.run(Extractor(client, "m", cache_control=None).extract([photo()]))
    assert "extra_body" not in client.requests[0]


def test_cache_counters_are_collected():
    first = Response(call("c1", "crop", {"photo_index": 0, "x": 0, "y": 0, "width": 50, "height": 50}))
    first.usage.input_tokens_details = SimpleNamespace(cached_tokens=0, cache_write_tokens=900)
    second = Response(call("c2", "submit_books", BOOKS))
    second.usage.input_tokens_details = SimpleNamespace(cached_tokens=900, cache_write_tokens=300)
    second.cache_discount = 0.002
    result, stats = extract(FakeClient(first, second))
    assert stats["cached_tokens"] == 900 and stats["cache_write_tokens"] == 1200
    assert stats["cache_discount"] == pytest.approx(0.002)


def test_crop_maps_view_coordinates_onto_the_stored_photo():
    original = Image.new("RGB", (2000, 1000), "white")
    original.paste("red", (1000, 0, 1500, 500))
    out = BytesIO()
    original.save(out, "JPEG")
    # The model saw a 1000x500 view; it asks for the red quarter in view pixels.
    encoded, factor = images.crop(out.getvalue(), (1000, 500), 500, 0, 250, 250)
    crop = Image.open(BytesIO(encoded.data))
    assert crop.width == crop.height
    assert crop.getpixel((crop.width // 2, crop.height // 2))[0] > 200
    assert factor > 1


def test_progress_reports_reach_the_caller_immediately():
    seen = []

    async def on_progress(message):
        seen.append(message)

    client = FakeClient(
        Response(call("c1", "report_progress", {"message": "  Reading shelf 1 of 3 "}), call("c2", "crop", {"photo_index": 0, "x": 0, "y": 0, "width": 50, "height": 50})),
        Response(call("c3", "report_progress", {"message": "x" * 300}), call("c4", "submit_books", BOOKS)),
    )
    extractor = Extractor(client, "m")
    result, stats = asyncio.run(extractor.extract([photo()], on_progress=on_progress))
    assert seen[0] == "Reading shelf 1 of 3"
    assert len(seen[1]) == 120 and seen[1].endswith("…")
    assert stats["progress"] == seen
    # The tool call is answered like any other so the conversation stays valid.
    answered = [i for i in client.requests[1]["input"] if i.get("type") == "function_call_output"]
    assert [a["call_id"] for a in answered] == ["c1", "c2"] and answered[0]["output"] == "noted"
