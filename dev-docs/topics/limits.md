# Limits and configuration

**In one minute.** An archive can ask for far more memory, disk and work than its own
size. `ArchiveyConfig` holds a limit for each of those, on by default at values that
ordinary archives do not reach, and going over one raises `ResourceLimitError`. The
limits are for the machine that reads. They are not a check that an archive is good. The
fields' own values and costs are in the docstrings of `config.py`, and
[`docs/security.md`](../../docs/security.md#hardening) explains them to users. How each
one is enforced, and what is not bounded, is in
[`threat-model.md`](../threat-model.md#resource-use-is-bounded).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/` change only together with it. Everything else on
this page describes how it works today and may change.

**Every limit**

| Guarantee | Why |
| --- | --- |
| Going over a limit raises `ResourceLimitError`, with the name of the field and its value in the message. It is never reported as damage or as a wrong password | The caller decides whether to raise the limit or to refuse the file, and has to know which one it was |
| The limits are on by default, and `None` turns one off. `UNLIMITED` turns a whole group off | Most callers never think about them. Those who trust their files can say so once |
| A memory limit is checked before the memory is asked for, when the archive declares the size | An allocation that fails inside a native decoder can end the process |
| Limits hold for one reader. Three also hold over a [nest](nested-archives.md) | A server uses one config for all requests |
| A value of the wrong type or sign raises `ArchiveyUsageError` when the config is built | The mistake shows where it was made, and not in the middle of an extraction |

**Listing** (`ListingLimits`)

| Guarantee | Why |
| --- | --- |
| **`max_members`, `max_metadata_bytes` and `max_decoded_bytes` hold for every call that lists**, in both access modes, and a listing over one is never published as a list | Or `for member in reader` would be the way around `members()` |
| A pass that lists as it goes gives the members within the limits, and raises before the one that crosses it. Other readers raise before the first member, some already in `open_archive()`. An extraction of a whole 7z with no `filter=` reads link targets as it goes, and raises at the link where its target, or the decode over files before it that the extraction left unread, crosses a limit | Work that was already given out stays valid. An extraction stops before it writes the member |
| `max_metadata_bytes` covers the text and the records that the archive controls: names, comments, link targets, owner names, `extra`, and what the format keeps to read its members. It is a weight. The memory used can be higher or lower | It stops an archive from filling memory with its listing. An exact number would cost more than the listing |
| `max_decoded_bytes` counts what archivey, or a plugin that says so, decodes by itself in order to list, at open too, and not what the caller reads | Listing a `.tar.gz` decodes all of it before the caller has asked for anything |

**Decoding, temporary files, extraction**

| Guarantee | Why |
| --- | --- |
| `DecoderLimits.max_decoder_memory` holds for the working memory that an archive declares for a decoder, whatever the format, and `max_key_derivation_rounds` for all password hashing of one reader | A 153-byte 7z file can ask for 4 GiB. Hashing cannot be interrupted |
| `DecoderLimits.max_ratio` holds for reading as well as extracting, for each member and for the whole archive. Small outputs are not checked | A bomb costs the same in `read()`. Small files compress very well and are harmless. The command line raises it with `--max-ratio` |
| **archivey does not put member data or a copy of the archive on disk by itself, except where a format needs it, and then within `SpoolLimits`.** `max_bytes` refuses, and `max_seek_bytes` only stops keeping | A temporary folder can be small, or be memory. A copy that a program needs cannot be left out, and kept bytes can always be decoded again |
| Nothing is left there when the reader is closed | It can be a member's plain text |
| `extract_all(limits=)` replaces `ExtractionLimits` for that call. No other limit can be changed on an open reader | See [reading members](reading-members.md) |

**The config object**

| Guarantee | Why |
| --- | --- |
| It cannot be changed after it is built, and archivey changes no global setting | It can be shared between threads and requests. `dataclasses.replace` gives a changed copy |
| `ArchiveyConfig.UNTRUSTED` is for files from strangers: the common formats only, `STRICT` diagnostics, native decoders in a child process, lower limits, and no rapidgzip.  Every other field keeps its default, and `dataclasses.replace` adjusts it | One name for what a server needs, so nobody has to find each setting |
| `fallback_encoding` is used only for a member name that says no encoding and is not valid UTF-8, in every format that has such names. An encoding that Python does not know raises when the config is built | A name that says what it is must not be overruled |
| `format_options` holds one object of each class, such as `RarOptions`. A second one of a class, or something that is no options object, raises | Two answers to one question |

## 1. What the metadata weight counts

Text counts one byte per character when it is ASCII and four when it is not, so the
weight is never below the size in UTF-8, and nothing has to be encoded to find out. Some
records are cheap for the archive and costly to keep, and have a fixed weight on top:

| Record | Weight |
| --- | --- |
| An entry of a dictionary in `extra`, such as a TAR PAX keyword | 96 bytes and its key and value |
| A ZIP extra field | 72 bytes and its data |
| A distinct PAX keyword, while its header is parsed | 256 bytes |
| An entry of a TAR sparse map | 24 bytes |

The keys of `extra` itself are not counted, because the format sets them, and neither
are hashes, diagnostics and the objects themselves. A field that is known later, such as
a link target that is stored as data, is weighed when it is read.

**Where a parser builds something large before a member exists, it weighs that first.**
7z and RAR weigh their header's names at open. TAR weighs each extended header by its
declared size before reading it, and all headers in front of one member together. RAR
weighs compressed comments by the larger of their declared and packed size before
decoding any. The other formats' rules are in the docstring of `ListingLimits`.

## 2. Decisions

- **No fixed ceiling on a single `read()`** ([threat
  model](../threat-model.md#reads-have-no-output-bound)).
- **The default ratio is 800**, below the 1003 to 1032 that Deflate reaches on zeros, so
  a gzip of zeros fails each time and not by a few bytes.
- **A ratio error names the limit and how to raise it**, because an honest file of zeros
  crosses it: 1025 to 1 in Deflate, over 20,000 to 1 in RAR.
- **Kept bytes are declined, copies are refused.** Reading must not fail for lack of a
  shortcut.
- **Options of one format are not fields of the config**, so a plugin's format is set
  the same way as a built-in one. An options object holds plain values only.

## 3. Verify

```bash
./scripts/test.sh tests/test_archivey_config.py tests/test_listing_limits.py \
    tests/test_decoder_limits.py tests/test_key_derivation_budget.py \
    tests/test_rar_spool_limit.py tests/test_seek_kept_ranges.py \
    tests/test_format_api_limits.py
```

`scripts/investigations/measure_limit_costs.py` measures what the defaults cost.
