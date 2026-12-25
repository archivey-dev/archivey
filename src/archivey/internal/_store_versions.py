"""Range requests to S3 and Google Cloud Storage that notice a replaced object.

fsspec's own ``cat_file(path, start, end)`` returns bytes alone, so a new object under
the same name goes unseen. Both stores say which version of an object they hold, and
:func:`stored_object` keeps the one seen at open (fsspec-integration design D7, tier 1):

- **Google Cloud Storage** (``gcsfs``) numbers every write of an object, its
  *generation*, and answers a request that names one with that generation or with "not
  found".
- **S3** (``s3fs``) sends an ``ETag`` with every answer. ``cat_file`` drops it, so the
  request is made here, and an answer with another ``ETag`` is refused before its body
  is read. The comparison is made on this side instead of with ``If-Match``, because
  some stores that speak S3 ignore that header.

Neither library is imported here: :func:`stored_object` answers ``None`` unless the one
a file system belongs to is loaded already and has the members used.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast


class ObjectReplacedError(Exception):
    """The store no longer holds the version of the object seen at open. Never leaves
    :mod:`archivey.internal.remote`, which raises ``SourceChangedError`` for it."""


@dataclass(frozen=True)
class StoredObject:
    """An object as a store described it at open."""

    size: Any
    """The size the file system gave, unchecked."""
    cat: Callable[[int, int], bytes] | None
    """One request for bytes ``[start, end)`` of the version seen at open, or
    :class:`ObjectReplacedError`; ``None`` when the store named no version."""


def stored_object(fs: Any, path: str) -> StoredObject | None:
    """What ``fs`` says about the object at ``path``, with one request; ``None`` for a
    file system other than ``s3fs`` and ``gcsfs``.

    The answer is the store's current one. Both libraries answer ``info`` from a folder
    listing they made earlier when they have one, and a version from there may be gone
    by now, which would read as a change during the read.
    """
    s3 = _library(fs, "s3fs.core", "S3FileSystem")
    if s3 is not None:
        return _s3_object(s3, fs, path)
    if _library(fs, "gcsfs.core", "GCSFileSystem") is not None:
        return _gcs_object(fs, path)
    return None


def _library(fs: Any, module: str, class_name: str) -> Any:
    """The loaded ``module`` when ``fs`` is an instance of its ``class_name``."""
    loaded = sys.modules.get(module)
    if loaded is not None and isinstance(fs, getattr(loaded, class_name, ())):
        return loaded
    return None


def _s3_object(s3: Any, fs: Any, path: str) -> StoredObject:
    info = fs.info(path, refresh=True)
    size, etag = info.get("size"), info.get("ETag")
    # What ``s3fs``'s own ``cat_file`` is made of, in every release since 2023.
    retrying = getattr(s3, "_error_wrapper", None)
    if not etag or retrying is None or not hasattr(fs, "_call_s3"):
        return StoredObject(size, None)
    from fsspec.asyn import sync

    bucket, key, version = fs.split_path(path)
    named = {} if version is None else {"VersionId": version}

    async def read(start: int, end: int) -> bytes:
        async def once() -> bytes:
            answer = await fs._call_s3(
                "get_object",
                getattr(fs, "req_kw", {}),
                Bucket=bucket,
                Key=key,
                Range=f"bytes={start}-{end - 1}",
                **named,
            )
            body = answer["Body"]
            try:
                # An answer that names no version is not compared, as over HTTP:
                # refusing it would make such a store unreadable.
                if answer.get("ETag", etag) != etag:
                    raise ObjectReplacedError
                return await body.read()
            finally:
                body.close()

        try:
            # Retries a connection lost in the body too, as ``cat_file`` does.
            return await retrying(once, retries=fs.retries)
        except OSError as exc:
            # The range lies inside the object seen at open, so a store that refuses it
            # ("not satisfiable", "not found") may hold a shorter object, or none. Its
            # error does not say; asking again does.
            if await replaced():
                raise ObjectReplacedError from exc
            raise

    async def replaced() -> bool:
        try:
            now = await fs._info(path, refresh=True)
        except FileNotFoundError:
            return True
        except OSError:
            return False  # the store is out of reach: the read's own error stands
        return now.get("ETag") != etag

    def cat(start: int, end: int) -> bytes:
        return cast(bytes, sync(fs.loop, read, start, end))

    return StoredObject(size, cat)


def _gcs_object(fs: Any, path: str) -> StoredObject:
    bucket, key, generation = fs.split_path(path)
    try:
        info = fs.call(
            "GET", "b/{}/o/{}", bucket, key, json_out=True, generation=generation
        )
        size = int(info["size"])
    except (OSError, KeyError):
        # Not an object, or its metadata is forbidden: gcsfs knows the ways round that,
        # and its error is the one a caller of gcsfs expects. Its answer may come from
        # an old listing, so the version in it is not held against the reads.
        return StoredObject(fs.info(path).get("size"), None)
    generation = info.get("generation")
    # gcsfs 2026.7 added ``generation`` to ``url``, which its ``cat_file`` builds the
    # request from. Before it, ``cat_file`` took the keyword and dropped it.
    if generation is None or "generation" not in inspect.signature(fs.url).parameters:
        return StoredObject(size, None)

    def cat(start: int, end: int) -> bytes:
        try:
            data = fs.cat_file(path, start=start, end=end, generation=generation)
        except FileNotFoundError as exc:
            raise ObjectReplacedError from exc
        return cast(bytes, data)

    return StoredObject(size, cat)
