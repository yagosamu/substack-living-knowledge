"""Sparse full-text ranking and dense cosine retrieval over Postgres/pgvector."""

from __future__ import annotations

import json
from typing import Any, TypedDict
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from living_kb.sources.embedder import EmbeddingUsage

SPARSE_SQL = """
SELECT p.text, a.title, a.url,
       ts_rank_cd(p.search_vector, websearch_to_tsquery('english', :query)) AS score
FROM passages AS p
JOIN articles AS a ON a.id = p.article_id
WHERE p.search_vector @@ websearch_to_tsquery('english', :query)
ORDER BY score DESC, p.id ASC
LIMIT :limit
"""

DENSE_SQL = """
SELECT p.id, p.text, a.title, a.url, p.embedding <=> CAST(:vector AS vector) AS distance
FROM passages AS p
JOIN articles AS a ON a.id = p.article_id
ORDER BY p.embedding <=> CAST(:vector AS vector)
LIMIT :limit
"""

COST_SQL = """
INSERT INTO costs (call_id, article_id, model, input_tokens, output_tokens, estimated_usd)
VALUES (:call_id, NULL, :model, :input_tokens, 0, :estimated_usd)
"""


class PassageMetadata(TypedDict):
    text: str
    title: str | None
    url: str


class SearchResult(PassageMetadata):
    score: float


def _metadata(row: Row[Any]) -> PassageMetadata:
    return {
        "text": str(row.text),
        "title": None if row.title is None else str(row.title),
        "url": str(row.url),
    }


def _sparse_result(row: Row[Any]) -> SearchResult:
    return {**_metadata(row), "score": float(row.score)}


def _dense_result(row: Row[Any]) -> SearchResult:
    return {**_metadata(row), "score": 1.0 - float(row.distance)}


async def search_sparse(session: AsyncSession, query: str, limit: int) -> list[SearchResult]:
    """Rank passages by Postgres full-text ranking over the generated tsvector."""
    rows = (await session.execute(text(SPARSE_SQL), {"query": query, "limit": limit})).all()
    return [_sparse_result(row) for row in rows]


async def search_dense(
    session: AsyncSession, vector: list[float], limit: int
) -> list[SearchResult]:
    """Use the HNSW cosine index, then break equal distances by passage id.

    HNSW is approximate, so a tie across the limit boundary may not be stable: the index can
    choose a different equal-distance row set before the Python tie-break runs.
    """
    rows = (
        await session.execute(
            text(DENSE_SQL),
            {"vector": json.dumps(vector), "limit": limit},
        )
    ).all()
    ordered = sorted(rows, key=lambda row: (float(row.distance), int(row.id)))[:limit]
    return [_dense_result(row) for row in ordered]


async def record_query_cost(session: AsyncSession, usage: EmbeddingUsage) -> str:
    """Book one paid query embedding before retrieval runs; tokens remain the source of truth.

    The session is committed so the row is durable before retrieval can fail.
    """
    call_id = uuid4().hex
    await session.execute(
        text(COST_SQL),
        {
            "call_id": call_id,
            "model": usage["model"],
            "input_tokens": usage["input_tokens"],
            "estimated_usd": usage["estimated_usd"],
        },
    )
    await session.commit()
    return call_id
