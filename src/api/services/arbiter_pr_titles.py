"""Read and briefly cache titles obtained from public GitHub repositories."""

import asyncio
import logging
import os
from collections import OrderedDict
from time import monotonic

import httpx

logger = logging.getLogger(__name__)
_CACHE_TTL = 3600
_MISS_TTL = 60
_CACHE_LIMIT = 25_000
_anonymous_retry_at = 0.0
_TitleKey = tuple[str, str, int]
_titles: OrderedDict[_TitleKey, tuple[float, str | None]] = OrderedDict()


async def _graphql(
    client: httpx.AsyncClient,
    org: str,
    repo: str,
    numbers: list[int],
    token: str,
) -> dict[int, str]:
    fields = " ".join(
        f"pr{number}: pullRequest(number: {number}) {{ title }}" for number in numbers
    )
    response = await client.post(
        "https://api.github.com/graphql",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "query": "query ($org: String!, $repo: String!) { repository(owner: $org, name: $repo) "
            "{ isPrivate " + fields + " } }",
            "variables": {"org": org, "repo": repo},
        },
    )
    response.raise_for_status()
    payload = response.json()
    repository = (payload.get("data") or {}).get("repository") or {}
    if payload.get("errors") and not repository:
        raise ValueError("GitHub GraphQL title query failed")
    if repository.get("isPrivate") is not False:
        return {}
    return {
        number: title
        for number in numbers
        if isinstance(title := (repository.get(f"pr{number}") or {}).get("title"), str)
    }


async def _public_title(
    client: httpx.AsyncClient,
    org: str,
    repo: str,
    number: int,
) -> tuple[int, str | None]:
    global _anonymous_retry_at
    try:
        response = await client.get(f"https://api.github.com/repos/{org}/{repo}/pulls/{number}")
        if response.status_code in {403, 429}:
            _anonymous_retry_at = monotonic() + 300
        response.raise_for_status()
        title = response.json().get("title")
        return number, title if isinstance(title, str) else None
    except (httpx.HTTPError, ValueError):
        return number, None


async def get_public_pr_titles(org: str, repo: str, numbers: list[int]) -> dict[int, str]:
    """Return cached public titles and fetch misses in parallel on AWS."""
    titles = {}
    now = monotonic()
    for number in numbers:
        if (entry := _titles.get((org, repo, number))) and entry[0] > now:
            titles[number] = entry[1]
    missing = list(dict.fromkeys(number for number in numbers if number not in titles))
    if not missing:
        return {number: title for number, title in titles.items() if title is not None}

    token = os.getenv("GITHUB_PUBLIC_METADATA_TOKEN", "").strip()
    async with httpx.AsyncClient(
        timeout=3.5, headers={"Accept": "application/vnd.github+json"}
    ) as client:
        if token:
            try:
                fetched = await _graphql(client, org, repo, missing, token)
            except (httpx.HTTPError, ValueError):
                logger.warning("GitHub public PR title batch failed; using anonymous lookup")
            else:
                return _remember(
                    org, repo, titles, {number: fetched.get(number) for number in missing}
                )
        if monotonic() < _anonymous_retry_at:
            return {number: title for number, title in titles.items() if title is not None}
        results = await asyncio.gather(
            *(_public_title(client, org, repo, number) for number in missing)
        )
    return _remember(org, repo, titles, dict(results))


def _remember(
    org: str,
    repo: str,
    cached: dict[int, str | None],
    fetched: dict[int, str | None],
) -> dict[int, str]:
    now = monotonic()
    for number, title in fetched.items():
        key = org, repo, number
        _titles[key] = now + (_CACHE_TTL if title is not None else _MISS_TTL), title
        _titles.move_to_end(key)
        if len(_titles) > _CACHE_LIMIT:
            _titles.popitem(last=False)
    return {number: title for number, title in {**cached, **fetched}.items() if title is not None}
