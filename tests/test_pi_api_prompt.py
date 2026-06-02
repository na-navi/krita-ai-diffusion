import json

from ai_diffusion import pi_api


def test_prompt_from_model_snapshot_includes_prompt_and_generation_fields():
    prompt = pi_api._prompt_from_model_snapshot(
        {
            "has_document": True,
            "prompt": {
                "positive": "A watercolor painting",
                "negative": "lowres",
                "negative_enabled": True,
            },
            "seed": 42,
            "strength": 0.7,
            "style": "default",
            "workspace": "generation",
        }
    )

    assert prompt == {
        "positive": "A watercolor painting",
        "negative": "lowres",
        "negative_enabled": True,
        "seed": 42,
        "strength": 0.7,
        "style": "default",
        "workspace": "generation",
    }


def test_handle_prompt_returns_live_prompt(monkeypatch):
    monkeypatch.setattr(
        pi_api.pi_api_bridge,
        "request_snapshot",
        lambda timeout=2.0: {  # noqa: ARG005
            "model": {
                "has_document": True,
                "prompt": {
                    "positive": "Good morning",
                    "negative": "",
                    "negative_enabled": False,
                },
                "seed": 123,
                "strength": 0.8,
                "style": "anime",
            }
        },
    )
    handler = object.__new__(pi_api.PiApiHandler)

    body, status, content_type = handler._handle_prompt()

    assert status == 200
    assert content_type == "application/json"
    assert json.loads(body.decode("utf-8")) == {
        "status": "ok",
        "data": {
            "positive": "Good morning",
            "negative": "",
            "negative_enabled": False,
            "seed": 123,
            "strength": 0.8,
            "style": "anime",
        },
    }


def test_handle_prompt_without_document_returns_404(monkeypatch):
    monkeypatch.setattr(
        pi_api.pi_api_bridge,
        "request_snapshot",
        lambda timeout=2.0: {"model": {"has_document": False}},  # noqa: ARG005
    )
    handler = object.__new__(pi_api.PiApiHandler)

    body, status, _content_type = handler._handle_prompt()

    assert status == 404
    assert json.loads(body.decode("utf-8"))["status"] == "error"


def test_handle_set_prompt_updates_live_prompt(monkeypatch):
    captured = {}

    def fake_request_set_prompt(body, timeout=2.0):  # noqa: ANN001, ARG001
        captured.update(body)
        return {
            "data": {
                "positive": "double exposure",
                "negative": "lowres",
                "negative_enabled": True,
            },
            "http_code": 200,
        }

    monkeypatch.setattr(pi_api.pi_api_bridge, "request_set_prompt", fake_request_set_prompt)
    handler = object.__new__(pi_api.PiApiHandler)

    body, status, content_type = handler._handle_set_prompt(
        b'{"positive": "double exposure", "negative": "lowres"}'
    )

    assert status == 200
    assert content_type == "application/json"
    assert captured == {"fields": {"positive": "double exposure", "negative": "lowres"}}
    assert json.loads(body.decode("utf-8")) == {
        "status": "ok",
        "data": {
            "positive": "double exposure",
            "negative": "lowres",
            "negative_enabled": True,
        },
    }


def test_handle_set_prompt_rejects_unknown_fields():
    handler = object.__new__(pi_api.PiApiHandler)

    body, status, _content_type = handler._handle_set_prompt(
        b'{"positive": "test", "style": "anime"}'
    )

    assert status == 400
    assert json.loads(body.decode("utf-8"))["status"] == "error"
