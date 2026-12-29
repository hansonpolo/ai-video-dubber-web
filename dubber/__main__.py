from __future__ import annotations

import argparse

from dubber.config import load_settings


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m dubber", description="默认启动配音工作台")
    commands = parser.add_subparsers(dest="command")
    doctor = commands.add_parser("doctor", help="启动前检查本机环境", allow_abbrev=False)
    doctor.add_argument("--online", action="store_true", help="额外请求 Edge TTS 音色列表")
    args = parser.parse_args()
    if args.command == "doctor":
        from dubber.doctor import run_doctor

        return run_doctor(online=args.online)

    # Importing the API creates an app and its data directories.
    import uvicorn

    from dubber.api import create_app

    settings = load_settings()
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.server.host,
        port=settings.server.port,
        log_level="info",
        access_log=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
