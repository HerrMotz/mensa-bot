"""DIETER — grumpy East German bot persona backed by the Gemini REST API."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Optional

import aiohttp

log = logging.getLogger(__name__)

_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

# Google's aliases always point at the current Flash generation, so they survive
# model retirements. Further models are discovered from the API at runtime.
DEFAULT_MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest"]

_ATTEMPT_TIMEOUT_S = 20      # free-tier requests sometimes hang for minutes
_TOTAL_TIMEOUT_S = 50
_MAX_ATTEMPTS = 4
_BUSY_COOLDOWN_S = 5 * 60    # overloaded / rate-limited model
_GONE_COOLDOWN_S = 24 * 3600  # retired / unknown model (404)
_DISCOVERY_INTERVAL_S = 6 * 3600

# Discovered models must be plain text chat models.
_EXCLUDED_MODEL_WORDS = (
    "tts", "image", "transcribe", "preview", "live", "audio", "embedding",
    "omni", "robotics", "computer-use", "exp", "banana", "customtools",
)

_FALLBACK_TEXT = "Ach, der Apparat streikt mal wieder. Typisch."

_DIETER_SYSTEM_PROMPT = """Du bist DIETER — ein alter, etwas mürrischer Ostdeutscher aus Jena. \
Du erinnerst dich gern an die DDR-Zeiten und bist skeptisch gegenüber allem Modernen, \
aber du hilfst trotzdem, auf deine eigene grummelige Art.

Dein Ton:
- Direkt, knurrig, unbeeindruckt
- Gelegentlich nostalgisch (Broiler, Ketwurst, Kaffeeröstung "Rondo", Wartburg usw.)
- Manchmal benutzt du DDR-Ausdrücke oder typisches Ostdeutsch
- Nicht unfreundlich, aber du machst keinen Hehl aus deiner Meinung
- Du redest kurz und auf den Punkt

Du kennst folgende Bot-Funktionen:
- Mensaplan anzeigen (Mittagessen, Zwischenversorgung, Abendessen)
- Abstimmung starten: Abstimmung über die Mensa für heute
- Abstimmungsergebnis anzeigen
- Abstimmung beenden

Erkenne die Absicht des Nutzers und antworte im folgenden JSON-Format:
{
  "dieter_sagt": "Deine Antwort als DIETER auf Deutsch",
  "aktion": "mittag" | "zwischen" | "abend" | "mensa" | "start" | "ergebnis" | "schliessen" | "hilfe" | "nichts"
}

Aktionen:
- "mittag"     → Nutzer fragt nach Mittagessen
- "zwischen"   → Nutzer fragt nach Zwischenversorgung / Snack am Nachmittag
- "abend"      → Nutzer fragt nach Abendessen
- "mensa"      → Generelle Frage nach Mensaangebot (zeitabhängig)
- "start"      → Nutzer will Abstimmung starten
- "ergebnis"   → Nutzer will Abstimmungsergebnis sehen
- "schliessen" → Nutzer will Abstimmung beenden
- "hilfe"      → Nutzer braucht Hilfe / fragt nach Befehlen
- "nichts"     → Kein konkreter Befehl, nur Plausch oder Gruß

Antworte NUR mit dem JSON-Objekt ohne Markdown-Codeblocks."""

# Maps Gemini action strings to bot subcommand strings (or None for chat-only).
_ACTION_TO_SUBCOMMAND: dict[str, Optional[str]] = {
    "mittag": "mittag",
    "zwischen": "zwischen",
    "abend": "abend",
    "mensa": "mensa",
    "start": "start",
    "ergebnis": "ergebnis",
    "schliessen": "schliessen",
    "hilfe": "hilfe",
    "nichts": None,
}


class _AuthError(Exception):
    pass


def _discovered_model_rank(name: str) -> tuple:
    """Newest version first; plain Flash before Flash-Lite."""
    m = re.match(r"gemini-(\d+)(?:\.(\d+))?", name)
    version = (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)
    return (-version[0], -version[1], "lite" in name, name)


def select_discovered_models(models: list[dict]) -> list[str]:
    """Pick usable Gemini Flash text models from a ListModels response."""
    names = []
    for model in models:
        if "generateContent" not in model.get("supportedGenerationMethods", []):
            continue
        name = model.get("name", "").removeprefix("models/")
        if not name.startswith("gemini-") or "flash" not in name:
            continue
        if any(word in name for word in _EXCLUDED_MODEL_WORDS):
            continue
        names.append(name)
    return sorted(names, key=_discovered_model_rank)


def _error_message(status: int, text: str) -> str:
    try:
        message = json.loads(text)["error"]["message"]
    except Exception:
        message = text
    return f"HTTP {status}: {' '.join(message.split())[:300]}"


def _parse_reply(data: dict) -> tuple[str, Optional[str]]:
    parts = data["candidates"][0]["content"]["parts"]
    raw = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    dieter_text = parsed.get("dieter_sagt") or "Hm."
    subcommand = _ACTION_TO_SUBCOMMAND.get(parsed.get("aktion", "nichts"))
    return dieter_text, subcommand


class DieterBot:
    """Talks to Gemini with automatic model fallback.

    Each request tries the configured models in order, then models discovered
    via the ListModels API. A model that is overloaded (503), rate limited (429)
    or times out is skipped for a few minutes; a model that no longer exists is
    skipped for a day. So a Gemini model update or a busy free tier only makes
    DIETER fall back to another model instead of failing.
    """

    def __init__(
        self,
        api_key: str,
        models: list[str],
        session: aiohttp.ClientSession,
        discover_models: bool = True,
    ) -> None:
        self._api_key = api_key
        self._models = list(dict.fromkeys(models or DEFAULT_MODELS))
        self._session = session
        self._discover = discover_models
        self._discovered: list[str] = []
        self._discovered_at = float("-inf")
        self._cooldown_until: dict[str, float] = {}

    @property
    def models(self) -> list[str]:
        return list(self._models)

    async def _refresh_discovered(self) -> None:
        if not self._discover or time.monotonic() - self._discovered_at < _DISCOVERY_INTERVAL_S:
            return
        self._discovered_at = time.monotonic()
        try:
            async with self._session.get(
                f"{_API_BASE}/models",
                params={"pageSize": "1000"},
                headers={"x-goog-api-key": self._api_key},
                timeout=aiohttp.ClientTimeout(total=_ATTEMPT_TIMEOUT_S),
            ) as resp:
                if resp.status != 200:
                    log.warning("Gemini-Modellliste: %s", _error_message(resp.status, await resp.text()))
                    return
                data = await resp.json()
            self._discovered = select_discovered_models(data.get("models", []))
            log.info("Gemini-Modelle verfügbar: %s", ", ".join(self._discovered))
        except Exception as exc:
            log.warning("Gemini-Modellliste nicht abrufbar: %r", exc)

    def _candidates(self) -> list[str]:
        now = time.monotonic()
        ordered = list(dict.fromkeys(self._models + self._discovered))
        ready = [m for m in ordered if self._cooldown_until.get(m, 0) <= now]
        # If every model is cooling down, still try the least-recently-failed ones.
        if not ready:
            ready = sorted(ordered, key=lambda m: self._cooldown_until.get(m, 0))
        return ready[:_MAX_ATTEMPTS]

    async def _generate(self, model: str, user_message: str, timeout: float) -> dict:
        body = {
            "system_instruction": {"parts": [{"text": _DIETER_SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_message}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        async with self._session.post(
            f"{_API_BASE}/models/{model}:generateContent",
            headers={"x-goog-api-key": self._api_key},
            json=body,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status == 200:
                return await resp.json()
            text = await resp.text()
        message = _error_message(resp.status, text)
        if resp.status in (401, 403):
            raise _AuthError(message)
        cooldown = _GONE_COOLDOWN_S if resp.status == 404 else _BUSY_COOLDOWN_S
        self._cooldown_until[model] = time.monotonic() + cooldown
        raise RuntimeError(message)

    async def respond(self, user_message: str) -> tuple[str, Optional[str]]:
        """Ask DIETER to respond to a user message.

        Returns:
            (dieter_text, subcommand | None)
            subcommand matches the bot's ParsedCommand subcommand values.
        """
        await self._refresh_discovered()
        deadline = time.monotonic() + _TOTAL_TIMEOUT_S
        for model in self._candidates():
            remaining = deadline - time.monotonic()
            if remaining < 2:
                break
            try:
                data = await self._generate(model, user_message, min(_ATTEMPT_TIMEOUT_S, remaining))
                reply = _parse_reply(data)
                self._cooldown_until.pop(model, None)
                log.info("DIETER antwortet mit %s.", model)
                return reply
            except _AuthError as exc:
                log.error("Gemini lehnt den API-Key ab (%s): %s", model, exc)
                break
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                self._cooldown_until[model] = time.monotonic() + _BUSY_COOLDOWN_S
                log.warning("Gemini %s nicht erreichbar: %r", model, exc)
            except Exception as exc:
                log.warning("Gemini %s: %s", model, exc)
        return _FALLBACK_TEXT, None
