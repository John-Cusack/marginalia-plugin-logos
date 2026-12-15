"""Marks the tools that answer by reading Logos instead of the local library.

Research Engine is a library on your own machine: a question is answered from
what is stored there, and Logos is asked only what titles you own and for the
text of a book being ingested. The tools marked here do the other thing, so
core hides them unless ``RE_LIVE_LOOKUPS=true``.

Core reads the mark off the handler, as it reads the metadata `tool` leaves
there. A core too old to know it lists the tools as it always did.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def live_lookup(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Mark *handler* as answering from Logos. Sits under ``@tool``, which keeps it."""
    handler._tool_live_lookup = True  # type: ignore[attr-defined]
    return handler
