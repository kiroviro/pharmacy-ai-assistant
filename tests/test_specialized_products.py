"""A query about a specialised skin condition gets the notice that the catalogue has only alternatives."""


def test_atopic_skin_query(make_pipeline, sample_search_results):
    pipeline = make_pipeline(products=sample_search_results)

    response = pipeline.process("Имате ли крем за атопична кожа?").response

    for expected in (
        "атопична кожа / атопичен дерматит",
        "Атопичният дерматит",
        "Препоръчани специализирани продукти",
        "Алтернативи в наличност",
        "дерматолог",
    ):
        assert expected in response
