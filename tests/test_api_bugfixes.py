from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import api


client = TestClient(api.app)


class _MockResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_favorites_delete_is_case_insensitive(tmp_path, monkeypatch):
    api.cache.clear()
    favorites_path = tmp_path / "favorites.json"
    monkeypatch.setattr(api, "FAVORITES_FILE", str(favorites_path))
    user_client = TestClient(api.app, client=("198.51.100.50", 12345))

    add_resp = user_client.post("/api/favorites", json={"name": "Inception", "year": 2010})
    assert add_resp.status_code == 200

    del_resp = user_client.request("DELETE", "/api/favorites", json={"name": "inception", "year": 2010})
    assert del_resp.status_code == 200

    favs_resp = user_client.get("/api/favorites")
    assert favs_resp.status_code == 200
    assert favs_resp.json() == []


def test_tv_genres_handles_genre_ids_from_list_endpoints(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")

    class _TVClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            return _MockResponse(
                200,
                {
                    "results": [
                        {
                            "id": 1396,
                            "name": "Breaking Bad",
                            "genre_ids": [18, 80],
                            "vote_average": 8.9,
                        }
                    ]
                },
            )

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _TVClient())

    resp = client.get("/api/tv/trending")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["genres"] == ["Drama", "Crime"]


def test_extract_filters_from_text_word_boundaries_and_free_text():
    # Substring "attraction" must not trigger "Action"
    filters = api.extract_filters_from_text("Fatal Attraction")
    assert "genres" not in filters
    assert filters["query"] == "Fatal Attraction"

    # Malformed rating dot must not raise ValueError
    safe_filters = api.extract_filters_from_text("movies with rating above .")
    assert "rating_min" not in safe_filters


def test_advanced_search_does_not_cache_upstream_failures(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")
    calls = 0

    class _FlakyClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _MockResponse(503, {"status_message": "Upstream error"})
            return _MockResponse(
                200,
                {
                    "total_results": 1,
                    "results": [
                        {
                            "id": 27205,
                            "title": "Inception",
                            "release_date": "2010-07-16",
                            "vote_average": 8.4,
                            "genre_ids": [28, 878],
                        }
                    ],
                },
            )

    mock_task = MagicMock()
    mock_task.done.return_value = False
    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _FlakyClient())
    monkeypatch.setattr(api, "schedule_recommendation_warm", lambda *a, **kw: mock_task)

    first = client.get("/api/movies/advanced-search?genres=Action&year_min=2010")
    assert first.status_code == 200
    assert first.json()["search_results"] == []

    second = client.get("/api/movies/advanced-search?genres=Action&year_min=2010")
    assert second.status_code == 200
    assert len(second.json()["search_results"]) == 1
    assert calls == 2


def test_watch_providers_normalizes_country_and_missing_logo(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")

    class _ProvidersClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            if "watch/providers" in url:
                return _MockResponse(
                    200,
                    {
                        "results": {
                            "US": {
                                "link": "https://www.themoviedb.org/movie/550/watch?locale=US",
                                "flatrate": [
                                    {"provider_id": 8, "provider_name": "Netflix", "logo_path": None}
                                ],
                            }
                        }
                    },
                )
            return _MockResponse(200, {"title": "Fight Club"})

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _ProvidersClient())

    resp = client.get("/api/movies/550/watch-providers?country_code=us")
    assert resp.status_code == 200
    data = resp.json()
    assert data["country"] == "US"
    assert len(data["providers"]) == 1
    assert data["providers"][0]["logo_url"] == ""


def test_discovery_does_not_label_high_vote_blockbuster_as_hidden_gem(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")

    class _DiscoveryClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            return _MockResponse(
                200,
                {
                    "results": [
                        {
                            "id": 155,
                            "title": "The Dark Knight",
                            "release_date": "2008-07-16",
                            "vote_average": 8.5,
                            "vote_count": 32000,
                            "genre_ids": [28],
                        }
                    ]
                },
            )

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _DiscoveryClient())

    resp = client.get("/api/recommendations/discovery")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["recommendations"]) == 1
    assert data["recommendations"][0]["match_reason"] == "Critically acclaimed"


def test_parse_release_year_handles_malformed_values():
    assert api._parse_release_year("2024-05-01") == 2024
    assert api._parse_release_year("TBD") == 0
    assert api._parse_release_year("") == 0
    assert api._parse_release_year(None) == 0


def test_get_client_ip_prefers_forwarded_header():
    class _FakeClient:
        host = "127.0.0.1"

    class _FakeReq:
        headers = {"x-forwarded-for": "203.0.113.9, 10.0.0.1"}
        client = _FakeClient()

    assert api.get_client_ip(_FakeReq()) == "203.0.113.9"


def test_smart_search_free_text_uses_search_movie(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")
    seen_urls = []

    class _SearchClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            seen_urls.append((url, params))
            return _MockResponse(
                200,
                {
                    "total_results": 1,
                    "results": [
                        {
                            "id": 27205,
                            "title": "Inception",
                            "release_date": "2010-07-16",
                            "vote_average": 8.4,
                            "genre_ids": [28, 878],
                        }
                    ],
                },
            )

    mock_task = MagicMock()
    mock_task.done.return_value = False
    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _SearchClient())
    monkeypatch.setattr(api, "schedule_recommendation_warm", lambda *a, **kw: mock_task)

    resp = client.post("/api/movies/smart-search", json={"search_query": "Inception"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["filters_used"]["query"] == "Inception"
    assert len(data["search_results"]) == 1
    assert seen_urls[0][0].endswith("/search/movie")


@pytest.mark.asyncio
async def test_hybrid_recommendations_preserves_tmdb_score_for_recs_and_seed(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")

    class _HybridClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            if url.endswith("/movie/550/recommendations"):
                return _MockResponse(
                    200,
                    {
                        "results": [
                            {
                                "id": 807,
                                "title": "Se7en",
                                "release_date": "1995-09-22",
                                "vote_average": 8.4,
                                "popularity": 120.0,
                                "vote_count": 20000,
                                "genre_ids": [80, 18],
                            }
                        ]
                    },
                )
            if url.endswith("/movie/550/similar"):
                return _MockResponse(200, {"results": []})
            if url.endswith("/discover/movie"):
                return _MockResponse(200, {"results": []})
            if url.endswith("/movie/550"):
                return _MockResponse(
                    200,
                    {
                        "id": 550,
                        "title": "Fight Club",
                        "release_date": "1999-10-15",
                        "vote_average": 8.4,
                        "genres": [{"id": 18, "name": "Drama"}],
                    },
                )
            return _MockResponse(404, {})

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _HybridClient())

    results = await api.get_hybrid_recommendations(tmdb_id=550, limit=5)
    assert len(results) == 1
    assert results[0]["name"] == "Se7en"
    assert results[0]["tmdb_score"] > 0.0


def test_tv_recommendations_survives_partial_upstream_failure(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")

    class _PartialTVClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            if url.endswith("/recommendations"):
                return _MockResponse(
                    200,
                    {
                        "results": [
                            {
                                "id": 1399,
                                "name": "Game of Thrones",
                                "genre_ids": [18],
                                "vote_average": 8.4,
                            }
                        ]
                    },
                )
            return _MockResponse(500, {"status_message": "Error"})

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _PartialTVClient())

    resp = client.get("/api/tv/1396/recommendations")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["name"] == "Game of Thrones"
    assert data[0]["genres"] == ["Drama"]
