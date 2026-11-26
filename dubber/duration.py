from __future__ import annotations

import re


def estimate_speech_duration(text: str, language: str = "en") -> float:
    """A conservative text-only estimate; actual TTS duration always wins."""
    text = text.strip()
    if not text:
        return 0.0
    language = language.split("-")[0].lower()
    punctuation_pauses = len(re.findall(r"[,.!?;:，。！？；：、]", text)) * 0.10
    if language in {"zh", "ja", "ko"}:
        cjk_chars = len(re.findall(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", text))
        latin_words = len(re.findall(r"[A-Za-z0-9]+(?:['’][A-Za-z]+)?", text))
        return max(0.25, cjk_chars / 4.3 + latin_words / 2.7 + punctuation_pauses)
    words = re.findall(r"[\w’']+", text, flags=re.UNICODE)
    return max(0.25, len(words) / 2.75 + punctuation_pauses)


LANGUAGE_NAMES = {
    "en": "English",
    "zh": "Chinese (Simplified)",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "ar": "Arabic",
    "hi": "Hindi",
}


def language_name(code: str) -> str:
    base = code.split("-")[0].lower()
    if code.lower() in {"zh-tw", "zh-hk"}:
        return "Chinese (Traditional)"
    return LANGUAGE_NAMES.get(base, code)
