# Archives inside archives

**In one minute.** A ZIP can hold a ZIP, and each level can multiply the work.
`reader.open_nested(member)` opens the inner archive in place, and
`open_archive(copy, parent=reader)` does the same for a copy that the caller made. Both
join the inner reader to the outer one's **nest**, which counts some totals over all
levels. An archive opened without `parent=` starts a nest of its own. The code is
`internal/nesting.py`. Users read [`docs/security.md`](../../docs/security.md#hardening)
and the [recipe](../../docs/recipes.md#archives-inside-the-upload), and what an attacker
can still do is in [`threat-model.md`](../threat-model.md#nested-archive-amplification).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/` change only together with it. Everything else on
this page describes how it works today and may change.

**Opening**

| Guarantee | Why |
| --- | --- |
| `open_nested(member)` gives the same archive as `open_archive()` over that member's data would, and takes the same arguments apart from `parent`, `pipe` and `encoding` | One thing to learn. The inner archive does not know where it is |
| It works without `seekable_members=True`, on any member, at any depth. A step back reads kept bytes, or decodes again when there is no room to keep them, and never fails for that | Most formats need to seek to be read at all. The caller should not have to know that in advance |
| With `parent=` and no `config=`, the inner reader uses its parent's config | Limits set for an upload should hold for what is inside it |
| **The password is not passed on** | It was given for one archive. A crafted inner archive could make the caller test it many times |
| Closing the inner reader closes the member it reads. Closing the outer one closes every reader that `open_nested` made from it. One made with `parent=` stays open, and can be opened after its parent was closed | The first reads through the outer reader, the second has its own file. So a program can extract an upload first and look into the results afterwards |
| While it is open, a reader from `open_nested` counts as an open member of the outer reader, so a second one needs `concurrent_operations=True` | It reads the outer archive's file |
| A one-pass reader refuses `open_nested` with `ArchiveyUsageError`, and a member that is no archive raises `FormatDetectionError` | |
| At most nine archives deep, counting the outermost. The tenth raises `UnsupportedFeatureError` | A file that contains itself has no end |

**Limits**

| Guarantee | Why |
| --- | --- |
| Each reader keeps every limit it would have alone | An inner archive is no more trusted than the outer one |
| **Three totals hold over the whole nest, closed readers included:** `ListingLimits.max_members`, `DecoderLimits.max_ratio` times the size of the outermost archive, and `DecoderLimits.max_nest_decoded_bytes` when it is set | Without them every level would multiply the last one. 90 times in 90 times is 8100 |
| A config given to an inner reader can make a total stricter, and never looser | Or the innermost archive's code path would decide for the upload |
| Reading a member again adds nothing to the ratio total, and listing again adds nothing to the members. Every decoded byte counts against `max_nest_decoded_bytes`, again each time | The first two ask what the archive is. The last asks what the caller's machine did |
| An archive that passes its own ratio check is not refused by the nest's ratio total while nothing is opened inside it | The total must not cost those who do not nest |
| Going over raises `ResourceLimitError` and stops an extraction, also one that goes on past failed members | The total is spent, so the next member would fail too |

The ratio total needs a size to compare with. When the outermost reader is a folder, or
a stream of unknown length, it is off, and each inner archive is held to its own ratio
only.

## 1. How it counts

One account belongs to the outermost reader. Each reader takes its share as it goes, and
each share is held to the stricter of the outermost config and its own.

- **Members** are drawn when they are registered, once for each reader.
- **The ratio** adds, for each reader, the most it decoded of its archive in one pass.
  The check starts after `ratio_activation_threshold` bytes, the lower of the two
  configs' values.
- **Decoded bytes** are drawn as the decoders produce them. How far a read can pass the
  cap is in [`docs/security.md`](../../docs/security.md#hardening).

A reader that a **format** opens inside its own (`ReaderContext.open_nested`: the tar in
a `.deb`, a `.pkg`'s payload) is another case. Its members are the outer archive's
members, so nothing is counted twice, and it shares the outer reader's metadata, decoder
memory, listing and ratio limits as well. The [threat
model](../threat-model.md#nested-archive-amplification) says how each is shared. Both
kinds count toward the depth.

A reader with `parent=` reports its own `MEMBER_NAME_DUPLICATE` and names with a NUL,
since no outer listing shows its members. A reader that a password function or a
diagnostic callback opens while the inner archive is being opened does not join the
nest.

What a reader from `open_nested` keeps for seeking counts against
`SpoolLimits.max_seek_bytes`, one allowance for the nest. Unlike a plain member stream
it keeps from the first byte, because a format that reads its index at the end always
steps back. A member stored without compression is not kept.

## 2. Decisions

- **Not named `open_archive` or `open_member`**, and no version for a one-pass reader
  (maintainer, 2026-12-15 and 2026-12-16).
- **No limit on time or total work by default.** `max_nest_decoded_bytes` is off,
  because the right number depends on the machine and the job.
- **Archives that are not inside each other share nothing.** One config serves many
  requests. The program that runs a batch bounds it.

## 3. Verify

```bash
./scripts/test.sh tests/test_open_nested.py tests/test_nested_archives.py \
    tests/test_nested_random_access.py tests/test_nest_limits.py \
    tests/test_sweep_s81_nested.py
```
