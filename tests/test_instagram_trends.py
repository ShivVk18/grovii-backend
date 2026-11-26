"""Tests for 3rd-party Instagram trending audio integration in music_node."""
import itertools
import json
from unittest.mock import MagicMock, patch

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from src.services import instagram_trends_service as trends_svc
from src.services import openai_service as openai_mod


def _fake_music_llm(songs: list[dict], ig_tags: list[str] | None = None):
    payload = json.dumps({
        "songs": songs,
        "trending_instagram_audio": ig_tags or ["Fallback Tag"],
        "trending_tiktok_audio": ["TikTok Hit"],
        "trending_youtube_shorts_audio": ["Shorts Hit"],
    })
    return patch.object(
        openai_mod,
        "_chat_model",
        side_effect=lambda **kw: GenericFakeChatModel(
            messages=itertools.repeat(AIMessage(content=payload)),
            callbacks=kw.get("callbacks"),
        ),
    )


def test_apify_normalization_and_redis_cache(monkeypatch):
    monkeypatch.setenv("APIFY_API_TOKEN", "test-token")
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("INSTAGRAM_TRENDS_API_URL", raising=False)

    fake_resp = MagicMock()
    fake_resp.json.return_value = [
        {"musicInfo": {"song_name": "Espresso", "artist_name": "Sabrina Carpenter", "uses_count": 250000}},
        {"musicInfo": {"song_name": "Espresso", "artist_name": "Sabrina Carpenter", "uses_count": 250000}},
        {"audioTitle": "Midnight City", "audioAuthor": "M83", "usesCount": 90000, "audioUrl": "https://cdn.example/m83"},
    ]
    fake_resp.raise_for_status.return_value = None

    store: dict[str, str] = {}
    fake_redis = MagicMock()
    fake_redis.get.side_effect = lambda k: store.get(k)
    fake_redis.setex.side_effect = lambda k, ttl, v: store.__setitem__(k, v)

    with (
        patch.object(trends_svc, "redis_client", fake_redis),
        patch.object(trends_svc.httpx, "post", return_value=fake_resp) as post_mock,
    ):
        first = trends_svc.get_trending_instagram_audio(limit=10)
        second = trends_svc.get_trending_instagram_audio(limit=10)

    assert post_mock.call_count == 1
    assert len(first) == 2
    assert first[0]["title"] == "Espresso"
    assert first[0]["uses_count"] == 250000
    assert first[1]["audio_url"] == "https://cdn.example/m83"
    assert second == first


def test_rapidapi_fallback_when_apify_unset(monkeypatch):
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)
    monkeypatch.setenv("RAPIDAPI_KEY", "rapid-key")
    monkeypatch.setenv("RAPIDAPI_INSTAGRAM_TRENDS_URL", "https://rapid.example/ig/trending")
    monkeypatch.setenv("RAPIDAPI_INSTAGRAM_HOST", "rapid.example")

    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "data": {
            "items": [
                {"title": "Birds of a Feather", "artist": "Billie Eilish", "reels_count": 410000},
            ]
        }
    }
    fake_resp.raise_for_status.return_value = None

    with (
        patch.object(trends_svc, "_read_cache", return_value=None),
        patch.object(trends_svc, "_write_cache"),
        patch.object(trends_svc.httpx, "get", return_value=fake_resp) as get_mock,
    ):
        tracks = trends_svc.get_trending_instagram_audio(limit=5)

    assert get_mock.call_count == 1
    assert tracks == [{
        "title": "Birds of a Feather",
        "artist": "Billie Eilish",
        "uses_count": 410000,
        "audio_url": None,
        "source": "rapidapi",
    }]


def test_graceful_fallback_when_no_provider_or_error(monkeypatch):
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)
    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("INSTAGRAM_TRENDS_API_URL", raising=False)

    with patch.object(trends_svc, "_read_cache", return_value=None):
        assert trends_svc.get_trending_instagram_audio() == []


def test_music_node_marks_live_trend_matches_verified():
    from src.ai.nodes.music_node import music_node

    live_tracks = [
        {"title": "Espresso", "artist": "Sabrina Carpenter", "uses_count": 250000, "audio_url": None, "source": "apify"},
    ]
    llm_songs = [
        {
            "song_name": "Espresso",
            "artist": "Sabrina Carpenter",
            "why_fits": "Upbeat hook energy.",
            "best_scene": "Hook",
            "mood": "Pop / Energetic",
            "platform_popularity": "250K+ Reels",
            "royalty_free_alt": "Sunny Pop Beat",
        },
        {
            "song_name": "Nightcall",
            "artist": "Kavinsky",
            "why_fits": "Moody synth bed.",
            "best_scene": "Full Background Bed",
            "mood": "Synthwave",
            "platform_popularity": "Classic",
            "royalty_free_alt": "Neon Drive",
        },
    ]

    state = {
        "idea": "Quick morning coffee routine",
        "goal": "Engagement",
        "tone": "Energetic",
        "style": "Fast-paced",
        "audience": "Young professionals",
        "language": "English",
        "platform": "Instagram Reels",
        "duration": 30,
        "script": "Stop making bitter coffee.",
    }

    with (
        patch("src.ai.nodes.music_node.get_trending_instagram_audio", return_value=live_tracks),
        _fake_music_llm(llm_songs, ig_tags=["Coffee Trend"]),
    ):
        out = music_node(state)

    assert out["scene_music"][0]["verified"] is True
    assert "trending instagram" in out["scene_music"][0]["label"].lower()
    assert out["scene_music"][1]["verified"] is False
    assert out["trending_instagram_audio"][0] == "Espresso - Sabrina Carpenter (250,000 Reels)"
    assert "Coffee Trend" in out["trending_instagram_audio"]
