# Pharmacy AI Assistant

> **Archived prototype.** This repository is an early pilot of a pharmacy chatbot and is no longer developed.
> The production assistant is a separate project (`pharmassist-shopify`); nothing here runs in production.
>
> **Do not use it for medical advice.** It is a software experiment, not a medical device. Its answers are
> not checked by a pharmacist or a doctor. In an emergency call **112**.

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)

A Bulgarian-language assistant that points to OTC products for a described symptom. It runs a local
MedGemma model (MLX, Apple Silicon), searches a product catalogue in ChromaDB and answers from fixed
templates. It is kept public as a reference for the hard-coded safety layer and its tests.

**What is not in the repository:** the model weights and the product catalogue. You bring both.

## Architecture

```
User (Bulgarian)
      │
      ▼
┌─────────────────┐
│ Hard-coded       │──── Emergency or urgent? ──▶ fixed message (112 / see a doctor), no products
│ safety layer     │
└────────┬────────┘
         │
         ▼
┌─────────────────┐     One local LLM call (MedGemma 4B):
│ Unified          │     intent, safety level, symptoms, reasoning
│ processor        │──── safety level emergency/urgent, or no usable answer ──▶ fixed message, no products
└────────┬────────┘
         │
         ▼
┌─────────────────┐     1. ChromaDB vector search
│ Product          │     2. OTC-only, age and contraindication filters
│ retrieval        │     3. LLM refinement
└────────┬────────┘
         │
         ▼
┌─────────────────┐     Templates + validation of model-written text
│ Response builder │     (garbage, doses, prescription medicines)
└─────────────────┘
```

Catalogue questions ("Имате ли ...?") and comparisons skip the LLM and are answered from templates.
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the details.

## Safety layer

- **Emergency and urgent symptoms** are matched in code before anything else: literal phrases plus
  patterns for verb forms, word order and third person (`src/safety.py`). A match returns a fixed message
  and no products.
- **The model's safety level is read before its intent verdict**, and the more severe of the keyword and
  the model finding wins.
- **Fail closed:** model output that is not valid JSON, or has no known safety level, is treated as
  "not assessed": fixed message with 112, no products.
- **OTC only:** a product is shown only if the catalogue marks it `is_otc = true`.
- **Model-written text** is dropped when it states a dose or names a prescription medicine.
- **User text** is stripped of control tokens and prompt tags before it enters the prompt.
- **Logs** hold the length and a hash of a question, never its text.

`tests/test_safety_regressions.py` holds the bypasses found in review and the shopping questions that must
keep working.

## Quick start

Requirements: Python 3.11+, a Mac with Apple Silicon (MLX), about 8 GB of disk for the models.

```bash
# 1. Pinned dependencies
pip install -r requirements.txt

# 2. Model weights (needs a Hugging Face account)
huggingface-cli login
huggingface-cli download mlx-community/medgemma-4b-it-bf16 --local-dir models/medgemma-4b-it-bf16

# 3. Your product catalogue (format: data/README.md), then build the index
export VIAPHARMA_PRODUCT_CSV_PATH=/path/to/products.csv
python -m src.product_store --reload

# 4. Server (Swagger UI at http://localhost:8000/docs)
python api_server.py
```

Without a catalogue file the loader stops with `Product catalogue not found: <path>` and names the setting.

The API is OpenAI-compatible, so a client such as Open WebUI can be pointed at `http://localhost:8000/v1`
(model `viapharma-assistant`).

## API endpoints

| Endpoint | Auth | Description |
|----------|------|-------------|
| `POST /v1/chat/completions` | optional chat key | Chat (OpenAI-compatible, `stream` supported) |
| `GET /v1/models` | - | List models (OpenAI-compatible) |
| `GET /health`, `/health/live`, `/health/ready` | - | Health and probes |
| `GET /hints` | - | Bulgarian UI hints |
| `GET /metrics`, `GET /metrics/prometheus` | admin key | Request counts, latencies, cache statistics |
| `POST /cache/clear` | admin key | Clear in-memory caches |
| `POST /admin/reload` | admin key | Rebuild the product index from the catalogue CSV |

Admin endpoints answer `503` until `VIAPHARMA_RELOAD_API_KEY` is set, then need
`Authorization: Bearer <key>`. Chat needs a Bearer key only when `VIAPHARMA_CHAT_API_KEY` is set.

Inference runs on one worker (concurrent MLX inference crashes). The queue in front of it is bounded:
a full queue answers `503`, a client that already holds its share answers `429`, both with `Retry-After`.

## Configuration

Settings live in `src/config.py` (pydantic-settings). Use environment variables with the `VIAPHARMA_`
prefix or a `.env` file.

| Variable | Default | Description |
|----------|---------|-------------|
| `VIAPHARMA_PRODUCT_CSV_PATH` | `data/products_processed.csv` | Product catalogue CSV (not shipped) |
| `VIAPHARMA_MEDGEMMA_MODEL_PATH` | `./models/medgemma-4b-it-bf16` | MedGemma weights |
| `VIAPHARMA_RELOAD_API_KEY` | unset | Admin key; admin endpoints are disabled without it |
| `VIAPHARMA_CHAT_API_KEY` | unset | If set, chat requires this Bearer key |
| `VIAPHARMA_MAX_QUEUED_REQUESTS` | 4 | Requests waiting for or running on the worker |
| `VIAPHARMA_MAX_QUEUED_REQUESTS_PER_CLIENT` | 2 | Places in the queue per client IP |
| `VIAPHARMA_REQUEST_TIMEOUT_SECONDS` | 60 | Timeout of one chat request |
| `VIAPHARMA_RATE_LIMIT_PER_MINUTE` | 30 | Rate limit per IP |
| `VIAPHARMA_ENABLE_RATE_LIMITING` | true | Enable rate limiting |
| `VIAPHARMA_MAX_MESSAGE_LENGTH` | 2000 | Max user message length |
| `VIAPHARMA_PREWARM_MODELS` | true | Load models on startup |
| `VIAPHARMA_API_PORT` | 8000 | API server port |
| `VIAPHARMA_LOG_LEVEL` | INFO | Logging level |
| `VIAPHARMA_LOG_JSON` | true | JSON structured logging |

## Testing

```bash
pytest                      # whole suite with coverage (minimum 35%)
ruff check . && ruff format --check .
```

The suite needs no model weights, no catalogue and no network: models and the product index are test
doubles, and the catalogue is a synthetic fixture (`tests/fixtures/sample_products.csv`).
`tests/test_e2e_regression.py` is the exception: it drives the real pipeline and is skipped unless the
weights and a catalogue are on disk.

## Dependencies

`requirements.in` lists the direct dependencies, `requirements.txt` is the pinned set compiled from it:

```bash
uv pip compile requirements.in --universal --python-version 3.11 -o requirements.txt
```

## Docker

```bash
docker-compose up -d        # mounts ./data (catalogue + index), ./models and ./logs
```

MLX inference needs Apple Silicon; the image is useful for the API surface, not for fast inference.

## Project structure

```
pharmacy-ai-assistant/
├── api_server.py                  # OpenAI-compatible FastAPI server
├── src/
│   ├── config.py                  # Settings (pydantic-settings)
│   ├── logging_config.py          # Structured logging, audit log
│   ├── safety.py                  # Hard-coded safety layer
│   ├── unified_processor.py       # One LLM call: intent, safety, reasoning
│   ├── medical_model.py           # MedGemma MLX wrapper, shared weights
│   ├── translator.py              # EN→BG translation (MarianMT)
│   ├── product_store.py           # ChromaDB vector search
│   ├── data_loader.py             # Catalogue CSV loader
│   ├── common/                    # Product and result models, contraindications
│   ├── pipeline/                  # Orchestrator, matching, validation, response templates
│   ├── prompts/                   # LLM prompt
│   └── utils/                     # Text validation helpers
├── tests/                         # Unit and integration tests, contracts, fixtures
├── scripts/                       # One-off maintenance scripts from the pilot
├── data/                          # README with the catalogue format; data files are git-ignored
└── docs/                          # Architecture and history of the pilot
```

## License

MIT License — See [LICENSE](LICENSE) for details.
