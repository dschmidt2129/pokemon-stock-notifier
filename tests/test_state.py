import json
from unittest.mock import patch

import pytest

from state import StateLock, StateLockedError, load_state, save_state

URLS = ["https://t.example/a", "https://t.example/b"]


def test_missing_file_starts_fresh(tmp_path):
    in_stock, last_alert = load_state(str(tmp_path / "none.json"), URLS)
    assert in_stock == {url: False for url in URLS}
    assert last_alert == {url: 0.0 for url in URLS}


def test_empty_path_disables_persistence(tmp_path):
    assert load_state("", URLS) == ({u: False for u in URLS}, {u: 0.0 for u in URLS})
    assert save_state("", {URLS[0]: True}, {URLS[0]: 1.0}) is False


def test_round_trip(tmp_path):
    path = str(tmp_path / "state.json")
    assert save_state(path, {URLS[0]: True, URLS[1]: False}, {URLS[0]: 500.0, URLS[1]: 0.0})

    with patch("state.time.time", return_value=1000):
        in_stock, last_alert = load_state(path, URLS)

    assert in_stock == {URLS[0]: True, URLS[1]: False}
    assert last_alert == {URLS[0]: 500.0, URLS[1]: 0.0}
    assert not (tmp_path / "state.json.tmp").exists()  # temp file renamed into place


def test_products_added_or_removed_since_last_run(tmp_path):
    path = str(tmp_path / "state.json")
    save_state(path, {"https://old.example/x": True, URLS[0]: True}, {URLS[0]: 10.0})

    with patch("state.time.time", return_value=1000):
        in_stock, last_alert = load_state(path, URLS)

    assert set(in_stock) == set(URLS)  # removed product dropped
    assert in_stock[URLS[0]] is True  # kept product restored
    assert in_stock[URLS[1]] is False  # new product starts fresh


def test_corrupt_file_starts_fresh_with_warning(tmp_path, caplog):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        in_stock, _ = load_state(str(path), URLS)
    assert in_stock == {url: False for url in URLS}
    assert "starting fresh" in caplog.text


def test_invalid_entries_are_ignored(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps({"products": {URLS[0]: {"in_stock": "yes", "last_alert_time": True}, URLS[1]: 5}}),
        encoding="utf-8",
    )
    in_stock, last_alert = load_state(str(path), URLS)
    assert in_stock == {url: False for url in URLS}
    assert last_alert == {url: 0.0 for url in URLS}


@pytest.mark.parametrize("bad_time", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_alert_time_is_ignored(tmp_path, bad_time):
    # json accepts NaN/Infinity; a NaN alert time would make the cooldown never pass.
    path = tmp_path / "state.json"
    path.write_text(
        '{"products": {"%s": {"in_stock": true, "last_alert_time": %s}}}' % (URLS[0], bad_time),
        encoding="utf-8",
    )
    in_stock, last_alert = load_state(str(path), [URLS[0]])
    assert in_stock[URLS[0]] is True
    assert last_alert[URLS[0]] == 0.0


def test_restored_count_only_includes_entries_with_valid_values(tmp_path, caplog):
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps({"products": {URLS[0]: {"in_stock": True}, URLS[1]: {"in_stock": "yes"}}}),
        encoding="utf-8",
    )
    with caplog.at_level("INFO", logger="state"):
        load_state(str(path), URLS)
    assert f"Restored stock state for 1 of {len(URLS)} product(s)" in caplog.text


def test_lock_is_kept_when_writing_the_pid_fails(tmp_path):
    state_file = tmp_path / "stock_state.json"
    with patch("state.os.ftruncate", side_effect=OSError(28, "No space left on device")):
        lock = StateLock(state_file).acquire()
    try:
        with pytest.raises(StateLockedError, match="already running"):
            StateLock(state_file).acquire()
    finally:
        lock.release()


def test_future_alert_time_is_clamped_to_now(tmp_path):
    path = str(tmp_path / "state.json")
    save_state(path, {URLS[0]: True}, {URLS[0]: 99_999.0})
    with patch("state.time.time", return_value=1000.0):
        _, last_alert = load_state(path, [URLS[0]])
    assert last_alert[URLS[0]] == 1000.0


def test_repeated_save_failures_warn_once_then_report_recovery(tmp_path, caplog):
    target_dir = tmp_path / "later"
    path = str(target_dir / "state.json")  # parent missing: saves fail until it exists
    with caplog.at_level("DEBUG", logger="state"):
        for _ in range(3):
            assert save_state(path, {URLS[0]: True}, {URLS[0]: 1.0}) is False
        target_dir.mkdir()
        assert save_state(path, {URLS[0]: True}, {URLS[0]: 1.0}) is True

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1  # not one per round
    assert any("saved to" in r.getMessage() and "again" in r.getMessage() for r in caplog.records)


def test_failed_save_leaves_no_temp_file(tmp_path):
    path = tmp_path / "state.json"
    path.mkdir()  # a directory where the file should be: the final rename fails
    assert save_state(str(path), {URLS[0]: True}, {URLS[0]: 1.0}) is False
    assert not (tmp_path / "state.json.tmp").exists()


def test_state_lock_is_exclusive_and_released(tmp_path):
    state_file = tmp_path / "stock_state.json"
    first = StateLock(state_file).acquire()
    try:
        with pytest.raises(StateLockedError, match="already running"):
            StateLock(state_file).acquire()
    finally:
        first.release()
    with StateLock(state_file):  # free again once released
        pass
    first.release()  # releasing twice is harmless


def test_state_lock_in_missing_folder_explains_instead_of_crashing(tmp_path):
    lock = StateLock(tmp_path / "no-such-folder" / "stock_state.json")
    with pytest.raises(StateLockedError, match="Could not create the lock file") as excinfo:
        lock.acquire()
    assert "already running" not in str(excinfo.value)


def test_save_failure_is_reported_not_raised(tmp_path, caplog):
    path = tmp_path / "missing-dir" / "state.json"  # parent doesn't exist
    with caplog.at_level("WARNING"):
        assert save_state(str(path), {URLS[0]: True}, {URLS[0]: 1.0}) is False
    assert "Could not save stock state" in caplog.text
