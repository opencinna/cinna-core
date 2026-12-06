"""Capability search, ``knowledge`` rows (plan §2): articles the caller may read.

Rows come from the vector search over the caller's accessible knowledge
sources (public, superuser, or shared with the user or their group). The
query embedding is a synchronous provider call: async callers run the search
in a threadpool. When it fails (no API key, provider error) the search
returns no knowledge rows and the ``knowledge_unavailable`` warning.

Knowledge rows have no install: their actions are ``use_in_chat`` and
``open``, and trust is always ``admin`` (sources are superuser-managed).
"""

from __future__ import annotations

import logging
import uuid

from sqlmodel import Session, select

from app.core.config import settings
from app.models.addons.capabilities import (
    KNOWLEDGE_UNAVAILABLE,
    CapabilityKnowledgeArticlePublic,
    CapabilityKnowledgeArticleSource,
    CapabilityRow,
    CapabilitySource,
)
from app.models.addons.directory import DirectoryPublisher
from app.models.knowledge.knowledge import AIKnowledgeGitRepo, KnowledgeArticle
from app.models.users.user import User
from app.services.knowledge import embedding_service
from app.services.knowledge.knowledge_access_service import get_accessible_source_ids
from app.services.knowledge.vector_search_service import search_knowledge

logger = logging.getLogger(__name__)

KNOWLEDGE_REF_PREFIX = "knowledge:"
_SUMMARY_MAX = 500


def is_knowledge_ref(ref: str) -> bool:
    return ref.startswith(KNOWLEDGE_REF_PREFIX)


def article_web_url(article_id: uuid.UUID) -> str:
    return f"{settings.FRONTEND_HOST.rstrip('/')}/knowledge/{article_id}"


class CapabilityKnowledgeSource:
    # ── Public entry points ────────────────────────────────────────────

    @staticmethod
    def search(
        session: Session, user: User, q: str, cap: int
    ) -> tuple[list[CapabilityRow], list[str]]:
        """Up to ``cap`` article rows for ``q`` and any warnings.

        No accessible source means no embedding call and no warning.
        """
        if cap <= 0 or not get_accessible_source_ids(session=session, user_id=user.id):
            return [], []
        try:
            query_embedding, _ = embedding_service.generate_query_embedding(
                q, model=embedding_service.DEFAULT_EMBEDDING_MODEL
            )
            # A savepoint: a failed statement must not abort the caller's
            # transaction, which the policy lookup after this still needs.
            # Manual (not ``with``) so a test harness that restarts its own
            # savepoint on transaction end can still open one.
            savepoint = session.begin_nested()
            try:
                articles = search_knowledge(
                    session=session,
                    query_embedding=query_embedding,
                    user_id=user.id,
                    embedding_model=embedding_service.DEFAULT_EMBEDDING_MODEL,
                    limit=cap,
                )
            except Exception:
                savepoint.rollback()
                raise
            savepoint.commit()
        except Exception:  # EmbeddingError, provider or vector search failure
            logger.exception("Knowledge search for capabilities failed")
            return [], [KNOWLEDGE_UNAVAILABLE]
        rows = [
            CapabilityKnowledgeSource._row(
                article_id=a.id,
                title=a.title,
                description=a.description,
                source_id=a.git_repo_id,
                source_name=a.source_name,
            )
            for a in articles[:cap]
        ]
        return rows, []

    @staticmethod
    def resolve(session: Session, user: User, ref: str) -> CapabilityRow | None:
        """The row ``ref`` names, or ``None`` when missing or not accessible."""
        if not is_knowledge_ref(ref):
            return None
        found = CapabilityKnowledgeSource._load(
            session, user, ref[len(KNOWLEDGE_REF_PREFIX) :]
        )
        if found is None:
            return None
        article, source = found
        return CapabilityKnowledgeSource._row(
            article_id=article.id,
            title=article.title,
            description=article.description,
            source_id=source.id,
            source_name=source.name,
        )

    @staticmethod
    def article(
        session: Session, user: User, article_id: uuid.UUID
    ) -> CapabilityKnowledgeArticlePublic | None:
        """The full article (no content cap), or ``None`` when missing or not
        accessible; callers answer both with the same 404."""
        found = CapabilityKnowledgeSource._load(session, user, str(article_id))
        if found is None:
            return None
        article, source = found
        return CapabilityKnowledgeArticlePublic(
            id=article.id,
            title=article.title,
            description=article.description,
            content=article.content,
            file_path=article.file_path,
            tags=list(article.tags or []),
            source=CapabilityKnowledgeArticleSource(id=source.id, name=source.name),
            web_url=article_web_url(article.id),
        )

    # ── Internals ──────────────────────────────────────────────────────

    @staticmethod
    def _load(
        session: Session, user: User, raw_id: str
    ) -> tuple[KnowledgeArticle, AIKnowledgeGitRepo] | None:
        try:
            article_id = uuid.UUID(raw_id)
        except ValueError:
            return None
        source_ids = get_accessible_source_ids(session=session, user_id=user.id)
        if not source_ids:
            return None
        found = session.exec(
            select(KnowledgeArticle, AIKnowledgeGitRepo)
            .join(
                AIKnowledgeGitRepo,
                KnowledgeArticle.git_repo_id == AIKnowledgeGitRepo.id,
            )
            .where(KnowledgeArticle.id == article_id)
            .where(KnowledgeArticle.git_repo_id.in_(source_ids))
        ).first()
        return (found[0], found[1]) if found is not None else None

    @staticmethod
    def _row(
        *,
        article_id: uuid.UUID,
        title: str,
        description: str | None,
        source_id: uuid.UUID,
        source_name: str,
    ) -> CapabilityRow:
        return CapabilityRow(
            ref=f"{KNOWLEDGE_REF_PREFIX}{article_id}",
            kind="knowledge",
            name=title,
            title=title,
            summary=(description or "")[:_SUMMARY_MAX] or None,
            publisher=DirectoryPublisher(name=source_name, verified=False),
            source=CapabilitySource(
                type="knowledge_source",
                id=f"knowledge-source:{source_id}",
                name=source_name,
                trust="admin",
            ),
            adds=[],
            installed_state=None,
            actions=["use_in_chat", "open"],
            web_url=article_web_url(article_id),
        )
