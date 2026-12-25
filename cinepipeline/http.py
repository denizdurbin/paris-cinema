import asyncio
import re
from contextlib import asynccontextmanager

import httpx

USER_AGENT = "paris-cinema-app/1.0 (personal project)"
TIMEOUT = 20.0
MAX_CONCURRENCY = 4
MIN_DELAY = 0.3

GATE = asyncio.Semaphore(MAX_CONCURRENCY)


@asynccontextmanager
async def client():
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "fr-FR,fr;q=0.9"},
        timeout=TIMEOUT,
        follow_redirects=True,
    ) as c:
        yield c


def is_stale(headers: httpx.Headers) -> bool:
    """Whether a shared cache served this past the max-age its origin set."""
    age = headers.get("Age", "")
    max_age = re.search(r"\bmax-age=(\d+)", headers.get("Cache-Control", ""))
    return age.isdecimal() and max_age is not None and int(age) > int(max_age.group(1))


async def get_page(c: httpx.AsyncClient, url: str) -> tuple[str, bool]:
    """The page body, and whether it is a stale cached copy."""
    async with GATE:
        resp = await c.get(url)
        await asyncio.sleep(MIN_DELAY)
    resp.raise_for_status()
    return resp.text, is_stale(resp.headers)


async def get_json(c: httpx.AsyncClient, url: str):
    async with GATE:
        resp = await c.get(url)
        await asyncio.sleep(MIN_DELAY)
    resp.raise_for_status()
    return resp.json()
