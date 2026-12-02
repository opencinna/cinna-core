"""Unit tests: workspace setup fingerprint and output tail (pure, tmp_path).

Run: docker compose exec backend python -m pytest tests/unit/test_workspace_setup_fingerprint.py -q
"""

import os
from pathlib import Path

from app.services.environments.workspace_setup import (
    AGENT_ENV_SETUP_SCRIPT,
    OUTPUT_TAIL_BYTES,
    SETUP_INPUT_FILES,
    WORKSPACE_REQUIREMENTS_FILE,
    WORKSPACE_SYSTEM_PACKAGES_FILE,
    compute_setup_fingerprint,
    setup_input_present,
    tail_output,
)


def test_all_absent_is_stable_64_hex(tmp_path: Path) -> None:
    first = compute_setup_fingerprint(tmp_path)

    assert len(first) == 64 and set(first) <= set("0123456789abcdef")
    assert compute_setup_fingerprint(tmp_path) == first
    # A missing workspace directory is the same as an empty one.
    assert compute_setup_fingerprint(tmp_path / "nope") == first


def test_input_files_are_in_step_order() -> None:
    assert SETUP_INPUT_FILES == (
        WORKSPACE_SYSTEM_PACKAGES_FILE,
        WORKSPACE_REQUIREMENTS_FILE,
        AGENT_ENV_SETUP_SCRIPT,
    )


def test_each_file_content_change_changes_the_fingerprint(tmp_path: Path) -> None:
    seen = {compute_setup_fingerprint(tmp_path)}
    for name in SETUP_INPUT_FILES:
        (tmp_path / name).write_text("one\n")
        fp1 = compute_setup_fingerprint(tmp_path)
        (tmp_path / name).write_text("two\n")
        fp2 = compute_setup_fingerprint(tmp_path)
        assert fp1 != fp2
        assert fp1 not in seen and fp2 not in seen
        seen |= {fp1, fp2}
        (tmp_path / name).unlink()


def test_same_content_in_different_files_differs(tmp_path: Path) -> None:
    (tmp_path / WORKSPACE_REQUIREMENTS_FILE).write_text("x\n")
    a = compute_setup_fingerprint(tmp_path)
    (tmp_path / WORKSPACE_REQUIREMENTS_FILE).unlink()
    (tmp_path / WORKSPACE_SYSTEM_PACKAGES_FILE).write_text("x\n")

    assert compute_setup_fingerprint(tmp_path) != a


def test_empty_file_differs_from_absent(tmp_path: Path) -> None:
    absent = compute_setup_fingerprint(tmp_path)
    (tmp_path / AGENT_ENV_SETUP_SCRIPT).write_bytes(b"")

    assert compute_setup_fingerprint(tmp_path) != absent
    assert setup_input_present(tmp_path, AGENT_ENV_SETUP_SCRIPT) is True


def test_whitespace_edit_changes_fingerprint_byte_exact(tmp_path: Path) -> None:
    (tmp_path / WORKSPACE_REQUIREMENTS_FILE).write_bytes(b"requests\n")
    a = compute_setup_fingerprint(tmp_path)
    (tmp_path / WORKSPACE_REQUIREMENTS_FILE).write_bytes(b"requests\r\n")

    assert compute_setup_fingerprint(tmp_path) != a


def test_unrelated_files_do_not_affect_fingerprint(tmp_path: Path) -> None:
    a = compute_setup_fingerprint(tmp_path)
    (tmp_path / "notes.md").write_text("hello")
    (tmp_path / "scripts").mkdir()

    assert compute_setup_fingerprint(tmp_path) == a


def test_symlink_to_file_outside_workspace_is_absent(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")
    absent = compute_setup_fingerprint(ws)
    (ws / WORKSPACE_REQUIREMENTS_FILE).symlink_to(outside)

    assert compute_setup_fingerprint(ws) == absent
    assert setup_input_present(ws, WORKSPACE_REQUIREMENTS_FILE) is False


def test_symlink_to_file_inside_workspace_also_counts_as_absent(tmp_path: Path) -> None:
    # Stricter than "outside the workspace": any top-level symlink is absent.
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "real.txt").write_text("pkg\n")
    absent = compute_setup_fingerprint(ws)
    (ws / WORKSPACE_REQUIREMENTS_FILE).symlink_to(ws / "real.txt")

    assert compute_setup_fingerprint(ws) == absent


def test_directory_or_dangling_link_counts_as_absent(tmp_path: Path) -> None:
    absent = compute_setup_fingerprint(tmp_path)
    (tmp_path / WORKSPACE_SYSTEM_PACKAGES_FILE).mkdir()
    os.symlink(tmp_path / "missing", tmp_path / AGENT_ENV_SETUP_SCRIPT)

    assert compute_setup_fingerprint(tmp_path) == absent


def test_large_file_is_hashed_across_chunks(tmp_path: Path) -> None:
    (tmp_path / AGENT_ENV_SETUP_SCRIPT).write_bytes(b"a" * 200_000)
    a = compute_setup_fingerprint(tmp_path)
    (tmp_path / AGENT_ENV_SETUP_SCRIPT).write_bytes(b"a" * 199_999 + b"b")

    assert compute_setup_fingerprint(tmp_path) != a


# --- tail_output -------------------------------------------------------------


def test_tail_output_short_text_unchanged() -> None:
    assert tail_output("hello") == "hello"
    assert tail_output("x" * OUTPUT_TAIL_BYTES) == "x" * OUTPUT_TAIL_BYTES


def test_tail_output_caps_at_64_kib_and_marks_truncation() -> None:
    text = "start-" + "m" * (OUTPUT_TAIL_BYTES * 2) + "-end"

    out = tail_output(text)

    assert out.startswith("[… truncated]")
    assert out.endswith("-end")
    assert "start-" not in out
    body = out.split("\n", 1)[1]
    assert len(body.encode()) <= OUTPUT_TAIL_BYTES


def test_tail_output_script_variant_points_at_the_log_file() -> None:
    out = tail_output("y" * (OUTPUT_TAIL_BYTES + 1), script=True)

    assert out.startswith("[… output truncated, full log in logs/agent_env_setup.log]")
    assert len(out.split("\n", 1)[1].encode()) <= OUTPUT_TAIL_BYTES


def test_tail_output_multibyte_cut_does_not_raise() -> None:
    out = tail_output("é" * OUTPUT_TAIL_BYTES)  # 2 bytes each → cut mid-char possible

    assert out.startswith("[… truncated]")
