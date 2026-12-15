"""AniList GraphQL HTTP client with optional OAuth bearer token and retry."""

import asyncio

from aiohttp import ContentTypeError

from ... import get_session
from ._storage import AUTH_USERS


async def _anilist_headers(auth: bool, user: int | None) -> dict[str, str]:
    """JSON headers, plus the user's AniList bearer token when `auth` and they linked one."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if auth and user is not None:
        auth_doc = await AUTH_USERS.find_one({"id": int(user)})
        if auth_doc and auth_doc.get("token"):
            headers["Authorization"] = f"Bearer {auth_doc['token']}"
    return headers


def _retry_delay(retry_header: str) -> int:
    """Seconds to wait from a Retry-After header: 2 when it isn't a number, kept within 1-5."""
    return min(max(int(retry_header) if retry_header.isdigit() else 2, 1), 5)


async def query_anilist_graphql(
    query: str,
    vars_: dict,
    auth: bool = False,
    user: int | None = None,
) -> dict:
    """Execute an AniList GraphQL request with optional auth token and retry logic."""
    url = "https://graphql.anilist.co"
    headers = await _anilist_headers(auth, user)
    session = await get_session()
    payload = {"query": query, "variables": vars_}
    for attempt in range(2):
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status not in (429, 502, 503, 504) or attempt == 1:
                return await _anilist_json(resp)
            retry_header = resp.headers.get("Retry-After", "2")
        # Wait outside the request, so the pooled connection is free meanwhile.
        await asyncio.sleep(_retry_delay(retry_header))
    return {"errors": [{"message": "AniList API unavailable"}], "data": {}}


async def _anilist_json(resp) -> dict:
    """The JSON body of an AniList reply, or an `errors` dict when it isn't a JSON object."""
    try:
        data = await resp.json(content_type=None)
    except (ContentTypeError, ValueError):  # ValueError covers JSONDecodeError
        return {
            "errors": [{"message": f"AniList API error (HTTP {resp.status})"}],
            "data": {},
        }
    if isinstance(data, dict):
        return data
    return {
        "errors": [{"message": "Unexpected AniList API response"}],
        "data": {},
    }
