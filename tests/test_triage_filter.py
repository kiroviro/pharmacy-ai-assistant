"""Model-written triage warnings that carry text from unrelated products are dropped (Issue #17)."""

from src.unified_processor import (
    ExtractionResult,
    IntentResult,
    ReasoningResult,
    SafetyResult,
    UnifiedProcessorResult,
)

VALID_WARNING = "Потърсете лекар, ако дрезгавият глас продължи повече от две седмици"
GARBAGE_WARNINGS = [
    "Грижа за зъбні протези при дрезгав глас",
    "Използвайте репелент срещу комари всяка вечер",
]


def test_triage_garbage_filtering(make_pipeline, sample_search_results):
    model_result = UnifiedProcessorResult(
        intent=IntentResult(is_pharmacy_related=True, confidence=0.9),
        safety=SafetyResult(level="safe"),
        extraction=ExtractionResult(symptoms=["hoarse voice"]),
        reasoning=ReasoningResult(
            treatment_category="throat",
            explanation_bg="Ларингитът е възпаление на гласните връзки.",
            warnings_bg=[*GARBAGE_WARNINGS, VALID_WARNING],
        ),
    )
    pipeline = make_pipeline(model_result=model_result, products=sample_search_results)

    response = pipeline.process("Какво да направя при ларингит?").response

    assert VALID_WARNING in response
    for garbage in ("протези", "репелент", "комар"):
        assert garbage not in response.lower()
