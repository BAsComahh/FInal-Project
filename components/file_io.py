"""Publish completed files and directories with bounded Windows lock retries."""

import os
from pathlib import Path
import shutil
from time import sleep
from uuid import uuid4


WINDOWS_TRANSIENT_WINERRORS = (5, 32)


def retry_windows_io(action, *, delays=(0.02, 0.05, 0.1, 0.2, 0.4, 0.8)):
    if os.name == "nt":
        for delay in delays:
            try:
                return action()
            except OSError as error:
                if getattr(error, "winerror", None) not in WINDOWS_TRANSIENT_WINERRORS:
                    raise
                sleep(delay)
    return action()


def replace_file(source, destination):
    return retry_windows_io(lambda: Path(source).replace(destination))


def rename_path(source, destination):
    return retry_windows_io(lambda: Path(source).rename(destination))


def atomic_write_file(path, writer, *, mode="wb", encoding=None, prefix=".", suffix=".tmp", posix_private=False):
    """Write once to an exclusively created sibling and replace the final file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.parent / f"{prefix}{uuid4().hex[:12]}{suffix}"
    created = replaced = False
    try:
        if os.name != "nt" and posix_private:
            fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            try:
                stream = os.fdopen(fd, mode, encoding=encoding)
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
        else:
            stream = open(temp_path, "xb" if "b" in mode else "x", encoding=encoding)
            created = True
        try:
            writer(stream)
        except BaseException:
            try:
                stream.close()
            except BaseException:
                pass
            raise
        stream.close()
        replace_file(temp_path, path)
        replaced = True
    finally:
        if created and not replaced:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return path


def publish_directory(parent, destination_fn, populate, *, prefix=".pending_"):
    """Populate a sibling directory before publishing it under its final name."""
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    stage = parent / f"{prefix}{uuid4().hex[:12]}"
    created = published = False
    try:
        stage.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        created = True
        populate(stage)
        target = Path(destination_fn(stage))
        rename_path(stage, target)
        published = True
    finally:
        if created and not published:
            shutil.rmtree(stage, ignore_errors=True)
    return target
