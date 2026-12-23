from fastapi.testclient import TestClient

import api


client = TestClient(api.app)


class _MockResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_movie_details_by_id_aggregates_and_caches(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")
    calls = 0

    class _DetailsClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            nonlocal calls
            calls += 1
            assert params["append_to_response"] == "credits,videos,watch/providers,recommendations"
            return _MockResponse(
                200,
                {
                    "id": 27205,
                    "title": "Inception",
                    "original_title": "Inception",
                    "tagline": "Your mind is the scene of the crime.",
                    "overview": "A thief steals secrets through dream-sharing.",
                    "release_date": "2010-07-16",
                    "runtime": 148,
                    "status": "Released",
                    "genres": [{"id": 28, "name": "Action"}, {"id": 878, "name": "Sci-Fi"}],
                    "vote_average": 8.4,
                    "vote_count": 35000,
                    "popularity": 120.5,
                    "budget": 160000000,
                    "revenue": 829895144,
                    "poster_path": "/inception.jpg",
                    "backdrop_path": "/inception_bg.jpg",
                    "credits": {
                        "cast": [{"id": 6193, "name": "Leonardo DiCaprio"}],
                        "crew": [{"id": 525, "name": "Christopher Nolan", "job": "Director"}],
                    },
                    "videos": {
                        "results": [
                            {"site": "YouTube", "type": "Trailer", "official": True, "key": "YoHD9XEInc0"}
                        ]
                    },
                    "watch/providers": {"results": {"US": {"flatrate": [{"provider_id": 8, "provider_name": "Netflix"}]}}},
                    "recommendations": {
                        "results": [
                            {
                                "id": 157336,
                                "title": "Interstellar",
                                "release_date": "2014-11-05",
                                "vote_average": 8.4,
                                "genre_ids": [18, 878],
                                "poster_path": "/interstellar.jpg",
                            }
                        ]
                    },
                },
            )

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _DetailsClient())

    first = client.get("/api/movies/27205")
    assert first.status_code == 200
    data = first.json()
    assert data["id"] == 27205
    assert data["name"] == "Inception"
    assert data["year"] == 2010
    assert data["runtime"] == 148
    assert data["genres"] == ["Action", "Sci-Fi"]
    assert data["trailer_youtube_key"] == "YoHD9XEInc0"
    assert data["credits"]["cast"][0]["name"] == "Leonardo DiCaprio"
    assert "US" in data["streaming_providers"]
    assert data["recommendations"][0]["name"] == "Interstellar"
    assert data["stream_url"] == "https://vidlink.pro/movie/27205"
    assert data["fallback_stream_url"] == "https://nontongo.win/movie/27205"

    # Second call should hit cache without another TMDB request
    second = client.get("/api/movies/27205")
    assert second.status_code == 200
    assert second.json() == data
    assert calls == 1


def test_movie_details_by_id_not_found_and_missing_key(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", None)
    assert client.get("/api/movies/550").status_code == 503

    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")

    class _NotFoundClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            return _MockResponse(404, {"status_message": "Not found"})

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _NotFoundClient())
    assert client.get("/api/movies/99999999").status_code == 404


def test_tv_favorites_and_personalized_recommendations(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")
    user_client = TestClient(api.app, client=("198.51.100.77", 54321))

    class _TVClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            if url.endswith("/tv/top_rated"):
                return _MockResponse(
                    200,
                    {"results": [{"id": 1396, "name": "Breaking Bad", "genre_ids": [18, 80], "vote_average": 8.9}]},
                )
            if url.endswith("/tv/1396"):
                return _MockResponse(
                    200,
                    {
                        "id": 1396,
                        "name": "Breaking Bad",
                        "genres": [{"id": 18, "name": "Drama"}, {"id": 80, "name": "Crime"}],
                        "first_air_date": "2008-01-20",
                        "vote_average": 8.9,
                        "credits": {"cast": [{"name": "Bryan Cranston"}], "crew": []},
                        "created_by": [{"name": "Vince Gilligan"}],
                    },
                )
            if url.endswith("/tv/1396/recommendations"):
                return _MockResponse(
                    200,
                    {
                        "results": [
                            {
                                "id": 60059,
                                "name": "Better Call Saul",
                                "genre_ids": [18, 80],
                                "first_air_date": "2015-02-08",
                                "vote_average": 8.7,
                                "popularity": 95.0,
                                "vote_count": 5000,
                            }
                        ]
                    },
                )
            if url.endswith("/tv/1396/similar"):
                return _MockResponse(200, {"results": []})
            return _MockResponse(200, {"results": []})

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _TVClient())

    # Before adding TV favorites, falls back to TMDB top_rated
    empty_recs = user_client.get("/api/tv/recommendations/personalized")
    assert empty_recs.status_code == 200
    assert empty_recs.json()["based_on"]["favorites_count"] == 0

    # Add a TV favorite
    add_resp = user_client.post("/api/tv/favorites", json={"id": 1396, "name": "Breaking Bad"})
    assert add_resp.status_code == 200

    favs_resp = user_client.get("/api/tv/favorites")
    assert favs_resp.status_code == 200
    assert len(favs_resp.json()) == 1
    assert favs_resp.json()[0]["name"] == "Breaking Bad"

    # Personalized TV recommendations now use the TV favorite + get_tv_features()
    recs_resp = user_client.get("/api/tv/recommendations/personalized")
    assert recs_resp.status_code == 200
    recs_data = recs_resp.json()
    assert recs_data["based_on"]["favorites_count"] == 1
    assert len(recs_data["recommendations"]) == 1
    assert recs_data["recommendations"][0]["series"]["name"] == "Better Call Saul"
    assert "Breaking Bad" in recs_data["recommendations"][0]["match_reason"]

    # Delete TV favorite
    del_resp = user_client.delete("/api/tv/favorites?series_id=1396")
    assert del_resp.status_code == 200
    assert user_client.get("/api/tv/favorites").json() == []


def test_tv_hybrid_recommendations_blends_tmdb_and_tv_features(monkeypatch):
    api.cache.clear()
    monkeypatch.setattr(api, "TMDB_API_KEY", "dummy_key")
    user_client = TestClient(api.app, client=("198.51.100.88", 54322))

    class _HybridTVClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            if url.endswith("/discover/tv"):
                return _MockResponse(
                    200,
                    {
                        "results": [
                            {
                                "id": 60059,
                                "name": "Better Call Saul",
                                "genre_ids": [18, 80],
                                "first_air_date": "2015-02-08",
                                "vote_average": 8.7,
                                "popularity": 150.0,
                                "vote_count": 6000,
                            },
                            {
                                "id": 99999,
                                "name": "Unrelated Comedy",
                                "genre_ids": [35],
                                "first_air_date": "2023-01-01",
                                "vote_average": 6.5,
                                "popularity": 50.0,
                                "vote_count": 200,
                            },
                        ]
                    },
                )
            if url.endswith("/tv/1396"):
                return _MockResponse(
                    200,
                    {
                        "id": 1396,
                        "name": "Breaking Bad",
                        "genres": [{"id": 18, "name": "Drama"}, {"id": 80, "name": "Crime"}],
                        "first_air_date": "2008-01-20",
                        "vote_average": 8.9,
                        "credits": {"cast": [{"name": "Bryan Cranston"}], "crew": []},
                        "created_by": [{"name": "Vince Gilligan"}],
                    },
                )
            return _MockResponse(200, {"results": []})

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda *args, **kwargs: _HybridTVClient())

    resp = user_client.get("/api/tv/recommendations/hybrid?series_id=1396&genres=Drama&limit=5")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_available"] == 2
    assert data["recommendations"][0]["series"]["name"] == "Better Call Saul"
    assert "Hybrid:" in data["recommendations"][0]["match_reason"]
