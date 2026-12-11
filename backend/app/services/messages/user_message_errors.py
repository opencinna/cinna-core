"""The one error type the user message services raise, and its HTTP mapping.

``detail`` is a bare code where the API names one (``recipient_unavailable``,
``client_ref_conflict``, ...), otherwise a sentence.
"""
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException


class UserMessageError(Exception):
    def __init__(
        self, status: int, detail: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.headers = headers


def not_found() -> UserMessageError:
    """The same for an unknown id, a stranger's message and a deleted copy."""
    return UserMessageError(404, "Message not found")


def recipient_unavailable() -> UserMessageError:
    return UserMessageError(404, "recipient_unavailable")


@contextmanager
def user_message_errors() -> Iterator[None]:
    try:
        yield
    except UserMessageError as exc:
        raise HTTPException(
            status_code=exc.status, detail=exc.detail, headers=exc.headers
        ) from exc
