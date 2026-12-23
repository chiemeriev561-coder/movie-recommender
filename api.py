"""
Movie Recommender API
FastAPI application exposing movie recommendation functionality as REST endpoints
"""

import os
import sys
from pathlib import Path as FilePath
import re
import threading

# Ensure local site packages / snap packages are discoverable
snap_dist_packages = "/home/victor/snap/antigravity-cli/common/local/lib/python3.14/dist-packages"
if FilePath(snap_dist_packages).is_dir() and snap_dist_packages not in sys.path:
    sys.path.insert(0, snap_dist_packages)

import logging
import asyncio
import hashlib
import json
import httpx
import math
from contextlib import asynccontextmanager
from typing import List, Optional, Dict, Any, Set, Literal

from fastapi import FastAPI, HTTPException, Query, Path, status, Response
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.requests import Request
from pydantic import BaseModel, ConfigDict, Field
from dotenv import load_dotenv

from scraper_service.client import ThenkiriClient
from scraper_service.bypass import resolve_download_link

import diskcache
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

# Load environment variables from .env file
load_dotenv(override=True)

# Configure logging early
LOG_LEVEL = os.getenv("LOG_LEVEL", "info").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

def get_client_ip(request: Request) -> str:
    """Resolve client IP from forwarding headers when present, else socket peer."""
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        first_ip = forwarded_for.split(",", 1)[0].strip()
        if first_ip:
            return first_ip
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


# Initialize Limiter for rate limiting
limiter = Limiter(key_func=get_client_ip)

# Import the existing movie recommender functionality (robust to import contexts)
try:
    import movie_recommender
    from movie_recommender import (
        add_favorite, remove_favorite, get_favorite_movies, get_favorite_entries,
        load_favorites, save_favorites, format_movie, serialize_movies,
        expand_dataset_if_needed, compute_weighted_score, get_content_recommendations,
        get_personalized_content_recommendations, ensure_search_fields,
        _update_movies_map_if_needed, _movies_map
    )
except Exception:
    # Fallback: load the module by file path so api.py works even when the package
    # import context doesn't include the repository root on sys.path.
    import importlib.util
    import sys
    module_path = FilePath(__file__).parent / "movie_recommender.py"
    if module_path.exists():
        spec = importlib.util.spec_from_file_location("movie_recommender", str(module_path))
        movie_recommender = importlib.util.module_from_spec(spec)
        sys.modules["movie_recommender"] = movie_recommender
        spec.loader.exec_module(movie_recommender)
        # Export the expected symbols into this module's namespace
        add_favorite = movie_recommender.add_favorite
        remove_favorite = movie_recommender.remove_favorite
        get_favorite_movies = movie_recommender.get_favorite_movies
        get_favorite_entries = movie_recommender.get_favorite_entries
        load_favorites = movie_recommender.load_favorites
        save_favorites = movie_recommender.save_favorites
        format_movie = movie_recommender.format_movie
        serialize_movies = movie_recommender.serialize_movies
        expand_dataset_if_needed = getattr(movie_recommender, 'expand_dataset_if_needed', None)
        compute_weighted_score = getattr(movie_recommender, 'compute_weighted_score', None)
        get_content_recommendations = getattr(movie_recommender, 'get_content_recommendations', None)
        get_personalized_content_recommendations = getattr(movie_recommender, 'get_personalized_content_recommendations', None)
        ensure_search_fields = getattr(movie_recommender, 'ensure_search_fields', None)
        _update_movies_map_if_needed = getattr(movie_recommender, '_update_movies_map_if_needed', None)
        _movies_map = getattr(movie_recommender, '_movies_map', {})
    else:
        raise

# Import CSV statistics if available
try:
    from csv_loader import get_csv_statistics
    _HAS_CSV_STATS = True
except ImportError:
    _HAS_CSV_STATS = False

# Configuration from environment variables
PORT = int(os.getenv("PORT", "8000"))
HOST = os.getenv("HOST", "0.0.0.0")
RELOAD = os.getenv("RELOAD", "false").lower() == "true"
TMDB_API_KEY = os.getenv("TMDB_API_KEY")

# The scraper is merged into this API process, so it is enabled by default.
# Set ENABLE_THENKIRI_SCRAPER=false only for deployments that intentionally do
# not provide download functionality.
THENKIRI_ENABLED = os.getenv("ENABLE_THENKIRI_SCRAPER", "true").lower() in {
    "1", "true", "yes", "on"
}

# Initialize the in-process client only when download functionality is enabled.
thenkiri_client = ThenkiriClient() if THENKIRI_ENABLED else None

# TMDB Genre ID to Name Mapping
TMDB_GENRES = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy", 80: "Crime",
    99: "Documentary", 18: "Drama", 10751: "Family", 14: "Fantasy", 36: "History",
    27: "Horror", 10402: "Music", 9648: "Mystery", 10749: "Romance", 878: "Sci-Fi",
    10770: "TV Movie", 53: "Thriller", 10752: "War", 37: "Western"
}

# TV uses a different set of genre IDs for several categories.
TMDB_TV_GENRES = {
    10759: "Action & Adventure", 16: "Animation", 35: "Comedy",
    80: "Crime", 99: "Documentary", 18: "Drama", 10751: "Family",
    10762: "Kids", 9648: "Mystery", 10763: "News", 10764: "Reality",
    10765: "Sci-Fi & Fantasy", 10766: "Soap", 10767: "Talk",
    10768: "War & Politics", 37: "Western"
}
GENRE_NAME_TO_TV_ID = {name.lower(): genre_id for genre_id, name in TMDB_TV_GENRES.items()}

# Reverse mapping: genre name -> TMDB ID
GENRE_NAME_TO_ID = {name.lower(): id for id, name in TMDB_GENRES.items()}

def get_genre_ids_from_names(genre_names: List[str]) -> List[int]:
    """Convert genre names to TMDB genre IDs"""
    genre_ids = []
    for name in genre_names:
        genre_id = GENRE_NAME_TO_ID.get(name.lower())
        if genre_id:
            genre_ids.append(genre_id)
    return genre_ids

# Persistent Disk Cache for TMDB responses and user state
cache = diskcache.Cache("./.api_cache")
_background_tasks: Set[asyncio.Task] = set()
_scheduled_recommendations: Dict[tuple[int, int], asyncio.Task] = {}
_tmdb_inflight: Dict[str, asyncio.Task] = {}
_tmdb_client: Optional[httpx.AsyncClient] = None
_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
TV_SEASON_FETCH_CONCURRENCY = 4
_tv_season_semaphore = asyncio.Semaphore(TV_SEASON_FETCH_CONCURRENCY)
_user_state_locks_guard = threading.Lock()
_user_state_locks: Dict[str, threading.Lock] = {}
_movies_by_id: Dict[int, Dict[str, Any]] = {}
_movies_by_id_meta: tuple[int, int] = (0, -1)


def _get_user_state_lock(user_ip: str) -> threading.Lock:
    with _user_state_locks_guard:
        lock = _user_state_locks.get(user_ip)
        if lock is None:
            if len(_user_state_locks) > 4096:
                _user_state_locks.clear()
            lock = threading.Lock()
            _user_state_locks[user_ip] = lock
        return lock


def _parse_release_year(value: Any) -> int:
    """Safely extract a 4-digit year from a TMDB date string."""
    if not value:
        return 0
    prefix = str(value).strip()[:4]
    if len(prefix) == 4 and prefix.isdigit():
        return int(prefix)
    return 0


def _get_local_movie_by_id(movie_id: int) -> Optional[Dict[str, Any]]:
    """O(1) cached lookup of local dataset movies by id/movieId."""
    global _movies_by_id, _movies_by_id_meta
    movie_recommender._update_movies_map_if_needed()
    movies_map = movie_recommender._movies_map
    meta = (id(movies_map), len(movies_map))
    if _movies_by_id_meta != meta:
        index: Dict[int, Dict[str, Any]] = {}
        for m in movies_map.values():
            for key in ("id", "movieId"):
                val = m.get(key)
                if isinstance(val, int):
                    index.setdefault(val, m)
        _movies_by_id = index
        _movies_by_id_meta = meta
    return _movies_by_id.get(movie_id)


async def cache_get(key: str, default: Any = None) -> Any:
    """Read DiskCache without blocking the event loop."""
    return await asyncio.to_thread(cache.get, key, default)


async def cache_set(key: str, value: Any, *, expire: Optional[float] = None) -> None:
    """Write DiskCache without blocking the event loop."""
    if expire is None:
        await asyncio.to_thread(cache.set, key, value)
    else:
        await asyncio.to_thread(cache.set, key, value, expire=expire)


async def get_tmdb_client() -> httpx.AsyncClient:
    """Return the process-wide TMDB client and connection pool (or test double)."""
    global _tmdb_client
    if httpx.AsyncClient is not _REAL_HTTPX_ASYNC_CLIENT:
        return httpx.AsyncClient(timeout=15.0)
    if _tmdb_client is None or _tmdb_client.is_closed:
        _tmdb_client = _REAL_HTTPX_ASYNC_CLIENT(
            timeout=15.0,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )
    return _tmdb_client


@asynccontextmanager
async def tmdb_client_session(timeout: float = 15.0):
    """Yield the pooled TMDB client in production or a fresh patched client in tests."""
    if httpx.AsyncClient is not _REAL_HTTPX_ASYNC_CLIENT:
        async with httpx.AsyncClient(timeout=timeout) as client:
            yield client
    else:
        yield await get_tmdb_client()


async def coalesced_tmdb_call(cache_key: str, operation):
    """Share one upstream request among concurrent cache misses."""
    existing = _tmdb_inflight.get(cache_key)
    if existing is not None and not existing.done():
        return await existing
    task = asyncio.create_task(operation())
    _tmdb_inflight[cache_key] = task
    try:
        return await task
    finally:
        if _tmdb_inflight.get(cache_key) is task:
            _tmdb_inflight.pop(cache_key, None)


def indexed_cache_key(namespace: str, values: Dict[str, Any]) -> str:
    """Build a compact, deterministic cache key in constant time."""
    payload = json.dumps(values, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.blake2b(payload.encode("utf-8"), digest_size=16).hexdigest()
    return f"{namespace}:v1:{digest}"


def _log_background_task_result(completed: asyncio.Task) -> None:
    if completed.cancelled():
        return
    exc = completed.exception()
    if exc is not None:
        logger.warning("Background task failed: %s", exc)


def schedule_background(coro) -> asyncio.Task:
    """Schedule cache warming work without delaying an HTTP response."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    task.add_done_callback(_log_background_task_result)
    return task


def schedule_recommendation_warm(tmdb_id: int, top_n: int = 10) -> asyncio.Task:
    marker = (tmdb_id, top_n)
    existing = _scheduled_recommendations.get(marker)
    if existing is not None and not existing.done():
        return existing

    async def warm() -> List[Dict[str, Any]]:
        try:
            return await tmdb_get_recommendations(tmdb_id, top_n=top_n)
        finally:
            _scheduled_recommendations.pop(marker, None)

    task = schedule_background(warm())
    _scheduled_recommendations[marker] = task
    return task


async def prewarm_popular_searches() -> None:
    if not TMDB_API_KEY:
        return
    titles = ["Inception", "Interstellar", "The Dark Knight", "The Avengers"]
    await asyncio.gather(*(tmdb_search_movie(title, limit=5) for title in titles), return_exceptions=True)

def get_user_genres_set(user_ip: str) -> Set[str]:
    """Get unique genres searched/filtered by a specific user IP."""
    return cache.get(f"genres_{user_ip}", set())

def add_user_genre(user_ip: str, genre: str) -> None:
    """Track a unique genre for a specific user IP."""
    normalized = genre.strip().lower()
    if not normalized:
        return
    with _get_user_state_lock(user_ip):
        genres = set(get_user_genres_set(user_ip))
        if normalized not in genres:
            genres.add(normalized)
            cache.set(f"genres_{user_ip}", genres, expire=86400 * 7)

def get_user_favorite_keys(user_ip: str) -> Set[tuple[str, int]]:
    """Get favorite movie keys associated with a specific user IP."""
    return cache.get(f"fav_keys_{user_ip}", set())

def add_user_favorite_key(user_ip: str, name: str, year: int) -> None:
    """Add a favorite movie key for a specific user IP (case-insensitive dedup)."""
    clean_name = name.strip()
    norm_key = (clean_name.lower(), year)
    with _get_user_state_lock(user_ip):
        keys = set(get_user_favorite_keys(user_ip))
        if not any((str(saved_name).strip().lower(), saved_year) == norm_key for saved_name, saved_year in keys):
            keys.add((clean_name, year))
            cache.set(f"fav_keys_{user_ip}", keys, expire=86400 * 30)

def remove_user_favorite_key(user_ip: str, name: str, year: int) -> None:
    """Remove a favorite movie key for a specific user IP (case-insensitive)."""
    norm_key = (name.strip().lower(), year)
    with _get_user_state_lock(user_ip):
        keys = get_user_favorite_keys(user_ip)
        updated = {
            (saved_name, saved_year)
            for saved_name, saved_year in keys
            if (str(saved_name).strip().lower(), saved_year) != norm_key
        }
        if len(updated) != len(keys):
            cache.set(f"fav_keys_{user_ip}", updated, expire=86400 * 30)


_orig_get_user_genres_set = get_user_genres_set
_orig_get_user_favorite_keys = get_user_favorite_keys


async def async_get_user_genres_set(user_ip: str) -> Set[str]:
    if get_user_genres_set is not _orig_get_user_genres_set:
        return get_user_genres_set(user_ip)
    return await asyncio.to_thread(get_user_genres_set, user_ip)


async def async_add_user_genre(user_ip: str, genre: str) -> None:
    await asyncio.to_thread(add_user_genre, user_ip, genre)


async def async_get_user_favorite_keys(user_ip: str) -> Set[tuple[str, int]]:
    if get_user_favorite_keys is not _orig_get_user_favorite_keys:
        return get_user_favorite_keys(user_ip)
    return await asyncio.to_thread(get_user_favorite_keys, user_ip)


async def async_add_user_favorite_key(user_ip: str, name: str, year: int) -> None:
    await asyncio.to_thread(add_user_favorite_key, user_ip, name, year)


async def async_remove_user_favorite_key(user_ip: str, name: str, year: int) -> None:
    await asyncio.to_thread(remove_user_favorite_key, user_ip, name, year)


def _build_favorite_movies_from_keys(fav_keys: Set[tuple[str, int]]) -> tuple[Set[tuple[str, int]], List[Dict[str, Any]]]:
    """Build recommendation seeds from local movies and TMDB-only favorites."""
    # The recommender can replace its map when the dataset is reloaded. Read
    # the module attribute after refreshing instead of using the imported
    # snapshot captured during API startup.
    movie_recommender._update_movies_map_if_needed()
    current_movies_map = movie_recommender._movies_map

    favorite_movies = []
    for name, year in fav_keys:
        key = (str(name).strip().lower(), year)
        if key in current_movies_map:
            favorite_movies.append(current_movies_map[key])
        else:
            favorite = {
                "name": name,
                "year": year,
                "genre": "Movie",
                "all_genres": [],
                "category": "Favorite",
                "rating": 7.0,
                "box_office_millions": 0.0,
            }
            # Content scoring expects the same cached fields as local movies.
            ensure_search_fields(favorite)
            favorite_movies.append(favorite)

    return fav_keys, favorite_movies


def build_user_favorite_movies(user_ip: str) -> tuple[Set[tuple[str, int]], List[Dict[str, Any]]]:
    """Build recommendation seeds from local movies and TMDB-only favorites."""
    return _build_favorite_movies_from_keys(get_user_favorite_keys(user_ip))


async def async_build_user_favorite_movies(user_ip: str) -> tuple[Set[tuple[str, int]], List[Dict[str, Any]]]:
    """Non-blocking version of build_user_favorite_movies for async endpoints."""
    fav_keys = await async_get_user_favorite_keys(user_ip)
    return await asyncio.to_thread(_build_favorite_movies_from_keys, fav_keys)

# Add bare domains and both http/https for common origins
base_origins = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
    "https://cine-craft-box.lovable.app",
    "http://cine-craft-box.lovable.app",
    "https://lovable.app",
    "http://lovable.app",
]
env_origins = [origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "").split(",") if origin.strip()]
ALLOWED_ORIGINS = list(dict.fromkeys(base_origins + env_origins))
env_regex = os.getenv("ALLOWED_ORIGIN_REGEX", "").strip()
# Anchor the default pattern.  Without anchors, origins such as
# ``https://lovable.app.evil.example`` could match while credentials are
# enabled on the CORS middleware.
ALLOWED_ORIGIN_REGEX = env_regex if env_regex else r"^https?://([a-z0-9-]+\.)*lovable(app|project)\.com$|^https?://([a-z0-9-]+\.)*lovable\.app$"

FAVORITES_FILE = os.getenv("FAVORITES_FILE", "favorites.json")

# Custom CORS Logging Middleware (pure ASGI to avoid BaseHTTPMiddleware buffering overhead)
class CORSLoggingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        origin = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"origin":
                origin = value.decode("latin1")
                break

        async def send_wrapper(message):
            if message["type"] == "http.response.start" and message.get("status") == 400:
                logger.warning(
                    "HTTP 400 response: method=%s, path=%s, origin=%s",
                    scope.get("method", "UNKNOWN"),
                    scope.get("path", ""),
                    origin or "none",
                )
            await send(message)

        await self.app(scope, receive, send_wrapper)

def refresh_favorites_state() -> None:
    load_favorites(FAVORITES_FILE)


async def async_refresh_favorites_state() -> None:
    await asyncio.to_thread(refresh_favorites_state)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Movie Recommender API")
    load_favorites(FAVORITES_FILE)
    logger.info(f"Loaded {len(get_favorite_entries())} favorites from {FAVORITES_FILE}")
    if TMDB_API_KEY:
        schedule_background(prewarm_popular_searches())
        logger.info("Scheduled TMDB cache pre-warming for popular searches")
    logger.info("API ready")
    yield
    for task in list(_background_tasks):
        task.cancel()
    if _background_tasks:
        await asyncio.gather(*_background_tasks, return_exceptions=True)
    if thenkiri_client is not None:
        await thenkiri_client.close()
    global _tmdb_client
    if _tmdb_client is not None and not _tmdb_client.is_closed:
        await _tmdb_client.aclose()
        _tmdb_client = None
    logger.info("Shutting down Movie Recommender API")

# Initialize FastAPI app
app = FastAPI(
    title="Movie Recommender API",
    description="A REST API for movie recommendations with search, filtering, and favorites management",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan
)

# Rate limiting setup
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(CORSLoggingMiddleware)

# Pydantic models for request/response
from pydantic import AliasChoices

class MovieResponse(BaseModel):
    id: Optional[int] = Field(None, validation_alias=AliasChoices("id", "movieId"))
    name: str
    year: int
    category: str
    genre: str
    description: Optional[str] = None
    box_office_millions: Optional[float] = None
    rating: float
    poster_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

class TrendingResponse(BaseModel):
    movies: List[MovieResponse]
    engagement_count: int
    is_unlocked: bool
    needed_to_unlock: int

class SearchResponse(BaseModel):
    source: str
    results: List[MovieResponse]
    is_unlocked: bool

class FeaturedResponse(BaseModel):
    latest_movies: List[MovieResponse]
    old_movies: List[MovieResponse]

class TrailerResponse(BaseModel):
    youtube_key: str

class MovieDetailsResponse(BaseModel):
    id: int
    name: str
    original_title: Optional[str] = None
    tagline: Optional[str] = None
    overview: Optional[str] = None
    release_date: Optional[str] = None
    year: int = 0
    runtime: Optional[int] = None
    status: Optional[str] = None
    genres: List[str] = Field(default_factory=list)
    rating: float = 0.0
    vote_count: int = 0
    popularity: float = 0.0
    budget: Optional[int] = None
    revenue: Optional[int] = None
    poster_url: Optional[str] = None
    backdrop_url: Optional[str] = None
    trailer_youtube_key: Optional[str] = None
    credits: Optional[Dict[str, Any]] = None
    streaming_providers: Optional[Dict[str, Any]] = None
    recommendations: List[MovieResponse] = Field(default_factory=list)
    stream_url: Optional[str] = None
    fallback_stream_url: Optional[str] = None

class StreamResponse(BaseModel):
    movie_id: str
    stream_url: str
    provider: str
    fallback_stream_url: Optional[str] = None
    fallback_provider: Optional[str] = None

class MovieDownloadOption(BaseModel):
    quality: str
    download_url: str
    file_size: Optional[str] = None
    hoster: Optional[str] = "downloadwella"
    direct_url: Optional[str] = None

class MovieDownloadsResponse(BaseModel):
    movie_id: str
    title: str
    available: bool = False
    options: List[MovieDownloadOption] = Field(default_factory=list)
    source_url: Optional[str] = None
    status: str = "ok"
    error: Optional[str] = None

class TVDownloadOption(BaseModel):
    season_name: str
    episodes: List[dict]

class TVDownloadResponse(BaseModel):
    series_id: int
    series_title: str
    seasons: List[TVDownloadOption]
    is_available: bool

class DownloadResolveRequest(BaseModel):
    url: str

class DownloadResolveResponse(BaseModel):
    original_url: str
    direct_url: Optional[str] = None
    file_name: Optional[str] = None
    file_size: Optional[str] = None
    status: str = "pending"
    error: Optional[str] = None

class TMDBRecommendationItem(BaseModel):
    id: Optional[int] = None
    name: Optional[str] = None
    poster_url: Optional[str] = None
    year: str
    rating: Optional[float] = None

class TMDBRecommendationsResponse(BaseModel):
    movies: List[TMDBRecommendationItem]

class RecommendationResponse(BaseModel):
    movie: MovieResponse
    similarity_score: float
    match_reason: str

class RecommendationsResponse(BaseModel):
    recommendations: List[RecommendationResponse]
    based_on: Dict[str, Any]
    total_available: int

class FavoriteRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    year: int = Field(..., ge=1888, le=2100)

class FavoriteResponse(BaseModel):
    name: str
    year: int

class GenreResponse(BaseModel):
    genre: str
    count: int

class CategoryResponse(BaseModel):
    category: str
    count: int

class WatchProviderItem(BaseModel):
    provider_id: int
    provider_name: str
    logo_url: str
    link: str
    type: str  # "stream", "rent", or "buy"

class WatchProvidersResponse(BaseModel):
    movie_id: int
    movie_title: str = "movies"
    country: str
    providers: List[WatchProviderItem]

# --- ADVANCED SEARCH MODELS ---
class AdvancedSearchFilters(BaseModel):
    """All possible search filters"""
    query: Optional[str] = Field(None, description="Movie title or keywords")
    genres: Optional[List[str]] = Field(None, description="Genre names (e.g., ['Action', 'Sci-Fi'])")
    year_min: Optional[int] = Field(None, description="Minimum release year")
    year_max: Optional[int] = Field(None, description="Maximum release year")
    rating_min: Optional[float] = Field(None, description="Minimum rating (0-10)")
    rating_max: Optional[float] = Field(None, description="Maximum rating (0-10)")
    cast: Optional[str] = Field(None, description="Actor name (e.g., 'Tom Hanks')")
    director: Optional[str] = Field(None, description="Director name (e.g., 'Christopher Nolan')")
    language: Optional[str] = Field(None, description="Original language (e.g., 'en', 'fr')")
    sort_by: Optional[str] = Field(
        "popularity.desc",
        description="Sort order: popularity.desc, vote_average.desc, release_date.desc, revenue.desc"
    )
    include_adult: bool = Field(False, description="Include adult content")
    region: Optional[str] = Field(None, description="ISO 3166-1 country code for release date filtering")

class AdvancedSearchResponse(BaseModel):
    """Response for advanced search"""
    search_results: List[MovieResponse]
    recommendations: List[MovieResponse]
    filters_used: AdvancedSearchFilters
    total_results: int
    source: str = "TMDB"

class SmartSearchRequest(BaseModel):
    """Request model for smart search endpoint"""
    search_query: str

# --- AFFILIATE LINKS CONFIGURATION ---
# Map TMDB provider IDs to your affiliate URLs.
# You can find provider IDs in the TMDB response (e.g., 9 = Amazon Prime, 350 = Apple TV)
AFFILIATE_LINKS = {
    9: "https://www.amazon.com/s?k=prime+video&tag=YOUR_AMAZON_TAG",       # Amazon Prime
    350: "https://tv.apple.com/?at=YOUR_APPLE_TAG",                        # Apple TV
    337: "https://www.disneyplus.com?cid=YOUR_DISNEY_AFFILIATE_ID",        # Disney Plus
    # Add more as you get accepted into affiliate programs!
}

async def fetch_trending_from_tmdb(pages: int = 3) -> List[Dict[str, Any]]:
    """Helper to fetch multiple pages of trending/popular movies from TMDB."""
    if not TMDB_API_KEY:
        # TMDB is required for trending data; return empty list when API key not configured
        return []

    cache_key = f"trending_pages_{pages}"
    cached_result = await cache_get(cache_key)
    if cached_result is not None:
        logger.info(f"Returning cached trending results for {pages} pages")
        return cached_result

    all_results = []
    async with tmdb_client_session() as client:
        # Fetch multiple pages concurrently to avoid sequential HTTP wait
        tasks = [
            client.get(
                "https://api.themoviedb.org/3/movie/popular",
                params={"api_key": TMDB_API_KEY, "page": page},
            )
            for page in range(1, pages + 1)
        ]
        responses = await asyncio.gather(*tasks, return_exceptions=True)
        for response in responses:
            if isinstance(response, httpx.Response) and response.status_code == 200:
                try:
                    data = response.json()
                    all_results.extend(data.get("results", []))
                except Exception as e:
                    logger.warning(f"Failed to parse TMDB page response: {e}")

    if not all_results:
        # No TMDB results available for trending; return empty list
        return []

    # Deduplicate by TMDB ID
    unique_results = {r['id']: r for r in all_results if r.get('id') is not None}.values()

    formatted = []
    for m in unique_results:
        genre_ids = m.get("genre_ids", [])
        genre_names = [TMDB_GENRES.get(gid, "Unknown") for gid in genre_ids]
        formatted.append({
            "id": m.get("id"),
            "name": m.get("title"),
            "year": _parse_release_year(m.get("release_date")),
            "description": m.get("overview"),
            "rating": round(m.get("vote_average", 0), 1),
            "poster_url": f"https://image.tmdb.org/t/p/w500{m.get('poster_path')}" if m.get("poster_path") else None,
            "genre": ", ".join(genre_names) if genre_names else "Movie",
            "category": "Trending",
            "box_office_millions": None
        })

    # Cache the formatted results for 30 minutes
    await cache_set(cache_key, formatted, expire=1800)
    return formatted

def select_tmdb_trailer(videos: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Pick the best available YouTube trailer from a TMDB video list."""
    youtube_videos = [
        video for video in videos
        if video.get("site") == "YouTube" and video.get("key")
    ]
    if not youtube_videos:
        return None

    official_trailer = next(
        (
            video for video in youtube_videos
            if video.get("type") == "Trailer" and video.get("official") is True
        ),
        None,
    )
    if official_trailer:
        return official_trailer

    trailer = next(
        (video for video in youtube_videos if video.get("type") == "Trailer"),
        None,
    )
    if trailer:
        return trailer

    return youtube_videos[0]


# --- TMDB helper utilities for TMDB-only recommendations ---
async def tmdb_search_movie(title: str, year: Optional[int] = None, limit: int = 5, client: Optional[httpx.AsyncClient] = None) -> List[Dict[str, Any]]:
    """Search TMDB for movies matching title (optionally year). Returns list of TMDB movie dicts."""
    if not TMDB_API_KEY:
        return []

    cache_key = indexed_cache_key("tmdb-search", {
        "title": title.strip().casefold(), "year": year, "limit": limit
    })
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached

    params = {"api_key": TMDB_API_KEY, "query": title, "page": 1}
    if year:
        params["primary_release_year"] = year

    async def _fetch(c):
        try:
            resp = await c.get("https://api.themoviedb.org/3/search/movie", params=params)
            if resp.status_code != 200:
                logger.warning("TMDB search returned status %s for title=%s", resp.status_code, title)
                return []
            results = resp.json().get("results", [])[:limit]
            await cache_set(cache_key, results, expire=86400)
            return results
        except Exception:
            logger.exception("TMDB search request failed for title=%s year=%s", title, year)
            return []

    async def operation():
        if client is not None:
            return await _fetch(client)
        async with tmdb_client_session() as session_client:
            return await _fetch(session_client)
    return await coalesced_tmdb_call(cache_key, operation)


def _format_tmdb_movie_entry(r: Dict[str, Any], category: str = "TMDB") -> Dict[str, Any]:
    return {
        "id": r.get("id"),
        "name": r.get("title"),
        "year": _parse_release_year(r.get("release_date")),
        "category": category,
        "genre": ", ".join([TMDB_GENRES.get(g, "Movie") for g in r.get("genre_ids", [])]) if r.get("genre_ids") else "Movie",
        "box_office_millions": None,
        "rating": round(r.get("vote_average", 0), 1),
        "description": r.get("overview"),
        "poster_url": f"https://image.tmdb.org/t/p/w500{r.get('poster_path')}" if r.get('poster_path') else None,
        "tmdb_popularity": r.get("popularity", 0.0),
        "tmdb_rank": r.get("vote_count", 0),
    }


async def tmdb_get_recommendations(tmdb_id: int, top_n: int = 10, client: Optional[httpx.AsyncClient] = None) -> List[Dict[str, Any]]:
    """Get TMDB recommendations for a TMDB movie ID and return formatted movie dicts."""
    if not TMDB_API_KEY:
        return []
    cache_key = indexed_cache_key("tmdb-recommendations", {"tmdb_id": tmdb_id, "top_n": top_n})
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached

    async def _fetch(c):
        try:
            resp = await c.get(f"https://api.themoviedb.org/3/movie/{tmdb_id}/recommendations", params={"api_key": TMDB_API_KEY, "page": 1})
            if resp.status_code != 200:
                logger.warning("TMDB recommendations returned status %s for id=%s", resp.status_code, tmdb_id)
                return []
            raw = resp.json().get("results", [])[:top_n]
            formatted = [_format_tmdb_movie_entry(r) for r in raw]
            await cache_set(cache_key, formatted, expire=86400)
            return formatted
        except Exception:
            logger.exception("Failed to fetch TMDB recommendations for id=%s", tmdb_id)
            return []

    async def operation():
        if client is not None:
            return await _fetch(client)
        async with tmdb_client_session() as session_client:
            return await _fetch(session_client)
    return await coalesced_tmdb_call(cache_key, operation)


async def tmdb_get_similar(tmdb_id: int, top_n: int = 10, client: Optional[httpx.AsyncClient] = None) -> List[Dict[str, Any]]:
    """Get TMDB similar movies for a TMDB movie ID and return formatted movie dicts."""
    if not TMDB_API_KEY:
        return []
    cache_key = indexed_cache_key("tmdb-similar", {"tmdb_id": tmdb_id, "top_n": top_n})
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached

    async def _fetch(c):
        try:
            resp = await c.get(f"https://api.themoviedb.org/3/movie/{tmdb_id}/similar", params={"api_key": TMDB_API_KEY, "page": 1})
            if resp.status_code != 200:
                logger.warning("TMDB similar returned status %s for id=%s", resp.status_code, tmdb_id)
                return []
            raw = resp.json().get("results", [])[:top_n]
            formatted = [_format_tmdb_movie_entry(r) for r in raw]
            await cache_set(cache_key, formatted, expire=86400)
            return formatted
        except Exception:
            logger.exception("Failed to fetch TMDB similar for id=%s", tmdb_id)
            return []

    async def operation():
        if client is not None:
            return await _fetch(client)
        async with tmdb_client_session() as session_client:
            return await _fetch(session_client)
    return await coalesced_tmdb_call(cache_key, operation)


async def tmdb_discover(
    genre_ids: Optional[List[int]] = None,
    year_min: Optional[int] = None,
    year_max: Optional[int] = None,
    rating_min: Optional[float] = None,
    sort_by: str = "popularity.desc",
    page: int = 1,
    limit: int = 20,
    client: Optional[httpx.AsyncClient] = None
) -> List[Dict[str, Any]]:
    """Discover movies using TMDB discover endpoint with filters."""
    if not TMDB_API_KEY:
        return []
    
    params: Dict[str, Any] = {
        "api_key": TMDB_API_KEY,
        "page": page,
        "sort_by": sort_by,
    }
    
    if genre_ids:
        params["with_genres"] = ",".join(map(str, genre_ids))
    if year_min:
        params["primary_release_date.gte"] = f"{year_min}-01-01"
    if year_max:
        params["primary_release_date.lte"] = f"{year_max}-12-31"
    if rating_min is not None:
        params["vote_average.gte"] = rating_min
    
    cache_params = {k: v for k, v in params.items() if k != "api_key"}
    cache_params["_limit"] = limit
    cache_key = indexed_cache_key("tmdb-discover", cache_params)
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached[:limit]

    async def _fetch(c):
        try:
            resp = await c.get("https://api.themoviedb.org/3/discover/movie", params=params)
            if resp.status_code != 200:
                logger.warning("TMDB discover returned status %s", resp.status_code)
                return []
            raw = resp.json().get("results", [])[:limit]
            formatted = [_format_tmdb_movie_entry(r) for r in raw]
            await cache_set(cache_key, formatted, expire=86400)
            return formatted
        except Exception:
            logger.exception("Failed to fetch TMDB discover")
            return []

    async def operation():
        if client is not None:
            return await _fetch(client)
        async with tmdb_client_session() as session_client:
            return await _fetch(session_client)
    return await coalesced_tmdb_call(cache_key, operation)


def convert_tmdb_to_content_format(tmdb_movie: Dict[str, Any]) -> Dict[str, Any]:
    """Convert TMDB movie format to the format expected by content functions."""
    genre_str = tmdb_movie.get("genre", "Movie")
    all_genres = [g.strip() for g in genre_str.split(",") if g.strip()]
    
    converted = {
        "name": tmdb_movie.get("name", ""),
        "year": tmdb_movie.get("year", 0),
        "category": tmdb_movie.get("category", "TMDB"),
        "genre": genre_str,
        "all_genres": all_genres,
        "box_office_millions": tmdb_movie.get("box_office_millions") or 0.0,
        "rating": tmdb_movie.get("rating", 0.0),
        "description": tmdb_movie.get("description"),
        "poster_url": tmdb_movie.get("poster_url"),
        "id": tmdb_movie.get("id"),
        "tmdb_popularity": tmdb_movie.get("tmdb_popularity", 0.0),
        "tmdb_rank": tmdb_movie.get("tmdb_rank", 0)
    }
    
    ensure_search_fields(converted)
    return converted


async def get_hybrid_recommendations(
    tmdb_id: Optional[int] = None,
    favorite_movies: Optional[List[Dict[str, Any]]] = None,
    genre_ids: Optional[List[int]] = None,
    year_min: Optional[int] = None,
    year_max: Optional[int] = None,
    rating_min: Optional[float] = None,
    limit: int = 20,
    tmdb_weight: float = 0.4,
    content_weight: float = 0.6
) -> List[Dict[str, Any]]:
    """
    Get hybrid recommendations combining TMDB data with content-based scoring.
    
    Strategy:
    1. Fetch strong candidate pool from TMDB (recommendations/similar/discover)
    2. Convert candidates to content function format
    3. Score with content-based functions
    4. Blend TMDB rank/popularity with content score
    5. Return re-ranked list
    
    Args:
        tmdb_id: Optional TMDB movie ID to base recommendations on
        favorite_movies: Optional list of user's favorite movies for personalization
        genre_ids: Optional genre IDs for discover endpoint
        year_min: Optional minimum year filter
        year_max: Optional maximum year filter
        rating_min: Optional minimum rating filter
        limit: Maximum number of recommendations to return
        tmdb_weight: Weight for TMDB popularity/rank (0.0-1.0)
        content_weight: Weight for content-based score (0.0-1.0)
        
    Returns:
        List of movie dicts with hybrid_score, tmdb_score, and content_score added
    """
    if not TMDB_API_KEY:
        logger.warning("TMDB API key not configured, returning empty hybrid recommendations")
        return []
    
    candidates = []
    seed_movie: Optional[Dict[str, Any]] = None

    async def _fetch_seed_movie(movie_id: int, c: httpx.AsyncClient) -> Optional[Dict[str, Any]]:
        try:
            resp = await c.get(f"https://api.themoviedb.org/3/movie/{movie_id}", params={"api_key": TMDB_API_KEY})
            if resp.status_code == 200:
                data = resp.json()
                genre_names = [g.get("name") for g in data.get("genres", []) if g.get("name")]
                return {
                    "id": data.get("id"),
                    "name": data.get("title", ""),
                    "year": _parse_release_year(data.get("release_date")),
                    "category": "TMDB",
                    "genre": ", ".join(genre_names) if genre_names else "Movie",
                    "box_office_millions": None,
                    "rating": round(data.get("vote_average", 0.0), 1),
                    "description": data.get("overview"),
                    "poster_url": f"https://image.tmdb.org/t/p/w500{data.get('poster_path')}" if data.get("poster_path") else None,
                    "tmdb_popularity": data.get("popularity", 0.0),
                    "tmdb_rank": data.get("vote_count", 0),
                }
        except Exception:
            logger.debug("Could not fetch seed movie details for id=%s", movie_id)
        return None

    # 1. Fetch candidate pool from TMDB concurrently
    async with tmdb_client_session(timeout=15.0) as client:
        discover_coro = tmdb_discover(
            genre_ids=genre_ids,
            year_min=year_min,
            year_max=year_max,
            rating_min=rating_min,
            sort_by="popularity.desc",
            page=1,
            limit=30,
            client=client
        )
        if tmdb_id:
            coros = [
                tmdb_get_recommendations(tmdb_id, top_n=15, client=client),
                tmdb_get_similar(tmdb_id, top_n=15, client=client),
                discover_coro,
            ]
            if not favorite_movies:
                coros.append(_fetch_seed_movie(tmdb_id, client))
            gathered = await asyncio.gather(*coros, return_exceptions=True)
            for idx, res in enumerate(gathered[:3]):
                if isinstance(res, list):
                    candidates.extend(res)
            if not favorite_movies and len(gathered) > 3 and isinstance(gathered[3], dict):
                seed_movie = gathered[3]
        else:
            discover_results = await discover_coro
            candidates.extend(discover_results)

    # Deduplicate by TMDB ID (exclude seed movie itself when tmdb_id is given)
    unique_candidates = {
        c.get("id"): c for c in candidates
        if c.get("id") and (tmdb_id is None or c.get("id") != tmdb_id)
    }.values()
    candidates_list = list(unique_candidates)

    if not candidates_list:
        return []

    # 2. Convert to content function format
    content_candidates = [convert_tmdb_to_content_format(c) for c in candidates_list]

    # 3. Score with content-based functions
    if favorite_movies:
        # Personalized scoring based on favorites
        scored = get_personalized_content_recommendations(
            favorite_movies=favorite_movies,
            candidate_movies=content_candidates,
            metric="weighted",
            limit=len(content_candidates)
        )
    elif tmdb_id:
        target_movie = (
            convert_tmdb_to_content_format(seed_movie)
            if seed_movie is not None
            else next((c for c in content_candidates if c.get("id") == tmdb_id), None)
        )
        if target_movie:
            scored = get_content_recommendations(
                target_movie=target_movie,
                candidate_movies=content_candidates,
                metric="weighted",
                limit=len(content_candidates)
            )
        else:
            # Fallback: score all candidates against each other
            scored = []
            for c in content_candidates:
                other_candidates = [m for m in content_candidates if m.get("id") != c.get("id")]
                if other_candidates:
                    avg_score = sum(compute_weighted_score(c, m) for m in other_candidates[:10]) / min(10, len(other_candidates))
                else:
                    avg_score = 0.5
                c_copy = c.copy()
                c_copy['similarity_score'] = round(avg_score, 4)
                c_copy['match_reason'] = "Content-based similarity"
                scored.append(c_copy)
    else:
        # No target, use popularity-based content scoring
        scored = []
        for c in content_candidates:
            c_copy = c.copy()
            # Use rating and genre diversity as content signals
            c_copy['similarity_score'] = round(c.get('rating', 0) / 10.0, 4)
            c_copy['match_reason'] = "Rating-based content score"
            scored.append(c_copy)
    
    # 4. Blend TMDB rank/popularity with content score
    final_results = []
    for movie in scored:
        tmdb_score = 0.0
        
        # Normalize TMDB popularity (log scale to handle outliers)
        popularity = movie.get("tmdb_popularity", 0.0)
        if popularity > 0:
            tmdb_score = min(1.0, math.log(popularity + 1) / math.log(1000))
        
        # Normalize TMDB vote count
        vote_count = movie.get("tmdb_rank", 0)
        if vote_count > 0:
            rank_score = min(1.0, math.log(vote_count + 1) / math.log(10000))
            tmdb_score = (tmdb_score + rank_score) / 2
        
        content_score = movie.get("similarity_score", 0.0)
        
        # Blend scores
        hybrid_score = (tmdb_score * tmdb_weight) + (content_score * content_weight)
        
        movie_copy = movie.copy()
        movie_copy['hybrid_score'] = round(hybrid_score, 4)
        movie_copy['tmdb_score'] = round(tmdb_score, 4)
        movie_copy['content_score'] = round(content_score, 4)
        final_results.append(movie_copy)
    
    # 5. Sort by hybrid score and return
    final_results.sort(
        key=lambda x: (x['hybrid_score'], x.get('rating', 0.0), x.get('tmdb_popularity', 0.0)),
        reverse=True
    )
    
    return final_results[:limit]

async def get_person_id(name: str) -> Optional[int]:
    """Get TMDB person ID from name"""
    normalized = name.strip().lower()
    if not normalized or not TMDB_API_KEY:
        return None
    cache_key = f"person_id_{normalized}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached

    async def operation():
        async with tmdb_client_session() as client:
            try:
                response = await client.get(
                    "https://api.themoviedb.org/3/search/person",
                    params={"api_key": TMDB_API_KEY, "query": name.strip()}
                )
                if response.status_code == 200:
                    data = response.json()
                    results = data.get("results", [])
                    if results:
                        person_id = results[0].get("id")
                        if person_id is not None:
                            await cache_set(cache_key, person_id, expire=86400 * 7)
                        return person_id
            except Exception as e:
                logger.warning(f"Failed to get person ID for {name}: {e}")
        return None

    return await coalesced_tmdb_call(cache_key, operation)


def extract_filters_from_text(text: str) -> Dict[str, Any]:
    """Simple rule-based filter extraction from text"""
    filters: Dict[str, Any] = {}
    if not text or not text.strip():
        return filters

    text_lower = text.lower()

    # Extract genres using word boundaries to avoid substring false positives
    genre_keywords = {name.lower(): name for name in TMDB_GENRES.values()}
    genre_keywords["sci-fi"] = "Sci-Fi"
    genre_keywords["scifi"] = "Sci-Fi"
    genre_keywords["science fiction"] = "Sci-Fi"

    genres = []
    for keyword, genre_name in genre_keywords.items():
        if re.search(rf"\b{re.escape(keyword)}\b", text_lower):
            if genre_name not in genres:
                genres.append(genre_name)

    if genres:
        filters["genres"] = genres

    # Extract years
    year_pattern = r'\b(19[0-9]{2}|20[0-9]{2})\b'
    years = re.findall(year_pattern, text)
    if years:
        years_int = [int(y) for y in years]
        if len(years_int) == 1:
            filters["year_min"] = years_int[0]
            filters["year_max"] = years_int[0]
        else:
            filters["year_min"] = min(years_int)
            filters["year_max"] = max(years_int)

    # Extract rating safely
    rating_pattern = r'rating\s*(?:above|over|>|>=)\s*(\d+(?:\.\d+)?)'
    rating_match = re.search(rating_pattern, text_lower)
    if rating_match:
        filters["rating_min"] = float(rating_match.group(1))

    # Extract cast / director mentions
    cast_match = re.search(r'(?:starring|with|featuring)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)', text)
    if cast_match:
        filters["cast"] = cast_match.group(1)

    director_match = re.search(r'(?:directed by|director)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)', text, re.IGNORECASE)
    if director_match:
        filters["director"] = director_match.group(1)

    # Preserve plain title/keyword search when no structured filters matched
    if not filters:
        filters["query"] = text.strip()

    return filters

def get_user_preferences(user_ip: str) -> Dict[str, Any]:
    """Get or initialize user preferences for content-based filtering."""
    prefs = cache.get(f"prefs_{user_ip}")
    if prefs is None:
        prefs = {
            "viewed_movies": set(),  # (name, year) tuples
            "liked_genres": set(),
            "liked_categories": set(),
            "rating_preference": 7.0,  # Default preference
            "year_range": {"min": 1980, "max": 2024},
            "favorite_movies": [],  # List of movie dicts
        }
    return prefs

def save_user_preferences(user_ip: str, prefs: Dict[str, Any]) -> None:
    """Save user preferences to disk cache."""
    cache.set(f"prefs_{user_ip}", prefs, expire=86400 * 30)

def update_user_preferences_from_favorites(user_ip: str) -> None:
    """Update user preferences based on their favorite movies."""
    with _get_user_state_lock(user_ip):
        prefs = get_user_preferences(user_ip)
        fav_keys = get_user_favorite_keys(user_ip)
        prefs["viewed_movies"] = {(name, year) for name, year in fav_keys}
        save_user_preferences(user_ip, prefs)


async def async_get_user_preferences(user_ip: str) -> Dict[str, Any]:
    return await asyncio.to_thread(get_user_preferences, user_ip)


async def async_update_user_preferences_from_favorites(user_ip: str) -> None:
    await asyncio.to_thread(update_user_preferences_from_favorites, user_ip)






@app.api_route("/ping", methods=["GET", "HEAD"])
async def ping():
    """Ultra-lightweight endpoint for keep-alive services."""
    return "pong"

# Root endpoint
@app.api_route("/", methods=["GET", "HEAD"])
@limiter.limit("60/minute")
async def root(request: Request):
    """API root endpoint with basic information."""
    await async_refresh_favorites_state()
    return {
        "message": "Movie Recommender API",
        "version": "1.0.0",
        "docs": "/docs",
        "redoc": "/redoc",
        "favorites_count": len(get_favorite_entries())
    }

@app.get("/sitemap.xml")
async def generate_sitemap():
    """
    Dynamically generates a sitemap.xml for Google to crawl.
    """
    # Frontend base URL (from allowed origins config)
    base_url = "https://cine-craft-box.lovable.app"
    
    # Popular movie IDs to seed the sitemap
    # In production, query your database for all movie IDs
    movie_ids = [550, 157336, 27205, 299536, 634649]  # Fight Club, Interstellar, Inception, Avengers, Dune
    
    # Build the XML structure
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    
    # Add homepage
    xml += f'  <url>\n    <loc>{base_url}/</loc>\n    <priority>1.0</priority>\n  </url>\n'
    
    # Add movie pages
    # Update the path if your frontend uses a different structure (e.g., /movies/{id} or /details/{id})
    for movie_id in movie_ids:
        xml += f'  <url>\n    <loc>{base_url}/movie/{movie_id}</loc>\n    <priority>0.8</priority>\n  </url>\n'
    
    xml += '</urlset>'
    
    # Return as XML
    return Response(content=xml, media_type="application/xml")

# --- TV SERIES API ---
class Season(BaseModel):
    season_number: int
    episode_count: int
    name: str
    overview: Optional[str] = None
    poster_url: Optional[str] = None
    air_date: Optional[str] = None

class Episode(BaseModel):
    id: int
    episode_number: int
    season_number: int
    name: str
    overview: Optional[str] = None
    still_url: Optional[str] = None
    air_date: Optional[str] = None
    runtime: Optional[int] = None
    vote_average: Optional[float] = None

class TVSeriesResponse(BaseModel):
    id: int
    name: str
    original_name: Optional[str] = None
    overview: Optional[str] = None
    genres: List[str] = Field(default_factory=list)
    first_air_date: Optional[str] = None
    last_air_date: Optional[str] = None
    number_of_seasons: int = 0
    number_of_episodes: int = 0
    status: Optional[str] = None
    rating: float = 0.0
    poster_url: Optional[str] = None
    backdrop_url: Optional[str] = None
    seasons: List[Season] = Field(default_factory=list)
    credits: Optional[Dict[str, Any]] = None
    streaming_providers: Optional[Dict[str, Any]] = None
    similar: Optional[List[Dict[str, Any]]] = None
    recommendations: Optional[List[Dict[str, Any]]] = None

class TVSeriesSearchResponse(BaseModel):
    search_results: List[TVSeriesResponse]
    recommendations: List[TVSeriesResponse] = Field(default_factory=list)
    total_results: int
    source: str = "TMDB"

class EpisodeStreamResponse(BaseModel):
    series_id: int
    season_number: int
    episode_number: int
    stream_url: str
    provider: str
    fallback_stream_url: Optional[str] = None
    fallback_provider: Optional[str] = None


class TVFavoriteRequest(BaseModel):
    id: int = Field(..., ge=1)
    name: str = Field(..., min_length=1, max_length=200)


class TVRecommendationItem(BaseModel):
    series: TVSeriesResponse
    similarity_score: float
    match_reason: str


class TVRecommendationsResponse(BaseModel):
    recommendations: List[TVRecommendationItem]
    based_on: Dict[str, Any]
    total_available: int


def get_user_tv_favorites(user_ip: str) -> List[Dict[str, Any]]:
    """Get favorite TV series entries ({id, name}) for a specific user IP."""
    return cache.get(f"tv_favs_{user_ip}", [])


def add_user_tv_favorite(user_ip: str, series_id: int, name: str) -> bool:
    """Add a favorite TV series for a specific user IP. Returns True if newly added."""
    clean_name = name.strip()
    with _get_user_state_lock(user_ip):
        favs = list(get_user_tv_favorites(user_ip))
        if any(item.get("id") == series_id for item in favs):
            return False
        favs.append({"id": series_id, "name": clean_name})
        cache.set(f"tv_favs_{user_ip}", favs, expire=86400 * 30)
        return True


def remove_user_tv_favorite(user_ip: str, series_id: Optional[int] = None, name: Optional[str] = None) -> bool:
    """Remove a favorite TV series by ID or name (case-insensitive)."""
    norm_name = name.strip().lower() if name else None
    with _get_user_state_lock(user_ip):
        favs = list(get_user_tv_favorites(user_ip))
        updated = [
            item for item in favs
            if not (
                (series_id is not None and item.get("id") == series_id)
                or (norm_name is not None and str(item.get("name", "")).strip().lower() == norm_name)
            )
        ]
        if len(updated) == len(favs):
            return False
        cache.set(f"tv_favs_{user_ip}", updated, expire=86400 * 30)
        return True


async def async_get_user_tv_favorites(user_ip: str) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(get_user_tv_favorites, user_ip)


async def async_add_user_tv_favorite(user_ip: str, series_id: int, name: str) -> bool:
    return await asyncio.to_thread(add_user_tv_favorite, user_ip, series_id, name)


async def async_remove_user_tv_favorite(user_ip: str, series_id: Optional[int] = None, name: Optional[str] = None) -> bool:
    return await asyncio.to_thread(remove_user_tv_favorite, user_ip, series_id, name)


def _tmdb_image(path: Optional[str], size: str = "w500") -> Optional[str]:
    return f"https://image.tmdb.org/t/p/{size}{path}" if path else None


def _tv_genres(item: Dict[str, Any]) -> List[str]:
    values = item.get("genres")
    if values:
        if isinstance(values[0], dict):
            return [str(value.get("name")) for value in values if value.get("name")]
        return [TMDB_TV_GENRES.get(value, "Unknown") for value in values]
    genre_ids = item.get("genre_ids", [])
    return [TMDB_TV_GENRES.get(value, "Unknown") for value in genre_ids]


def _format_tv_summary(item: Dict[str, Any], *, include_details: bool = False) -> Dict[str, Any]:
    result = {
        "id": item.get("id"),
        "name": item.get("name", ""),
        "original_name": item.get("original_name"),
        "overview": item.get("overview"),
        "genres": _tv_genres(item),
        "first_air_date": item.get("first_air_date"),
        "last_air_date": item.get("last_air_date"),
        "number_of_seasons": item.get("number_of_seasons", 0) or 0,
        "number_of_episodes": item.get("number_of_episodes", 0) or 0,
        "status": item.get("status"),
        "rating": round(float(item.get("vote_average") or 0), 1),
        "poster_url": _tmdb_image(item.get("poster_path")),
        "backdrop_url": _tmdb_image(item.get("backdrop_path"), "w1280"),
    }
    if include_details:
        result["seasons"] = [_format_season(season) for season in item.get("seasons", [])]
        credits = item.get("credits") or {}
        result["credits"] = {
            "cast": credits.get("cast", [])[:20],
            "crew": credits.get("crew", [])[:20],
        }
        result["streaming_providers"] = (item.get("watch/providers") or {}).get("results", {})
    return result


def _format_season(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "season_number": item.get("season_number", 0),
        "episode_count": item.get("episode_count", 0) or 0,
        "name": item.get("name") or f"Season {item.get('season_number', 0)}",
        "overview": item.get("overview"),
        "poster_url": _tmdb_image(item.get("poster_path")),
        "air_date": item.get("air_date"),
    }


def _format_episode(item: Dict[str, Any], season_number: int) -> Dict[str, Any]:
    return {
        "id": item.get("id"),
        "episode_number": item.get("episode_number", 0),
        "season_number": season_number,
        "name": item.get("name") or f"Episode {item.get('episode_number', 0)}",
        "overview": item.get("overview"),
        "still_url": _tmdb_image(item.get("still_path")),
        "air_date": item.get("air_date"),
        "runtime": item.get("runtime"),
        "vote_average": round(float(item.get("vote_average") or 0), 1),
    }


async def _tmdb_tv_get(path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not TMDB_API_KEY:
        raise HTTPException(status_code=503, detail="TMDB integration is not configured")
    request_params = {"api_key": TMDB_API_KEY, **(params or {})}
    try:
        async with tmdb_client_session() as client:
            response = await client.get(f"https://api.themoviedb.org/3{path}", params=request_params)
    except httpx.RequestError:
        logger.exception("TMDB TV request failed: %s", path)
        raise HTTPException(status_code=502, detail="Failed to reach TMDB")
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="TV series not found on TMDB")
    if response.status_code != 200:
        logger.warning("TMDB TV request returned %s for %s", response.status_code, path)
        raise HTTPException(status_code=502, detail="TMDB TV request failed")
    try:
        return response.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="Invalid response from TMDB")


async def _fetch_tv_season(series_id: int, season_number: int) -> Dict[str, Any]:
    cache_key = f"tv-season:v2:{series_id}:{season_number}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached
    data = await _tmdb_tv_get(f"/tv/{series_id}/season/{season_number}")
    data["episodes"] = [_format_episode(ep, season_number) for ep in data.get("episodes", [])]
    await cache_set(cache_key, data, expire=86400)
    return data


@app.get("/api/tv/trending", response_model=List[TVSeriesResponse])
@limiter.limit("20/minute")
async def get_trending_tv(request: Request, genre: Optional[str] = Query(None)):
    params: Dict[str, Any] = {"page": 1}
    if genre:
        genre_id = GENRE_NAME_TO_TV_ID.get(genre.strip().lower())
        if genre_id:
            params["with_genres"] = genre_id
    cache_key = indexed_cache_key("tv-trending", params)
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached
    data = await _tmdb_tv_get("/discover/tv", {**params, "sort_by": "popularity.desc"})
    result = [_format_tv_summary(item) for item in data.get("results", [])[:20]]
    await cache_set(cache_key, result, expire=1800)
    return result


@app.get("/api/tv/search", response_model=TVSeriesSearchResponse)
@limiter.limit("30/minute")
async def search_tv_series(
    request: Request,
    query: Optional[str] = Query(None, max_length=100),
    genres: Optional[str] = Query(None),
    year_min: Optional[int] = Query(None, ge=1900, le=2100),
    year_max: Optional[int] = Query(None, ge=1900, le=2100),
    rating_min: Optional[float] = Query(None, ge=0, le=10),
    rating_max: Optional[float] = Query(None, ge=0, le=10),
    sort_by: str = Query("popularity.desc"),
):
    if year_min and year_max and year_min > year_max:
        raise HTTPException(status_code=422, detail="year_min must not exceed year_max")
    if rating_min is not None and rating_max is not None and rating_min > rating_max:
        raise HTTPException(status_code=422, detail="rating_min must not exceed rating_max")
    genre_ids = [GENRE_NAME_TO_TV_ID[g.strip().lower()] for g in (genres or "").split(",") if g.strip().lower() in GENRE_NAME_TO_TV_ID]
    params: Dict[str, Any] = {"page": 1, "include_adult": False}
    if query and query.strip():
        path = "/search/tv"
        params["query"] = query.strip()
    else:
        path = "/discover/tv"
        if genre_ids: params["with_genres"] = ",".join(map(str, genre_ids))
        if year_min: params["first_air_date.gte"] = f"{year_min}-01-01"
        if year_max: params["first_air_date.lte"] = f"{year_max}-12-31"
        if rating_min is not None: params["vote_average.gte"] = rating_min
        if rating_max is not None: params["vote_average.lte"] = rating_max
        params["sort_by"] = sort_by
    cache_key = indexed_cache_key("tv-search", {"path": path, **params})
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached
    data = await _tmdb_tv_get(path, params)
    results = [_format_tv_summary(item) for item in data.get("results", [])[:20]]
    payload = {"search_results": results, "recommendations": [], "total_results": data.get("total_results", len(results)), "source": "TMDB"}
    await cache_set(cache_key, payload, expire=3600)
    return payload


def _extract_creator_names(raw_creators: Any) -> Set[str]:
    names: Set[str] = set()
    for item in raw_creators or []:
        if isinstance(item, dict) and item.get("name"):
            names.add(str(item["name"]).strip().lower())
        elif isinstance(item, str) and item.strip():
            names.add(item.strip().lower())
    return names


def compute_tv_similarity(
    seed_features: Dict[str, Any],
    candidate_features: Dict[str, Any],
    candidate_rating: float = 0.0,
) -> tuple[float, str]:
    """Compute content similarity between a seed TV series and a candidate using get_tv_features()."""
    seed_genres = {str(g).lower() for g in seed_features.get("genres", set()) if g}
    cand_genres = {str(g).lower() for g in candidate_features.get("genres", set()) if g}
    if seed_genres and cand_genres:
        genre_sim = len(seed_genres & cand_genres) / len(seed_genres | cand_genres)
    else:
        genre_sim = 0.0

    seed_actors = {str(a).lower() for a in seed_features.get("actors", set()) if a}
    cand_actors = {str(a).lower() for a in candidate_features.get("actors", set()) if a}
    actor_sim = (len(seed_actors & cand_actors) / len(seed_actors | cand_actors)) if (seed_actors and cand_actors) else 0.0

    seed_creators = _extract_creator_names(seed_features.get("director"))
    cand_creators = _extract_creator_names(candidate_features.get("director"))
    creator_sim = (len(seed_creators & cand_creators) / len(seed_creators | cand_creators)) if (seed_creators and cand_creators) else 0.0

    seed_year = seed_features.get("year") or 0
    cand_year = candidate_features.get("year") or 0
    year_sim = max(0.0, 1.0 - abs(seed_year - cand_year) / 30.0) if (seed_year and cand_year) else 0.5

    rating_sim = min(1.0, max(0.0, float(candidate_rating or 0.0) / 10.0))

    # Allocate weight dynamically to available metadata so summary-only TMDB candidates remain comparable.
    if seed_actors or seed_creators:
        score = (genre_sim * 0.50) + (actor_sim * 0.15) + (creator_sim * 0.15) + (year_sim * 0.10) + (rating_sim * 0.10)
    else:
        score = (genre_sim * 0.65) + (year_sim * 0.20) + (rating_sim * 0.15)

    reasons = []
    overlap_genres = sorted(seed_genres & cand_genres)
    if overlap_genres:
        reasons.append(f"Shared genres ({', '.join(g.title() for g in overlap_genres[:2])})")
    if seed_creators & cand_creators:
        reasons.append("Same creator")
    if seed_actors & cand_actors:
        reasons.append("Shared cast")
    if not reasons:
        reasons.append("TMDB & TV attribute match")
    return round(score, 4), "; ".join(reasons)


def _format_tv_candidate(item: Dict[str, Any]) -> Dict[str, Any]:
    summary = _format_tv_summary(item)
    summary["tmdb_popularity"] = float(item.get("popularity") or 0.0)
    summary["tmdb_rank"] = int(item.get("vote_count") or 0)
    return summary


async def _fetch_tv_seed_with_details(series_id: int) -> Optional[Dict[str, Any]]:
    cache_key = f"tv-details:v2:{series_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        data = await _tmdb_tv_get(f"/tv/{series_id}", {"append_to_response": "credits,watch/providers"})
        formatted = _format_tv_summary(data, include_details=True)
        await cache_set(cache_key, formatted, expire=86400)
        return formatted
    except HTTPException:
        return None


@app.get("/api/tv/favorites", response_model=List[TVSeriesResponse])
@limiter.limit("20/minute")
async def get_tv_favorites(request: Request):
    user_ip = get_client_ip(request)
    favs = await async_get_user_tv_favorites(user_ip)
    if not favs:
        return []
    if not TMDB_API_KEY:
        return [TVSeriesResponse(id=item["id"], name=item["name"]) for item in favs]
    details = await asyncio.gather(
        *(_fetch_tv_seed_with_details(item["id"]) for item in favs[:20]),
        return_exceptions=True,
    )
    results = []
    for item, detail in zip(favs[:20], details):
        if isinstance(detail, dict):
            results.append(TVSeriesResponse(**detail))
        else:
            results.append(TVSeriesResponse(id=item["id"], name=item["name"]))
    return results


@app.post("/api/tv/favorites", response_model=Dict[str, str])
@limiter.limit("15/minute")
async def add_tv_favorite(request: Request, favorite: TVFavoriteRequest):
    user_ip = get_client_ip(request)
    added = await async_add_user_tv_favorite(user_ip, favorite.id, favorite.name)
    return {"message": "Added TV series to favorites" if added else "Already in TV favorites"}


@app.delete("/api/tv/favorites", response_model=Dict[str, str])
@limiter.limit("15/minute")
async def delete_tv_favorite(
    request: Request,
    series_id: Optional[int] = Query(None, ge=1),
    name: Optional[str] = Query(None),
    favorite: Optional[TVFavoriteRequest] = None,
):
    if favorite is not None:
        series_id = favorite.id
        name = favorite.name
    if series_id is None and (not name or not name.strip()):
        raise HTTPException(status_code=422, detail="series_id or name is required")
    user_ip = get_client_ip(request)
    removed = await async_remove_user_tv_favorite(user_ip, series_id=series_id, name=name)
    if not removed:
        raise HTTPException(status_code=404, detail="TV series not found in favorites")
    return {"message": "Removed TV series from favorites"}


@app.get("/api/tv/recommendations/hybrid", response_model=TVRecommendationsResponse)
@limiter.limit("20/minute")
async def get_hybrid_tv_recommendations(
    request: Request,
    series_id: Optional[int] = Query(None, ge=1, description="Seed TMDB TV series ID"),
    genres: Optional[str] = Query(None, description="Comma-separated TV genre names"),
    year_min: Optional[int] = Query(None, ge=1900, le=2100),
    year_max: Optional[int] = Query(None, ge=1900, le=2100),
    rating_min: Optional[float] = Query(None, ge=0.0, le=10.0),
    limit: int = Query(10, ge=1, le=30),
    tmdb_weight: float = Query(0.4, ge=0.0, le=1.0),
    content_weight: float = Query(0.6, ge=0.0, le=1.0),
):
    """Hybrid TV recommendations blending TMDB signals with get_tv_features() similarity."""
    if year_min is not None and year_max is not None and year_min > year_max:
        raise HTTPException(status_code=422, detail="year_min cannot be greater than year_max")
    if not TMDB_API_KEY:
        raise HTTPException(status_code=503, detail="TMDB integration is not configured")

    user_ip = get_client_ip(request)
    user_favs = await async_get_user_tv_favorites(user_ip)
    genre_list = [g.strip() for g in genres.split(",") if g.strip()] if genres else []
    genre_ids = [GENRE_NAME_TO_TV_ID[g.lower()] for g in genre_list if g.lower() in GENRE_NAME_TO_TV_ID]

    cache_key = indexed_cache_key("tv-hybrid-recommendations", {
        "series_id": series_id,
        "genres": genre_list,
        "genre_ids": genre_ids,
        "year_min": year_min,
        "year_max": year_max,
        "rating_min": rating_min,
        "limit": limit,
        "tmdb_weight": tmdb_weight,
        "content_weight": content_weight,
        "fav_ids": sorted(item["id"] for item in user_favs),
    })
    cached = await cache_get(cache_key)
    if cached is not None:
        return TVRecommendationsResponse.model_validate(cached)

    if genre_list and not genre_ids:
        return TVRecommendationsResponse(
            recommendations=[],
            based_on={"series_id": series_id, "genres": genre_list, "favorites_count": len(user_favs)},
            total_available=0,
        )

    discover_params: Dict[str, Any] = {"page": 1, "sort_by": "popularity.desc", "include_adult": False}
    if genre_ids:
        discover_params["with_genres"] = ",".join(map(str, genre_ids))
    if year_min:
        discover_params["first_air_date.gte"] = f"{year_min}-01-01"
    if year_max:
        discover_params["first_air_date.lte"] = f"{year_max}-12-31"
    if rating_min is not None:
        discover_params["vote_average.gte"] = rating_min

    coros: List[Any] = [_tmdb_tv_get("/discover/tv", discover_params)]
    seed_ids: List[int] = [series_id] if series_id is not None else [item["id"] for item in user_favs[:3]]
    for sid in seed_ids:
        coros.append(_fetch_tv_seed_with_details(sid))
        coros.append(_tmdb_tv_get(f"/tv/{sid}/recommendations", {"page": 1}))
        coros.append(_tmdb_tv_get(f"/tv/{sid}/similar", {"page": 1}))

    gathered = await asyncio.gather(*coros, return_exceptions=True)
    discover_resp = gathered[0]
    raw_candidates: List[Dict[str, Any]] = []
    if isinstance(discover_resp, dict):
        raw_candidates.extend(discover_resp.get("results", []))

    seed_feature_sets: List[Dict[str, Any]] = []
    idx = 1
    for _sid in seed_ids:
        seed_detail = gathered[idx]
        rec_resp = gathered[idx + 1]
        sim_resp = gathered[idx + 2]
        idx += 3
        if isinstance(seed_detail, dict):
            seed_feature_sets.append(get_tv_features(seed_detail))
        if isinstance(rec_resp, dict):
            raw_candidates.extend(rec_resp.get("results", []))
        if isinstance(sim_resp, dict):
            raw_candidates.extend(sim_resp.get("results", []))

    excluded_ids = set(seed_ids) | {item["id"] for item in user_favs}
    unique_candidates: Dict[int, Dict[str, Any]] = {}
    for raw in raw_candidates:
        cid = raw.get("id")
        if not cid or cid in excluded_ids or cid in unique_candidates:
            continue
        unique_candidates[cid] = _format_tv_candidate(raw)

    scored_items: List[Dict[str, Any]] = []
    for cand in unique_candidates.values():
        cand_features = get_tv_features(cand)
        if seed_feature_sets:
            best_content_score = -1.0
            best_reason = "TV attribute match"
            for s_feat in seed_feature_sets:
                c_score, c_reason = compute_tv_similarity(s_feat, cand_features, cand.get("rating", 0.0))
                if c_score > best_content_score:
                    best_content_score = c_score
                    best_reason = c_reason
        else:
            best_content_score = round(min(1.0, float(cand.get("rating", 0.0)) / 10.0), 4)
            best_reason = "Rating & popularity pick"

        pop = cand.get("tmdb_popularity", 0.0)
        tmdb_score = min(1.0, math.log(pop + 1) / math.log(1000)) if pop > 0 else 0.0
        votes = cand.get("tmdb_rank", 0)
        if votes > 0:
            tmdb_score = (tmdb_score + min(1.0, math.log(votes + 1) / math.log(10000))) / 2

        hybrid_score = round((tmdb_score * tmdb_weight) + (best_content_score * content_weight), 4)
        scored_items.append({
            "series": cand,
            "similarity_score": hybrid_score,
            "match_reason": f"Hybrid: TMDB {tmdb_score:.2f} + Content {best_content_score:.2f} ({best_reason})",
        })

    scored_items.sort(
        key=lambda x: (x["similarity_score"], x["series"].get("rating", 0.0), x["series"].get("tmdb_popularity", 0.0)),
        reverse=True,
    )

    response = TVRecommendationsResponse(
        recommendations=[
            TVRecommendationItem(
                series=TVSeriesResponse(**item["series"]),
                similarity_score=item["similarity_score"],
                match_reason=item["match_reason"],
            )
            for item in scored_items[:limit]
        ],
        based_on={
            "series_id": series_id,
            "genres": genre_list,
            "year_range": {"min": year_min, "max": year_max},
            "rating_min": rating_min,
            "weights": {"tmdb": tmdb_weight, "content": content_weight},
            "favorites_count": len(user_favs),
        },
        total_available=len(scored_items),
    )
    await cache_set(cache_key, response.model_dump(), expire=1800)
    return response


@app.get("/api/tv/recommendations/personalized", response_model=TVRecommendationsResponse)
@limiter.limit("20/minute")
async def get_personalized_tv_recommendations(
    request: Request,
    limit: int = Query(10, ge=1, le=30),
    include_viewed: bool = Query(False, description="Include TV series already in user's TV favorites"),
):
    """Personalized TV recommendations scored from the user's TV favorites via get_tv_features()."""
    if not TMDB_API_KEY:
        raise HTTPException(status_code=503, detail="TMDB integration is not configured")

    user_ip = get_client_ip(request)
    user_favs = await async_get_user_tv_favorites(user_ip)

    if not user_favs:
        fallback_key = f"tv_personalized_no_favs_{limit}_v1"
        cached_fallback = await cache_get(fallback_key)
        if cached_fallback is not None:
            return TVRecommendationsResponse.model_validate(cached_fallback)
        top_tv = await _tmdb_tv_get("/tv/top_rated", {"page": 1})
        items = []
        for raw in top_tv.get("results", [])[:limit]:
            formatted = _format_tv_summary(raw)
            items.append(TVRecommendationItem(
                series=TVSeriesResponse(**formatted),
                similarity_score=round(float(formatted.get("rating", 0.0)) / 10.0, 4),
                match_reason="Popular on TMDB (no TV favorites yet)",
            ))
        resp = TVRecommendationsResponse(
            recommendations=items,
            based_on={"source": "tmdb_popular", "favorites_count": 0},
            total_available=len(items),
        )
        await cache_set(fallback_key, resp.model_dump(), expire=1800)
        return resp

    sorted_favs = sorted(user_favs, key=lambda item: (str(item.get("name", "")).lower(), item["id"]))
    cache_key = indexed_cache_key("tv-personalized-recommendations", {
        "fav_ids": [item["id"] for item in sorted_favs],
        "limit": limit,
        "include_viewed": include_viewed,
    })
    cached = await cache_get(cache_key)
    if cached is not None:
        return TVRecommendationsResponse.model_validate(cached)

    seed_tasks = []
    for fav in sorted_favs[:5]:
        sid = fav["id"]
        seed_tasks.append(_fetch_tv_seed_with_details(sid))
        seed_tasks.append(_tmdb_tv_get(f"/tv/{sid}/recommendations", {"page": 1}))
        seed_tasks.append(_tmdb_tv_get(f"/tv/{sid}/similar", {"page": 1}))

    gathered = await asyncio.gather(*seed_tasks, return_exceptions=True)
    seed_feature_sets: List[tuple[str, Dict[str, Any]]] = []
    raw_candidates: List[Dict[str, Any]] = []
    fav_id_set = {item["id"] for item in user_favs}

    for i in range(0, len(gathered), 3):
        detail = gathered[i]
        rec_resp = gathered[i + 1]
        sim_resp = gathered[i + 2]
        if isinstance(detail, dict):
            seed_feature_sets.append((detail.get("name", ""), get_tv_features(detail)))
            if include_viewed:
                raw_candidates.append(detail)
        if isinstance(rec_resp, dict):
            raw_candidates.extend(rec_resp.get("results", []))
        if isinstance(sim_resp, dict):
            raw_candidates.extend(sim_resp.get("results", []))

    if not raw_candidates:
        discover_resp = await _tmdb_tv_get("/discover/tv", {"page": 1, "sort_by": "popularity.desc"})
        raw_candidates.extend(discover_resp.get("results", []))

    unique_candidates: Dict[int, Dict[str, Any]] = {}
    for raw in raw_candidates:
        cid = raw.get("id")
        if not cid or cid in unique_candidates:
            continue
        if not include_viewed and cid in fav_id_set:
            continue
        unique_candidates[cid] = _format_tv_candidate(raw)

    scored_items: List[Dict[str, Any]] = []
    for cid, cand in unique_candidates.items():
        if include_viewed and cid in fav_id_set:
            score, reason = 1.0, "Already in your TV favorites"
        elif seed_feature_sets:
            cand_features = get_tv_features(cand)
            score = -1.0
            reason = "TV attribute match"
            for fav_name, s_feat in seed_feature_sets:
                s_score, s_reason = compute_tv_similarity(s_feat, cand_features, cand.get("rating", 0.0))
                if s_score > score:
                    score = s_score
                    reason = f"{s_reason} (similar to '{fav_name}')" if fav_name else s_reason
        else:
            score = round(min(1.0, float(cand.get("rating", 0.0)) / 10.0), 4)
            reason = "TMDB recommendation"
        scored_items.append({
            "series": cand,
            "similarity_score": round(score, 4),
            "match_reason": reason,
        })

    scored_items.sort(
        key=lambda x: (x["similarity_score"], x["series"].get("rating", 0.0), x["series"].get("tmdb_popularity", 0.0)),
        reverse=True,
    )

    response = TVRecommendationsResponse(
        recommendations=[
            TVRecommendationItem(
                series=TVSeriesResponse(**item["series"]),
                similarity_score=item["similarity_score"],
                match_reason=item["match_reason"],
            )
            for item in scored_items[:limit]
        ],
        based_on={
            "source": "hybrid_tv_tmdb_content",
            "favorites_count": len(user_favs),
            "candidate_pool_size": len(unique_candidates),
        },
        total_available=len(scored_items),
    )
    await cache_set(cache_key, response.model_dump(), expire=1800)
    return response


@app.get("/api/tv/{series_id}", response_model=TVSeriesResponse)
@limiter.limit("30/minute")
async def get_tv_series_details(request: Request, series_id: int = Path(..., ge=1)):
    cache_key = f"tv-details:v2:{series_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached
    data = await _tmdb_tv_get(f"/tv/{series_id}", {"append_to_response": "credits,watch/providers"})
    result = _format_tv_summary(data, include_details=True)
    await cache_set(cache_key, result, expire=86400)
    return result


@app.get("/api/tv/{series_id}/stream", response_model=EpisodeStreamResponse)
@limiter.limit("30/minute")
async def get_tv_stream(request: Request, series_id: int = Path(..., ge=1)):
    """Return the series-level player URL used by the frontend.

    Episode playback should use the season/episode stream endpoint below.
    Includes Nontongo.win as a secondary fallback option if VidLink fails.
    """
    return EpisodeStreamResponse(
        series_id=series_id,
        season_number=0,
        episode_number=0,
        stream_url=f"https://vidlink.pro/tv/{series_id}",
        provider="VidLink",
        fallback_stream_url=f"https://nontongo.win/tv/{series_id}/1/1",
        fallback_provider="Nontongo.win"
    )

@app.get("/api/tv/{series_id}/seasons", response_model=List[Season])
@limiter.limit("30/minute")
async def get_tv_seasons(request: Request, series_id: int = Path(..., ge=1)):
    cache_key = f"tv-details:v2:{series_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return [Season(**s) for s in cached.get("seasons", [])]
    details = await _tmdb_tv_get(f"/tv/{series_id}", {"append_to_response": "credits,watch/providers"})
    formatted = _format_tv_summary(details, include_details=True)
    await cache_set(cache_key, formatted, expire=86400)
    return [Season(**s) for s in formatted.get("seasons", [])]


@app.get("/api/tv/{series_id}/season/{season_number}", response_model=Dict[str, Any])
@limiter.limit("30/minute")
async def get_tv_season(request: Request, series_id: int = Path(..., ge=1), season_number: int = Path(..., ge=0)):
    return await _fetch_tv_season(series_id, season_number)


@app.get("/api/tv/{series_id}/episodes", response_model=List[Episode])
@limiter.limit("30/minute")
async def get_tv_episodes(request: Request, series_id: int = Path(..., ge=1), season: Optional[int] = Query(None, ge=0)):
    if season is not None:
        return (await _fetch_tv_season(series_id, season)).get("episodes", [])
    details = await _tmdb_tv_get(f"/tv/{series_id}")
    seasons = [s.get("season_number", 0) for s in details.get("seasons", [])]
    # Limit fan-out both per request and across concurrent requests.
    async def fetch_limited(number: int):
        async with _tv_season_semaphore:
            return await _fetch_tv_season(series_id, number)

    target_seasons = seasons[:30]
    season_data = await asyncio.gather(
        *(fetch_limited(number) for number in target_seasons),
        return_exceptions=True,
    )
    successful = [data for data in season_data if isinstance(data, dict)]
    if target_seasons and not successful:
        raise HTTPException(status_code=502, detail="Failed to fetch TV episodes from TMDB")
    return [episode for data in successful for episode in data.get("episodes", [])]


@app.get("/api/tv/{series_id}/season/{season_number}/episode/{episode_number}/stream", response_model=EpisodeStreamResponse)
@limiter.limit("30/minute")
async def get_episode_stream(
    request: Request,
    series_id: int = Path(..., ge=1),
    season_number: int = Path(..., ge=0),
    episode_number: int = Path(..., ge=1),
):
    stream_url = f"https://vidlink.pro/tv/{series_id}/{season_number}/{episode_number}"
    fallback_url = f"https://nontongo.win/tv/{series_id}/{season_number}/{episode_number}"
    return EpisodeStreamResponse(
        series_id=series_id,
        season_number=season_number,
        episode_number=episode_number,
        stream_url=stream_url,
        provider="VidLink",
        fallback_stream_url=fallback_url,
        fallback_provider="Nontongo.win"
    )


@app.get("/api/tv/{series_id}/recommendations", response_model=List[TVSeriesResponse])
@limiter.limit("30/minute")
async def get_tv_recommendations(request: Request, series_id: int = Path(..., ge=1), top_n: int = Query(10, ge=1, le=30)):
    cache_key = f"tv-recommendations:v2:{series_id}:{top_n}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached
    recommendations, similar = await asyncio.gather(
        _tmdb_tv_get(f"/tv/{series_id}/recommendations", {"page": 1}),
        _tmdb_tv_get(f"/tv/{series_id}/similar", {"page": 1}),
        return_exceptions=True,
    )
    if isinstance(recommendations, BaseException) and isinstance(similar, BaseException):
        if isinstance(recommendations, HTTPException):
            raise recommendations
        raise HTTPException(status_code=502, detail="Failed to fetch TV recommendations from TMDB")
    rec_items = recommendations.get("results", []) if isinstance(recommendations, dict) else []
    sim_items = similar.get("results", []) if isinstance(similar, dict) else []
    result, seen = [], set()
    for item in rec_items + sim_items:
        if item.get("id") and item["id"] not in seen:
            seen.add(item["id"])
            result.append(_format_tv_summary(item))
            if len(result) >= top_n:
                break
    await cache_set(cache_key, result, expire=86400)
    return result


def get_tv_features(series: Dict[str, Any]) -> Dict[str, Any]:
    """Extract normalized features for TV content-based similarity matching."""
    return {
        "genres": set(series.get("genres", [])),
        "actors": {person.get("name") for person in (series.get("credits", {}).get("cast", []) if isinstance(series.get("credits"), dict) else series.get("cast", []))[:5] if isinstance(person, dict) and person.get("name")},
        "director": series.get("created_by", []),
        "year": _parse_release_year(series.get("first_air_date")),
        "status": series.get("status", ""),
        "seasons": series.get("number_of_seasons", 0),
        "keywords": set(series.get("keywords", [])),
    }


@app.get("/api/movies/trending")
@limiter.limit("20/minute")
async def get_trending_movies(request: Request, genre: Optional[str] = Query(None)):
    """Fetch trending movies. Returns 10 by default, or filtered results, with caching"""
    user_ip = get_client_ip(request)

    if genre:
        await async_add_user_genre(user_ip, genre)

    trending_data = await fetch_trending_from_tmdb()

    # Fall back to local dataset if TMDB returns no data
    if not trending_data:
        from movie_recommender import movies as local_movies
        if genre:
            g_lower = genre.lower()
            fallback_data = [
                m for m in local_movies
                if g_lower in m.get('genre', '').lower() or any(g_lower in ag.lower() for ag in m.get('all_genres', []))
            ]
        else:
            fallback_data = local_movies
        # Sort local movies by rating descending and return up to 20
        fallback_data = sorted(fallback_data, key=lambda x: x.get('rating', 0.0), reverse=True)[:20]
        return [MovieResponse(**m) for m in fallback_data]

    # Filter by genre if provided
    if genre:
        g_lower = genre.lower()
        trending_data = [m for m in trending_data if g_lower in (m.get('genre') or '').lower()]
    else:
        # Initial view: show only top 10
        trending_data = trending_data[:10]

    # Return simple list for frontend compatibility
    return [MovieResponse(**m) for m in trending_data]

@app.get("/api/movies/search")
@limiter.limit("30/minute")
async def search_movies(
    request: Request,
    q: Optional[str] = Query(None, description="Search query"),
    genre: Optional[str] = Query(None),
    year: Optional[int] = Query(None, description="Release year to filter"),
    max_results: int = Query(60, ge=1, le=200)
):
    """
    Unified Search Endpoint:
    Searches live TMDB (/search/movie or /discover/movie) when configured,
    falling back to trending TMDB results and the local dataset.
    """
    user_ip = get_client_ip(request)

    if genre:
        await async_add_user_genre(user_ip, genre)

    if not q and not genre and year is None:
        return []

    q_clean = q.strip() if q else ""
    q_lower = q_clean.lower()
    g_lower = genre.strip().lower() if genre else ""
    matches: List[Dict[str, Any]] = []

    if TMDB_API_KEY:
        if q_clean:
            raw_tmdb = await tmdb_search_movie(q_clean, year=year, limit=min(max_results, 20))
            for r in raw_tmdb:
                formatted = _format_tmdb_movie_entry(r, category="Search Result")
                if g_lower and g_lower not in formatted.get("genre", "").lower():
                    continue
                matches.append(formatted)
        elif g_lower or year is not None:
            genre_ids = get_genre_ids_from_names([genre.strip()]) if genre else None
            if genre and not genre_ids:
                matches = []
            else:
                matches = await tmdb_discover(
                    genre_ids=genre_ids,
                    year_min=year,
                    year_max=year,
                    limit=min(max_results, 20),
                )

    if not matches:
        trending = await fetch_trending_from_tmdb()
        for m in trending:
            name_match = not q_lower or q_lower in m.get('name', '').lower()
            genre_match = not g_lower or g_lower in m.get('genre', '').lower()
            q_genre_match = bool(q_lower and q_lower in m.get('genre', '').lower())
            year_match = (year is None) or (m.get('year') == year)

            if (name_match or q_genre_match) and genre_match and year_match:
                matches.append(m)

    if not matches:
        import movie_recommender as mr
        for m in mr.movies:
            name_match = not q_lower or q_lower in m.get('name', '').lower()
            genre_str = m.get('genre', '')
            all_genres = m.get('all_genres', [])
            genre_match = not g_lower or g_lower in genre_str.lower() or any(g_lower in ag.lower() for ag in all_genres)
            q_genre_match = bool(q_lower and (q_lower in genre_str.lower() or any(q_lower in ag.lower() for ag in all_genres)))
            year_match = (year is None) or (m.get('year') == year)

            if (name_match or q_genre_match) and genre_match and year_match:
                matches.append(m)

    return [MovieResponse(**m) for m in matches[:max_results]]


ALLOWED_SORT_BY = {
    "popularity.desc",
    "popularity.asc",
    "vote_average.desc",
    "vote_average.asc",
    "release_date.desc",
    "release_date.asc",
    "primary_release_date.desc",
    "primary_release_date.asc",
    "revenue.desc",
    "revenue.asc",
    "vote_count.desc",
    "vote_count.asc",
}


async def _execute_advanced_search(
    request: Request,
    query: Optional[str] = None,
    keywords: Optional[str] = None,
    genres: Optional[str] = None,
    year_min: Optional[int] = None,
    year_max: Optional[int] = None,
    rating_min: Optional[float] = None,
    rating_max: Optional[float] = None,
    cast: Optional[str] = None,
    director: Optional[str] = None,
    language: Optional[str] = None,
    region: Optional[str] = None,
    include_adult: bool = False,
    sort_by: str = "popularity.desc",
    page: int = 1,
    limit: int = 20,
) -> AdvancedSearchResponse:
    user_ip = get_client_ip(request)
    query = (query or keywords or "").strip() or None

    if sort_by not in ALLOWED_SORT_BY:
        raise HTTPException(status_code=422, detail=f"Unsupported sort_by value: {sort_by}")

    # 1. Parse genres if provided
    genre_list = [g.strip() for g in genres.split(',') if g.strip()] if genres else []
    genre_ids = get_genre_ids_from_names(genre_list) if genre_list else []

    # Track user preferences for personalization
    for genre in genre_list:
        await async_add_user_genre(user_ip, genre)

    if year_min is not None and not 1888 <= year_min <= 2100:
        raise HTTPException(status_code=422, detail="year_min must be between 1888 and 2100")
    if year_max is not None and not 1888 <= year_max <= 2100:
        raise HTTPException(status_code=422, detail="year_max must be between 1888 and 2100")
    if year_min is not None and year_max is not None and year_min > year_max:
        raise HTTPException(status_code=422, detail="year_min cannot be greater than year_max")
    if rating_min is not None and not 0 <= rating_min <= 10:
        raise HTTPException(status_code=422, detail="rating_min must be between 0 and 10")
    if rating_max is not None and not 0 <= rating_max <= 10:
        raise HTTPException(status_code=422, detail="rating_max must be between 0 and 10")
    if rating_min is not None and rating_max is not None and rating_min > rating_max:
        raise HTTPException(status_code=422, detail="rating_min cannot be greater than rating_max")

    filters = AdvancedSearchFilters(
        query=query,
        genres=genre_list if genre_list else None,
        year_min=year_min,
        year_max=year_max,
        rating_min=rating_min,
        rating_max=rating_max,
        cast=cast,
        director=director,
        language=language,
        region=region.upper() if region else None,
        include_adult=include_adult,
        sort_by=sort_by
    )

    # Unknown genre filter cannot match any movie; short-circuit instead of returning unfiltered movies.
    if genre_list and not genre_ids:
        return AdvancedSearchResponse(
            search_results=[],
            recommendations=[],
            filters_used=filters,
            total_results=0,
            source="TMDB"
        )

    # Resolve cast and director concurrently
    cast_id: Optional[int] = None
    director_id: Optional[int] = None
    if TMDB_API_KEY and (cast or director):
        person_tasks = []
        if cast:
            person_tasks.append(get_person_id(cast))
        if director:
            person_tasks.append(get_person_id(director))
        person_results = await asyncio.gather(*person_tasks)
        idx = 0
        if cast:
            cast_id = person_results[idx]
            idx += 1
            if cast_id is None:
                return AdvancedSearchResponse(
                    search_results=[], recommendations=[], filters_used=filters, total_results=0, source="TMDB"
                )
        if director:
            director_id = person_results[idx]
            if director_id is None:
                return AdvancedSearchResponse(
                    search_results=[], recommendations=[], filters_used=filters, total_results=0, source="TMDB"
                )

    # TMDB's /discover/movie supports metadata, cast, and crew filters (but not free-text query),
    # while /search/movie supports text query. Use /search/movie when query is given without cast/director
    # and apply metadata filters to results; use /discover/movie otherwise.
    use_discover = not query or bool(cast_id or director_id)
    params: Dict[str, Any] = {
        "api_key": TMDB_API_KEY,
        "page": page,
        "include_adult": include_adult,
    }

    if region:
        params["region"] = region.upper()
    if language:
        params["with_original_language"] = language.lower()

    if use_discover:
        params["sort_by"] = sort_by
        if cast_id:
            params["with_cast"] = cast_id
        if director_id:
            params["with_crew"] = director_id
        if genre_ids:
            params["with_genres"] = ",".join(map(str, genre_ids))
        if year_min:
            params["primary_release_date.gte"] = f"{year_min}-01-01"
        if year_max:
            params["primary_release_date.lte"] = f"{year_max}-12-31"
        if rating_min is not None:
            params["vote_average.gte"] = rating_min
        if rating_max is not None:
            params["vote_average.lte"] = rating_max
    else:
        params["query"] = query

    # 3. Generate cache key (include post-filter params when using /search/movie)
    cache_params = {key: value for key, value in params.items() if key != "api_key"}
    cache_params.update({
        "_use_discover": use_discover,
        "_query": query,
        "_genre_ids": genre_ids,
        "_year_min": year_min,
        "_year_max": year_max,
        "_rating_min": rating_min,
        "_rating_max": rating_max,
        "_sort_by": sort_by,
        "_limit": limit,
    })
    cache_key = indexed_cache_key(
        "advanced-search-tmdb" if TMDB_API_KEY else "advanced-search-local",
        cache_params,
    )
    cached = await cache_get(cache_key)
    if cached is not None:
        logger.info(f"Returning cached advanced search for {query or 'filters'}")
        return AdvancedSearchResponse.model_validate(cached) if isinstance(cached, dict) else cached

    # 4. Execute TMDB API call
    search_results = []
    total_results = 0
    upstream_ok = True
    if TMDB_API_KEY:
        async with tmdb_client_session(timeout=10.0) as client:
            try:
                url = ("https://api.themoviedb.org/3/discover/movie" if use_discover
                       else "https://api.themoviedb.org/3/search/movie")

                response = await client.get(url, params=params)
                if response.status_code == 200:
                    data = response.json()
                    raw_results = data.get("results", [])

                    # Apply client-side constraints when endpoint doesn't support all filters natively
                    filtered_raw = []
                    q_lower = query.lower() if query else ""
                    required_genres = set(genre_ids)
                    for r in raw_results:
                        r_year = _parse_release_year(r.get("release_date"))
                        r_rating = float(r.get("vote_average", 0.0) or 0.0)
                        r_genres = set(r.get("genre_ids", []))
                        if use_discover and q_lower:
                            haystack = f"{r.get('title', '')} {r.get('overview', '')}".lower()
                            if q_lower not in haystack:
                                continue
                        if not use_discover:
                            if required_genres and not required_genres.issubset(r_genres):
                                continue
                            if year_min is not None and (r_year == 0 or r_year < year_min):
                                continue
                            if year_max is not None and (r_year == 0 or r_year > year_max):
                                continue
                            if rating_min is not None and r_rating < rating_min:
                                continue
                            if rating_max is not None and r_rating > rating_max:
                                continue
                            if language and (r.get("original_language") or "").lower() != language.lower():
                                continue
                        filtered_raw.append(r)

                    total_results = (
                        int(data.get("total_results", len(filtered_raw)))
                        if use_discover and not query
                        else len(filtered_raw)
                    )

                    # Format results
                    for r in filtered_raw[:limit]:
                        genre_names = [TMDB_GENRES.get(gid, "Unknown") for gid in r.get("genre_ids", [])]
                        search_results.append(MovieResponse(
                            id=r.get("id"),
                            name=r.get("title", ""),
                            year=_parse_release_year(r.get("release_date")),
                            category="Search Result",
                            genre=", ".join(genre_names) if genre_names else "Movie",
                            description=r.get("overview"),
                            rating=round(r.get("vote_average", 0.0), 1),
                            poster_url=f"https://image.tmdb.org/t/p/w500{r.get('poster_path')}" if r.get("poster_path") else None,
                            box_office_millions=None
                        ))
                else:
                    upstream_ok = False
                    logger.warning(f"TMDB API returned {response.status_code}")

            except Exception as e:
                logger.error(f"Error in advanced search: {e}")
                raise HTTPException(status_code=500, detail="Search failed")

    # 5. Reuse warm recommendations; otherwise populate them in the
    # background so the search response is not held up by a second TMDB call.
    recommendations = []
    if search_results:
        top_match_id = search_results[0].id
        if top_match_id:
            rec_cache_key = indexed_cache_key(
                "tmdb-recommendations", {"tmdb_id": top_match_id, "top_n": 10}
            )
            cached_recs = await cache_get(rec_cache_key)
            if cached_recs is not None:
                recommendations = [MovieResponse(**r) for r in cached_recs]
            elif TMDB_API_KEY:
                recommendation_task = schedule_recommendation_warm(top_match_id, top_n=10)
                await asyncio.sleep(0)
                if (
                    recommendation_task.done()
                    and not recommendation_task.cancelled()
                    and recommendation_task.exception() is None
                ):
                    recs = recommendation_task.result()
                    recommendations = [MovieResponse(**r) for r in recs]

    response_payload = AdvancedSearchResponse(
        search_results=search_results,
        recommendations=recommendations,
        filters_used=filters,
        total_results=total_results,
        source="TMDB"
    )

    # Only cache valid responses (avoid poisoning cache on upstream errors)
    if upstream_ok:
        await cache_set(cache_key, response_payload.model_dump(), expire=3600)

    return response_payload


@app.get("/api/movies/advanced-search", response_model=AdvancedSearchResponse)
@limiter.limit("20/minute")
async def advanced_search(
    request: Request,
    query: Optional[str] = Query(None, description="Movie title or keywords"),
    keywords: Optional[str] = Query(None, description="Keyword or phrase to search for"),
    genres: Optional[str] = Query(None, description="Comma-separated genre names (e.g., 'Action,Sci-Fi')"),
    year_min: Optional[int] = Query(None, description="Minimum release year"),
    year_max: Optional[int] = Query(None, description="Maximum release year"),
    rating_min: Optional[float] = Query(None, description="Minimum rating (0-10)"),
    rating_max: Optional[float] = Query(None, description="Maximum rating (0-10)"),
    cast: Optional[str] = Query(None, description="Actor name"),
    director: Optional[str] = Query(None, description="Director name"),
    language: Optional[str] = Query(None, description="Original language code (e.g. en)"),
    region: Optional[str] = Query(None, description="ISO 3166-1 country code"),
    include_adult: bool = Query(False, description="Include adult content"),
    sort_by: str = Query("popularity.desc", description="Sort order"),
    page: int = Query(1, ge=1, le=10, description="Page number for pagination"),
    limit: int = Query(20, ge=1, le=50, description="Results per page"),
):
    """
    Advanced search with multiple filters and automatic recommendations.
    """
    return await _execute_advanced_search(
        request=request,
        query=query,
        keywords=keywords,
        genres=genres,
        year_min=year_min,
        year_max=year_max,
        rating_min=rating_min,
        rating_max=rating_max,
        cast=cast,
        director=director,
        language=language,
        region=region,
        include_adult=include_adult,
        sort_by=sort_by,
        page=page,
        limit=limit,
    )

@app.post("/api/movies/smart-search", response_model=AdvancedSearchResponse)
@limiter.limit("15/minute")
async def smart_search(
    request: Request,
    search_query: Optional[str] = Query(None, description="Natural language search query"),
    body: Optional[SmartSearchRequest] = None
):
    """
    Natural language search that parses the query and applies filters.
    Example: "sci-fi action movies from 2015 to 2020 with rating above 7"
    """
    query_text = (body.search_query if body and body.search_query else search_query) or ""

    filters = extract_filters_from_text(query_text)

    return await _execute_advanced_search(
        request=request,
        query=filters.get("query"),
        genres=",".join(filters.get("genres", [])) if filters.get("genres") else None,
        year_min=filters.get("year_min"),
        year_max=filters.get("year_max"),
        rating_min=filters.get("rating_min"),
        rating_max=filters.get("rating_max"),
        cast=filters.get("cast"),
        director=filters.get("director")
    )

@app.get("/api/movies/featured", response_model=FeaturedResponse)
@limiter.limit("20/minute")
async def get_featured_movies(request: Request):
    """Featured: TMDB popular (latest) and top rated (old favorites) with caching"""
    if not TMDB_API_KEY:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="TMDB integration is not configured")

    cache_key = "featured_popular_top_v1"
    cached = await cache_get(cache_key)
    if cached is not None:
        return FeaturedResponse(latest_movies=[MovieResponse(**m) for m in cached.get("latest", [])], old_movies=[MovieResponse(**m) for m in cached.get("old", [])])

    async with tmdb_client_session(timeout=8.0) as client:
        try:
            pop_resp, top_resp = await asyncio.gather(
                client.get("https://api.themoviedb.org/3/movie/popular", params={"api_key": TMDB_API_KEY, "page": 1}),
                client.get("https://api.themoviedb.org/3/movie/top_rated", params={"api_key": TMDB_API_KEY, "page": 1}),
            )
        except Exception:
            logger.exception("Failed to fetch TMDB for featured/top")
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to fetch TMDB data")

    if pop_resp.status_code != 200 or top_resp.status_code != 200:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="TMDB returned error")

    try:
        pop_results = pop_resp.json().get("results", [])[:10]
        top_results = top_resp.json().get("results", [])[:10]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Invalid TMDB response")

    latest_movies = []
    old_movies = []
    for r in pop_results:
        latest_movies.append({
            "id": r.get("id"),
            "name": r.get("title"),
            "year": _parse_release_year(r.get("release_date")),
            "description": r.get("overview"),
            "category": "Trending",
            "genre": ", ".join([TMDB_GENRES.get(g, "Movie") for g in r.get("genre_ids", [])]) if r.get("genre_ids") else "Movie",
            "box_office_millions": None,
            "rating": round(r.get("vote_average", 0), 1),
            "poster_url": f"https://image.tmdb.org/t/p/w500{r.get('poster_path')}" if r.get('poster_path') else None
        })
    for r in top_results:
        old_movies.append({
            "id": r.get("id"),
            "name": r.get("title"),
            "year": _parse_release_year(r.get("release_date")),
            "description": r.get("overview"),
            "category": "Top",
            "genre": ", ".join([TMDB_GENRES.get(g, "Movie") for g in r.get("genre_ids", [])]) if r.get("genre_ids") else "Movie",
            "box_office_millions": None,
            "rating": round(r.get("vote_average", 0), 1),
            "poster_url": f"https://image.tmdb.org/t/p/w500{r.get('poster_path')}" if r.get('poster_path') else None
        })

    # Cache for 1 hour
    await cache_set(cache_key, {"latest": latest_movies, "old": old_movies}, expire=3600)

    return FeaturedResponse(latest_movies=[MovieResponse(**m) for m in latest_movies], old_movies=[MovieResponse(**m) for m in old_movies])

@app.get("/api/movies/top", response_model=List[MovieResponse])
@limiter.limit("20/minute")
async def get_top_movies(request: Request, limit: int = Query(10, ge=1, le=50)):
    if not TMDB_API_KEY:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="TMDB integration is not configured")

    cache_key = f"top_rated_{limit}_v1"
    cached = await cache_get(cache_key)
    if cached is not None:
        return [MovieResponse(**m) for m in cached]

    async with tmdb_client_session(timeout=8.0) as client:
        try:
            resp = await client.get("https://api.themoviedb.org/3/movie/top_rated", params={"api_key": TMDB_API_KEY, "page": 1})
        except Exception:
            logger.exception("Failed to fetch TMDB top movies")
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to fetch TMDB data")

    if resp.status_code != 200:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="TMDB returned error")

    try:
        raw = resp.json().get("results", [])[:limit]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Invalid TMDB response")

    top_movies = []
    for r in raw:
        top_movies.append({
            "id": r.get("id"),
            "name": r.get("title"),
            "year": _parse_release_year(r.get("release_date")),
            "description": r.get("overview"),
            "category": "Top",
            "genre": ", ".join([TMDB_GENRES.get(g, "Movie") for g in r.get("genre_ids", [])]) if r.get("genre_ids") else "Movie",
            "box_office_millions": None,
            "rating": round(r.get("vote_average", 0), 1),
            "poster_url": f"https://image.tmdb.org/t/p/w500{r.get('poster_path')}" if r.get('poster_path') else None
        })

    # Cache for 1 hour
    await cache_set(cache_key, top_movies, expire=3600)

    return [MovieResponse(**m) for m in top_movies]

@app.get("/api/movies/{movie_id}", response_model=MovieDetailsResponse)
@limiter.limit("30/minute")
async def get_movie_details_by_id(request: Request, movie_id: int = Path(..., ge=1)):
    """Fetch aggregated movie details (metadata, credits, trailer, watch providers, recommendations)."""
    if not TMDB_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TMDB integration is not configured"
        )

    cache_key = f"movie-details:v1:{movie_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return MovieDetailsResponse.model_validate(cached)

    async def _fetch():
        try:
            async with tmdb_client_session(timeout=10.0) as client:
                response = await client.get(
                    f"https://api.themoviedb.org/3/movie/{movie_id}",
                    params={
                        "api_key": TMDB_API_KEY,
                        "append_to_response": "credits,videos,watch/providers,recommendations",
                    },
                )
        except httpx.RequestError:
            logger.exception("Failed to reach TMDB movie details endpoint for movie_id=%s", movie_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to fetch movie details from TMDB"
            )

        if response.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status_code=404, detail="Movie not found on TMDB")

        if response.status_code != status.HTTP_200_OK:
            logger.warning("TMDB movie details returned %s for movie_id=%s", response.status_code, movie_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to fetch movie details from TMDB"
            )

        try:
            data = response.json()
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Invalid movie details response from TMDB"
            )

        credits = data.get("credits") or {}
        videos = (data.get("videos") or {}).get("results", [])
        trailer = select_tmdb_trailer(videos)
        rec_results = (data.get("recommendations") or {}).get("results", [])[:10]
        formatted_recs = [_format_tmdb_movie_entry(r) for r in rec_results]

        payload = MovieDetailsResponse(
            id=data.get("id") or movie_id,
            name=data.get("title") or "",
            original_title=data.get("original_title"),
            tagline=data.get("tagline") or None,
            overview=data.get("overview"),
            release_date=data.get("release_date") or None,
            year=_parse_release_year(data.get("release_date")),
            runtime=data.get("runtime"),
            status=data.get("status"),
            genres=[str(g.get("name")) for g in data.get("genres", []) if isinstance(g, dict) and g.get("name")],
            rating=round(float(data.get("vote_average") or 0.0), 1),
            vote_count=int(data.get("vote_count") or 0),
            popularity=float(data.get("popularity") or 0.0),
            budget=data.get("budget"),
            revenue=data.get("revenue"),
            poster_url=_tmdb_image(data.get("poster_path")),
            backdrop_url=_tmdb_image(data.get("backdrop_path"), "w1280"),
            trailer_youtube_key=trailer["key"] if trailer else None,
            credits={
                "cast": credits.get("cast", [])[:20],
                "crew": credits.get("crew", [])[:20],
            },
            streaming_providers=(data.get("watch/providers") or {}).get("results", {}),
            recommendations=[MovieResponse(**m) for m in formatted_recs],
            stream_url=f"https://vidlink.pro/movie/{movie_id}",
            fallback_stream_url=f"https://nontongo.win/movie/{movie_id}",
        )
        dumped = payload.model_dump()
        await cache_set(cache_key, dumped, expire=86400)
        return dumped

    result = await coalesced_tmdb_call(cache_key, _fetch)
    return MovieDetailsResponse.model_validate(result)


@app.get("/api/movies/{movie_id}/trailer", response_model=TrailerResponse)
@limiter.limit("20/minute")
async def get_movie_trailer(request: Request, movie_id: int = Path(..., ge=1)):
    if not TMDB_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TMDB integration is not configured"
        )

    cache_key = f"trailer_{movie_id}"
    cached_result = await cache_get(cache_key)
    if cached_result is not None:
        return TrailerResponse(youtube_key=cached_result)

    url = f"https://api.themoviedb.org/3/movie/{movie_id}/videos"

    try:
        async with tmdb_client_session(timeout=7.0) as client:
            response = await client.get(url, params={"api_key": TMDB_API_KEY})
    except httpx.RequestError:
        logger.exception("Failed to reach TMDB trailer endpoint for movie_id=%s", movie_id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to fetch trailer from TMDB"
        )

    if response.status_code == status.HTTP_404_NOT_FOUND:
        raise HTTPException(status_code=404, detail="Movie not found on TMDB")

    if response.status_code != status.HTTP_200_OK:
        logger.warning(
            "TMDB trailer lookup failed for movie_id=%s with status=%s",
            movie_id,
            response.status_code,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to fetch trailer from TMDB"
        )

    try:
        videos = response.json().get("results", [])
    except ValueError:
        logger.warning("TMDB returned invalid JSON for movie_id=%s trailer lookup", movie_id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid trailer response from TMDB"
        )

    trailer = select_tmdb_trailer(videos)
    if not trailer:
        raise HTTPException(status_code=404, detail="No YouTube trailer found")

    await cache_set(cache_key, trailer["key"], expire=86400 * 7)  # Cache trailers for 7 days
    return TrailerResponse(youtube_key=trailer["key"])

@app.get("/api/movies/{movie_id}/stream", response_model=StreamResponse)
@limiter.limit("30/minute")
async def get_movie_stream_url(request: Request, movie_id: str):
    """
    Returns the high-speed streaming embed URL for a given TMDB ID.
    This bypasses the need to host video files locally.
    """
    clean_id = str(movie_id).strip()
    if not clean_id:
        raise HTTPException(status_code=422, detail="movie_id cannot be empty")

    stream_url = f"https://vidlink.pro/movie/{clean_id}"
    fallback_url = f"https://nontongo.win/movie/{clean_id}"

    return StreamResponse(
        movie_id=clean_id,
        stream_url=stream_url,
        provider="Phlox Premium Secure Stream",
        fallback_stream_url=fallback_url,
        fallback_provider="Nontongo.win"
    )

@app.get("/api/movies/{movie_id}/downloads", response_model=MovieDownloadsResponse)
@limiter.limit("30/minute")
async def get_movie_downloads(request: Request, movie_id: str, title: Optional[str] = Query(None)):
    """
    Returns available high-speed download options for a movie from Thenkiri.
    """
    clean_id = str(movie_id).strip()
    if not clean_id:
        raise HTTPException(status_code=422, detail="movie_id cannot be empty")
    target_title = title.strip() if title else None

    if not THENKIRI_ENABLED or thenkiri_client is None:
        return MovieDownloadsResponse(
            movie_id=clean_id,
            title=target_title or clean_id,
            available=False,
            options=[],
            status="scraper_disabled",
            error="Download service is disabled for this deployment",
        )

    # If title not provided, attempt to look it up from local movie records or TMDB
    if not target_title:
        try:
            if clean_id.isdigit():
                local_match = await asyncio.to_thread(_get_local_movie_by_id, int(clean_id))
                if local_match:
                    target_title = local_match.get("name")
            if not target_title and TMDB_API_KEY:
                async with tmdb_client_session(timeout=4.0) as client:
                    resp = await client.get(
                        f"https://api.themoviedb.org/3/movie/{clean_id}",
                        params={"api_key": TMDB_API_KEY}
                    )
                    if resp.status_code == 200:
                        target_title = resp.json().get("title")
        except Exception as exc:
            logger.debug("Could not resolve movie title for id %s: %s", clean_id, exc)

    if not target_title:
        target_title = clean_id

    # Check cache first (30 minutes)
    # The normalized title affects the upstream search result, so it must be
    # part of the cache key.
    cache_key = indexed_cache_key("movie-downloads", {
        "movie_id": clean_id,
        "title": target_title.casefold(),
    })
    cached_val = await cache_get(cache_key)
    if cached_val:
        return MovieDownloadsResponse(**cached_val)

    # Search Thenkiri and resolve the matching movie page in-process.
    try:
        results, search_error = await thenkiri_client.search_movies(query=target_title, limit=1)
        if search_error:
            return MovieDownloadsResponse(movie_id=clean_id, title=target_title, available=False,
                                          options=[], status="scraper_error", error=search_error)
        if not results:
            res = MovieDownloadsResponse(movie_id=clean_id, title=target_title, available=False,
                                         options=[], status="not_found",
                                         error="No download sources found for movie title")
            await cache_set(cache_key, res.model_dump(), expire=1800)
            return res

        movie_page_url = results[0].url
        raw_options, found_title, options_error = await thenkiri_client.get_download_options(
            movie_url=movie_page_url, title=target_title
        )
        if options_error:
            return MovieDownloadsResponse(movie_id=clean_id, title=target_title, available=False,
                                          options=[], status="scraper_error", error=options_error)

        options = [MovieDownloadOption(
            quality=opt.quality,
            download_url=opt.download_url,
            file_size=opt.file_size,
            hoster=opt.hoster or "downloadwella",
            direct_url=opt.direct_url,
        ) for opt in raw_options]
        res = MovieDownloadsResponse(movie_id=clean_id, title=found_title or target_title,
                                     available=bool(options), options=options,
                                     source_url=movie_page_url, status="ok")
        await cache_set(cache_key, res.model_dump(), expire=3600)
        return res

    except Exception as exc:
        logger.warning("Thenkiri scraper unavailable or failed for movie_id=%s: %s", clean_id, exc)
        return MovieDownloadsResponse(
            movie_id=clean_id,
            title=target_title,
            available=False,
            options=[],
            status="scraper_unavailable",
            error="Download service is currently unreachable"
        )

@app.get("/api/tv/{series_id}/downloads", response_model=TVDownloadResponse)
@limiter.limit("10/minute")
async def get_tv_download_options(
    request: Request,
    series_id: int = Path(..., ge=1),
    title: str = Query(..., min_length=1, description="TV Series title")
):
    """Get download options for a TV series, preferring TV-specific results."""
    target_title = title.strip()
    if not THENKIRI_ENABLED or thenkiri_client is None:
        return TVDownloadResponse(
            series_id=series_id,
            series_title=target_title,
            seasons=[],
            is_available=False,
        )

    cache_key = indexed_cache_key("tv-downloads", {
        "series_id": series_id,
        "title": target_title.casefold(),
    })
    cached = await cache_get(cache_key)
    if cached is not None:
        return TVDownloadResponse(**cached)

    try:
        results, search_error = await thenkiri_client.search_movies(query=target_title, limit=10)
        if search_error or not results:
            return TVDownloadResponse(series_id=series_id, series_title=target_title, seasons=[], is_available=False)

        # Prefer a result explicitly labelled as a TV series, falling back to
        # the first result when the provider omits that label.
        series_result = next(
            (result for result in results
             if "tv series" in result.title.lower() or "tv-series" in result.url.lower()),
            results[0],
        )
        seasons, found_title, options_error = await thenkiri_client.get_tv_options(series_result.url)
        if options_error:
            return TVDownloadResponse(series_id=series_id, series_title=target_title, seasons=[], is_available=False)

        response = TVDownloadResponse(
            series_id=series_id,
            series_title=found_title or target_title,
            seasons=[season.model_dump() for season in seasons],
            is_available=bool(seasons),
        )
        await cache_set(cache_key, response.model_dump(), expire=1800)
        return response
    except Exception as exc:
        logger.warning("Thenkiri TV scraper failed for series_id=%s: %s", series_id, exc)
        return TVDownloadResponse(series_id=series_id, series_title=target_title, seasons=[], is_available=False)


@app.post("/api/movies/downloads/resolve", response_model=DownloadResolveResponse)
@limiter.limit("20/minute")
async def resolve_movie_download(request: Request, body: DownloadResolveRequest):
    """
    Resolve an intermediate hoster link (e.g. Downloadwella) to a direct CDN download link.
    Resolves the hoster link in-process.
    """
    if not THENKIRI_ENABLED:
        return DownloadResolveResponse(
            original_url=body.url,
            status="scraper_disabled",
            error="Download service is disabled for this deployment",
        )

    try:
        direct_url, file_name, file_size, error = await resolve_download_link(body.url)
        return DownloadResolveResponse(
            original_url=body.url,
            direct_url=direct_url,
            file_name=file_name,
            file_size=file_size,
            status="resolved" if direct_url else "failed",
            error=error,
        )
    except Exception as exc:
        logger.warning("Thenkiri bypass failed: %s", exc)
        return DownloadResolveResponse(
            original_url=body.url,
            status="failed",
            error=str(exc)
        )

@app.get("/api/movies/{movie_id}/recommendations", response_model=TMDBRecommendationsResponse)
@limiter.limit("20/minute")
async def get_movie_recommendations(request: Request, movie_id: int = Path(..., ge=1)):
    if not TMDB_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TMDB integration is not configured"
        )

    clean_id = str(movie_id).strip()
    cache_key = f"tmdb_rec_{clean_id}"
    cached_result = await cache_get(cache_key)
    if cached_result is not None:
        return TMDBRecommendationsResponse(movies=cached_result)

    url = f"https://api.themoviedb.org/3/movie/{clean_id}/recommendations"

    async def _fetch():
        try:
            async with tmdb_client_session(timeout=10.0) as client:
                response = await client.get(url, params={"api_key": TMDB_API_KEY})
        except httpx.RequestError:
            logger.exception("Failed to reach TMDB recommendations endpoint for movie_id=%s", clean_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to fetch recommendations from TMDB"
            )

        if response.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status_code=404, detail="Movie not found on TMDB")

        if response.status_code != status.HTTP_200_OK:
            logger.warning(
                "TMDB recommendations lookup failed for movie_id=%s with status=%s",
                clean_id,
                response.status_code,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to fetch recommendations from TMDB"
            )

        try:
            raw_results = response.json().get("results", [])
        except ValueError:
            logger.warning("TMDB returned invalid JSON for movie_id=%s recommendations lookup", clean_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Invalid recommendations response from TMDB"
            )

        recommendations = [
            {
                "id": m.get("id"),
                "name": m.get("title"),
                "poster_url": f"https://image.tmdb.org/t/p/w500{m.get('poster_path')}" if m.get("poster_path") else None,
                "year": (m.get("release_date") or "0000")[:4],
                "rating": m.get("vote_average"),
            }
            for m in raw_results[:10]
        ]

        await cache_set(cache_key, recommendations, expire=86400)
        return recommendations

    recommendations = await coalesced_tmdb_call(cache_key, _fetch)
    return TMDBRecommendationsResponse(movies=recommendations)

@app.get("/api/genres", response_model=List[GenreResponse])
@limiter.limit("20/minute")
async def get_genres(request: Request):
    try:
        # Return TMDB-known genres (counts not tracked locally)
        return [GenreResponse(genre=name, count=0) for _id, name in TMDB_GENRES.items()]
    except Exception as e:
        logger.exception("Error getting genres")
        raise HTTPException(status_code=500, detail="Internal error")

@app.get("/api/categories", response_model=List[CategoryResponse])
@limiter.limit("20/minute")
async def get_categories(request: Request):
    try:
        # No local categories available when using TMDB-only mode
        return []
    except Exception as e:
        logger.exception("Error getting categories")
        raise HTTPException(status_code=500, detail="Internal error")

@app.get("/api/favorites", response_model=List[MovieResponse])
@limiter.limit("20/minute")
async def get_favorites(request: Request):
    try:
        user_ip = get_client_ip(request)
        _, fav_movies = await async_build_user_favorite_movies(user_ip)
        return [MovieResponse(**movie) for movie in fav_movies]
    except Exception as e:
        logger.exception("Error getting favorites")
        raise HTTPException(status_code=500, detail="Internal error")

@app.post("/api/favorites", response_model=Dict[str, str])
@limiter.limit("5/minute")
async def add_to_favorites(request: Request, favorite: FavoriteRequest):
    try:
        user_ip = get_client_ip(request)
        name, year = favorite.name.strip(), favorite.year
        if not name:
            raise HTTPException(status_code=422, detail="Movie name cannot be empty")

        # Always track for personalization (works for both local-dataset and TMDB-only titles)
        await async_add_user_favorite_key(user_ip, name, year)
        await async_update_user_preferences_from_favorites(user_ip)

        # Only try to write to the global favorites file if the movie exists locally
        await asyncio.to_thread(movie_recommender._update_movies_map_if_needed)
        if (name.lower(), year) in movie_recommender._movies_map:
            success = await asyncio.to_thread(add_favorite, name, year, FAVORITES_FILE)
            if success:
                return {"message": "Added to favorites"}
            return {"message": "Already in favorites"}

        # TMDB-only title — personalization is already updated, just report success
        return {"message": "Favorite registered for recommendations"}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error adding to favorites")
        raise HTTPException(status_code=500, detail="Internal error")

@app.delete("/api/favorites", response_model=Dict[str, str])
@limiter.limit("5/minute")
async def remove_from_favorites(
    request: Request,
    name: Optional[str] = Query(None),
    year: Optional[int] = Query(None),
    favorite: Optional[FavoriteRequest] = None,
):
    try:
        # Accept both the documented query form and the POST-compatible JSON
        # form used by existing clients.
        if favorite is not None:
            name = favorite.name
            year = favorite.year
        if name is None or year is None:
            raise HTTPException(status_code=422, detail="name and year are required")
        name = name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="Movie name cannot be empty")
        user_ip = get_client_ip(request)

        user_favorite_keys = await async_get_user_favorite_keys(user_ip)
        normalized_key = (name.strip().lower(), year)
        if not any((str(saved_name).strip().lower(), saved_year) == normalized_key
                   for saved_name, saved_year in user_favorite_keys):
            raise HTTPException(status_code=404, detail="Not found in favorites")

        # Remove from the user's profile regardless of global-file state.
        await async_remove_user_favorite_key(user_ip, name, year)
        await async_update_user_preferences_from_favorites(user_ip)

        # Global favorites are best-effort; the IP profile is authoritative
        # for personalization and has already been updated.
        await asyncio.to_thread(remove_favorite, name, year, FAVORITES_FILE)
        return {"message": "Removed from favorites"}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error removing from favorites")
        raise HTTPException(status_code=500, detail="Internal error")

@app.get("/api/health")
@limiter.limit("60/minute")
async def health_check(request: Request):
    await async_refresh_favorites_state()
    return {
        "status": "healthy",
        "movies_count": None,
        "favorites_count": len(get_favorite_entries()),
        "csv_integration": _HAS_CSV_STATS,
        "tmdb_integration": bool(TMDB_API_KEY)
    }

@app.get("/api/statistics")
@limiter.limit("20/minute")
async def get_statistics(request: Request):
    try:
        await async_refresh_favorites_state()
        stats = {
            "total_movies": None,
            "favorites_count": len(get_favorite_entries()),
            "available_genres": len(TMDB_GENRES),
            "available_categories": 0
        }
        if _HAS_CSV_STATS:
            csv_stats = await asyncio.to_thread(get_csv_statistics)
            stats["csv_data"] = csv_stats
        return stats
    except Exception as e:
        logger.exception("Error getting statistics")
        raise HTTPException(status_code=500, detail="Internal error")

@app.get("/api/movies/{movie_id}/watch-providers", response_model=WatchProvidersResponse)
@limiter.limit("30/minute")
async def get_watch_providers(
    request: Request,
    movie_id: int = Path(..., ge=1),
    country_code: str = Query(default="US", description="ISO 3166-1 country code (e.g., US, GB, NG)")
):
    """
    Fetches where a movie is streaming, renting, or buying, and injects affiliate links.
    """
    if not TMDB_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TMDB integration is not configured"
        )

    clean_id = str(movie_id).strip()
    normalized_country = country_code.strip().upper() or "US"
    cache_key = f"watch_providers_{clean_id}_{normalized_country}"
    cached_result = await cache_get(cache_key)
    if cached_result is not None:
        return WatchProvidersResponse.model_validate(cached_result) if isinstance(cached_result, dict) else cached_result

    # 1. Fetch Movie Details (to get the title) AND Watch Providers at the same time
    async with tmdb_client_session(timeout=10.0) as client:
        details_task = client.get(
            f"https://api.themoviedb.org/3/movie/{clean_id}",
            params={"api_key": TMDB_API_KEY}
        )
        providers_task = client.get(
            f"https://api.themoviedb.org/3/movie/{clean_id}/watch/providers",
            params={"api_key": TMDB_API_KEY}
        )
        try:
            details_response, providers_response = await asyncio.gather(details_task, providers_task)
        except httpx.RequestError:
            logger.exception("Failed to reach TMDB endpoints for movie_id=%s", clean_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to fetch data from TMDB"
            )

    if details_response.status_code == status.HTTP_404_NOT_FOUND:
        raise HTTPException(status_code=404, detail="Movie not found on TMDB")

    if details_response.status_code != 200 or providers_response.status_code != 200:
        logger.warning(
            "TMDB fetch failed for movie_id=%s. Details status=%s, Providers status=%s",
            clean_id,
            details_response.status_code,
            providers_response.status_code
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to fetch data from TMDB"
        )

    movie_data = details_response.json()
    providers_data = providers_response.json()

    # Get the movie title and clean it for a URL (replace spaces with +)
    movie_title = movie_data.get("title", "movies")
    search_query = movie_title.replace(" ", "+")

    # 2. Create your dynamic Amazon Affiliate Link
    AMAZON_TAG = "phloxmovies20-20"
    amazon_link = f"https://www.amazon.com/s?k={search_query}&tag={AMAZON_TAG}"

    # 3. Process the providers
    results = providers_data.get("results", {})
    country_data = results.get(normalized_country, {})

    providers_list = []
    categories = {"flatrate": "stream", "rent": "rent", "buy": "buy"}

    for tmdb_category, our_type in categories.items():
        if tmdb_category in country_data:
            for provider in country_data[tmdb_category]:
                prov_id = provider.get("provider_id")
                if prov_id is None:
                    continue

                # If it's Amazon Video (ID 10), use your dynamic affiliate link!
                # Otherwise, use the default TMDB link.
                if prov_id == 10:
                    final_link = amazon_link
                else:
                    final_link = country_data.get("link", "#")

                logo_path = provider.get("logo_path")
                providers_list.append(WatchProviderItem(
                    provider_id=prov_id,
                    provider_name=provider.get("provider_name", "Unknown"),
                    logo_url=f"https://image.tmdb.org/t/p/original{logo_path}" if logo_path else "",
                    link=final_link,
                    type=our_type
                ))

    result = WatchProvidersResponse(
        movie_id=int(clean_id),
        movie_title=movie_title,
        country=normalized_country,
        providers=providers_list
    )

    # Cache serialized dict for 24 hours
    await cache_set(cache_key, result.model_dump(), expire=86400)

    return result

@app.get("/api/movies/{name}/{year}", response_model=MovieResponse)
@limiter.limit("30/minute")
async def get_movie_details(request: Request, name: str, year: int = Path(..., ge=1888, le=2100)):
    try:
        if not TMDB_API_KEY:
            raise HTTPException(status_code=503, detail="TMDB integration is not configured")
        results = await tmdb_search_movie(name, year=year, limit=5)
        if not results:
            raise HTTPException(status_code=404, detail="Movie not found on TMDB")
        m = results[0]
        movie = {
            "id": m.get("id"),
            "name": m.get("title"),
            "year": _parse_release_year(m.get("release_date")),
            "description": m.get("overview"),
            "category": "TMDB",
            "genre": ", ".join([TMDB_GENRES.get(g, "Movie") for g in m.get("genre_ids", [])]) if m.get("genre_ids") else "Movie",
            "box_office_millions": None,
            "rating": round(m.get("vote_average", 0), 1),
            "poster_url": f"https://image.tmdb.org/t/p/w500{m.get('poster_path')}" if m.get('poster_path') else None
        }
        return MovieResponse(**movie)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error getting movie details")
        raise HTTPException(status_code=500, detail="Internal error")

@app.get("/api/movies/{name}/{year}/similar", response_model=RecommendationsResponse)
@limiter.limit("30/minute")
async def get_similar_movies_endpoint(
    request: Request,
    name: str,
    year: int = Path(..., ge=1888, le=2100),
    limit: int = Query(8, ge=1, le=20)
):
    """
    TMDB-based similar movies endpoint. Does not use the local dataset.
    Searches TMDB for the given title+year, then returns TMDB's recommendations for that movie.
    """
    try:
        if not TMDB_API_KEY:
            raise HTTPException(status_code=503, detail="TMDB integration is not configured")

        # Search TMDB for the movie title and narrow by year
        results = await tmdb_search_movie(name, year=year, limit=5)
        if not results:
            raise HTTPException(status_code=404, detail="Movie not found on TMDB")

        tmdb_movie = results[0]
        tmdb_id = tmdb_movie.get("id")

        recs = await tmdb_get_recommendations(tmdb_id, top_n=limit)

        recommendations = [
            RecommendationResponse(
                movie=MovieResponse(**m),
                similarity_score=m.get('rating') or 0.0,
                match_reason="TMDB recommendation"
            )
            for m in recs
        ]

        return RecommendationsResponse(
            recommendations=recommendations,
            based_on={
                "query": name,
                "matched_title": tmdb_movie.get("title"),
                "matched_year": _parse_release_year(tmdb_movie.get("release_date")) or year,
                "source": "tmdb"
            },
            total_available=len(recommendations)
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Error getting similar movies from TMDB")
        raise HTTPException(status_code=500, detail="Internal error")


@app.get("/api/recommend/by-title", response_model=RecommendationsResponse)
@limiter.limit("30/minute")
async def recommend_by_title(
    request: Request,
    title: str = Query(..., description="Movie title to base recommendations on"),
    top_n: int = Query(8, ge=1, le=50)
):
    """
    Recommend movies based on a provided movie title. This endpoint is resilient:
    - Attempts to match the title against the local dataset (fast, offline).
    - If no local match is found and TMDB is configured, falls back to TMDB search
      and uses TMDB's recommendations for that title.
    """
    try:
        if not title or not title.strip():
            raise HTTPException(status_code=400, detail="Title is required")

        # Search TMDB for the title (caching is handled inside tmdb_search_movie)
        results = await tmdb_search_movie(title, limit=5)
        if not results:
            raise HTTPException(status_code=404, detail="Movie not found on TMDB")

        movie0 = results[0]
        tmdb_id = movie0.get("id")

        # Fetch TMDB recommendations (caching is handled inside tmdb_get_recommendations)
        recs = await tmdb_get_recommendations(tmdb_id, top_n=top_n)

        recommendations = [
            RecommendationResponse(
                movie=MovieResponse(**m),
                similarity_score=m.get('rating') or 0.0,
                match_reason="TMDB recommendation"
            )
            for m in recs
        ]

        return RecommendationsResponse(
            recommendations=recommendations,
            based_on={"query": title, "matched_title": movie0.get("title"), "source": "tmdb"},
            total_available=len(recommendations)
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Error in recommend_by_title endpoint")
        raise HTTPException(status_code=500, detail="Internal error")

@app.get("/api/recommend/content/by-title", response_model=RecommendationsResponse)
@limiter.limit("30/minute")
async def recommend_content_by_title(
    request: Request,
    title: str = Query(..., description="Movie title to base recommendations on"),
    metric: Literal["weighted", "jaccard", "cosine"] = Query("weighted", description="Similarity metric: weighted, jaccard, cosine"),
    top_n: int = Query(8, ge=1, le=50)
):
    """
    Content-based recommendations using the local dataset (falls back to TMDB for title matching).
    """
    try:
        import movie_recommender as mr

        clean_title = title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="Title is required")

        cache_key = indexed_cache_key("content-by-title", {
            "title": clean_title.casefold(),
            "metric": metric,
            "top_n": top_n,
            "dataset_len": len(mr.movies),
            "has_tmdb": bool(TMDB_API_KEY),
        })
        cached = await cache_get(cache_key)
        if cached is not None:
            return RecommendationsResponse.model_validate(cached)

        # 1) Try local dataset match first
        local_matches = await asyncio.to_thread(mr.find_matches, clean_title, max_results=5)
        if local_matches:
            target = local_matches[0]
            source = "local"
        else:
            # 2) Fallback to TMDB lookup to construct a target movie
            results = await tmdb_search_movie(clean_title, limit=5)
            if not results:
                raise HTTPException(status_code=404, detail="Movie not found (local or TMDB)")
            m = results[0]
            target = {
                "name": m.get("title"),
                "year": _parse_release_year(m.get("release_date")),
                "genre": ", ".join([TMDB_GENRES.get(g, "Movie") for g in m.get("genre_ids", [])]) if m.get("genre_ids") else "Movie",
                "box_office_millions": None,
                "rating": round(m.get("vote_average", 0.0), 1),
                "category": "TMDB"
            }
            mr.ensure_search_fields(target)
            source = "tmdb"

        # 3) Candidates: use local dataset (movie_recommender.movies)
        recommendations_raw = await asyncio.to_thread(
            mr.get_content_recommendations, target, list(mr.movies), metric=metric, limit=top_n
        )

        allowed_fields = {'id', 'name', 'year', 'category', 'genre', 'description', 'box_office_millions', 'rating', 'poster_url'}
        recommendations = [
            RecommendationResponse(
                movie=MovieResponse(**{k: v for k, v in r.items() if k in allowed_fields}),
                similarity_score=r.get('similarity_score', 0.0),
                match_reason=r.get('match_reason', '')
            )
            for r in recommendations_raw
        ]

        response = RecommendationsResponse(
            recommendations=recommendations,
            based_on={"query": title, "matched_source": source, "metric": metric},
            total_available=len(recommendations)
        )
        await cache_set(cache_key, response.model_dump(), expire=1800)
        return response
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error in content-based recommend_by_title endpoint")
        raise HTTPException(status_code=500, detail="Internal error")


@app.get("/api/recommend/content/personalized", response_model=RecommendationsResponse)
@limiter.limit("30/minute")
async def personalized_content_recommendations(
    request: Request,
    metric: Literal["weighted", "jaccard", "cosine"] = Query("weighted", description="Similarity metric: weighted, jaccard, cosine"),
    top_n: int = Query(10, ge=1, le=50),
    include_viewed: bool = Query(False, description="Include movies already in user's favorites")
):
    """
    Personalized content-based recommendations using the user's favorites and the local dataset.
    """
    user_ip = get_client_ip(request)
    try:
        import movie_recommender as mr

        fav_keys, favorite_movies = await async_build_user_favorite_movies(user_ip)
        if not favorite_movies:
            raise HTTPException(status_code=404, detail="No favorites found for user; add favorites first")

        cache_key = indexed_cache_key("content-personalized", {
            "fav_keys": sorted((str(n).lower(), y) for n, y in fav_keys),
            "metric": metric,
            "top_n": top_n,
            "include_viewed": include_viewed,
            "dataset_len": len(mr.movies),
        })
        cached = await cache_get(cache_key)
        if cached is not None:
            return RecommendationsResponse.model_validate(cached)

        candidates = list(mr.movies)
        recommendations_raw = await asyncio.to_thread(
            mr.get_personalized_content_recommendations, favorite_movies, candidates, metric=metric, limit=top_n
        )

        if include_viewed:
            seen_keys = {(str(r.get('name', '')).strip().lower(), r.get('year')) for r in recommendations_raw}
            fav_key_set = {(str(f['name']).strip().lower(), f['year']) for f in favorite_movies}
            for c in candidates:
                c_key = (str(c.get('name', '')).strip().lower(), c.get('year'))
                if c_key in fav_key_set and c_key not in seen_keys:
                    c_copy = c.copy()
                    c_copy['similarity_score'] = 1.0
                    c_copy['match_reason'] = "Already in your favorites"
                    recommendations_raw.append(c_copy)
            recommendations_raw.sort(key=lambda x: x.get('similarity_score', 0.0), reverse=True)
            recommendations_raw = recommendations_raw[:top_n]

        allowed_fields = {'id', 'name', 'year', 'category', 'genre', 'description', 'box_office_millions', 'rating', 'poster_url'}
        recommendations = [
            RecommendationResponse(
                movie=MovieResponse(**{k: v for k, v in r.items() if k in allowed_fields}),
                similarity_score=r.get('similarity_score', 0.0),
                match_reason=r.get('match_reason', '')
            )
            for r in recommendations_raw
        ]

        response = RecommendationsResponse(
            recommendations=recommendations,
            based_on={"source": "local_favorites", "favorites_count": len(favorite_movies), "metric": metric},
            total_available=len(recommendations)
        )
        await cache_set(cache_key, response.model_dump(), expire=1800)
        return response
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error in personalized_content_recommendations endpoint")
        raise HTTPException(status_code=500, detail="Internal error")


@app.get("/api/recommendations", response_model=RecommendationsResponse)
@limiter.limit("30/minute")
async def get_personalized_recommendations(
    request: Request,
    limit: int = Query(10, ge=1, le=50),
    include_viewed: bool = Query(False, description="Include movies user has already favorited")
):
    """
    Get personalized movie recommendations using hybrid strategy.
    """
    user_ip = get_client_ip(request)

    try:
        if not TMDB_API_KEY:
            raise HTTPException(status_code=503, detail="TMDB integration is not configured")

        # 1. Get all of this user's favorite keys. Favorites outside the local
        # dataset remain valid seeds and are resolved through TMDB below.
        fav_keys, favorite_movies = await async_build_user_favorite_movies(user_ip)

        if not favorite_movies:
            fallback_cache_key = f"personalized_no_favs_top_{limit}_v1"
            cached_fallback = await cache_get(fallback_cache_key)
            if cached_fallback is not None:
                return RecommendationsResponse.model_validate(cached_fallback)

            # No favorites, fallback to TMDB popular
            async with tmdb_client_session(timeout=8.0) as client:
                try:
                    resp = await client.get("https://api.themoviedb.org/3/movie/top_rated", params={"api_key": TMDB_API_KEY, "page": 1})
                except Exception:
                    logger.exception("Failed to fetch TMDB top_rated")
                    raise HTTPException(status_code=502, detail="Failed to fetch TMDB data")
                if resp.status_code != 200:
                    raise HTTPException(status_code=502, detail="TMDB top_rated failed")
                try:
                    raw = resp.json().get("results", [])[:limit]
                except ValueError:
                    raise HTTPException(status_code=502, detail="Invalid TMDB response")

                recommendations = []
                for r in raw:
                    recommendations.append({
                        "movie": {
                            "id": r.get("id"),
                            "name": r.get("title"),
                            "year": _parse_release_year(r.get("release_date")),
                            "category": "TMDB",
                            "genre": ", ".join([TMDB_GENRES.get(g, "Movie") for g in r.get("genre_ids", [])]) if r.get("genre_ids") else "Movie",
                            "box_office_millions": None,
                            "rating": round(r.get("vote_average", 0), 1),
                            "description": r.get("overview"),
                            "poster_url": f"https://image.tmdb.org/t/p/w500{r.get('poster_path')}" if r.get('poster_path') else None
                        },
                        "similarity_score": r.get("vote_average", 0.0) / 10.0,
                        "match_reason": "Popular on TMDB (no favorites yet)"
                    })

                fallback_resp = RecommendationsResponse(
                    recommendations=recommendations[:limit],
                    based_on={"source": "tmdb_popular", "favorites_count": 0},
                    total_available=len(recommendations)
                )
                await cache_set(fallback_cache_key, fallback_resp.model_dump(), expire=1800)
                return fallback_resp

        # 2. For each favorite, pull TMDB recommendations
        sorted_fav_keys = sorted(list(fav_keys), key=lambda item: (str(item[0]).lower(), item[1]))
        cache_key = indexed_cache_key("personalized-recommendations", {
            "user_ip": user_ip,
            "fav_keys": sorted_fav_keys,
            "limit": limit,
            "include_viewed": include_viewed
        })
        cached = await cache_get(cache_key)
        if cached is not None:
            logger.info(f"Returning cached personalized recommendations for user {user_ip}")
            return RecommendationsResponse.model_validate(cached) if isinstance(cached, dict) else cached

        tmdb_candidates = []
        seen_ids = set()

        async def get_recs_for_favorite(name, year, client):
            search_results = await tmdb_search_movie(name, year=year, limit=5, client=client)
            if not search_results:
                return []
            tmdb_id = search_results[0].get("id")
            if not tmdb_id:
                return []
            recs, similar = await asyncio.gather(
                tmdb_get_recommendations(tmdb_id, top_n=15, client=client),
                tmdb_get_similar(tmdb_id, top_n=15, client=client),
            )
            return recs + similar

        async with tmdb_client_session(timeout=15.0) as client:
            tasks = [get_recs_for_favorite(name, year, client) for name, year in sorted_fav_keys[:5]]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception) or not res:
                    continue
                for r in res:
                    if r.get('id') in seen_ids:
                        continue
                    seen_ids.add(r.get('id'))
                    tmdb_candidates.append(r)

        # 3. Collect candidate pool (deduplicated)
        if not tmdb_candidates:
            tmdb_candidates = await tmdb_discover(limit=50)

        # 4. Convert candidates to content format and score with content-based filtering
        content_candidates = [convert_tmdb_to_content_format(c) for c in tmdb_candidates]

        scored_candidates = get_personalized_content_recommendations(
            favorite_movies=favorite_movies,
            candidate_movies=content_candidates,
            metric="weighted",
            limit=len(content_candidates)
        )

        # 5. Re-include favorited candidates when include_viewed=True, else keep filtered
        fav_names_years = {(str(name).strip().lower(), year) for name, year in fav_keys}
        if include_viewed:
            present_keys = {(str(c.get('name', '')).strip().lower(), c.get('year', 0)) for c in scored_candidates}
            for c in content_candidates:
                c_key = (str(c.get('name', '')).strip().lower(), c.get('year', 0))
                if c_key in fav_names_years and c_key not in present_keys:
                    c_copy = c.copy()
                    c_copy['similarity_score'] = 1.0
                    c_copy['match_reason'] = "Already in your favorites"
                    scored_candidates.append(c_copy)
            scored_candidates.sort(key=lambda x: x.get('similarity_score', 0.0), reverse=True)
            filtered_candidates = scored_candidates
        else:
            filtered_candidates = [
                candidate for candidate in scored_candidates
                if (str(candidate.get('name', '')).strip().lower(), candidate.get('year', 0)) not in fav_names_years
            ]

        # Build recommendations response
        recommendations = [
            {
                "movie": {
                    "id": c.get("id"),
                    "name": c.get("name"),
                    "year": c.get("year"),
                    "category": c.get("category"),
                    "genre": c.get("genre"),
                    "description": c.get("description"),
                    "box_office_millions": c.get("box_office_millions"),
                    "rating": c.get("rating"),
                    "poster_url": c.get("poster_url")
                },
                "similarity_score": c.get("similarity_score", 0.0),
                "match_reason": c.get("match_reason", "Content-based similarity")
            }
            for c in filtered_candidates[:limit]
        ]

        based_on = {
            "source": "hybrid_tmdb_content",
            "favorites_count": len(favorite_movies),
            "candidate_pool_size": len(tmdb_candidates),
            "strategy": "TMDB recommendations + content-based re-ranking"
        }

        response = RecommendationsResponse(
            recommendations=recommendations,
            based_on=based_on,
            total_available=len(filtered_candidates)
        )

        # Cache for 30 minutes
        await cache_set(cache_key, response.model_dump(), expire=1800)

        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error generating personalized recommendations")
        raise HTTPException(status_code=500, detail="Internal error")

@app.get("/api/recommendations/hybrid", response_model=RecommendationsResponse)
@limiter.limit("20/minute")
async def get_hybrid_recommendations_endpoint(
    request: Request,
    tmdb_id: Optional[int] = Query(None, ge=1, description="TMDB movie ID to base recommendations on"),
    genres: Optional[str] = Query(None, description="Comma-separated genre names"),
    year_min: Optional[int] = Query(None, ge=1888, le=2100, description="Minimum release year"),
    year_max: Optional[int] = Query(None, ge=1888, le=2100, description="Maximum release year"),
    rating_min: Optional[float] = Query(None, ge=0.0, le=10.0, description="Minimum rating"),
    limit: int = Query(20, ge=1, le=50),
    tmdb_weight: float = Query(0.4, ge=0.0, le=1.0, description="Weight for TMDB popularity (0.0-1.0)"),
    content_weight: float = Query(0.6, ge=0.0, le=1.0, description="Weight for content score (0.0-1.0)")
):
    """
    Hybrid recommendations combining TMDB data with content-based scoring.
    """
    user_ip = get_client_ip(request)

    if year_min is not None and year_max is not None and year_min > year_max:
        raise HTTPException(status_code=422, detail="year_min cannot be greater than year_max")

    if not TMDB_API_KEY:
        raise HTTPException(status_code=503, detail="TMDB integration is not configured")

    try:
        # Parse genres if provided
        genre_list = [g.strip() for g in genres.split(',') if g.strip()] if genres else []
        genre_ids = get_genre_ids_from_names(genre_list) if genre_list else []

        # Get user's favorite movies for personalization
        fav_keys = await async_get_user_favorite_keys(user_ip)
        favorite_movies = []
        if fav_keys:
            _, favorite_movies = await asyncio.to_thread(_build_favorite_movies_from_keys, fav_keys)

        hybrid_cache_key = indexed_cache_key("hybrid-recommendations", {
            "tmdb_id": tmdb_id,
            "genres": genre_list,
            "genre_ids": genre_ids,
            "year_min": year_min,
            "year_max": year_max,
            "rating_min": rating_min,
            "limit": limit,
            "tmdb_weight": tmdb_weight,
            "content_weight": content_weight,
            "favorite_keys": sorted(
                [(name, year) for name, year in fav_keys],
                key=lambda item: (str(item[0]).lower(), item[1]),
            ),
        })
        cached_response = await cache_get(hybrid_cache_key)
        if cached_response is not None:
            logger.info("Returning cached hybrid recommendations")
            return RecommendationsResponse.model_validate(cached_response)

        # Get hybrid recommendations
        hybrid_recs = await get_hybrid_recommendations(
            tmdb_id=tmdb_id,
            favorite_movies=favorite_movies if favorite_movies else None,
            genre_ids=genre_ids if genre_ids else None,
            year_min=year_min,
            year_max=year_max,
            rating_min=rating_min,
            limit=limit,
            tmdb_weight=tmdb_weight,
            content_weight=content_weight
        )

        # Convert to RecommendationsResponse format
        recommendations = []
        for rec in hybrid_recs:
            recommendations.append({
                "movie": {
                    "id": rec.get("id"),
                    "name": rec.get("name"),
                    "year": rec.get("year"),
                    "category": rec.get("category"),
                    "genre": rec.get("genre"),
                    "description": rec.get("description"),
                    "box_office_millions": rec.get("box_office_millions"),
                    "rating": rec.get("rating"),
                    "poster_url": rec.get("poster_url")
                },
                "similarity_score": rec.get("hybrid_score", 0.0),
                "match_reason": f"Hybrid: TMDB score {rec.get('tmdb_score', 0.0):.2f} + Content score {rec.get('content_score', 0.0):.2f}"
            })

        based_on = {
            "tmdb_id": tmdb_id,
            "genres": genre_list,
            "year_range": {"min": year_min, "max": year_max},
            "rating_min": rating_min,
            "weights": {"tmdb": tmdb_weight, "content": content_weight},
            "favorites_count": len(favorite_movies)
        }

        response = RecommendationsResponse(
            recommendations=recommendations,
            based_on=based_on,
            total_available=len(hybrid_recs)
        )
        await cache_set(hybrid_cache_key, response.model_dump(), expire=1800)
        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in hybrid recommendations endpoint")
        raise HTTPException(status_code=500, detail="Internal error")


@app.get("/api/recommendations/discovery", response_model=RecommendationsResponse)
@limiter.limit("20/minute")
async def get_discovery_recommendations(
    request: Request,
    limit: int = Query(10, ge=1, le=30)
):
    """
    Get "Discovery" recommendations - movies outside usual preferences but highly rated.
    Surprises the user with hidden gems they might not have found otherwise.
    """
    user_ip = get_client_ip(request)

    try:
        if not TMDB_API_KEY:
            raise HTTPException(status_code=503, detail="TMDB integration is not configured")

        prefs = await async_get_user_preferences(user_ip)
        liked_genres = prefs.get("liked_genres", set())
        viewed_normalized = {
            (str(name).strip().lower(), year)
            for name, year in prefs.get("viewed_movies", set())
        }

        # Use cached TMDB discover results to find high-rated movies outside user's liked genres
        discover_cache_key = "tmdb_discovery_pool_v1"
        raw = await cache_get(discover_cache_key)
        if raw is None:
            async def _fetch_discovery_pool():
                params = {"api_key": TMDB_API_KEY, "sort_by": "vote_average.desc", "vote_count.gte": 200, "page": 1}
                async with tmdb_client_session(timeout=10.0) as client:
                    try:
                        resp = await client.get("https://api.themoviedb.org/3/discover/movie", params=params)
                    except Exception:
                        logger.exception("Failed to fetch TMDB discover")
                        raise HTTPException(status_code=502, detail="Failed to reach TMDB")
                if resp.status_code != 200:
                    logger.warning("TMDB discover failed with status %s", resp.status_code)
                    raise HTTPException(status_code=502, detail="TMDB discover failed")
                try:
                    results = resp.json().get("results", [])
                except ValueError:
                    raise HTTPException(status_code=502, detail="Invalid TMDB response")
                await cache_set(discover_cache_key, results, expire=3600)
                return results

            raw = await coalesced_tmdb_call(discover_cache_key, _fetch_discovery_pool)

        candidates = []
        for r in raw:
            title = r.get('title') or ''
            year = _parse_release_year(r.get('release_date'))
            if (title.strip().lower(), year) in viewed_normalized:
                continue
            # encourage different genres
            genres = set(TMDB_GENRES.get(g, '').lower() for g in r.get('genre_ids', []) if TMDB_GENRES.get(g))
            overlap = len(genres & liked_genres)
            # compute discovery score
            score = 0
            reasons = []
            rating = r.get('vote_average', 0)
            if rating >= 8.0:
                score += 40
                reasons.append('Critically acclaimed')
            elif rating >= 7.5:
                score += 25
            if liked_genres:
                if overlap == 0:
                    score += 20
                    reasons.append('New genre for you')
                elif overlap == 1:
                    score += 10
            vote_count = r.get('vote_count', 0) or 0
            if rating >= 7.5 and vote_count < 1500:
                score += 10
                reasons.append('Hidden gem')
            if score >= 30:
                reason_str = reasons[0] if reasons else 'Discovery pick'
                candidates.append({
                    'movie': {
                        'id': r.get('id'),
                        'name': title,
                        'year': year,
                        'category': 'TMDB',
                        'genre': ", ".join([TMDB_GENRES.get(g, 'Movie') for g in r.get('genre_ids', [])]) if r.get('genre_ids') else 'Movie',
                        'box_office_millions': None,
                        'rating': round(r.get('vote_average', 0), 1),
                        'description': r.get('overview'),
                        'poster_url': f"https://image.tmdb.org/t/p/w500{r.get('poster_path')}" if r.get('poster_path') else None
                    },
                    'score': min(score, 100),
                    'reason': reason_str
                })
        candidates.sort(key=lambda x: x['score'], reverse=True)
        recommendations = [
            RecommendationResponse(
                movie=MovieResponse(**item['movie']),
                similarity_score=item['score'],
                match_reason=item['reason']
            )
            for item in candidates[:limit]
        ]
        return RecommendationsResponse(
            recommendations=recommendations,
            based_on={'mode': 'tmdb_discovery'},
            total_available=len(recommendations)
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error generating TMDB discovery recommendations")
        raise HTTPException(status_code=500, detail="Internal error")

@app.exception_handler(404)
async def not_found_handler(request, exc):
    if isinstance(exc, FastAPIHTTPException) and exc.detail:
        return JSONResponse(status_code=404, content={"detail": exc.detail})
    return JSONResponse(status_code=404, content={"detail": "Resource not found"})

@app.exception_handler(500)
async def internal_error_handler(request, exc):
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("api:app", host=HOST, port=PORT, reload=RELOAD)
