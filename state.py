"""Stock state that survives restarts.

For each product URL the notifier remembers whether it was last seen in stock and when
the last alert was sent. Without this, every restart forgets both, so anything in stock
is alerted again immediately, ignoring the cooldown.

The file is JSON, written atomically (temp file + rename) so a crash mid-write can't
corrupt it. A missing, unreadable or malformed file just means starting fresh.
"""
import errno
import json
import logging
import math
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

STATE_VERSION = 1


def _fresh(urls):
    return {url: False for url in urls}, {url: 0.0 for url in urls}


def load_state(path, urls):
    """Return ``(in_stock, last_alert_time)`` dicts covering exactly ``urls``.

    Values come from ``path`` where present and valid; anything else uses the
    defaults (not in stock, never alerted). Entries for products no longer
    configured are ignored.
    """
    in_stock, last_alert_time = _fresh(urls)
    if not path:
        return in_stock, last_alert_time
    state_path = Path(path)
    if not state_path.is_file():
        return in_stock, last_alert_time

    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        products = data["products"]
        if not isinstance(products, dict):
            raise TypeError("'products' is not a mapping")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Could not read stock state from %s (%s); starting fresh", path, exc)
        return in_stock, last_alert_time

    now = time.time()
    restored = 0
    for url in urls:
        entry = products.get(url)
        if not isinstance(entry, dict):
            continue
        found = False
        if isinstance(entry.get("in_stock"), bool):
            in_stock[url] = entry["in_stock"]
            found = True
        alert_time = entry.get("last_alert_time")
        if (
            isinstance(alert_time, (int, float))
            and not isinstance(alert_time, bool)
            and math.isfinite(alert_time)
        ):
            # A time in the future (clock changed) would block repeat alerts; clamp it.
            last_alert_time[url] = min(float(alert_time), now)
            found = True
        # Count only entries that actually contributed a value, so the log is accurate.
        restored += found
    logger.info("Restored stock state for %d of %d product(s) from %s", restored, len(urls), path)
    return in_stock, last_alert_time


def save_state(path, in_stock, last_alert_time):
    """Write the state for every product in ``in_stock`` to ``path``. Never raises.

    Returns True if the file was written.
    """
    if not path:
        return False
    data = {
        "version": STATE_VERSION,
        "products": {
            url: {"in_stock": in_stock[url], "last_alert_time": last_alert_time.get(url, 0.0)}
            for url in in_stock
        },
    }
    state_path = Path(path)
    temp_path = state_path.with_name(state_path.name + ".tmp")
    try:
        temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temp_path, state_path)
    except OSError as exc:
        # The caller retries every round until a save succeeds, so warn only on the
        # first failure; repeats go to DEBUG instead of filling the log.
        if path not in _failing_paths:
            _failing_paths.add(path)
            logger.warning(
                "Could not save stock state to %s: %s (will keep retrying; further "
                "failures are logged at DEBUG level)",
                path,
                exc,
            )
        else:
            logger.debug("Still could not save stock state to %s: %s", path, exc)
        _remove_quietly(temp_path)
        return False
    if path in _failing_paths:
        _failing_paths.discard(path)
        logger.info("Stock state saved to %s again", path)
    return True


# State-file paths whose last save failed (to warn once, and report recovery).
_failing_paths = set()


class StateLockedError(RuntimeError):
    """Another notifier process is already using this state file."""


class StateLock:
    """An exclusive OS lock on ``<state file>.lock`` for as long as the notifier runs.

    Two notifiers sharing one state file would overwrite each other's state and send
    every alert twice. The OS releases the lock when the process exits, even after a
    crash or a kill, so a stale lock file never blocks a restart.
    """

    def __init__(self, state_path):
        self.path = Path(str(state_path) + ".lock")
        self._fd = None

    def acquire(self):
        """Take the lock, or raise StateLockedError if another process holds it (or the
        lock file can't be created)."""
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            raise StateLockedError(
                f"Could not create the lock file {self.path} ({exc.strerror or exc}). "
                "Check that the folder exists and is writable, or set state_file to a "
                "path in one that is."
            ) from None
        try:
            _lock_fd(fd)
        except OSError as exc:
            os.close(fd)
            if not _is_lock_conflict(exc):
                raise StateLockedError(
                    f"Could not lock {self.path} ({exc.strerror or exc})"
                ) from None
            raise StateLockedError(
                f"Another copy of the notifier is already running with this state file "
                f"(locked: {self.path}). Stop it first, or give this copy its own state_file."
            ) from None
        # Record who holds it, for anyone inspecting the file. Informational only, so a
        # failure here (e.g. a full disk) must not stop the notifier: the lock is held.
        try:
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
        except OSError:
            pass
        self._fd = fd
        return self

    def release(self):
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            _unlock_fd(fd)
        except OSError:
            pass
        os.close(fd)

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc_info):
        self.release()


def _is_lock_conflict(exc):
    """True if a failed lock attempt means another process holds the lock (as opposed
    to some other I/O problem). Windows reports EACCES/EDEADLOCK, POSIX EWOULDBLOCK."""
    return exc.errno in {
        errno.EACCES,
        errno.EAGAIN,
        getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
        getattr(errno, "EDEADLOCK", errno.EDEADLK),
        errno.EDEADLK,
    }


if os.name == "nt":
    import msvcrt

    def _lock_fd(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # raises OSError if locked elsewhere

    def _unlock_fd(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock_fd(fd):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises OSError if locked elsewhere

    def _unlock_fd(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)


def _remove_quietly(path):
    """Delete a leftover temp file; ignore errors (it may not exist or still be locked)."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
