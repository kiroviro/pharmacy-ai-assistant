"""Tests for loading the product catalogue from the configured CSV path."""

from pathlib import Path

import pytest

from src.config import get_settings
from src.data_loader import load_products

SAMPLE_CSV = Path(__file__).parent / "fixtures" / "sample_products.csv"


@pytest.fixture
def fresh_settings():
    """Let a test set VIAPHARMA_* variables without leaking cached settings."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_loads_only_active_products():
    products = load_products(str(SAMPLE_CSV))

    assert len(products) == 12
    assert "T-013" not in {p.sku for p in products}
    first = products[0]
    assert (first.sku, first.price_eur, first.tags) == ("T-001", 2.10, ["болка", "температура"])


def test_prescription_only_product_is_flagged():
    products = {p.sku: p for p in load_products(str(SAMPLE_CSV))}

    assert products["T-012"].is_otc is False
    assert products["T-001"].is_otc is True


def test_path_comes_from_settings_when_not_given(monkeypatch, fresh_settings):
    monkeypatch.setenv("VIAPHARMA_PRODUCT_CSV_PATH", str(SAMPLE_CSV))

    assert len(load_products()) == 12


def test_missing_file_error_names_the_path_and_the_setting(monkeypatch, fresh_settings, tmp_path):
    missing = tmp_path / "no_such_file.csv"
    monkeypatch.setenv("VIAPHARMA_PRODUCT_CSV_PATH", str(missing))

    with pytest.raises(FileNotFoundError) as error:
        load_products()

    assert str(missing) in str(error.value)
    assert "VIAPHARMA_PRODUCT_CSV_PATH" in str(error.value)
