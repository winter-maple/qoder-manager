"""Central log paths, conservative legacy usage migration, and stream tee."""
import os
import shutil
import sys
import threading
from pathlib import Path


def resolve_log_root(app_root):
    return str(Path(os.environ.get("QD_LOG_DIR") or Path(app_root)/"logs").resolve())


def resolve_usage_dir(app_root):
    explicit = os.environ.get("QD_PROXY_USAGE_DIR")
    return str(Path(explicit).resolve()) if explicit else str(Path(resolve_log_root(app_root))/"usage")


def migrate_legacy_usage(app_root, destination=None):
    """Copy old data before first new start; never overwrite or delete originals.

    Existing destination wins. If destination has any file while source contains
    missing names, report conflicts instead of merging unrelated history.
    """
    old = Path(app_root)/"usage"
    new = Path(destination or resolve_usage_dir(app_root))
    if not old.is_dir() or old.resolve() == new.resolve():
        return {"copied": [], "conflicts": []}
    candidates = [p for p in old.iterdir() if p.is_file() and p.suffix in (".jsonl", ".json")]
    copied, conflicts = [], []
    populated = new.is_dir() and any(new.iterdir())
    for source in candidates:
        target = new/source.name
        if target.exists() or populated:
            conflicts.append(source.name)
            continue
        new.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix+".migrate.tmp")
        try:
            shutil.copy2(source, temporary)
            os.replace(temporary, target)
            copied.append(source.name)
        finally:
            if temporary.exists():
                temporary.unlink()
    return {"copied": copied, "conflicts": conflicts}


_LOG_ROTATE_BYTES = 50 * 1024 * 1024


class _LogTee:
    def __init__(self, original, path, max_bytes=_LOG_ROTATE_BYTES):
        self.original = original
        self.path = Path(path)
        self.max_bytes = max(0, int(max_bytes or 0))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a", encoding="utf-8", buffering=1)
        self.lock = threading.Lock()
        self.encoding = "utf-8"
        self.errors = "replace"
        self._written = 0
        try:
            self._written = self.path.stat().st_size
        except OSError:
            self._written = 0

    def _rotate_locked(self):
        if self.max_bytes <= 0 or self._written < self.max_bytes:
            return
        try:
            self.file.flush()
            self.file.close()
        except OSError:
            pass
        backup = Path(str(self.path) + ".1")
        try:
            os.replace(str(self.path), str(backup))
        except OSError:
            pass
        self.file = self.path.open("a", encoding="utf-8", buffering=1)
        try:
            self._written = self.path.stat().st_size
        except OSError:
            self._written = 0

    def write(self, text):
        if text is None:
            return 0
        with self.lock:
            if self.original is not None:
                try:
                    self.original.write(text)
                except (OSError, UnicodeError, ValueError):
                    pass
            try:
                self.file.write(text)
                self._written += len(text.encode("utf-8", "replace"))
                if self.max_bytes > 0 and self._written >= self.max_bytes:
                    self._rotate_locked()
            except (OSError, ValueError):
                pass
        return len(text)

    def flush(self):
        with self.lock:
            if self.original is not None:
                try:
                    self.original.flush()
                except (OSError, ValueError):
                    pass
            try:
                self.file.flush()
            except (OSError, ValueError):
                pass

    def close(self):
        with self.lock:
            try:
                self.file.flush()
                self.file.close()
            except (OSError, ValueError):
                pass

    def isatty(self):
        return False

    def fileno(self):
        if self.original is not None:
            try:
                return self.original.fileno()
            except (OSError, ValueError, AttributeError):
                pass
        return self.file.fileno()


def install_stream_logging(app_root):
    """Only call at server startup, not module import or unit-test bootstrap.

    Launchers may already redirect to these files; QD_LOG_REDIRECTED avoids
    duplicate writes. Direct terminal/container starts retain console output.
    """
    root = Path(resolve_log_root(app_root))
    root.mkdir(parents=True, exist_ok=True)
    if os.environ.get("QD_LOG_REDIRECTED") != "1":
        if not isinstance(sys.stdout, _LogTee):
            sys.stdout = _LogTee(sys.stdout, root/"gateway.log")
        if not isinstance(sys.stderr, _LogTee):
            sys.stderr = _LogTee(sys.stderr, root/"gateway.err.log")
    return str(root)
