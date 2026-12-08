"""Тонкая обёртка над Gemini: повторы при временных ошибках и JSON-режим."""
import json
import re
import time

from config import GEMINI_API_KEY, GEMINI_MODEL

_client = None


def _get_client():
    global _client
    if _client is None:
        from google import genai

        _client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": 120_000})
    return _client


def _call(contents, system: str | None, json_mode: bool, temperature: float) -> str:
    from google.genai import types

    cfg = {"temperature": temperature}
    if system:
        cfg["system_instruction"] = system
    if json_mode:
        cfg["response_mime_type"] = "application/json"
    last_error = None
    for attempt in range(3):
        try:
            response = _get_client().models.generate_content(
                model=GEMINI_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(**cfg),
            )
            if not response.text:
                raise RuntimeError("Модель вернула пустой ответ")
            return response.text.strip()
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            text = str(exc).lower()
            transient = any(
                m in text for m in ("503", "429", "unavailable", "resource_exhausted", "500", "502")
            )
            if not transient or attempt == 2:
                break
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Ошибка генерации: {last_error}")


def generate_text(contents: str, system: str | None = None, temperature: float = 0.8) -> str:
    return _call(contents, system, False, temperature)


def generate_media_text(prompt: str, data: bytes, mime_type: str, temperature: float = 0.1) -> str:
    """Запрос с аудио/видео-вложением (расшифровка голосовых и кружков)."""
    from google.genai import types

    part = types.Part.from_bytes(data=data, mime_type=mime_type)
    return _call([prompt, part], None, False, temperature)


def extract_json(raw: str):
    """Достаёт JSON из ответа модели (с учётом ```json ... ``` обёртки)."""
    raw = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, flags=re.DOTALL)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        return json.loads(raw)
    except ValueError:
        start = min([i for i in (raw.find("{"), raw.find("[")) if i != -1], default=-1)
        end = max(raw.rfind("}"), raw.rfind("]"))
        if start != -1 and end > start:
            return json.loads(raw[start : end + 1])
        raise


def generate_json(contents: str, system: str | None = None, temperature: float = 0.7):
    return extract_json(_call(contents, system, True, temperature))
