"""Text that leaked from unrelated products into model output must be detected as garbage."""

import pytest

from src.pipeline.response_validator import TextValidator


@pytest.mark.parametrize(
    ("text", "is_garbage"),
    [
        ("Това е лекарство за температура. Те могат да бъдат средство за защита на личните данни.", True),
        ("Препоръчвам парацетамол. Също има зъбні протези в аптеката.", True),
        ("За температура е добре да вземете ибупрофен. Репелент за комари.", True),
        ("За температура е добре да вземете ибупрофен. Пийте много течности.", False),
    ],
)
def test_garbage_detection(text, is_garbage):
    assert TextValidator().contains_garbage(text) is is_garbage
