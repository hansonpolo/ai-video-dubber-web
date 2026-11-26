"""Voice cloning must be opt-in, and capability flags must be honest.

See issue #7: the shipped default must not promise cloning, because most TTS
adapters cannot clone and F5-TTS has not been validated on real audio yet.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from dubber.config import PipelineSettings


def _repo_file(relative: str) -> str:
    return (Path(__file__).resolve().parents[1] / relative).read_text(encoding="utf-8")


def test_code_and_yaml_defaults_disable_cloning():
    assert PipelineSettings().clone_voice is False
    for name in ("config.yaml", "config.example.yaml"):
        document = yaml.safe_load(_repo_file(name))
        assert document["pipeline"]["clone_voice"] is False, name


def test_web_form_does_not_preselect_cloning():
    markup = _repo_file("dubber/web/index.html")
    clone_input = re.search(r'<input[^>]*id="clone_voice"[^>]*>', markup)
    assert clone_input is not None, "clone_voice input not found in the web form"
    assert "checked" not in clone_input.group(0)


def test_health_exposes_capability_flags_for_every_tts_adapter(client):
    providers = client.get("/api/health").json()["adapters"]["tts"]["providers"]
    assert providers["edge"]["supports_cloning"] is False
    assert providers["flite"]["supports_cloning"] is False
    assert providers["openai_compatible"]["supports_cloning"] is False
    assert providers["f5_tts"]["supports_cloning"] is True


def test_ui_marks_unvalidated_clone_adapters_and_warns_for_any_provider():
    script = _repo_file("dubber/web/app.js")
    assert 'flags.push("未验收")' in script
    # The warning must not be hardcoded to flite: any non-cloning adapter needs it.
    assert "!ttsInfo.supports_cloning" in script
    legacy = 'if ($(\'[data-option="clone_voice"]\').checked && ttsProvider === "flite")'
    assert legacy not in script
