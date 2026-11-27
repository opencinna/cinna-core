"""RFC 9110 weak If-None-Match comparison used by the agent details routes."""

import pytest

from app.services.agents.agent_details.service import etag_matches

ETAG = '"sha256-abc123"'


@pytest.mark.parametrize(
    "header",
    [
        ETAG,
        f"W/{ETAG}",
        "*",
        f'"sha256-other", {ETAG}',
        f' "sha256-other" ,  W/{ETAG} ',
        f'"sha256-other",{ETAG}',
    ],
)
def test_matches(header: str) -> None:
    assert etag_matches(header, ETAG)


@pytest.mark.parametrize(
    "header",
    ['"sha256-other"', 'W/"sha256-other"', "sha256-abc123", "W/", ",", "", None],
)
def test_no_match(header: str | None) -> None:
    assert not etag_matches(header, ETAG)
