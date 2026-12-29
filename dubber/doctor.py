"""Preflight checks. Never start a job or download model weights."""

from __future__ import annotations

import asyncio
import re
import shutil
import socket
import subprocess
import tempfile
from functools import partial
from ipaddress import ip_address
from pathlib import Path

import yaml
from pydantic import ValidationError

from dubber.adapters.registry import AdapterRegistry
from dubber.config import Settings, load_settings
from dubber.errors import AdapterError, DubberError
from dubber.media import ffmpeg_binary, ffprobe_binary, run_command


def _version(binary: str, name: str) -> tuple[str, str]:
    try:
        result = run_command([binary, "-version"], timeout=8)
    except (DubberError, OSError, ValueError):
        return "FAIL", f"无法运行，请检查 PATH 或 {name.upper()}_BINARY"
    match = re.search(rf"^{name} version (\S+)", result.stdout, re.MULTILINE)
    if not match:
        return "FAIL", "无法识别版本，请确认安装了正确的可执行文件"
    version = match[1]
    number = re.match(r"n?(\d+)\.(\d+)", version)
    if not number:
        return "WARN", f"{version}，请手动确认构建版本"
    # EXECUTION_REPORT.md validates 4.4.2, but does not establish a hard minimum.
    if (int(number[1]), int(number[2])) < (4, 4):
        return "WARN", f"{version}，低于项目验证过的 4.4 系列，建议升级"
    return "OK", version


def _cjk(font: str) -> bool:
    # A successful drawtext call can still draw two identical missing-glyph boxes.
    # Compare two 32x32 tiles in one grayscale frame instead of trusting the exit code.
    if "'" in font or "\n" in font:
        return False
    try:
        path = Path(font).expanduser()
        if path.suffix.lower() in {".ttf", ".ttc", ".otf"} or "/" in font or "\\" in font:
            if not path.is_file():
                return False
            value = path.as_posix().replace(":", r"\:")
            source = f"fontfile='{value}'"
        else:
            value = font.replace(":", r"\:")
            source = f"font='{value}'"
        draw = f"drawtext={source}:fontsize=24:fontcolor=white"
        result = subprocess.run(
            [
                ffmpeg_binary(), "-nostdin", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=s=32x64,format=gray",
                "-vf", f"{draw}:text=中,{draw}:text=文:y=32",
                "-frames:v", "1", "-f", "rawvideo", "-",
            ],
            capture_output=True, timeout=8, check=True,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False
    top, bottom = result.stdout[:1024], result.stdout[1024:]
    return len(bottom) == 1024 and top != bottom and len(set(top)) > 1 and len(set(bottom)) > 1


def _disk(settings: Settings) -> tuple[str, str]:
    try:
        directory = settings.data_dir
        directory.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(directory).free / (1024 * 1024)
        with tempfile.TemporaryFile(dir=directory) as probe:
            probe.write(b"ok")
    except (OSError, RuntimeError, ValueError):
        return "FAIL", "无法写入，请检查目录权限或更换 DUBBER_DATA_DIR"
    minimum = settings.server.min_free_disk_mb
    if free < minimum:
        return "FAIL", f"剩余 {free:.0f} MiB，请清理磁盘，至少需要 {minimum} MiB"
    return "OK", f"{directory} 可写，剩余 {free:.0f} MiB"


def _port(host: str, port: int) -> tuple[str, str]:
    # Only bind literal addresses. A hostname could trigger a DNS query.
    try:
        address = ip_address("127.0.0.1" if host.lower() == "localhost" else host)
    except ValueError:
        return "WARN", f"跳过主机名解析，请将 DUBBER_HOST 设为本机 IP 后复查端口 {port}"
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    try:
        with socket.socket(family) as sock:
            sock.bind((str(address), port))
    except (OSError, OverflowError, ValueError):
        return "FAIL", f"{host}:{port} 已占用或无法绑定，请检查 DUBBER_HOST 或更换 DUBBER_PORT"
    return "OK", f"{host}:{port} 可绑定"


async def _edge_voices() -> bool:
    import edge_tts

    return bool(await asyncio.wait_for(edge_tts.list_voices(), timeout=8))


def _edge(online: bool) -> tuple[str, str]:
    if not online:
        return "OK", "已跳过联网检查，使用 --online 测试连通性"
    try:
        if asyncio.run(_edge_voices()):
            return "OK", "可获取音色列表"
    except ImportError:
        return "FAIL", "请先安装可选依赖 pip install -e '.[edge]'"
    except Exception:
        # Service exceptions can contain URLs with credentials.
        pass
    return "FAIL", "无法获取音色列表，请检查网络或稍后重试"


def run_doctor(*, online: bool = False) -> int:
    failed = False

    def report(label: str, level: str, detail: str) -> None:
        nonlocal failed
        failed |= level == "FAIL"
        print(f"[{level}] {label}：{detail}")

    try:
        settings = load_settings()
    except ValidationError as exc:
        field = ".".join(map(str, exc.errors(include_input=False)[0]["loc"]))
        report("配置", "FAIL", f"请检查 {field} 的类型和取值")
        return 1
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, yaml.YAMLError):
        # YAML and validation errors may include raw configuration values.
        report("配置", "FAIL", "无法加载，请检查 DUBBER_CONFIG、YAML 格式和环境变量")
        return 1
    report("配置", "OK", "已加载")
    report("ffmpeg", *_version(ffmpeg_binary(), "ffmpeg"))
    report("ffprobe", *_version(ffprobe_binary(), "ffprobe"))
    registry = AdapterRegistry(settings)
    health = registry.health()
    if health["tts"]["providers"]["flite"]["available"]:
        report("libflite", "OK", "可用")
    else:
        report("libflite", "WARN", "本地 Flite 不可用，请安装含 libflite 的 FFmpeg 或切换 TTS")
    pipeline = settings.pipeline
    if _cjk(pipeline.subtitle_font):
        report("CJK", "OK", "drawtext 可区分“中”和“文”")
    else:
        report("CJK", "WARN", "drawtext 未验证中文显示，请安装 Noto CJK 或设置 subtitle_font 字体路径")
    report("Edge TTS", *_edge(online))
    report("DUBBER_DATA_DIR", *_disk(settings))
    report("端口", *_port(settings.server.host, settings.server.port))
    separation = partial(registry.separation, allow_degraded=pipeline.allow_degraded_audio)
    providers = [
        ("TTS", "tts", "tts_provider", registry.tts),
        ("ASR", "asr", "asr_provider", registry.asr),
        ("分离", "separation", "separation_provider", separation),
    ]
    fallback = pipeline.tts_fallback_provider
    if fallback and fallback != pipeline.tts_provider and pipeline.tts_provider != "mock":
        providers.append(("备用 TTS", "tts", "tts_fallback_provider", registry.tts))
    for label, kind, field, resolve in providers:
        name = getattr(pipeline, field)
        try:
            resolve(name)
        except (AdapterError, OSError, ValueError):
            report(label, "FAIL", f"无法解析，请检查 {field} 和适配器配置")
            continue
        if kind == "separation" and name == "none" and not pipeline.allow_degraded_audio:
            report(label, "FAIL", "请配置分离适配器，或明确启用 allow_degraded_audio")
        elif health[kind]["providers"][name]["available"]:
            report(label, "OK", f"{name} 已解析")
        else:
            report(label, "WARN", f"{name} 已解析，请检查对应可选依赖和凭证")
    return int(failed)
