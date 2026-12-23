"""
Centralized configuration for ViaPharma chatbot.

Uses pydantic-settings for type-safe configuration with environment variable support.
All hardcoded values should be moved here.
"""

from functools import lru_cache

from pydantic import Field

# Check if pydantic-settings is available, fallback to dataclass if not
try:
    from pydantic_settings import BaseSettings

    PYDANTIC_SETTINGS_AVAILABLE = True
except ImportError:
    from pydantic import BaseModel as BaseSettings

    PYDANTIC_SETTINGS_AVAILABLE = False


class Settings(BaseSettings):
    """
    Application settings loaded from environment variables.

    Environment variables are prefixed with VIAPHARMA_ (e.g., VIAPHARMA_API_PORT=8080)
    """

    # ==========================================================================
    # API Server
    # ==========================================================================
    api_host: str = Field(default="0.0.0.0", description="API server host")
    api_port: int = Field(default=8000, description="API server port")
    debug: bool = Field(default=False, description="Enable debug mode")

    # ==========================================================================
    # Models
    # ==========================================================================
    medgemma_model_path: str = Field(default="./models/medgemma-4b-it-bf16", description="Path to MedGemma model")
    medgemma_max_tokens: int = Field(default=250, description="Max tokens for MedGemma")
    medgemma_temperature: float = Field(default=0.3, description="Temperature for MedGemma")

    # Translation models (Helsinki-NLP)
    translation_model_bg_en: str = Field(
        default="Helsinki-NLP/opus-mt-bg-en", description="Bulgarian to English translation model"
    )
    translation_model_en_bg: str = Field(
        default="Helsinki-NLP/opus-mt-en-bg", description="English to Bulgarian translation model"
    )

    # Embedding model for product search
    embedding_model: str = Field(
        default="paraphrase-multilingual-MiniLM-L12-v2", description="Sentence transformer model for embeddings"
    )

    # ==========================================================================
    # Database
    # ==========================================================================
    chromadb_path: str = Field(default="data/chromadb", description="ChromaDB storage path")
    chromadb_collection: str = Field(default="viapharma_products", description="ChromaDB collection name")

    # ==========================================================================
    # Product Settings
    # ==========================================================================
    product_base_url: str = Field(default="https://viapharma.us/products", description="Base URL for product links")
    product_csv_path: str = Field(
        default="data/products_processed.csv",
        description="Path to the product catalogue CSV (not shipped with the repository, see data/README.md)",
    )

    # ==========================================================================
    # Pipeline Settings
    # ==========================================================================
    vector_search_top_k: int = Field(default=10, description="Number of candidates from vector search")
    llm_refine_top_k: int = Field(default=3, description="Number of products after LLM refinement")
    max_products_per_ingredient: int = Field(default=1, description="Max products per ingredient (for deduplication)")
    translation_cache_size: int = Field(default=1000, description="Max entries in translation cache")

    # Medical reasoning generation
    medical_reasoning_max_tokens: int = Field(default=500, description="Max tokens for medical reasoning generation")
    medical_reasoning_temperature: float = Field(
        default=0.3, description="Temperature for medical reasoning (higher = more creative)"
    )

    # ==========================================================================
    # Security & Limits
    # ==========================================================================
    max_message_length: int = Field(default=2000, description="Maximum user message length")
    min_message_length: int = Field(default=2, description="Minimum user message length")
    rate_limit_per_minute: int = Field(default=30, description="Max requests per minute per IP")
    request_timeout_seconds: int = Field(default=60, description="Request timeout in seconds (hard cap)")
    cors_origins: str = Field(
        default="https://viapharma.us,https://www.viapharma.us,http://localhost:3000,http://localhost:3007,http://localhost:8080",
        description="Comma-separated list of allowed CORS origins",
    )
    reload_api_key: str | None = Field(
        default=None,
        description=(
            "Bearer token for the admin endpoints (/admin/reload, /cache/clear, /metrics, /metrics/prometheus). "
            "If unset, they return 503."
        ),
    )
    chat_api_key: str | None = Field(
        default=None,
        description="Bearer token for the chat endpoints. If unset, chat is open (rate and queue limits still apply).",
    )
    max_queued_requests: int = Field(
        default=4, description="Chat requests waiting for or running on the single inference worker; more get 503"
    )
    max_queued_requests_per_client: int = Field(
        default=2, description="Places in the queue one client IP may hold at a time; more get 429"
    )

    # ==========================================================================
    # Logging
    # ==========================================================================
    log_level: str = Field(default="INFO", description="Log level (DEBUG, INFO, WARNING, ERROR)")
    log_json: bool = Field(default=True, description="Use JSON format for logs (recommended for production)")
    log_file: str | None = Field(default=None, description="Optional log file path")

    # ==========================================================================
    # Feature Flags
    # ==========================================================================
    enable_rate_limiting: bool = Field(default=True, description="Enable rate limiting")
    enable_request_logging: bool = Field(default=True, description="Log all requests")
    prewarm_models: bool = Field(default=True, description="Pre-load models on startup")

    # ==========================================================================
    # Translation & Language Settings
    # ==========================================================================
    generate_bulgarian_directly: bool = Field(
        default=False, description="Generate Bulgarian responses directly from MedGemma (skip translation, faster)"
    )

    # ==========================================================================
    # Unified Processor (LLM-driven architecture)
    # ==========================================================================
    unified_processor_enabled: bool = Field(
        default=True, description="Enable unified LLM processor (replaces hard-coded patterns)"
    )
    unified_processor_temperature: float = Field(
        default=0.1, description="Temperature for unified processor (low for consistency)"
    )
    unified_processor_max_tokens: int = Field(default=1200, description="Max tokens for unified processor response")
    unified_processor_cache_size: int = Field(default=500, description="Cache size for unified processor results")
    unified_processor_timeout_ms: int = Field(default=5000, description="Timeout for unified processor inference")
    fallback_to_hardcoded: bool = Field(
        default=True, description="Fall back to hard-coded patterns if unified processor fails"
    )

    if PYDANTIC_SETTINGS_AVAILABLE:
        model_config = {
            "env_prefix": "VIAPHARMA_",
            "env_file": ".env",
            "env_file_encoding": "utf-8",
            "extra": "ignore",
        }


@lru_cache
def get_settings() -> Settings:
    """
    Get cached settings instance.

    Settings are loaded once and cached for the lifetime of the application.
    To reload settings, call get_settings.cache_clear() first.
    """
    return Settings()
