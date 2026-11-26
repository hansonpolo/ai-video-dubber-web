from __future__ import annotations

import uvicorn

from dubber.api import create_app
from dubber.config import load_settings


def main() -> None:
    settings = load_settings()
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.server.host,
        port=settings.server.port,
        log_level="info",
        access_log=True,
    )


if __name__ == "__main__":
    main()
