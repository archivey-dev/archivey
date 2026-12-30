# Invariants

Properties that hold for every archive and every call sequence, written so that a
Hypothesis test can check them against the real readers. Each one comes from a design
rule, a handbook page or a maintainer ruling; the source column names it. The rule
or page is what binds; this page restates it as something a test can assert.

Why this page exists: the bugs that sweeps keep finding sit in the glue between
components, in the call after a failure, and in close paths. A unit test pins one
sequence. A property test generates archives, damages them, and runs random call
sequences, and checks every step against a short model. See
`tests/test_invariants_reader_property.py` for the first one.

Status column: **tested** names the test that checks it; **next** means a candidate
for the next test; **unit** means unit tests pin it and no property test covers it yet.

## Same input, same outcome

| ID | Invariant | Source | Status |
| --- | --- | --- | --- |
| INV-1 | One archive read five ways (path + `stream_members()`, path + random access, path + `streaming=True`, `BytesIO` + random access, a pipe) gives the same members, in the same order, with the same bytes and the same errors, when any damage lies inside one member's data or cuts the archive short | DR-5; ZIP "member order = data order in every mode" (12-03) | **tested**: `test_access_modes_agree` (ZIP, TAR; the pipe for TAR only) and `test_a_zip_reads_from_a_pipe_as_from_a_file` (no cut: a cut ZIP has no index, and a pipe reads the members before the cut; what may differ when the sizes come after the data is in its docstring) |
| INV-1a | Accelerators on and off give the same members, bytes, error types and stream positions, also after an error and across seeks (a seek itself may raise with one and leave the error to the next read with the other; the position right after such a raise may differ) | DR-5, "accelerators never change result or error type" | **tested**: `test_invariants_accelerators_property.py`, for rapidgzip (gzip, zlib, bzip2, ZIP, compressed TAR) and archivey-speedups (LHA, ARJ, Zoo, CAB, lzop, ZipCrypto, 7z RISC-V) |
| INV-1b | `extract_all()` streaming and non-streaming write the same tree with the same statuses | ruling "streaming and non-streaming extraction match" | **tested** for TAR links: `test_link_parity_property.py`; next for other formats and damage |
| INV-1c | Options that only change how the caller uses a reader (`seekable_members`, `concurrent_operations`, `on_source_read`) do not change members or bytes | ruling "same archive, same contents regardless of options" | next |
| INV-1d | `members_report()`, `__iter__` and `stream_members()` give the same recovered prefix, then the same error; `members()` raises it and never returns a partial list | [errors.md](topics/errors.md) | partly: INV-1 compares prefixes; next: all three APIs on one reader |
| INV-20 | A member's `size`, `compression` and `hashes` describe its own data, in every format and access mode: a directory, a hard link, a device and an anti-item with no data list `size` 0, no compression and no digest; a symlink lists the length of its listed target in UTF-8 (the recorded data length where the target is the member's data); no member type has `None` as its normal size, so the sizes of an archive add up | ruling 2026-12-29, [member-model](topics/member-model.md#data-fields) | **tested**: `test_invariants_data_fields_property.py` (TAR, ZIP; listing, forward pass, pipe); every format on fixtures: `test_member_data_fields.py`, `test_corpus_sweep.py` |

## Wrong answers

| ID | Invariant | Source | Status |
| --- | --- | --- | --- |
| INV-2 | A member whose bytes are delivered without an error has its original bytes, for a format with a per-member checksum (ZIP), wherever a flipped byte or a cut lands | DR-1 | **tested**: `test_access_modes_agree` |
| INV-3 | Every error from damaged input is an `ArchiveyError`; nothing else escapes (no `struct.error`, `IndexError`, `zlib.error`) | DR-15a | **tested**: all three tests (any other exception fails them) |
| INV-5 | A member read start to end with no error gives its original bytes, also after seeks back to 0 | DR-1, [member-streams](topics/member-streams.md) "The error stays" | **tested**: `test_verdict_sequence`; `ReaderLifecycle` in deep runs |
| INV-10 | An error offset counts from the start of the file, also inside a nested or embedded archive | ruling "error offsets count from file start" | next |

## Streams and the call after a failure

| ID | Invariant | Source | Status |
| --- | --- | --- | --- |
| INV-4 | A member stream returns the member's bytes from its position, a bounded read returns `min(n, remaining)` bytes, and `tell()` follows, also after a read or seek that raised: the next call returns the bytes from `tell()`, or raises | member-streams "Reads and errors" | **tested**: `ReaderLifecycle`; `test_every_failed_read_or_seek_can_be_retried` |
| INV-6 | After a content verdict, every `read` raises it again (same type and arguments, no bytes) until a seek; after a seek, a read inside the member returns the prefix and the read that reaches the end raises the verdict again | member-streams "The error stays" | **tested**: `test_verdict_sequence`; `ReaderLifecycle` in deep runs (`read(0)` exempt, Q2) |
| INV-7 | A second `open()` while a stream is open, without `concurrent_operations=True`, raises `ArchiveyUsageError` and leaves the first stream readable at the same position | [errors](topics/errors.md) | **tested**: `ReaderLifecycle` |
| INV-8 | `close()` on a stream never raises a verdict and can repeat; a closed stream's `read` raises `ValueError` | member-streams, concurrency.md | **tested**: `ReaderLifecycle` |
| INV-11 | A stream that failed in `close()` stays closed: repeated `close()` neither retries nor re-raises | [concurrency](topics/concurrency.md) | next (needs a fault-injecting source) |
| INV-12 | A decoder that died (child crash, kill) raises the same error on every later read | [process-isolation](topics/process-isolation.md) Guarantees | unit |
| INV-13 | `verify()` after a failed `verify()` raises the same error; `read()` after `stream_members()` verification failure raises `ArchiveyUsageError` | [verification](topics/verification.md) §3.1 | next |

## Reader lifecycle

| ID | Invariant | Source | Status |
| --- | --- | --- | --- |
| INV-9 | After `reader.close()`, every reader call raises a plain `ArchiveyUsageError` (not a `TypeError` or `ValueError`), an open member stream reports `closed` and its `read` raises `ValueError`, and a second `close()` is quiet | [errors](topics/errors.md), [concurrency](topics/concurrency.md) | **tested**: `ReaderLifecycle` |
| INV-14 | A refused call (overlap, misuse) fails before it changes state: the earlier operation or stream stays usable | [concurrency](topics/concurrency.md) | partly (INV-7); next: overlapping passes |
| INV-15 | A second listing matches the first | DR-5 ("a call that works once works every time") | **tested**: `ReaderLifecycle` |
| INV-16 | A caller's source is borrowed: archivey never closes it, and a caller who closes it early gets `ArchiveyUsageError` on member I/O | [reading members](topics/reading-members.md) | next |

## Limits and safety

| ID | Invariant | Source | Status |
| --- | --- | --- | --- |
| INV-17 | No archive makes a read use memory or time past the configured limits; a limit trips as `ResourceLimitError`, before the cost is paid | DR-9, DR-9a | unit, Atheris; next: random limits against generated archives |
| INV-18 | Extraction writes nothing outside the destination and never changes what it did not create | DR-18, threat model | **tested** for names: `test_property_safety.py` |
| INV-19 | Name normalisation is total and idempotent and never introduces an escape | threat model O5 | **tested**: `test_property_safety.py` |

## Open questions found by the tests

The first run of the tests found no crash and no wrong bytes. It found two places where
the code and the spec text did not say the same thing. Where a question is still open,
the test follows the code and names the question.

- **Q1. `tell()` after a read that raised and withheld its bytes.** Settled (davi,
  2026-12-08): `tell()` is the bytes the caller received, on every stream, as the
  accelerated decoder already did. A stored ZIP member with a bad CRC used to report
  the declared size after `read(-1)` raised. Fixed; the state machine now checks it.
- **Q2. `read(0)` after a verdict.** Settled (davi, 2026-12-11): `read(0)` is a no-op
  on every stream, as on any `io` stream. It returns `b""` and never raises a content
  error, before or after a verdict; the next read that asks for bytes raises it. So it
  cannot serve as a health check (a wrong password or a damaged first block shows on
  the first `read(1)`). A separate check call stays an idea until someone needs it.

## What the tests catch

Mutations applied to the code under test, one run each at the CI budget:

| Mutation | Caught by |
| --- | --- |
| The digest check never fails | all three tests |
| A seek to 0 neither re-arms the digest nor raises the verdict again at the end | `test_verdict_sequence` |
| The stream does not raise a kept verdict again before a seek | not caught: the decoder below raises the same error again |
| A seek to 0 does not re-arm the digest | not caught: the stream raises the verdict again at the end |

The two that are not caught are each one of two layers that guard the same promise;
taking out both layers is caught. The state machine reaches a verdict in only a few
of its 40 CI examples, because a random call sequence rarely opens a damaged member
and reads it to the end; `test_verdict_sequence` exists so that CI does not depend on
that draw. A deep run (`ARCHIVEY_FUZZ_EXAMPLES`) reaches it in the state machine too.

For the accelerator tests (INV-1a), each fix they led to was taken out again:

| Mutation | Caught by |
| --- | --- |
| A bzip2 block the seek index gave differs from the same block decoded | `test_rapidgzip_on_and_off_agree` (a pinned example: over 20 blocks) |
| The member verifier's seeks as before December 2026 | `test_rapidgzip_on_and_off_agree_across_seeks` |
| A CAB read after an error skips a block, or raises a plain `ValueError` | not caught: the same with speedups on and off; pinned in `test_cab.py` |

The differences these tests make room for are ruled or documented; the module's
docstring lists them. Not covered yet: 7z with rapidgzip, `.Z`, the old ZIP methods,
BCJ2, SquashFS LZO and DMG with speedups.

## Running and extending

The tests use the shared `archivey` Hypothesis profile (`tests/conftest.py`): 100
derandomized examples in CI. `ReaderLifecycle` costs the most, so in CI it runs 40
examples of 15 steps; `test_lifecycle_ci_budget` keeps that budget small, because on a
loaded runner the old 100 x 25 took over 30 seconds. All three take about four seconds
alone, and the accelerator tests about ten. For a deeper run, set
`ARCHIVEY_FUZZ_EXAMPLES` (1,500 examples take about two minutes); a deeper run turns
off the per-test timeout. Long runs go to GitHub CI from a pushed branch.

To add an invariant: write it here with its source, add a rule or a check to a
property test, and run it deep. A counterexample becomes a red unit test first, then
a fix in its own pull request.
