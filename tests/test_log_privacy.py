"""A health question must not reach the application log in clear text (only its length and a hash)."""

import json
import logging

import pytest

from tests.test_safety_regressions import model_json


class RecordCollector(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def logged_text():
    """Everything the application loggers received, messages and extra fields, as one string."""
    collector = RecordCollector()
    root_logger = logging.getLogger("viapharma")
    previous_level = root_logger.level
    root_logger.addHandler(collector)
    root_logger.setLevel(logging.DEBUG)
    yield lambda: "\n".join(
        record.getMessage() + json.dumps(vars(record), default=str, ensure_ascii=False) for record in collector.records
    )
    root_logger.removeHandler(collector)
    root_logger.setLevel(previous_level)


@pytest.mark.parametrize(
    ("query", "model_output", "private_word"),
    [
        pytest.param("от три дни имам сърбеж в интимната област", model_json("safe"), "сърбеж", id="model-path"),
        pytest.param("от три дни имам сърбеж", 'Sorry: "itching for three days"', "itching", id="unparsed-reply"),
        pytest.param("Имате ли крем за хемороиди?", model_json("safe"), "хемороиди", id="catalogue-path"),
        pytest.param("повръщам кръв", model_json("safe"), "кръв", id="red-flag"),
        pytest.param("от вчера ми е зле", model_json("urgent"), "dizziness", id="model-flags"),
    ],
)
def test_question_is_not_logged_in_clear_text(
    make_pipeline, sample_search_results, logged_text, query, model_output, private_word
):
    pipeline = make_pipeline(model_output=model_output, products=sample_search_results)

    pipeline.process(query)

    assert logged_text(), "the test must see the log records"
    assert private_word not in logged_text().lower()
