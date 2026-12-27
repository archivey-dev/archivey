# Decoding ahead of a pass on threads

**In one minute.** With `ArchiveyConfig(decode_threads=4)`, a pass (`stream_members()`,
`extract_all()`, `verify_all()`) decodes the next independent parts of the archive on
worker threads while the caller handles the current one. `zlib` and `lzma` release the
GIL, so this uses more cores: about three times faster on four of them for large ZIP
members and default 7z archives. The threads only turn bytes into bytes, so the order,
the bytes, the errors and the limits are those of a pass without them. It is off by
default.

The code is `streams/decode_ahead.py`. Each format says what it can decode ahead: the
ZIP reader in `ZipReader._ahead_units`, the 7z reader in
`SevenZipReader._ahead_segments`. The measurements and the shapes that were not chosen
are in the parallel extraction investigation of December 2026.

## 1. Rules

Each numbered rule is a promise.

1. A pass gives the same members, bytes, errors and diagnostics with any
   `decode_threads`. How many bytes a read returns before it meets damage can differ, by
   less than one decoder call's output.
2. The source, `on_source_read`, `on_diagnostic`, the password provider and
   `on_progress` run on the thread that reads the pass, never on a worker. The source is
   read ahead, so `on_source_read` can fire for a later member's bytes.
3. At most 128 MiB of decoded data is held, plus one step (1 MiB) for each thread and
   two for the part being read. Each part in the window, one more than the threads, also
   holds up to about 2 MiB of packed data. The 128 MiB are a constant and not a limit in
   the config: they set how far an opt-in pass runs ahead, no archive can raise them,
   and none is refused for them.
4. The LZMA dictionaries of all decoders of a pass, taken as one size each, stay within
   `max_decoder_memory` together, with what the decoders of a folder read without
   threads declare. A pass uses fewer threads if the largest dictionary needs it. A 7z
   folder that two threads would take past the limit is decoded without them, and does
   not lower the count for the others.
5. Closing a pass or the reader never waits for a worker. A worker ends after its
   current step, which touches no file.
6. `open()` and `read()` start no thread.
7. A `members=` predicate is asked at most once for each member, in archive order. It
   can be asked before the pass reaches the member, but it sees each one as the pass
   yields it.
8. `decode_threads="auto"` is one thread for each CPU the process may run on. A
   container's CPU quota is not seen.

## 2. How it works

A **unit** is a run of packed bytes that decodes on its own to a known size.

| Format | Unit |
| --- | --- |
| ZIP | A deflated member of 1 MiB or more, not encrypted, whose size is known, and that rapidgzip does not take |
| 7z | A folder that is one LZMA2 stream, or each part of it between two dictionary resets ([restart rules](../formats/7z.md#restart-rules)) |

`DecodeAhead` keeps a window of units, one more than it has threads. Each `read()` of
the pass gives the units in the window packed bytes, up to 2 MiB each and the current
one first. A worker takes the earliest unit that has input and room for output, runs one
decoder call of at most 1 MiB of output, and looks again. So no worker waits inside a
unit, and a full buffer stops the units further ahead first.

**rapidgzip.** It splits one deflate stream over every core, which the threads cannot.
So a member that `use_rapidgzip` gives it stays with it: under `AUTO`, 16 MiB of packed
data or more that compresses 3:1 or less. The threads take the smaller members, where
starting its child process does not pay, and LZMA2, which it does not decode. In a ZIP
with both sizes, each member goes to the one that suits it.

**Errors of the source.** When a read for a unit raises, the unit keeps the exception.
The pass gives the bytes decoded from the reads before it, raises it as itself, and goes
on with the ordinary decoder if the caller reads again. Leaving the error to that
decoder would hide one that does not come twice. If the ordinary decoder has taken over
by then, its own read of the same packed bytes raises the kept error instead
(`SerialSource`). A pass that never reaches the unit does not raise it. The threads read
256 KiB at a time and the ordinary decoder less, so a caller that stops inside a member,
or skips one, can meet an error up to one such read past the bytes it took. Reads that
only look for units (a ZIP member's local header, a 7z folder's chunk headers) are
extra: when one fails, the member or folder is decoded without threads, which reads
those bytes itself.

**Errors of the data.** A unit must decode to exactly its declared size with exactly its
input. If it does not, the bytes decoded so far are given and
`AheadStream` goes on with the ordinary decoder from there. That one was opened with the
member or folder, so its checks (`max_decoder_memory`, the format policy) ran there too,
and it raises what it always raised. No error is worded here. If a worker thread itself
dies, the others stop and the rest of the pass goes on the same way, without threads.

**Selected members.** `members=` says up front which members a pass yields, so the
others are not units. Nor is the part of a 7z folder that the pass leaves part-way,
which the ordinary decoder reads: a failed read does not say which of its bytes failed,
so the threads could report an error past the bytes the pass needs. A collection of
names is asked as it is. `stream_members()` asks a predicate about every member at its
first step (`BaseArchiveReader._ask_ahead`), as `extract_all()` already does with or
without threads when the reader has a listing. In a streaming reader, or a 7z with a
link whose target is not read yet, the predicate is asked as each member comes, and
nothing is known up front: the pass can find that such a link is a file.

**Decoder memory.** The thread count leaves room for one dictionary, the largest of the
folders the threads take, for each thread, for the part being read and for the ordinary
decoder. A folder decoded without threads takes the place of that ordinary decoder. If
it declares more than `max_decoder_memory` leaves beside the others, no part after it
starts before the pass is past it. The parts before it are dropped, and the steps under
way awaited, before its decoder opens (`_FoldersAhead.enter`). A zstd window is not in
the folder's properties, so such a folder always counts as too large. A worker still in
a step of a part that was dropped counts as a decoder.

**Skipped members.** A pass cannot know which members its caller will skip in the loop.
When a unit in the window is skipped, only the current one is decoded until one is read
to its end. The window then doubles with each.

**When it is off.** Reading ahead reads several places in turn, so not on a source whose
seeks cost (a remote file, a member of another archive). Not on a source of unknown size
either: the bytes read so far are the ratio guard's denominator there. Not under
`NATIVE_DECODERS`, whose decoders run in a child process, and not for a ZIP opened with
`seekable_members=True` or `use_rapidgzip` on.

## 3. Verify

| Rule | Test |
| --- | --- |
| 1 | `test_a_pass_gives_the_same_bytes`, `test_damage_gives_the_same_errors` and `test_a_pass_that_skips_members_gives_the_same_bytes` in `tests/test_decode_ahead.py` |
| 1, an error of the source | `test_an_error_of_the_source_reaches_the_caller_who_can_retry`, `test_a_source_error_comes_after_the_bytes_before_it`, `test_two_errors_of_the_source_in_one_folder_both_reach_the_caller`, `test_a_source_error_is_kept_for_the_decoder_without_threads`, `test_an_error_past_the_selected_members_does_not_reach_the_caller` |
| 1, beside a member or folder that is not a unit | `test_a_member_that_is_not_ahead_leaves_the_ones_after_it`, `test_an_error_after_a_member_that_is_not_ahead_reaches_the_caller`, `test_a_folder_that_is_not_ahead_opens_as_without_threads` |
| 1, a damaged folder left out | `test_a_folder_the_pass_leaves_out_can_be_damaged` |
| 1, when a worker dies | `test_a_worker_that_dies_makes_the_pass_go_serial`, `test_the_window_changes_only_under_the_lock` |
| 2 | `test_the_source_is_read_on_the_callers_thread` |
| 3 | `test_decoded_bytes_held_stay_within_the_limit` |
| 4 | `test_dictionaries_past_the_memory_limit_together_use_no_threads`, `test_the_memory_limit_lowers_the_thread_count`, `test_dictionaries_of_different_folders_stay_within_the_limit_together`, `test_a_large_dictionary_is_not_held_beside_the_threads_decoders`, `test_a_step_of_a_skipped_unit_counts_as_a_decoder` |
| 5 | `test_leaving_a_pass_early_stops_the_threads` |
| 7 | `test_a_function_selector_is_asked_once_for_each_member_in_order`, `test_a_function_selector_sees_a_link_as_the_pass_yields_it` |
| 8 | `test_auto_is_one_thread_for_each_cpu` |

## 4. Open questions

- Members under 1 MiB gain nothing. Several could share one unit, which decodes them in
  one step.
- BCJ-filtered 7z folders, bzip2 members and compressed TARs have independent parts too.
