# 0010 — Fail fast on non-seekable random access; no silent buffering

- **Status:** accepted
- **Date:** access-mode hardening (e.g. commit messaging around non-seekable RA)
- **Provenance:** OpenSpec `access-mode-and-cost`; related fix notes in git history

## Context

A convenience path that buffers a pipe into memory or a temp file to “make ZIP work”
hides unbounded resource use and surprises callers who thought they were streaming.

## Decision

With `streaming=False`, if the format needs seek and the source is non-seekable, **error
at open**. Do not implicitly buffer. Callers choose `streaming=True` or a seekable
source.

## Consequences

- Honest failure mode for pipes + ZIP/ISO/etc.
- Streaming mode remains the supported non-seekable path where the backend can adapt.

## Update (2026-11-21)

The maintainer made reading a non-seekable source opt-in: only `open_archive(pipe=True)`
reads one, and without it such a source raises `StreamNotSeekableError` at open in both
`streaming=False` and `streaming=True`. `pipe=True` also reads a seekable source the way
a pipe is read. The decision above still holds: nothing buffers a pipe to make it work.

## Update (2026-12-22)

The maintainer moved pipe reading to a function of its own, `open_pipe()`, when asked
whether archivey should copy a pipe to disk so that 7z, ISO and the other formats that
need to seek could be read from one. An option for that copy may be added to
`open_pipe()` if callers need it; it is less important than the move, and nothing copies
a pipe until then. `open_archive(pipe=)` was deprecated in 0.8.0 and removed in 0.9.0.

## Update (2026-12-26)

The maintainer ruled that from 0.8.0 `open_pipe()` no longer reads ZIP and RAR. Opening
one raises `StreamNotSeekableError`, which says to copy the archive to a file first. ZIP
was the only format whose members changed name, type or permissions after the pass had
yielded them, and RAR from a pipe worked only with `unrar` 7.00, in one volume and with
one password. Without the two, `open_pipe()` needs no way to mark a field as
provisional, so it keeps the plain `stream_members()` loop. A separate pipe reader with
provisional members was prototyped and not adopted. TAR, compressed TAR, CPIO, ar, deb,
RPM, makeself and single compressed files are still read from a pipe. The decision above
still holds: nothing copies a pipe to make a format work.

The same day, in the project thread "Design a separate reader for pipes", the maintainer
approved the option foreseen on 2026-12-22, so that one call can read an archive of any
format: `open_pipe(allow_temp_copy=True)` copies an archive whose format needs to seek
to a temporary file, within `SpoolLimits.max_bytes`, and reads that. It is off by
default, so the decision still holds: archivey makes no copy that the caller did not
allow.

## Update (2026-12-27)

The maintainer took back the part about ZIP before 0.8.0 shipped. Tools that write a ZIP
to a network stream are common, and the other Python library that reads one that way is
no better, so users would have had nowhere to go. `open_pipe()` reads a ZIP as it
arrives, and what only the index decides raises in the loop instead of holding a
provisional value. One function serves every format that can be read from a pipe, so a
caller has one path. A separate function for ZIP, an `UNKNOWN` member type (`is_file`
would then be `False` for every file) and provisional names were considered and not
taken. RAR stays refused.
