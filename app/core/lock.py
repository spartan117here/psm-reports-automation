"""
Cross-platform process-level locking for pipeline execution.

Ensures that only one pipeline instance operates on a specific reporting date at a time.
Prevents duplicate report generation, overlapping scheduled runs, and race conditions.
"""

from datetime import date
import logging
import os
from pathlib import Path
import time
from typing import Optional
import uuid

logger = logging.getLogger("pothys_reporting")


def is_pid_running(pid: int) -> bool:
    """Check whether a process with the given PID is actively running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return exit_code.value == STILL_ACTIVE
    else:
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False


class PipelineLock:
    """
    Exclusive date-specific execution lock.

    Guarantees that two overlapping scheduled or manual runs for the same target
    reporting date cannot execute concurrently. Stale locks from crashed processes
    are automatically identified and reclaimed.
    """

    def __init__(self, lock_dir: Path, target_date: date, owner_pid: Optional[int] = None):
        self.lock_dir = Path(lock_dir)
        self.target_date = target_date
        self.lock_file = self.lock_dir / f"pipeline_{target_date.strftime('%Y%m%d')}.lock"
        self._is_locked = False
        self._owner_id = str(uuid.uuid4())
        self.owner_pid = owner_pid or os.getpid()

    def acquire(self) -> bool:
        """
        Attempt to acquire exclusive lock for target_date.

        Returns:
            True if lock was acquired by this instance.
            False if another actively running process/instance holds the lock.
        """
        self.lock_dir.mkdir(parents=True, exist_ok=True)

        if self.lock_file.exists():
            try:
                content = self.lock_file.read_text(encoding="utf-8").strip()
                parts = content.split(":")
                holder_pid = int(parts[0]) if parts else 0
                holder_owner = parts[1] if len(parts) > 1 else ""

                if self._is_locked and holder_owner == self._owner_id:
                    return True

                if is_pid_running(holder_pid):
                    logger.warning(
                        f"Pipeline execution for {self.target_date} blocked: "
                        f"Instance already running (PID: {holder_pid}, lock: {self.lock_file})."
                    )
                    return False
                else:
                    logger.info(
                        f"Reclaiming stale lock file {self.lock_file} from defunct PID {holder_pid}."
                    )
                    try:
                        self.lock_file.unlink(missing_ok=True)
                    except Exception as e:
                        logger.warning(f"Failed to unlink stale lock file: {e}")
            except Exception as e:
                logger.warning(f"Error reading existing lock file {self.lock_file}: {e}")

        # Write lock file with PID:owner_id:timestamp:date
        try:
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            self.lock_file.write_text(
                f"{self.owner_pid}:{self._owner_id}:{now_str}:{self.target_date.isoformat()}",
                encoding="utf-8",
            )
            self._is_locked = True
            logger.info(f"Acquired pipeline lock for {self.target_date} (PID: {self.owner_pid}, owner: {self._owner_id[:8]}).")
            return True
        except Exception as e:
            logger.error(f"Failed to acquire pipeline lock {self.lock_file}: {e}")
            return False

    def release(self) -> None:
        """Release the lock if owned by the current process/instance."""
        if not self._is_locked:
            return
        try:
            if self.lock_file.exists():
                content = self.lock_file.read_text(encoding="utf-8").strip()
                parts = content.split(":")
                holder_pid = int(parts[0]) if parts else 0
                holder_owner = parts[1] if len(parts) > 1 else ""
                if holder_owner == self._owner_id or holder_pid == self.owner_pid:
                    self.lock_file.unlink(missing_ok=True)
                    logger.info(f"Released pipeline lock for {self.target_date}.")
        except Exception as e:
            logger.warning(f"Error releasing lock file {self.lock_file}: {e}")
        finally:
            self._is_locked = False

    def __enter__(self):
        acquired = self.acquire()
        if not acquired:
            raise RuntimeError(f"Could not acquire pipeline lock for {self.target_date}.")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
