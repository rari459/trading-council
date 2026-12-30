"""Trading Council v2 Discussion Board Web API & UI package.

Domain isolation: pure Python stdlib + ``src.*`` modules (zero ``neuros`` imports).
"""

from src.web.server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    CouncilWebServer,
    create_server,
    main,
)

__all__ = [
    "CouncilWebServer",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "create_server",
    "main",
]
