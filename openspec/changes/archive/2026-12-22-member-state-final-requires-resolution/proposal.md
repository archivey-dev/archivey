## Why

`ArchiveMember.member_state_final` was specified as "`False` while the library can
still update the member in place, and `True` from the point it cannot". Closing the
reader is such a point, so the reader's teardown set every member it had listed to
`True`, as did a streaming pass that failed, the end of a streaming pass for a size no
read had filled, and a link-target read that failed.

That definition answers "will this object change again?". Callers ask a different
question: "can I rely on this metadata?". A member handed out by a pass that the caller
left early has not been checked against the rest of the archive, and closing the
reader does not change that:

```python
with archivey.open_archive(path, streaming=True) as reader:
    with reader.stream_members() as entries:
        member, stream = next(entries)
        assert not member.member_state_final
assert member.member_state_final  # True today, although a later "a.txt" was never seen
```

The original behaviour was deliberate (PR #790, `71e8f09f`: the field promised no
further mutation, and a closed reader cannot mutate), but it lets a caller mistake
abandoned resolution for successful resolution. The maintainer decided to change it
before 1.0 (2026-12-12), for 0.7.0.

## What Changes

- **Breaking:** `member_state_final` is `True` only once every pending resolution of the
  member's metadata has completed. An event that only prevents resolution never makes
  it `True`: closing the reader, a pass left early or abandoned by an exception, a
  failed or limited pass, a failed link-target read, a streaming pass that ends before a
  size was counted.
- A listing that ends on damage (its report carries an `error`, salvage mode included)
  leaves its members `False`.
- `ArchiveMember.replace()` keeps the source's pending state instead of clearing it: a
  copy of a provisional member is provisional, permanently unless it is a symlink whose
  target a read through the copy fills in.
- A RAR read fills a late size into the reader's own member, never into a copy, as the
  other backends already did.
- Specs, docstrings, user docs (reading guide, gotchas, formats), handbook pages, design
  rule DR-8's record and the changelog say so.

## Impact

- Code: `internal/base_reader.py` (`_settle_listing` and its four callers, the
  link-target memo), `types.py` (`replace`, docstrings), `internal/extraction.py` (the
  filter copy no longer needs the flag copied by hand), `backends/rar/reader.py` (fill
  target).
- Callers that relied on close making members final now read `False` for members whose
  metadata was never resolved. That is the point of the change.
- No performance or memory change: no field added, no work added.
