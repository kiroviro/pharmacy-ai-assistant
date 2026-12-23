"""
ViaPharma OTC Chatbot - OpenAI-Compatible API Server

Exposes the pipeline as an OpenAI-compatible API for integration
with Open WebUI and other OpenAI-compatible clients.
"""

import asyncio
import gc
import json
import secrets
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import mlx.core as mx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from src.config import get_settings
from src.data_loader import resolve_csv_path
from src.logging_config import (
    get_logger,
    hash_for_audit,
    init_default_logger,
    log_medical_query,
    set_request_id,
)
from src.pipeline.orchestrator import get_pipeline

# Load settings
settings = get_settings()

# Initialize logging
init_default_logger(level=settings.log_level, json_format=settings.log_json)
logger = get_logger("viapharma.api")

# Thread pool for running blocking operations
# Using 1 worker to serialize requests for memory safety
# VALIDATED: MLX segfaults with concurrent inference (exit code 139)
# For scaling: use horizontal pod replication, not threading
executor = ThreadPoolExecutor(max_workers=1)


class RequestQueue:
    """
    Admission control for the single inference worker.

    A request holds a place from the moment it is accepted until the worker thread is done
    with it (a client-side timeout does not free the place: the inference keeps running).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._places: Counter[str] = Counter()

    def is_full(self) -> bool:
        with self._lock:
            return self._places.total() >= settings.max_queued_requests

    def try_enter(self, client: str) -> bool:
        """Take a place for the client. False when the queue or the client's share is full."""
        with self._lock:
            if self._places.total() >= settings.max_queued_requests:
                return False
            if self._places[client] >= settings.max_queued_requests_per_client:
                return False
            self._places[client] += 1
            return True

    def leave(self, client: str) -> None:
        with self._lock:
            self._places[client] -= 1
            if self._places[client] <= 0:
                del self._places[client]


request_queue = RequestQueue()

# Rate limiting storage (simple in-memory implementation)
rate_limit_store: dict[str, list[float]] = {}
_rate_limit_last_eviction: float = 0.0
_RATE_LIMIT_EVICTION_INTERVAL = 300  # Evict stale IPs every 5 minutes

# Metrics tracking
metrics_store = {
    "requests_total": 0,
    "requests_success": 0,
    "requests_failed": 0,
    "requests_medical": 0,
    "requests_non_medical": 0,
    "requests_red_flag": 0,
    "total_latency_ms": 0.0,
}


# =============================================================================
# Input Validation
# =============================================================================


def validate_message(message: str) -> str:
    """Validate and sanitize user message, raising HTTPException if invalid."""
    if not message:
        raise HTTPException(status_code=400, detail="Съобщението е празно")

    message = message.strip()

    if len(message) < settings.min_message_length:
        raise HTTPException(
            status_code=400, detail=f"Съобщението е твърде кратко (мин. {settings.min_message_length} символа)"
        )

    if len(message) > settings.max_message_length:
        raise HTTPException(
            status_code=400, detail=f"Съобщението е твърде дълго (макс. {settings.max_message_length} символа)"
        )

    # Strip control characters (keep newlines and tabs)
    return "".join(char for char in message if char.isprintable() or char in "\n\t")


def check_rate_limit(client_ip: str) -> bool:
    """Check if client has exceeded rate limit. Returns True if within limit."""
    global _rate_limit_last_eviction

    if not settings.enable_rate_limiting:
        return True

    now = time.time()
    window_start = now - 60

    # Periodic eviction of stale IPs to prevent unbounded memory growth
    if now - _rate_limit_last_eviction > _RATE_LIMIT_EVICTION_INTERVAL:
        stale_ips = [
            ip for ip, timestamps in rate_limit_store.items() if not timestamps or timestamps[-1] < window_start
        ]
        for ip in stale_ips:
            del rate_limit_store[ip]
        _rate_limit_last_eviction = now

    if client_ip not in rate_limit_store:
        rate_limit_store[client_ip] = []

    # Remove old entries and check limit
    rate_limit_store[client_ip] = [ts for ts in rate_limit_store[client_ip] if ts > window_start]

    if len(rate_limit_store[client_ip]) >= settings.rate_limit_per_minute:
        return False

    rate_limit_store[client_ip].append(now)
    return True


def get_client_ip(request: Request) -> str:
    """Get client IP from the socket connection (not spoofable headers)."""
    return request.client.host if request.client else "unknown"


# =============================================================================
# API Models (OpenAI-compatible)
# =============================================================================


class Message(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    model: str = "viapharma-assistant"
    messages: list[Message]
    temperature: float | None = 0.7
    max_tokens: int | None = 2048
    stream: bool | None = False


class Choice(BaseModel):
    index: int
    message: Message
    finish_reason: str


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatCompletionResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage


class ModelInfo(BaseModel):
    id: str
    object: str = "model"
    created: int
    owned_by: str
    description: str = ""
    meta: dict = {}


class ModelsResponse(BaseModel):
    object: str = "list"
    data: list[ModelInfo]


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    models_loaded: dict
    products_count: int
    uptime_seconds: float


# =============================================================================
# Hints
# =============================================================================

MODEL_HINTS = [
    "Имам главоболие и се чувствам уморен",
    "Какво да взема за настинка?",
    "Боли ме гърлото от няколко дни",
    "Имам стомашни болки и гадене",
    "Търся нещо за алергия",
    "Какво помага при безсъние?",
    "Имам болки в мускулите след тренировка",
    "Търся витамини за имунитет",
]

MODEL_DESCRIPTION = "Аптечен асистент за препоръки на продукти без рецепта. Опишете вашите симптоми на български език."


# =============================================================================
# Application Lifecycle
# =============================================================================

# Track startup time for uptime calculation
startup_time: float = 0


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup/shutdown."""
    global startup_time
    startup_time = time.time()

    logger.info("=" * 60)
    logger.info("ViaPharma Аптечен Асистент - API Сървър")
    logger.info("=" * 60)

    # Pre-warm models if configured
    if settings.prewarm_models:
        logger.info("Pre-warming models...")
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(executor, _warmup_models)
        logger.info("Models ready!")

    logger.info("OpenAI-съвместими endpoints:")
    logger.info("  GET  /v1/models           (списък модели)")
    logger.info("  POST /v1/chat/completions (чат)")
    logger.info("  GET  /health              (статус)")
    logger.info("  GET  /hints               (примерни въпроси)")
    logger.info(f"Свържете Open WebUI към: http://localhost:{settings.api_port}/v1")
    logger.info("=" * 60)

    yield

    # Cleanup
    logger.info("Shutting down...")
    executor.shutdown(wait=True)  # Wait for pending tasks to complete
    gc.collect()
    try:
        mx.metal.clear_cache()
    except Exception as e:
        logger.debug(f"MLX cache cleanup failed: {e}")


def _warmup_models():
    """Pre-load models (runs in thread pool)."""
    try:
        pipeline = get_pipeline()
        # Trigger lazy loading of each component
        _ = pipeline.medical_model
        _ = pipeline.translator
        pipeline.translator.load_all()
        _ = pipeline.product_store
    except Exception as e:
        logger.error(f"Failed to pre-warm models: {e}")


# =============================================================================
# FastAPI Application
# =============================================================================

app = FastAPI(
    title="ViaPharma Аптечен Асистент",
    description="API за аптечен чатбот - препоръки за продукти без рецепта на български език",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS for Open WebUI and viapharma.us
# Parse allowed origins from config (comma-separated)
cors_origins = [origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


def _is_chat_endpoint(path: str) -> bool:
    """Check if path is a chat endpoint."""
    return "/chat/" in path or "/completions" in path


@app.middleware("http")
async def request_middleware(request: Request, call_next):
    """Log requests and handle rate limiting."""
    request_id = set_request_id()
    client_ip = get_client_ip(request)
    start_time = time.time()
    is_chat = _is_chat_endpoint(request.url.path)

    # Check rate limit for chat endpoints
    if is_chat and not check_rate_limit(client_ip):
        logger.warning("Rate limit exceeded", extra={"client_ip": client_ip})
        return JSONResponse(status_code=429, content={"detail": "Твърде много заявки. Моля, изчакайте минута."})

    if settings.enable_request_logging:
        logger.info(
            "Request started",
            extra={
                "method": request.method,
                "path": request.url.path,
                "client_ip": client_ip,
                "request_id": request_id,
            },
        )

    response = await call_next(request)
    duration_ms = (time.time() - start_time) * 1000

    if is_chat:
        metrics_store["total_latency_ms"] += duration_ms

    if settings.enable_request_logging:
        logger.info(
            "Request completed",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": round(duration_ms, 2),
                "request_id": request_id,
            },
        )

    response.headers["X-Request-ID"] = request_id
    response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
    return response


_GC_INTERVAL_SECONDS = 60  # Run GC every 60 seconds instead of every request
_last_gc_time: float = 0.0


@app.middleware("http")
async def memory_cleanup_middleware(request: Request, call_next):
    """
    Periodic memory cleanup after inference requests.
    Runs GC at most once per minute instead of every request.
    """
    global _last_gc_time
    response = await call_next(request)

    if "/chat/completions" in request.url.path:
        now = time.time()
        if now - _last_gc_time > _GC_INTERVAL_SECONDS:
            try:
                gc.collect()
                mx.metal.clear_cache()
            except Exception as e:
                logger.debug(f"MLX cache cleanup failed: {e}")
            _last_gc_time = now

    return response


# =============================================================================
# Endpoints
# =============================================================================


@app.get("/")
async def root():
    """Basic health check endpoint."""
    return {"status": "ok", "service": "ViaPharma Аптечен Асистент", "description": MODEL_DESCRIPTION, "language": "bg"}


@app.get("/health/live")
async def liveness():
    """Kubernetes liveness probe. Returns 200 if process is alive."""
    return {"status": "alive"}


@app.get("/health/ready")
async def readiness():
    """Kubernetes readiness probe. Returns 200 if models loaded, 503 otherwise."""
    pipeline = get_pipeline()

    medgemma_ready = pipeline._medical_model is not None and pipeline._medical_model._loaded
    if not medgemma_ready:
        raise HTTPException(status_code=503, detail="MedGemma model not loaded")

    try:
        products_count = pipeline.product_store.collection.count()
        if products_count == 0:
            raise HTTPException(status_code=503, detail="Product store empty or not initialized")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Product store empty or not initialized") from None

    return {"status": "ready", "models": {"medgemma": medgemma_ready}, "products_count": products_count}


@app.get("/health", response_model=HealthResponse)
async def health_check():
    """Detailed health check with model status."""
    pipeline = get_pipeline()

    models_loaded = {
        "medgemma": pipeline._medical_model is not None and pipeline._medical_model._loaded,
        "translator_en_bg": pipeline._translator is not None and pipeline._translator._en_to_bg_model is not None,
    }

    try:
        products_count = pipeline.product_store.collection.count()
    except Exception:
        products_count = 0

    return HealthResponse(
        status="healthy" if any(models_loaded.values()) else "starting",
        service="ViaPharma Аптечен Асистент",
        version="1.0.0",
        models_loaded=models_loaded,
        products_count=products_count,
        uptime_seconds=round(time.time() - startup_time, 2) if startup_time else 0,
    )


def _require_bearer(request: Request, expected_key: str) -> None:
    """Verify the Bearer token of the Authorization header. Raises HTTPException(401) if it does not match."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer ") or not secrets.compare_digest(
        auth_header[7:].encode(), expected_key.encode()
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing Authorization header.")


def _require_admin_auth(request: Request) -> None:
    """Admin endpoints are closed (503) until an admin key is configured, then require it (401)."""
    if settings.reload_api_key is None:
        raise HTTPException(
            status_code=503,
            detail="Admin endpoints are disabled: VIAPHARMA_RELOAD_API_KEY is not set.",
        )
    _require_bearer(request, settings.reload_api_key)


@app.post("/cache/clear")
async def clear_cache(req: Request):
    """Clear in-memory caches (translator, medical model, unified processor). Use before e2e tests for a clean run."""
    _require_admin_auth(req)
    pipeline = get_pipeline()
    cleared = []
    if pipeline._translator is not None and hasattr(pipeline._translator, "clear_cache"):
        pipeline._translator.clear_cache()
        cleared.append("translator")
    if pipeline._medical_model is not None and hasattr(pipeline._medical_model, "clear_cache"):
        pipeline._medical_model.clear_cache()
        cleared.append("medical_model")
    if pipeline._unified_processor is not None and hasattr(pipeline._unified_processor, "clear_cache"):
        pipeline._unified_processor.clear_cache()
        cleared.append("unified_processor")
    logger.info("Caches cleared", extra={"cleared": cleared})
    return {"ok": True, "cleared": cleared}


_reload_in_progress: bool = False


@app.post("/admin/reload")
async def admin_reload(req: Request):
    """
    Reload the product catalogue from the CSV at VIAPHARMA_PRODUCT_CSV_PATH into ChromaDB.

    Requires: Authorization: Bearer <VIAPHARMA_RELOAD_API_KEY>
    Returns 202 immediately; reload runs in the background (~30-60s).
    Poll GET /health for products_count to confirm completion.
    """
    global _reload_in_progress

    _require_admin_auth(req)

    try:
        resolve_csv_path(settings.product_csv_path)
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e)) from None

    if _reload_in_progress:
        return JSONResponse(
            status_code=409,
            content={"status": "reload_in_progress", "message": "A reload is already running."},
        )

    _reload_in_progress = True

    async def _do_reload():
        global _reload_in_progress
        try:
            pipeline = get_pipeline()
            count = await asyncio.to_thread(
                pipeline.product_store.load_products, csv_path=settings.product_csv_path, force_reload=True
            )
            logger.info("Admin reload complete", extra={"products_loaded": count})
        except Exception as e:
            logger.error(f"Admin reload failed: {e}", exc_info=True)
        finally:
            _reload_in_progress = False

    asyncio.create_task(_do_reload())
    return JSONResponse(
        status_code=202,
        content={
            "status": "reload_started",
            "message": "Reload started in background. Poll /health for products_count to confirm.",
        },
    )


@app.get("/hints")
async def get_hints():
    """Get suggested medical queries in Bulgarian for UI display."""
    return {
        "hints": MODEL_HINTS,
        "placeholder": "Опишете вашите симптоми...",
        "welcome_message": "Здравейте! Аз съм вашият аптечен асистент. Как мога да ви помогна днес?",
        "examples_title": "Примерни въпроси:",
    }


@app.get("/metrics")
async def get_metrics(req: Request):
    """Get application metrics for monitoring."""
    _require_admin_auth(req)
    pipeline = get_pipeline()

    avg_latency = (
        metrics_store["total_latency_ms"] / metrics_store["requests_total"]
        if metrics_store["requests_total"] > 0
        else 0.0
    )

    cache_stats = _get_cache_stats(pipeline)

    # Log cache performance for operational monitoring
    if cache_stats and metrics_store["requests_total"] > 0:
        for cache_name, stats in cache_stats.items():
            if stats and isinstance(stats, dict):
                # Handle nested translator stats
                if cache_name == "translator":
                    for direction, dir_stats in stats.items():
                        if dir_stats:
                            _log_cache_performance(f"translator_{direction}", dir_stats)
                else:
                    _log_cache_performance(cache_name, stats)

    try:
        products_count = pipeline.product_store.collection.count()
    except Exception:
        products_count = 0

    return JSONResponse(
        content={
            "requests": {
                "total": int(metrics_store["requests_total"]),
                "success": int(metrics_store["requests_success"]),
                "failed": int(metrics_store["requests_failed"]),
                "medical": int(metrics_store["requests_medical"]),
                "non_medical": int(metrics_store["requests_non_medical"]),
                "red_flag": int(metrics_store["requests_red_flag"]),
            },
            "latency": {
                "average_ms": round(float(avg_latency), 2),
                "total_ms": round(float(metrics_store["total_latency_ms"]), 2),
            },
            "cache": cache_stats,
            "products_count": int(products_count),
            "uptime_seconds": round(time.time() - startup_time, 2) if startup_time else 0,
            "rate_limit_ips_tracked": len(rate_limit_store),
        }
    )


def _log_cache_performance(cache_name: str, stats: dict) -> None:
    """Log cache performance metrics for operational visibility."""
    hit_rate = stats.get("hit_rate_percent", 0.0)
    hits = stats.get("hits", 0)
    misses = stats.get("misses", 0)
    size = stats.get("size", 0)

    # Only log if cache has seen usage
    if hits + misses > 0:
        logger.info(
            f"Cache performance: {cache_name}",
            extra={
                "cache": cache_name,
                "hit_rate_percent": round(hit_rate, 2),
                "hits": hits,
                "misses": misses,
                "size": size,
                "efficiency": "good" if hit_rate >= 50 else "poor" if hit_rate < 30 else "moderate",
            },
        )


def _get_cache_stats(pipeline) -> dict:
    """Get all cache stats (translator, medical model, unified processor)."""
    result = {}

    # Translator cache stats
    if pipeline._translator is not None and hasattr(pipeline._translator, "get_cache_stats"):
        try:
            stats = pipeline._translator.get_cache_stats()
            # Verify it's a real dict (not a Mock)
            if isinstance(stats, dict):
                bg_to_en = stats.get("bg_to_en")
                en_to_bg = stats.get("en_to_bg")
                result["translator"] = {
                    "bg_to_en": dict(bg_to_en) if isinstance(bg_to_en, dict) else None,
                    "en_to_bg": dict(en_to_bg) if isinstance(en_to_bg, dict) else None,
                }
        except Exception as e:
            logger.debug(f"Translator cache stats unavailable: {e}")

    # Medical model (MedGemma) cache stats
    if pipeline._medical_model is not None and hasattr(pipeline._medical_model, "get_cache_stats"):
        try:
            stats = pipeline._medical_model.get_cache_stats()
            # Verify it's a real dict (not a Mock)
            if isinstance(stats, dict):
                result["medical_reasoning"] = stats
        except Exception as e:
            logger.debug(f"Medical model cache stats unavailable: {e}")

    # Unified processor cache stats
    if (
        hasattr(pipeline, "_unified_processor")
        and pipeline._unified_processor is not None
        and hasattr(pipeline._unified_processor, "get_cache_stats")
    ):
        try:
            stats = pipeline._unified_processor.get_cache_stats()
            # Verify it's a real dict (not a Mock)
            if isinstance(stats, dict):
                result["unified_processor"] = stats
        except Exception as e:
            logger.debug(f"Unified processor cache stats unavailable: {e}")

    return result if result else None


@app.get("/metrics/prometheus")
async def prometheus_metrics(req: Request):
    """
    Export metrics in Prometheus format for monitoring systems.

    Requires: Authorization: Bearer <VIAPHARMA_RELOAD_API_KEY>

    Standard Prometheus text format compatible with:
    - Prometheus server
    - Grafana
    - DataDog
    - Other monitoring tools
    """
    _require_admin_auth(req)
    pipeline = get_pipeline()

    lines = [
        "# HELP viapharma_requests_total Total number of requests",
        "# TYPE viapharma_requests_total counter",
        f'viapharma_requests_total{{status="success"}} {metrics_store["requests_success"]}',
        f'viapharma_requests_total{{status="failed"}} {metrics_store["requests_failed"]}',
        "",
        "# HELP viapharma_requests_by_type Requests by type",
        "# TYPE viapharma_requests_by_type counter",
        f'viapharma_requests_by_type{{type="medical"}} {metrics_store["requests_medical"]}',
        f'viapharma_requests_by_type{{type="non_medical"}} {metrics_store["requests_non_medical"]}',
        f'viapharma_requests_by_type{{type="red_flag"}} {metrics_store["requests_red_flag"]}',
        "",
        "# HELP viapharma_latency_total_ms Total latency in milliseconds",
        "# TYPE viapharma_latency_total_ms counter",
        f"viapharma_latency_total_ms {metrics_store['total_latency_ms']:.2f}",
        "",
        "# HELP viapharma_latency_avg_ms Average latency in milliseconds",
        "# TYPE viapharma_latency_avg_ms gauge",
    ]

    avg_latency = (
        metrics_store["total_latency_ms"] / metrics_store["requests_total"]
        if metrics_store["requests_total"] > 0
        else 0.0
    )
    lines.append(f"viapharma_latency_avg_ms {avg_latency:.2f}")
    lines.append("")

    # Products count
    try:
        products_count = pipeline.product_store.collection.count()
    except Exception:
        products_count = 0

    lines.extend(
        [
            "# HELP viapharma_products_total Total products in catalog",
            "# TYPE viapharma_products_total gauge",
            f"viapharma_products_total {products_count}",
            "",
        ]
    )

    # Cache metrics - Medical reasoning
    if pipeline._medical_model is not None and hasattr(pipeline._medical_model, "get_cache_stats"):
        try:
            cache_stats = pipeline._medical_model.get_cache_stats()
            lines.extend(
                [
                    "# HELP viapharma_cache_size Current cache size",
                    "# TYPE viapharma_cache_size gauge",
                    f'viapharma_cache_size{{cache="medical_reasoning"}} {cache_stats["size"]}',
                    "",
                    "# HELP viapharma_cache_hits_total Cache hits",
                    "# TYPE viapharma_cache_hits_total counter",
                    f'viapharma_cache_hits_total{{cache="medical_reasoning"}} {cache_stats["hits"]}',
                    "",
                    "# HELP viapharma_cache_misses_total Cache misses",
                    "# TYPE viapharma_cache_misses_total counter",
                    f'viapharma_cache_misses_total{{cache="medical_reasoning"}} {cache_stats["misses"]}',
                    "",
                ]
            )
        except Exception as e:
            logger.debug(f"Medical model cache stats unavailable: {e}")

    # Uptime
    lines.extend(
        [
            "# HELP viapharma_uptime_seconds Server uptime in seconds",
            "# TYPE viapharma_uptime_seconds gauge",
            f"viapharma_uptime_seconds {time.time() - startup_time:.2f}"
            if startup_time
            else "viapharma_uptime_seconds 0",
            "",
        ]
    )

    # Rate limiting
    lines.extend(
        [
            "# HELP viapharma_rate_limit_ips_tracked Number of IPs being rate limited",
            "# TYPE viapharma_rate_limit_ips_tracked gauge",
            f"viapharma_rate_limit_ips_tracked {len(rate_limit_store)}",
        ]
    )

    return PlainTextResponse(content="\n".join(lines), media_type="text/plain; charset=utf-8")


@app.get("/v1/models", response_model=ModelsResponse)
@app.get("/models", response_model=ModelsResponse)
async def list_models():
    """List available models (OpenAI-compatible)."""
    return ModelsResponse(
        data=[
            ModelInfo(
                id="viapharma-assistant",
                created=int(time.time()),
                owned_by="viapharma",
                description=MODEL_DESCRIPTION,
                meta={
                    "hints": MODEL_HINTS,
                    "language": "bg",
                    "category": "medical",
                },
            )
        ]
    )


@app.post("/v1/chat/completions", response_model=ChatCompletionResponse)
@app.post("/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(request: ChatCompletionRequest, req: Request):
    """OpenAI-compatible chat completions endpoint."""
    if settings.chat_api_key is not None:
        _require_bearer(req, settings.chat_api_key)

    user_message = _extract_user_message(request.messages)
    if not user_message:
        logger.warning("No user message in request")
        raise HTTPException(status_code=400, detail="Няма съобщение от потребителя")

    user_message = validate_message(user_message)
    logger.info(
        "Chat request", extra={"model": request.model, "message_length": len(user_message), "stream": request.stream}
    )

    # Streaming and plain requests share one path: same queue, timeout, metrics and audit.
    client_ip = get_client_ip(req)
    result = await _process_with_timeout(user_message, client_ip)

    logger.debug(
        "Pipeline result",
        extra={
            "is_medical": result.is_medical,
            "is_red_flag": result.is_red_flag,
            "response_length": len(result.response),
        },
    )

    _update_metrics(result)
    _log_audit(user_message, result, client_ip)

    if request.stream:
        return _stream_response(result.response, request.model)
    return _build_chat_response(request, result)


def _extract_user_message(messages: list[Message]) -> str | None:
    """Extract the last user message from the message list."""
    for msg in reversed(messages):
        if msg.role == "user":
            return msg.content
    return None


async def _process_with_timeout(user_message: str, client_ip: str):
    """
    Process message through pipeline on the single worker, with a bounded queue and a timeout.

    A full queue is refused at once (503), as is a client that already holds its share (429),
    so one client cannot make everybody else wait for a timeout.
    """
    if not request_queue.try_enter(client_ip):
        if request_queue.is_full():
            status_code, detail = 503, "Сървърът е зает. Моля, опитайте отново след малко."
        else:
            status_code, detail = 429, "Предишните ви въпроси още се обработват. Моля, изчакайте отговора."
        raise HTTPException(status_code=status_code, detail=detail, headers={"Retry-After": "10"})

    job = executor.submit(_process_message, user_message)
    # The place is freed when the worker is done with the job (or the job is cancelled while
    # still waiting), not at the timeout: a running inference cannot be interrupted.
    job.add_done_callback(lambda _: request_queue.leave(client_ip))
    try:
        return await asyncio.wait_for(asyncio.wrap_future(job), timeout=settings.request_timeout_seconds)
    except TimeoutError:
        logger.error("Request timed out")
        metrics_store["requests_total"] += 1
        metrics_store["requests_failed"] += 1
        raise HTTPException(status_code=504, detail="Заявката отне твърде дълго. Моля, опитайте отново.") from None
    except Exception as e:
        logger.error(f"Pipeline error: {e}", exc_info=True)
        metrics_store["requests_total"] += 1
        metrics_store["requests_failed"] += 1
        raise HTTPException(
            status_code=500, detail="Вътрешна грешка при обработка. Проверете логовете на сървъра."
        ) from e


def _update_metrics(result) -> None:
    """Update metrics based on pipeline result."""
    metrics_store["requests_total"] += 1
    metrics_store["requests_success"] += 1
    if result.is_medical:
        metrics_store["requests_medical"] += 1
    else:
        metrics_store["requests_non_medical"] += 1
    if result.is_red_flag:
        metrics_store["requests_red_flag"] += 1


def _log_audit(user_message: str, result, client_ip: str) -> None:
    """Log medical query for compliance audit."""
    product_skus = []
    if hasattr(result, "selected_products") and result.selected_products:
        for p in result.selected_products:
            sku = getattr(p, "id", None) or getattr(p, "sku", None)
            if sku:
                product_skus.append(str(sku))

    log_medical_query(
        query_hash=hash_for_audit(user_message),
        is_medical=result.is_medical,
        is_red_flag=result.is_red_flag,
        products_recommended=product_skus,
        safety_severity="red_flag" if result.is_red_flag else "none",
        response_length=len(result.response),
        client_ip_hash=hash_for_audit(client_ip),
    )


def _build_chat_response(request: ChatCompletionRequest, result) -> ChatCompletionResponse:
    """Build OpenAI-compatible chat completion response."""
    prompt_tokens = sum(len(m.content.split()) * 2 for m in request.messages)
    completion_tokens = len(result.response.split()) * 2

    return ChatCompletionResponse(
        id=f"chatcmpl-{uuid.uuid4().hex[:8]}",
        created=int(time.time()),
        model=request.model,
        choices=[
            Choice(
                index=0,
                message=Message(role="assistant", content=result.response),
                finish_reason="stop",
            )
        ],
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def _process_message(user_message: str):
    """Process message through pipeline (runs in thread pool)."""
    pipeline = get_pipeline()
    return pipeline.process(user_message)


def _stream_response(response_text: str, model: str) -> StreamingResponse:
    """Send a finished pipeline answer in SSE format (OpenAI streaming format)."""

    async def generate():
        response_id = f"chatcmpl-{uuid.uuid4().hex[:8]}"
        created = int(time.time())

        words = response_text.split(" ")
        for i, word in enumerate(words):
            chunk_content = word + (" " if i < len(words) - 1 else "")
            chunk = {
                "id": response_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"content": chunk_content}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

        final_chunk = {
            "id": response_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(final_chunk)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


# =============================================================================
# Main
# =============================================================================

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=settings.api_host, port=settings.api_port, log_level="warning")
