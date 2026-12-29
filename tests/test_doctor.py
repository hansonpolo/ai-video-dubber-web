from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from dubber.__main__ import main
from dubber.adapters.registry import flite_available


def _fake_binary(tmp_path: Path, name: str, version: str) -> str:
    """Stand in for -version, -h filter=flite and the raw drawtext frame."""
    if os.name == "nt":
        path = tmp_path / f"{name}.cmd"
        script = (
            "@echo off\n"
            f'if "%~1"=="-version" (echo {name} version {version}) '
            'else if "%~1"=="-hide_banner" (echo %TEST_FLITE%) '
            'else (type "%~dp0frame")\n'
        )
    else:
        path = tmp_path / name
        script = (
            "#!/bin/sh\n"
            f'if [ "$1" = "-version" ]; then echo "{name} version {version}"\n'
            'elif [ "$1" = "-hide_banner" ]; then echo "$TEST_FLITE"\n'
            'else cat "$(dirname "$0")/frame"; fi\n'
        )
    path.write_text(script, encoding="ascii")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def doctor(tmp_path, monkeypatch, capsys):
    (tmp_path / "frame").write_bytes(b"ab" * 512 + b"ba" * 512)
    monkeypatch.setenv("FFMPEG_BINARY", _fake_binary(tmp_path, "ffmpeg", "7.1.1"))
    monkeypatch.setenv("FFPROBE_BINARY", _fake_binary(tmp_path, "ffprobe", "4.4.2-ubuntu"))
    monkeypatch.setenv("TEST_FLITE", "flite AVOptions")
    monkeypatch.setenv("DUBBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DUBBER_MIN_FREE_DISK_MB", "0")
    monkeypatch.setenv("DUBBER_PORT", "0")
    for kind in ("SEPARATION", "ASR", "TTS", "TTS_FALLBACK"):
        monkeypatch.setenv(f"DUBBER_{kind}_PROVIDER", "mock")
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: pytest.fail("started the web server"))
    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(list_voices=AsyncMock(return_value=[{}])))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["dubber", "doctor", *args])
        flite_available.cache_clear()
        status = main()
        return status, capsys.readouterr().out

    yield run
    flite_available.cache_clear()


def test_doctor_runs_offline_without_starting_api(doctor, tmp_path):
    status, output = doctor()
    assert status == 0
    assert "[OK] ffmpeg：7.1.1" in output
    assert "[OK] ffprobe：4.4.2-ubuntu" in output
    for label in ("libflite", "CJK", "DUBBER_DATA_DIR", "端口", "配置", "TTS", "ASR", "分离"):
        assert f"[OK] {label}" in output
    assert "MiB" in output
    assert "Edge TTS" in output and "--online" in output
    sys.modules["edge_tts"].list_voices.assert_not_called()
    assert not list((tmp_path / "data").iterdir())


def test_missing_ffmpeg_still_checks_ffprobe_and_adapters(doctor, monkeypatch, tmp_path):
    monkeypatch.setenv("FFMPEG_BINARY", str(tmp_path / "absent"))
    status, output = doctor()
    assert status != 0
    assert "[FAIL] ffmpeg" in output and "PATH" in output
    assert "[OK] ffprobe" in output and "[OK] ASR" in output


def test_old_ffprobe_warns_against_tested_version(doctor, tmp_path):
    _fake_binary(tmp_path, "ffprobe", "3.2.1")
    status, output = doctor()
    assert status == 0
    assert "[WARN] ffprobe：3.2.1" in output and "4.4" in output


def test_missing_flite_and_identical_glyphs_are_warnings(doctor, monkeypatch, tmp_path):
    monkeypatch.setenv("TEST_FLITE", "Unknown filter")
    (tmp_path / "frame").write_bytes(b"ab" * 1024)
    status, output = doctor()
    assert status == 0
    assert "[WARN] libflite" in output and "[WARN] CJK" in output


def test_busy_configured_port(doctor, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = str(sock.getsockname()[1])
        monkeypatch.setenv("DUBBER_PORT", port)
        status, output = doctor()
    assert status != 0
    assert "[FAIL] 端口" in output and port in output and "DUBBER_PORT" in output


def test_offline_skips_hostname_lookup(doctor, monkeypatch):
    monkeypatch.setenv("DUBBER_HOST", "my-host.invalid")
    monkeypatch.setattr(socket, "socket", lambda *args: pytest.fail("would resolve hostname"))
    status, output = doctor()
    assert status == 0 and "[WARN] 端口" in output


def test_doctor_rejects_abbreviated_network_flag(doctor):
    with pytest.raises(SystemExit) as exc:
        doctor("--on")
    assert exc.value.code == 2
    sys.modules["edge_tts"].list_voices.assert_not_called()


def test_unwritable_data_path(doctor, monkeypatch, tmp_path):
    monkeypatch.setenv("DUBBER_DATA_DIR", str(tmp_path / "frame"))
    status, output = doctor()
    assert status != 0
    assert "[FAIL] DUBBER_DATA_DIR" in output


def test_low_free_space(doctor, monkeypatch):
    monkeypatch.setenv("DUBBER_MIN_FREE_DISK_MB", "999999999999")
    status, output = doctor()
    assert status != 0
    assert "[FAIL] DUBBER_DATA_DIR" in output and "MiB" in output


@pytest.mark.parametrize(("key", "label"), [("ASR", "ASR"), ("TTS", "TTS"), ("SEPARATION", "分离")])
def test_unknown_provider(doctor, monkeypatch, key, label):
    monkeypatch.setenv(f"DUBBER_{key}_PROVIDER", "invalid")
    status, output = doctor()
    assert status != 0
    assert f"[FAIL] {label}" in output


def test_unknown_fallback_names_correct_setting(doctor, monkeypatch):
    monkeypatch.setenv("DUBBER_TTS_PROVIDER", "flite")
    monkeypatch.setenv("DUBBER_TTS_FALLBACK_PROVIDER", "invalid")
    status, output = doctor()
    assert status != 0 and "[FAIL] 备用 TTS" in output and "tts_fallback_provider" in output


def test_invalid_separation_mode(doctor, monkeypatch):
    monkeypatch.setenv("DUBBER_SEPARATION_PROVIDER", "none")
    monkeypatch.setenv("DUBBER_ALLOW_DEGRADED_AUDIO", "false")
    status, output = doctor()
    assert status != 0 and "[FAIL] 分离" in output and "allow_degraded_audio" in output


def test_bad_config_fails_before_importing_api(doctor, monkeypatch, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("pipeline:\n  subtitle_font_size: do-not-print-this\n", encoding="utf-8")
    monkeypatch.setenv("DUBBER_CONFIG", str(config))
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "dubber", "doctor"],
        capture_output=True, encoding="utf-8", timeout=15, check=False,
    )
    assert result.returncode != 0
    assert "[FAIL] 配置" in result.stdout and "pipeline.subtitle_font_size" in result.stdout
    assert "do-not-print-this" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr


def test_online_queries_voice_list_only_on_request(doctor):
    status, output = doctor("--online")
    assert status == 0 and "[OK] Edge TTS" in output
    sys.modules["edge_tts"].list_voices.assert_awaited_once()


def test_online_failure_hides_service_details(doctor):
    sys.modules["edge_tts"].list_voices.side_effect = OSError("private URL")
    status, output = doctor("--online")
    assert status != 0 and "[FAIL] Edge TTS" in output
    assert "private URL" not in output


def test_no_args_preserves_server_start(monkeypatch, tmp_path):
    run = Mock()
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr(sys, "argv", ["dubber"])
    monkeypatch.setenv("DUBBER_PORT", "8888")
    monkeypatch.setenv("DUBBER_DATA_DIR", str(tmp_path))
    assert main() == 0
    assert run.call_args.kwargs["port"] == 8888
