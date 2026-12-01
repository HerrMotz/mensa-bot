"""Tests for DIETER's Gemini model fallback."""

import asyncio
import json

import pytest
import yaml

from bot import dieter
from bot.config import load_config
from bot.dieter import DieterBot, select_discovered_models


def _reply(text: dict | str, thought: bool = False) -> dict:
    parts = [{"text": "thinking…", "thought": True}] if thought else []
    parts.append({"text": text if isinstance(text, str) else json.dumps(text)})
    return {"candidates": [{"content": {"parts": parts}}]}


class FakeResponse:
    def __init__(self, status: int, payload):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class FakeSession:
    """Answers generateContent per model from `responses`, ListModels from `listing`."""

    def __init__(self, responses: dict, listing=None):
        self.responses = responses
        self.listing = listing
        self.calls: list[str] = []

    def post(self, url, **kwargs):
        model = url.rsplit("/", 1)[1].split(":")[0]
        self.calls.append(model)
        status, payload = self.responses[model]
        return FakeResponse(status, payload)

    def get(self, url, **kwargs):
        if self.listing is None:
            return FakeResponse(500, {"error": {"message": "boom"}})
        return FakeResponse(200, {"models": self.listing})


OK = (200, _reply({"dieter_sagt": "Na gut.", "aktion": "mittag"}))
BUSY = (503, {"error": {"code": 503, "message": "This model is currently experiencing high demand."}})
GONE = (404, {"error": {"code": 404, "message": "models/x is not found"}})


async def test_falls_back_when_model_is_overloaded():
    session = FakeSession({"a": BUSY, "b": OK})
    bot = DieterBot("key", ["a", "b"], session, discover_models=False)

    assert await bot.respond("Was gibt's?") == ("Na gut.", "mittag")
    assert session.calls == ["a", "b"]

    # The overloaded model is skipped while it cools down.
    session.calls.clear()
    await bot.respond("Und jetzt?")
    assert session.calls == ["b"]


async def test_falls_back_on_timeout_and_retired_model():
    session = FakeSession({"a": (200, asyncio.TimeoutError()), "b": GONE, "c": OK})
    bot = DieterBot("key", ["a", "b", "c"], session, discover_models=False)

    assert await bot.respond("Hallo") == ("Na gut.", "mittag")
    assert session.calls == ["a", "b", "c"]


async def test_auth_error_stops_without_trying_other_models():
    session = FakeSession({"a": (403, {"error": {"message": "API key invalid"}}), "b": OK})
    bot = DieterBot("key", ["a", "b"], session, discover_models=False)

    text, subcommand = await bot.respond("Hallo")
    assert subcommand is None
    assert "streikt" in text
    assert session.calls == ["a"]


async def test_retries_cooling_models_when_all_are_cooling():
    session = FakeSession({"a": BUSY})
    bot = DieterBot("key", ["a"], session, discover_models=False)
    await bot.respond("1")
    session.responses["a"] = OK
    assert await bot.respond("2") == ("Na gut.", "mittag")


async def test_uses_discovered_models_after_configured_ones():
    listing = [
        {"name": "models/gemini-9.1-flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9.1-flash-tts", "supportedGenerationMethods": ["generateContent"]},
    ]
    session = FakeSession({"a": BUSY, "gemini-9.1-flash": OK}, listing)
    bot = DieterBot("key", ["a"], session)

    assert await bot.respond("Hallo") == ("Na gut.", "mittag")
    assert session.calls == ["a", "gemini-9.1-flash"]


async def test_parses_thinking_parts_and_code_fences():
    fenced = '```json\n{"dieter_sagt": "Jaja.", "aktion": "nichts"}\n```'
    session = FakeSession({"a": (200, _reply(fenced, thought=True))})
    bot = DieterBot("key", ["a"], session, discover_models=False)
    assert await bot.respond("Hallo") == ("Jaja.", None)


def test_select_discovered_models_orders_newest_flash_first():
    def m(name, methods=("generateContent",)):
        return {"name": f"models/{name}", "supportedGenerationMethods": list(methods)}

    listing = [
        m("gemini-2.5-flash"),
        m("gemini-3.5-flash-lite"),
        m("gemini-3.5-flash"),
        m("gemini-3.8-flash"),
        m("gemini-3.8-flash-tts"),
        m("gemini-3-flash-preview"),
        m("gemini-3.1-flash-image"),
        m("gemini-2.5-pro"),
        m("gemma-4-31b-it"),
        m("gemini-flash-latest"),
        m("text-embedding", ("embedContent",)),
    ]
    assert select_discovered_models(listing) == [
        "gemini-3.8-flash",
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-flash-latest",
    ]


@pytest.mark.parametrize(
    "bot_cfg, expected",
    [
        ({}, dieter.DEFAULT_MODELS),
        ({"gemini_model": "gemini-3.6-flash"}, ["gemini-3.6-flash", *dieter.DEFAULT_MODELS]),
        ({"gemini_models": ["x", "y"]}, ["x", "y"]),
        ({"gemini_models": "x"}, ["x"]),
    ],
)
def test_config_gemini_models(tmp_path, bot_cfg, expected):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "matrix": {"homeserver": "h", "username": "u", "room_id": "r", "password": "p"},
        "bot": bot_cfg,
        "mensas": [{"name": "M", "url": "u"}],
    }))
    assert load_config(str(path)).bot.gemini_models == expected
