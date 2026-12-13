"""Interpret arXiv API responses consistently across discovery, graph and diagnostics."""
from __future__ import annotations

import time
import xml.etree.ElementTree as ET

import httpx

ATOM = "{http://www.w3.org/2005/Atom}"


def cache_info(headers: httpx.Headers) -> dict:
    # A zero Age alone does not establish a miss.
    hops = [hop.strip().upper() for hop in headers.get("X-Cache", "").split(",")]
    cache = "unknown"
    if "HIT" in hops:
        cache = "hit"
    elif all(hop == "MISS" for hop in hops):
        cache = "miss"
    age = headers.get("Age", "").strip()
    seconds = int(age) if age.isascii() and age.isdecimal() and len(age) <= 10 else None
    return {"cache": cache, "age_seconds": seconds}


def valid_feed(feed: ET.Element) -> bool:
    return feed.tag == ATOM + "feed" and all(
        "/api/errors" not in entry.findtext(ATOM + "id", "")
        and (entry.findtext(ATOM + "title", "").strip() != "Error" or "/abs/" in entry.findtext(ATOM + "id", ""))
        for entry in feed.findall(ATOM + "entry")
    )


def feed_status(response: httpx.Response) -> str:
    if response.status_code != 200:
        return "invalid"
    try:
        feed = ET.fromstring(response.content)
    except (ET.ParseError, ValueError, LookupError):
        return "invalid"
    if not valid_feed(feed):
        return "invalid"
    cache = cache_info(response.headers)
    return "cached" if cache["cache"] == "hit" or cache["age_seconds"] else "ok"


def record_arxiv_success(response: httpx.Response, timing: dict | None) -> None:
    if timing is not None and feed_status(response) == "ok":
        timing["last_success"] = time.time()
