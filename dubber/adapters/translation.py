from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

from dubber.adapters.base import TranslationAdapter
from dubber.config import OpenAICompatibleSettings
from dubber.duration import estimate_speech_duration, language_name
from dubber.errors import AdapterError
from dubber.media import redact_text
from dubber.models import TranslationItem, TranslationResult


def _extract_json(content: str) -> Any:
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                pass
        raise


class OpenAICompatibleTranslator(TranslationAdapter):
    provider = "openai_compatible"

    def __init__(self, settings: OpenAICompatibleSettings):
        self.settings = settings
        self.api_key = os.getenv(settings.api_key_env, "")

    def configured(self) -> bool:
        if self.api_key:
            return True
        return any(host in self.settings.base_url for host in ("localhost", "127.0.0.1", "0.0.0.0"))

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def translate_batch(
        self,
        items: list[TranslationItem],
        *,
        source_language: str,
        target_language: str,
    ) -> list[TranslationResult]:
        if not items:
            return []
        if not self.configured():
            raise AdapterError(
                f"Translation credentials are missing: set {self.settings.api_key_env} in the environment "
                "or .env, or select a local/mock translation adapter explicitly",
                stage="translate",
            )
        results: list[TranslationResult] = []
        batch_size = max(1, self.settings.batch_size)
        for start in range(0, len(items), batch_size):
            chunk = items[start : start + batch_size]
            results.extend(
                self._translate_chunk(chunk, source_language=source_language, target_language=target_language)
            )
        return results

    def _translate_chunk(
        self,
        items: list[TranslationItem],
        *,
        source_language: str,
        target_language: str,
    ) -> list[TranslationResult]:
        source_name = language_name(source_language)
        target_name = language_name(target_language)
        payload_items = []
        for item in items:
            max_raw = item.max_raw_duration or max(0.45, (item.end - item.start) * 1.25)
            payload_items.append(
                {
                    "id": item.id,
                    "source_text": item.source_text,
                    "speaker_id": item.speaker_id,
                    "slot_seconds": round(item.end - item.start, 3),
                    "max_tts_raw_seconds": round(max_raw, 3),
                    "previous_line": item.before_text,
                    "next_line": item.after_text,
                    "current_translation": item.current_translation,
                    "must_shorten": item.shorten,
                }
            )

        system_prompt = (
            f"You are an expert audiovisual translator and dialogue editor. Translate {source_name} into "
            f"{target_name}. Preserve meaning, speaker intent, emotion, names and terminology; use the "
            "previous/next lines for context. Write natural spoken dialogue, not a literal explanation. "
            "Respect max_tts_raw_seconds: prefer concise lines that can be spoken within the original slot. "
            "Do not add narration or omit meaningful content. Return ONLY valid JSON in the form "
            '{"translations":[{"id":"...","text":"..."}]}. Every input ID must appear exactly once.'
        )
        if self.settings.terminology:
            system_prompt += "\nRequired terminology and name handling (preserve consistency): " + json.dumps(
                self.settings.terminology, ensure_ascii=False
            )
        user_prompt = "Translate and, when requested, shorten these lines:\n" + json.dumps(
            payload_items, ensure_ascii=False
        )
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        url = self.settings.base_url.rstrip("/") + "/chat/completions"
        last_error = "unknown translation error"
        best_valid: dict[str, str] | None = None
        best_warnings: list[str] = []

        for attempt in range(self.settings.max_retries + 1):
            try:
                content = self._chat(url, messages)
                parsed = _extract_json(content)
                translations = self._validate_payload(parsed, items)
                overlong = self._find_overlong(translations, items, target_language)
                if overlong and attempt < self.settings.max_retries:
                    last_error = (
                        "These translations are estimated to be too long: "
                        + ", ".join(f"{item_id}={seconds:.2f}s" for item_id, seconds in overlong.items())
                        + ". Rewrite them more concisely without dropping meaning."
                    )
                    messages = [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                        {"role": "assistant", "content": content},
                        {"role": "user", "content": last_error},
                    ]
                    continue

                warnings: list[str] = []
                if overlong:
                    warnings.append(
                        "Text-length estimate remains above the requested budget; actual TTS duration "
                        "will determine whether another rewrite is required."
                    )
                return [
                    TranslationResult(
                        id=item.id,
                        text=translations[item.id],
                        provider=self.provider,
                        model=self.settings.translation_model,
                        is_mock=False,
                        retries=attempt,
                        warnings=warnings,
                    )
                    for item in items
                ]
            except (ValueError, json.JSONDecodeError, KeyError, TypeError) as exc:
                last_error = f"Structured translation validation failed: {exc}"
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 403, 404}:
                    raise AdapterError(
                        f"Translation service returned HTTP {exc.response.status_code}; check base URL, "
                        "model name, and credentials",
                        stage="translate",
                        details=redact_text(exc.response.text)[-3000:],
                    ) from exc
                last_error = f"Translation service HTTP {exc.response.status_code}: {exc.response.text[:500]}"
            except (httpx.HTTPError, OSError) as exc:
                last_error = f"Translation service request failed: {exc}"

            if attempt < self.settings.max_retries:
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                    {
                        "role": "user",
                        "content": (
                            "The previous response was invalid or unsuitable. "
                            + last_error
                            + " Return only the corrected JSON object with every required ID."
                        ),
                    },
                ]

        if best_valid is not None:
            return [
                TranslationResult(
                    id=item.id,
                    text=best_valid[item.id],
                    provider=self.provider,
                    model=self.settings.translation_model,
                    retries=self.settings.max_retries,
                    warnings=best_warnings + ["Translation retry limit reached; using last valid response."],
                )
                for item in items
            ]
        raise AdapterError(
            f"Translation failed after {self.settings.max_retries + 1} attempts: {last_error[:800]}",
            stage="translate",
        )

    def _chat(self, url: str, messages: list[dict[str, str]]) -> str:
        body: dict[str, Any] = {
            "model": self.settings.translation_model,
            "messages": messages,
            "temperature": self.settings.temperature,
            "response_format": {"type": "json_object"},
        }
        if self.settings.disable_thinking:
            body["thinking"] = {"type": "disabled"}
        with httpx.Client(timeout=self.settings.timeout_seconds) as client:
            response = client.post(url, headers=self._headers(), json=body)
            if response.status_code == 400:
                changed = False
                if "response_format" in body and "response_format" in response.text:
                    body.pop("response_format", None)
                    changed = True
                if "thinking" in body and (
                    "thinking" in response.text.lower() or "reasoning" in response.text.lower()
                ):
                    body.pop("thinking", None)
                    changed = True
                if changed:
                    response = client.post(url, headers=self._headers(), json=body)
            response.raise_for_status()
            data = response.json()
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("chat completion response has no choices[0].message.content") from exc

    @staticmethod
    def _validate_payload(payload: Any, items: list[TranslationItem]) -> dict[str, str]:
        raw: Any = payload
        if isinstance(payload, dict):
            raw = payload.get("translations", payload.get("segments", payload.get("results", payload)))
        if isinstance(raw, list):
            translated: dict[str, str] = {}
            for entry in raw:
                if not isinstance(entry, dict):
                    raise ValueError("each translation entry must be an object")
                item_id = entry.get("id")
                text = entry.get("text", entry.get("translation"))
                if not isinstance(item_id, str) or not item_id:
                    raise ValueError("translation entry is missing id")
                if item_id in translated:
                    raise ValueError(f"duplicate translation id: {item_id}")
                if not isinstance(text, str) or not text.strip():
                    raise ValueError(f"translation for {item_id} must be a non-empty string")
                translated[item_id] = text.strip()
        elif isinstance(raw, dict):
            translated = {}
            for item_id, text in raw.items():
                if not isinstance(text, str) or not text.strip():
                    raise ValueError(f"translation for {item_id} must be a non-empty string")
                translated[str(item_id)] = text.strip()
        else:
            raise ValueError("response must contain a translations list or an id-to-text object")

        expected = {item.id for item in items}
        missing = expected - set(translated)
        unknown = set(translated) - expected
        if missing:
            raise ValueError(f"missing IDs: {', '.join(sorted(missing))}")
        if unknown:
            raise ValueError(f"unknown IDs: {', '.join(sorted(unknown))}")
        return translated

    @staticmethod
    def _find_overlong(
        translations: dict[str, str], items: list[TranslationItem], target_language: str
    ) -> dict[str, float]:
        overlong: dict[str, float] = {}
        for item in items:
            text = translations[item.id]
            estimate = estimate_speech_duration(text, target_language)
            budget = item.max_raw_duration or max(0.45, (item.end - item.start) * 1.25)
            if estimate > budget * 1.18:
                overlong[item.id] = estimate
        return overlong
