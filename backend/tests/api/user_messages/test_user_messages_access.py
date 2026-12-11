"""Who can reach a message: its two participants, as people."""
import uuid
from typing import Any

from fastapi.testclient import TestClient

from tests.utils.platform_token import mint_platform_token
from tests.utils.user_message import (
    MESSAGES,
    NOT_FOUND,
    Person,
    box_ids,
    build_payload,
    delete_message,
    get_message,
    list_mutes,
    mute,
    patch_message,
    post_message,
    post_payload,
    read_files,
    send_message,
    unmute,
    waiting_count,
)


def test_only_participants_reach_a_message(
    client: TestClient,
    alice: Person,
    bob: Person,
    carol: Person,
    superuser_token_headers: dict[str, str],
) -> None:
    """Never a participant, unknown, or deleted: all the same 404."""
    message = send_message(client, alice, bob, files=[("a.txt", b"one")])
    deleted = send_message(client, carol, bob, files=[("c.txt", b"three")])
    delete_message(client, carol, deleted["id"])
    unknown = {"id": str(uuid.uuid4()), "files": [{"id": str(uuid.uuid4())}]}
    before = get_message(client, bob, message["id"])
    mallory = Person("", "", superuser_token_headers)

    for person, target in (
        (carol, message),
        (carol, deleted),
        (carol, unknown),
        (mallory, message),  # administrators are no exception
    ):
        message_id = target["id"]
        url = f"{MESSAGES}/{message_id}"
        requests: list[tuple[str, str, Any]] = [
            ("GET", url, None),
            ("PATCH", url, {"read": True}),
            ("PATCH", url, {"archived": True}),
            ("PATCH", url, {}),
            ("DELETE", url, None),
            ("GET", f"{url}/files/{target['files'][0]['id']}", None),
            ("GET", f"{MESSAGES}/threads/{message_id}", None),
        ]
        for method, path, body in requests:
            r = client.request(method, path, headers=person.headers, json=body)
            assert (r.status_code, r.json()) == NOT_FOUND, (method, path)
        r = post_message(client, person, bob, reply_to=message_id)
        assert (r.status_code, r.json()) == NOT_FOUND

    assert box_ids(client, carol) == {"inbox": [], "sent": [], "archived": []}
    assert get_message(client, bob, message["id"]) == before
    assert read_files(client, bob, message) == {"a.txt": b"one"}


def test_file_is_reached_through_its_own_message_only(
    client: TestClient, alice: Person, bob: Person, carol: Person
) -> None:
    one = send_message(client, alice, bob, files=[("a.txt", b"one")])
    two = send_message(client, alice, bob, files=[("a.txt", b"two")])
    foreign = send_message(client, carol, bob, files=[("a.txt", b"three")])
    for other in (two, foreign):
        for person in (alice, bob):
            r = client.get(
                f"{MESSAGES}/{one['id']}/files/{other['files'][0]['id']}",
                headers=person.headers,
            )
            assert (r.status_code, r.json()) == (404, {"detail": "File not found"})


def test_no_agent_and_no_stranger(
    client: TestClient, alice: Person, bob: Person
) -> None:
    message = send_message(client, alice, bob, files=[("a.txt", b"one")])
    before = get_message(client, bob, message["id"])
    url = f"{MESSAGES}/{message['id']}"
    requests = [
        ("GET", f"{MESSAGES}/"),
        ("POST", f"{MESSAGES}/"),
        ("GET", url),
        ("PATCH", url),
        ("DELETE", url),
        ("GET", f"{url}/files/{message['files'][0]['id']}"),
        ("GET", f"{MESSAGES}/threads/{message['id']}"),
        ("GET", f"{MESSAGES}/mutes"),
        ("PUT", f"{MESSAGES}/mutes/{alice.id}"),
        ("DELETE", f"{MESSAGES}/mutes/{alice.id}"),
    ]

    def bearer(**claims: str) -> dict[str, str]:
        token = mint_platform_token(bob.id, extra_claims=claims)
        return {"Authorization": f"Bearer {token}"}

    # An agent environment's token names its owner as the subject.
    env = {"token_type": "agent_env", "env_id": str(uuid.uuid4())}
    callers: list[tuple[dict[str, str] | None, int]] = [
        (None, 401),
        (bearer(**env, aud="agent_env"), 403),
        (bearer(**env), 401),  # should it ever lose its audience
    ]
    for headers, status in callers:
        for method, path in requests:
            r = client.request(method, path, headers=headers)
            assert r.status_code == status, (method, path, r.text)
        sender = Person(bob.id, bob.email, headers or {})
        r = post_payload(client, sender, build_payload(alice))
        assert r.status_code == status, r.text
    assert client.get(url, headers=bearer()).status_code == 200  # the same, as a person

    assert box_ids(client, alice)["inbox"] == []
    assert list_mutes(client, bob) == []
    assert get_message(client, bob, message["id"]) == before


def test_boxes_and_mutes_are_per_caller(
    client: TestClient, alice: Person, bob: Person, carol: Person
) -> None:
    mute(client, bob, alice)
    assert [list_mutes(client, p) for p in (alice, bob, carol)] == [
        [],
        [alice.email],
        [],
    ]
    unmute(client, carol, alice)  # not Carol's to lift
    assert list_mutes(client, bob) == [alice.email]

    to_bob = send_message(client, alice, bob)["id"]
    to_carol = send_message(client, alice, carol)["id"]
    assert box_ids(client, bob) == {"inbox": [], "sent": [], "archived": [to_bob]}
    assert box_ids(client, carol) == {"inbox": [to_carol], "sent": [], "archived": []}

    patch_message(client, carol, to_carol, handled=True)
    patch_message(client, bob, to_bob, archived=False)
    assert [waiting_count(client, p) for p in (alice, bob, carol)] == [0, 1, 0]
