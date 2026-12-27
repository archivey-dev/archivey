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
`open_pipe()` if callers need it; it is less important than the move, and until then
archivey does not copy a whole pipe to make it seekable. (A RAR's data does pass through
temporary volumes for `unrar`, one on disk at a time, within `SpoolLimits`.)
`open_archive(pipe=)` is deprecated in 0.8.0 and goes in 0.9.0.
