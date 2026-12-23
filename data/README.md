# Data Directory

The product catalogue is **not part of this repository**. Bring your own CSV and point the
application at it:

```bash
export VIAPHARMA_PRODUCT_CSV_PATH=/path/to/your/products.csv   # default: data/products_processed.csv
python -m src.product_store --reload                           # builds the ChromaDB index
```

Without the file the loader stops with `Product catalogue not found: <path>` and names the setting.
`data/*.csv` is git-ignored: do not commit a catalogue, your own or anybody else's.

A small synthetic example with invented products is in `tests/fixtures/sample_products.csv`.

## Catalogue format

UTF-8 CSV with a header row.

| Column | Type | Required | Description |
|--------|------|----------|-------------|
| `sku` | string | Yes | Unique product identifier |
| `barcode` | string | No | Product barcode/EAN |
| `title` | string | Yes | Product name (Bulgarian); rows without a title are skipped |
| `url_handle` | string | No | URL slug for the product page |
| `price_eur` | float | Yes | Price in euro |
| `brand` | string | No | Product brand name |
| `manufacturer` | string | No | Manufacturer name |
| `category` | string | No | Product category |
| `tags` | string | No | Comma-separated tags |
| `target_audience` | string | No | Target group (e.g. "Възрастни", "Деца") |
| `form` | string | No | Form (e.g. "Таблетки", "Сироп", "Крем") |
| `description` | string | Yes | Product description (Bulgarian) |
| `composition` | string | No | Active ingredients |
| `usage` | string | No | Usage instructions |
| `contraindications` | string | No | Contraindications and warnings |
| `image_url` | string | No | Product image URL |
| `status` | string | No | Only rows with `Active` are loaded |
| `is_otc` | boolean | Yes | `true` for products sold without prescription. Any other value, or no value, keeps the product out of every answer |

## Generated folders

- `chromadb/` - vector index built from the catalogue (git-ignored, rebuilt with `--reload`)
- `metrics/`, `queries/` - local evaluation output (git-ignored)
