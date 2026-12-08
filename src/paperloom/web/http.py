"""Lightweight HTTP content-negotiation helpers for progressive web routes."""
from fastapi import Request


def wants_json(request: Request) -> bool:
    """Return True when the caller explicitly requests a JSON response."""
    accept = request.headers.get("accept", "").casefold()
    return "application/json" in accept or request.headers.get("x-requested-with", "").casefold() == "fetch"
