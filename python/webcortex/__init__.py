"""WebCortex — a Rust-cored Python framework where every route is also an agent tool.

    from webcortex import WebCortex

    app = WebCortex("bookstore", database="sqlite://./app.db")

    app.resource("books", fields={"id": int, "title": str, "year": int}, tools=True)

    @app.get("/books/{id}/blurb", tool=True)
    def blurb(id: int) -> str:
        return f"Book {id} is great."

Then `webcortex dev`. You now have a REST API, an OpenAPI document, and a live MCP
server exposing six tools — from nine lines.
"""

from ._bridge import HTTPError, Request, Response, free_threaded
from .app import WebCortex, Resource
from .media import Image
from . import guard
from .toolserver import ToolServer


def doctor(app: "WebCortex", *, online: bool = False, url: str | None = None,
           key: str | None = None) -> dict:
    """`webcortex doctor` as a function: see :meth:`WebCortex.doctor`."""
    return app.doctor(online=online, url=url, key=key)


__version__ = "2.11.0"

__all__ = [
    "WebCortex",
    "ToolServer",
    "guard",
    "Request",
    "Response",
    "HTTPError",
    "Resource",
    "Image",
    "free_threaded",
    "doctor",
    "__version__",
]
