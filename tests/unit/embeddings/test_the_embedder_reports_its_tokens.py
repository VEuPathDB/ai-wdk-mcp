from __future__ import annotations

from openai.types.create_embedding_response import CreateEmbeddingResponse

from veupathdb_mcp.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingSettings,
    EmbeddingUsage,
    OpenAIEmbedder,
    use_embedding_usage_reporter,
)


async def _billed(
    texts: list[str], model: str, dimensions: int
) -> CreateEmbeddingResponse:
    return CreateEmbeddingResponse.model_validate(
        {
            "object": "list",
            "model": model,
            "usage": {"prompt_tokens": 7 * len(texts), "total_tokens": 7 * len(texts)},
            "data": [
                {"object": "embedding", "index": i, "embedding": [1.0] * dimensions}
                for i, _ in enumerate(texts)
            ],
        },
    )


async def test_each_request_reports_the_tokens_it_was_billed() -> None:
    settings = EmbeddingSettings(openai_api_key="test-key", embedding_batch_size=2)
    reported: list[EmbeddingUsage] = []
    use_embedding_usage_reporter(reported.append)
    try:
        vectors = await OpenAIEmbedder(
            settings=settings, embed_call=_billed
        ).embed_documents(["one", "two", "three"])
    finally:
        use_embedding_usage_reporter(None)

    assert [len(vector) for vector in vectors] == [EMBEDDING_DIMENSIONS] * 3
    assert sorted(usage.input_tokens for usage in reported) == [7, 14]
    assert {usage.model for usage in reported} == {settings.embedding_model}
