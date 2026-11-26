"""Fetch and cache current Instagram Reels trending audio from a 3rd-party API.

Supports three configurable providers (checked in order):
1. Apify actor (`APIFY_API_TOKEN` + `APIFY_INSTAGRAM_TRENDS_ACTOR_ID`)
2. RapidAPI endpoint (`RAPIDAPI_KEY` + `RAPIDAPI_INSTAGRAM_TRENDS_URL`)
3. Generic JSON endpoint (`INSTAGRAM_TRENDS_API_URL`, optional `INSTAGRAM_TRENDS_API_KEY`)

Results are cached in Redis (`instagram:trending_audio`) so storyboard
generation does not hit the external API on every request. If no provider is
configured or the upstream call fails, returns `[]` so generation continues
gracefully using LLM suggestions.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx
from dotenv import load_dotenv

from src.config.log_safety import safe_error
from src.services.redis_service import redis_client

load_dotenv()

logger = logging.getLogger("grovii.instagram_trends")

CACHE_KEY = "instagram:trending_audio"
DEFAULT_CACHE_TTL_SECONDS = 6 * 3600  # 6 hours
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_APIFY_ACTOR = "apify~instagram-reel-scraper"


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return default
    return max(0, int(raw))


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return default
    return max(1.0, float(raw))


def _extract_items(payload: Any) -> list[dict[str, Any]]:
    """Unwrap common list/dict shapes returned by Apify, RapidAPI, or custom APIs."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("items", "tracks", "results", "audio", "audios", "data"):
        val = payload.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
        if isinstance(val, dict):
            nested = _extract_items(val)
            if nested:
                return nested
    return []


def _normalize_item(item: dict[str, Any], source: str) -> dict[str, Any] | None:
    """Normalize a raw 3rd-party audio/reel record into a standard track dict."""
    music_info = item.get("musicInfo") if isinstance(item.get("musicInfo"), dict) else {}
    audio_info = item.get("audio") if isinstance(item.get("audio"), dict) else {}

    title = (
        item.get("title")
        or item.get("song_name")
        or item.get("audioTitle")
        or item.get("audio_title")
        or item.get("musicName")
        or music_info.get("song_name")
        or music_info.get("title")
        or audio_info.get("title")
        or audio_info.get("song_name")
        or ""
    )
    title = str(title).strip()
    if not title:
        return None

    artist = (
        item.get("artist")
        or item.get("artist_name")
        or item.get("audioAuthor")
        or item.get("musicAuthor")
        or music_info.get("artist_name")
        or music_info.get("artist")
        or audio_info.get("artist")
        or "Original Audio"
    )
    artist = str(artist).strip() or "Original Audio"

    uses_raw = (
        item.get("usesCount")
        or item.get("uses_count")
        or item.get("reels_count")
        or item.get("videoCount")
        or music_info.get("uses_count")
        or audio_info.get("uses_count")
    )
    uses_count: int | None = None
    if uses_raw is not None:
        try:
            uses_count = int(uses_raw)
        except (TypeError, ValueError):
            uses_count = None

    audio_url = (
        item.get("audioUrl")
        or item.get("audio_url")
        or item.get("url")
        or music_info.get("audio_url")
        or audio_info.get("url")
    )

    return {
        "title": title,
        "artist": artist,
        "uses_count": uses_count,
        "audio_url": str(audio_url).strip() if audio_url else None,
        "source": source,
    }


def _dedupe_tracks(tracks: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for t in tracks:
        key = (t["title"].lower(), t["artist"].lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def _fetch_from_apify(timeout: float, limit: int) -> list[dict[str, Any]]:
    token = (os.getenv("APIFY_API_TOKEN") or "").strip()
    if not token:
        return []
    actor_id = (os.getenv("APIFY_INSTAGRAM_TRENDS_ACTOR_ID") or DEFAULT_APIFY_ACTOR).strip()
    url = f"https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"
    params = {"token": token, "limit": limit}
    resp = httpx.post(url, params=params, json={"resultsLimit": limit}, timeout=timeout)
    resp.raise_for_status()
    items = _extract_items(resp.json())
    tracks = [t for item in items if (t := _normalize_item(item, "apify")) is not None]
    return _dedupe_tracks(tracks, limit)


def _fetch_from_rapidapi(timeout: float, limit: int) -> list[dict[str, Any]]:
    key = (os.getenv("RAPIDAPI_KEY") or "").strip()
    url = (os.getenv("RAPIDAPI_INSTAGRAM_TRENDS_URL") or "").strip()
    if not key or not url:
        return []
    headers = {"x-rapidapi-key": key}
    host = (os.getenv("RAPIDAPI_INSTAGRAM_HOST") or "").strip()
    if host:
        headers["x-rapidapi-host"] = host
    resp = httpx.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    items = _extract_items(resp.json())
    tracks = [t for item in items if (t := _normalize_item(item, "rapidapi")) is not None]
    return _dedupe_tracks(tracks, limit)


def _fetch_from_custom_api(timeout: float, limit: int) -> list[dict[str, Any]]:
    url = (os.getenv("INSTAGRAM_TRENDS_API_URL") or "").strip()
    if not url:
        return []
    headers: dict[str, str] = {}
    api_key = (os.getenv("INSTAGRAM_TRENDS_API_KEY") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    resp = httpx.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    items = _extract_items(resp.json())
    tracks = [t for item in items if (t := _normalize_item(item, "custom_api")) is not None]
    return _dedupe_tracks(tracks, limit)


def _read_cache() -> list[dict[str, Any]] | None:
    try:
        raw = redis_client.get(CACHE_KEY)
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, list) else None
    except Exception as e:  # noqa: BLE001 - cache miss on Redis error
        logger.debug("Instagram trends cache read skipped: %s", safe_error(e))
        return None


def _write_cache(tracks: list[dict[str, Any]], ttl_seconds: int) -> None:
    if ttl_seconds <= 0 or not tracks:
        return
    try:
        redis_client.setex(CACHE_KEY, ttl_seconds, json.dumps(tracks))
    except Exception as e:  # noqa: BLE001 - cache write is best effort
        logger.debug("Instagram trends cache write skipped: %s", safe_error(e))


def get_trending_instagram_audio(limit: int = 15, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Return current trending Instagram Reels audio tracks, cached in Redis."""
    if not force_refresh:
        cached = _read_cache()
        if cached is not None:
            return cached[:limit]

    timeout = _float_env("INSTAGRAM_TRENDS_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    ttl = _int_env("INSTAGRAM_TRENDS_CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL_SECONDS)

    for name, fetcher in (
        ("apify", _fetch_from_apify),
        ("rapidapi", _fetch_from_rapidapi),
        ("custom_api", _fetch_from_custom_api),
    ):
        try:
            tracks = fetcher(timeout, limit)
        except Exception as e:  # noqa: BLE001 - never break storyboard generation
            logger.warning("Instagram trends fetch failed (%s): %s", name, safe_error(e))
            continue
        if tracks:
            _write_cache(tracks, ttl)
            logger.info("Fetched %d trending Instagram tracks via %s", len(tracks), name)
            return tracks

    return []


def format_trends_for_prompt(tracks: list[dict[str, Any]]) -> str:
    """Format fetched tracks into a prompt-ready block for the music LLM node."""
    if not tracks:
        return "No live Instagram trend feed configured; recommend fitting real-world tracks."
    lines = ["LIVE TRENDING INSTAGRAM REELS AUDIO (prioritize matching tracks from this list when they fit the video):"]
    for t in tracks:
        uses = f" ({t['uses_count']:,} Reels)" if isinstance(t.get("uses_count"), int) else ""
        lines.append(f"- \"{t['title']}\" by {t['artist']}{uses}")
    return "\n".join(lines)


def format_trend_tags(tracks: list[dict[str, Any]], limit: int = 5) -> list[str]:
    """Format top trending tracks as short display tags for `trending_instagram_audio`."""
    tags: list[str] = []
    for t in tracks[:limit]:
        uses = f" ({t['uses_count']:,} Reels)" if isinstance(t.get("uses_count"), int) else ""
        tags.append(f"{t['title']} - {t['artist']}{uses}")
    return tags
