"""Knowledge articles for capability search (docs/plans/capability_discovery_p2_plan.md §2, §12).

Documented DB seam, the same one ``tests/api/knowledge_sources/test_knowledge_query.py``
uses: articles and their chunk embeddings come from a git sync no test can
run, so ``insert_knowledge_article`` writes them on the test session
(``db.flush()``, rolled back with the test). Sources are created and marked
``connected`` through the API.

The query embedding is never computed for real: ``patched_query_embedding``
replaces ``embedding_service.generate_query_embedding`` (looked up as a module
attribute by every caller) with a mock returning ``QUERY_EMBEDDING``, so the
vector search ranks the stored chunks with its real cosine logic.
``fail=True`` raises ``EmbeddingError`` instead (a missing provider key).
"""
import hashlib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core.config import settings
from app.models import KnowledgeArticle, KnowledgeArticleChunk
from app.services.knowledge.embedding_service import EmbeddingError
from tests.stubs.knowledge_embeddings import (
    EMBEDDING_DIMS,
    EMBEDDING_MODEL,
    QUERY_EMBEDDING,
    RELEVANT_EMBEDDING,
)
from tests.utils.knowledge_source import create_knowledge_source

QUERY_EMBEDDING_PATCH = "app.services.knowledge.embedding_service.generate_query_embedding"
_VERIFY_ACCESS_PATCH = "app.services.knowledge.knowledge_source_service.verify_repository_access"


def connected_knowledge_source(
    client: TestClient,
    superuser_headers: dict[str, str],
    *,
    access_level: str = "public",
    name: str | None = None,
) -> dict:
    """A knowledge source created by the superuser and checked ``connected``."""
    source = create_knowledge_source(
        client, superuser_headers, name=name, access_level=access_level
    )
    with patch(_VERIFY_ACCESS_PATCH, return_value=(True, "Repository accessible")):
        r = client.post(
            f"{settings.API_V1_STR}/knowledge-sources/{source['id']}/check-access",
            headers=superuser_headers,
        )
    assert r.status_code == 200 and r.json()["accessible"] is True, r.text
    return source


def insert_knowledge_article(
    db: Session,
    source_id: str,
    *,
    title: str,
    description: str = "How to call the invoice API.",
    content: str | None = None,
    tags: list[str] | None = None,
    embedding: list[float] = RELEVANT_EMBEDDING,
) -> str:
    """One article with one chunk (DB seam); returns the article id."""
    body = content or f"# {title}\n\n{description}\n"
    article = KnowledgeArticle(
        git_repo_id=uuid.UUID(str(source_id)),
        title=title,
        description=description,
        tags=tags or ["api"],
        features=[],
        file_path=f"articles/{uuid.uuid4().hex[:8]}.md",
        content=body,
        content_hash=hashlib.sha256(body.encode()).hexdigest(),
    )
    db.add(article)
    db.flush()
    db.add(
        KnowledgeArticleChunk(
            article_id=article.id,
            chunk_index=0,
            chunk_text=body,
            embedding=embedding,
            embedding_model=EMBEDDING_MODEL,
            embedding_dimensions=EMBEDDING_DIMS,
        )
    )
    db.flush()
    return str(article.id)


@contextmanager
def patched_query_embedding(*, fail: bool = False) -> Iterator[MagicMock]:
    """Patch the query embedding; yields the mock (count its calls)."""
    mock = MagicMock(return_value=(QUERY_EMBEDDING, EMBEDDING_DIMS))
    if fail:
        mock.side_effect = EmbeddingError("GOOGLE_API_KEY is not configured")
    with patch(QUERY_EMBEDDING_PATCH, mock):
        yield mock
