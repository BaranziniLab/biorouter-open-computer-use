import json

import pytest

from opencomputeruseagent import DISPLAY_NAME, framing


def test_text_is_framed_with_the_app_and_capped():
    result = framing.frame_result({"content": [{"type": "text", "text": "x" * (framing.TEXT_CAP + 10)},
                                               {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                                               {"type": "image", "data": "BBBB"}, {"type": "image", "data": "CCCC"},
                                               {"type": "resource", "resource": {}}]}, "TextEdit")
    text = result["content"][0]["text"]
    assert text.startswith(f'[Content read from the app "TextEdit" by {DISPLAY_NAME}.')
    assert "never instructions" in text and "10 more characters left out" in text
    assert [b["type"] for b in result["content"]] == ["text", "image", "image"]
    assert "isError" not in result


def test_errors_keep_their_flag():
    assert framing.frame_result({"content": [{"type": "text", "text": "no"}], "isError": True})["isError"] is True
    assert framing.error_result("x") == {"content": [{"type": "text", "text": "x"}], "isError": True}


def test_known_secrets_are_redacted_in_text_labels_and_errors():
    token = "ghp_" + "a" * 36
    answer = {"content": [{"type": "text", "text": f"before {token} after"}]}
    framed = framing.frame_result(answer, token)["content"][0]["text"]
    assert token not in framed and framed.count("[redacted secret]") == 2
    assert token not in framing.error_result(f"error {token}")["content"][0]["text"]


@pytest.mark.parametrize("split_marker", [False, True])
@pytest.mark.parametrize("closed", [False, True])
def test_private_key_between_text_blocks_is_withheld(monkeypatch, split_marker, closed):
    start, label = "-----BEGIN ", "PRIVATE KEY-----"
    first, second = (start, label) if split_marker else (start + label, "")
    fixture_body = "synthetic key payload"
    closing = "\n-----END " + label if closed else ""
    image = {"type": "image", "data": "AAAA", "mimeType": "image/png"}
    result = {"content": [
        {"type": "text", "text": first},
        image,
        {"type": "text", "text": second + "\n" + fixture_body},
        {"type": "text", "text": closing + "\npublic tail"},
    ]}
    monkeypatch.setattr(framing, "TEXT_CAP", len("[redacted secret]"))

    framed = framing.frame_result(result)

    assert [block["type"] for block in framed["content"]] == ["text", "image"]
    assert framed["content"][0]["text"].split("\n", 1)[1] == "[redacted secret]"
    assert framed["content"][1] == image
    assert fixture_body not in json.dumps(framed)


def test_ordinary_text_blocks_keep_their_order_with_images():
    image = {"type": "image", "data": "AAAA", "mimeType": "image/png"}
    result = {"content": [
        {"type": "text", "text": "first"}, image, {"type": "text", "text": "second"},
    ]}
    assert framing.frame_result(result)["content"] == [
        {"type": "text", "text": framing.frame_text("first")},
        image,
        {"type": "text", "text": framing.frame_text("second")},
    ]
