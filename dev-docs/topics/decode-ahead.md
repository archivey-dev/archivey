# Decoding ahead of a pass on threads

**In one minute.** A pass (`stream_members()`, `extract_all()`, `verify_all()`) decodes
the next independent parts of the archive on worker threads while the caller handles the
current one. `zlib` and `lzma` release the GIL, so this uses more cores: about three
times faster on four of them for large ZIP members and default 7z archives. The threads
only turn bytes into bytes, so the order, the bytes, the errors and the limits are those
of a pass without them. The blocks of one long bzip2, xz or lzip stream decode on
threads too, in a pass or in any other read (§3). `ArchiveyConfig.decode_threads` says
how many threads, by default one for each CPU (maintainer, 2026-12-30). Both kinds share
that number and one bound on memory, for the whole process (§4).

The code is `streams/decode_ahead.py`. Each format says what it can decode ahead: the
ZIP reader in `ZipReader._ahead_units`, the 7z reader in
`SevenZipReader._ahead_segments`. The measurements and the shapes that were not chosen
are in the parallel extraction investigation of December 2026. Sections 1 and 2 are
about passes. Section 3 is about one stream, in `streams/block_ahead.py`.

## 1. Rules

Each numbered rule is a promise.

1. A pass gives the same members, bytes, errors and diagnostics with any
   `decode_threads`, and the same bytes before damage. At `recover_partial_data=OFF`
   those bytes can differ, by less than one decoder call's output: that level gives up
   what the failing call decoded, and with threads the calls start at other places. One
   exception for errors: a read error of the source that does not come again when the
   same bytes are read a second time is not reported. The bytes are right then too
   (maintainer, 2026-12-27).
2. The source, `on_source_read`, `on_diagnostic`, the password provider and
   `on_progress` run on the thread that reads the pass, never on a worker. The source is
   read ahead, so `on_source_read` can fire for a later member's bytes.
3. At most 128 MiB of decoded data is held, plus one step (1 MiB) for each thread and
   two for the part being read. Each part in the window, one more than the threads, also
   holds up to about 2 MiB of packed data. The 128 MiB are shared (§4). They are a
   constant and not a limit in the config: they set how far a pass runs ahead, no
   archive can raise them, and none is refused for them.
4. The LZMA dictionaries of all decoders of a pass, taken as one size each, stay within
   `max_decoder_memory` together, with what the decoders of a folder read without
   threads declare. A pass uses fewer threads if the largest dictionary needs it. A 7z
   folder that two threads would take past the limit is decoded without them, and does
   not lower the count for the others.
5. Closing a pass or the reader never waits for a worker. A worker ends after its
   current step, which touches no file.
6. `open()` and `read()` start no thread, except for the blocks of one stream (§3).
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

**Errors of the source.** When a read for a unit raises, the unit fails, and the error
is dropped. `AheadStream` gives the bytes decoded before it and goes on with the
ordinary decoder, which reads the same packed bytes again. If that read fails too, it
raises the error at the place, and only if the pass needs those bytes. If it succeeds,
nobody hears of the first failure (rule 1). Keeping the error for the caller was tried
and removed: a failed read does not say which of its bytes failed, so an error kept
could be lost, or raised for a member that did not need those bytes. An exception that
the caller's own `on_source_read` raises is a stop, and is raised at once.

**Errors of the data.** A unit must decode to exactly its declared size with exactly its
input. If it does not, the bytes decoded so far are given and
`AheadStream` goes on with the ordinary decoder from there. That one was opened with the
member or folder, so its checks (`max_decoder_memory`, the format policy) ran there too,
and it raises what it always raised. No error is worded here. If a worker thread itself
dies, the others stop and the rest of the pass goes on the same way, without threads.

**After an interrupt** (Ctrl-C) in a read, `AheadStream` drops what it took from the
units and goes on with the ordinary decoder, at the byte after the last one that a read
returned. That works whenever the ordinary decoder can seek. When it cannot, it works
only if that decoder has not been read yet, which is so at the first interrupt unless a
unit failed before it. Otherwise the read raises `ArchiveyUsageError`. In a 7z pass the
walk over the folder refuses first, solid or not ([member-streams.md](member-streams.md)
§3).

The threads end after an interrupt too, when the pass or the reader closes. A `with` on
the threads' lock does not promise a release then, so `read()`, `drain()`, `stop()` and
`close()` let go of a lock that their thread still holds (`release_left_held`). And an
interrupted read can keep its stream's call claim ([concurrency.md](concurrency.md) §2),
which puts off the pass's cleanup until the reader is collected. Waiting threads would
keep the reader from that, so the pass stops them on its own as it ends
(`DecodeAhead.stop`), and forgets them. Only the pass's own streams are given its
`DecodeAhead` (ZIP: `_pass_member_stream`). An `open()` after an interrupt must not find
it: what it holds of a member starts where the pass stood, and only the pass's thread
may read it. The backend's cleanup closes its `DecodeAhead` before it forgets it. What
one interrupt in the close of a pass leaves is then stopped as the pass ends, or else
when the next pass starts or the reader closes.

**After a fork** the child has none of the threads, and one of them may have held a
lock. So a hook of `decode_pool` empties the pool in the child and gives every
`DecodeAhead` and `BlockJobs` a new lock. A pass goes on without threads there, as when
a worker dies. A stream forgets the blocks that were under way, decodes those itself,
and starts threads for the ones after them.

**Selected members.** `members=` says up front which members a pass yields, so the
others are not units, and a 7z folder ends at the last one it needs. A collection of
names is asked as it is. `stream_members()` asks a predicate about every member at its
first step (`BaseArchiveReader._ask_ahead`), as `extract_all()` already does with or
without threads when the reader has a listing. In a streaming reader, or a 7z with a
link whose target is not read yet, the predicate is asked as each member comes, and
nothing is known up front: the pass can find that such a link is a file.

**Decoder memory.** The thread count leaves room for one dictionary, the largest of the
folders the threads take, for each thread, for the part being read and for the ordinary
decoder. A folder decoded without threads takes the place of that ordinary decoder. For
bzip2 that counts what the blocks of §3 may hold. If it declares more than
`max_decoder_memory` leaves beside the others, no part after it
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

## 3. The blocks of one stream

A bzip2 block decodes on its own, so one stream can use several threads: 100 MB of
source files took 4.2 s without threads, 2.2 s on two and 1.5 s on four (Python 3.11, 4
cores, 2026-12-30). So do the blocks of an xz stream and the members of an lzip file.

The threads only save time. The codec's ordinary decoder still walks the stream in
order, checks it and gives out its bytes. When it comes to a block that it has itself
found to start there, it takes that block's output from the thread that decoded it. If
that thread gave nothing, it decodes the block, and raises what it always raised. So
every seek point, checksum, warning and error is the ordinary decoder's.

1. A read gives the same bytes, errors, diagnostics and seek points with any
   `decode_threads`. The exception for a source error that does not come back is rule 1
   of §1. After a read that ended in an error, there can be more or fewer seek
   points with threads, all true: a decoder call that raises gives up those of what it
   passed.
2. The source and every callback are used on the thread that reads the stream, never on
   a worker. `on_source_read` can fire for bytes further on. A stop that it raises is
   raised at once.
3. The decoder reads ahead only after 1 MiB of output from where it started or last
   seeked. So a short read, a seek or an archive of small members starts no thread.
   Where the blocks are too small for a job, it reads at most a few MiB ahead. It holds
   no more input ahead than 8 MiB, or than the decoder has read since then if that is
   more, so a read that stops early fetches at most about twice what it needed.
4. What is held for the blocks stays within 128 MiB, or half of `max_decoder_memory`
   when that is less. Two fixed parts make it up, and neither borrows from the other:
   - **Input, a quarter.** `InputAhead` holds the input once, in the pieces it was read
     in, and counts it. The stream, the finder and the jobs point into the same pieces.
     What it lets go of while a thread is still in a dropped block counts until no thread
     is (`BlockJobs.input_left`). A read that the decoder itself needs comes in also past
     the limit, or the pool's (§4), and no block gets a job from it. The ordinary
     decoder can hold the input of the block it waits for once more, so half as much
     again is kept free for that.
   - **Output, the rest.** `BlockJobs` alone counts it. An xz or lzip block says how
     large its output is: it is counted before the job starts, and a block that does not
     fit gets no job. A bzip2 job asks for room before each step of its decoder, and one
     that finds none gives up: no job may pass this, not even the one that the reader
     needs next. A block that the decoder took counts until the decoder comes to the
     next one, and a dropped one until its thread lets go of it.

   The other half of `max_decoder_memory` is left for the ordinary decoder. It holds a
   bzip2 block that it decodes itself whole until the CRC fits: 46.6 MB at most. So with
   a `max_decoder_memory` under 96 MiB there are no threads.

   An xz or lzip block gets a job only when two like it fit in each part, or a thread
   gains nothing. The 128 MiB are shared with the members decoded ahead (§4). Not
   counted is what a thread's decoder works with, which does not grow with the input:
   for bzip2 one block of input twice, once shifted to whole bytes (4 MiB at most), one
   step of output (1 MiB) and `bz2`'s own 4 MiB, and for xz and lzip one step of output
   (256 KiB) and the rest of the piece of input it is in, which `lzma` copies when a
   step ends early.

   The LZMA dictionaries of all decoders stay within `max_decoder_memory` together with
   that bound. The ordinary decoder tells `BlockJobs` how large its own is before it
   makes one (`decoder_takes`). If that does not fit beside the ones at work, it drops
   the last of their blocks and waits for the threads to leave them. If its own does not
   even fit beside the bound, it drops them all, and nothing more is read ahead until it
   is done. Only the input that was read before stays until the decoder has used it. An
   xz block with a filter that archivey cannot read, such as ARM64, does not say how
   large its dictionary is. It gets no job while there is a limit.
5. Closing the stream never waits for a thread. A thread ends when no block waits, so a
   stream dropped without a close leaves none behind. A read that failed drops all that
   was read and decoded ahead, as the caller may keep the stream. An interrupt in a read
   must not leave the threads' lock held either, or they would wait for good: each call
   of `BlockJobs` on the reader's thread lets go of it (`_on_the_reader`). It can also
   stop the start of a thread that runs all the same. So the thread says under the lock
   that it has begun, and from then on only the thread gives its place back (`_Turn`).
6. A forked child has none of the threads, and a new lock. It decodes the blocks that
   they had itself, and starts threads for new ones.

`InputAhead` shows each piece it holds to the codec's `BlockFinder`, which gives
`BlockJobs` the blocks it finds. A piece is let go once it was fed and no job and no
block that is still open needs it. When the input is at its limit, the stream still
reads what it feeds next, and the block that is open then does not fit: the finder gives
it up, and the ordinary decoder decodes it. It is the same where other readers hold what
the pool has (§4). The window is one block for each thread, and two once the reader has
taken one. After a seek it starts again.

**bzip2.** Nothing gives a block's length, so `Bzip2BlockFinder` scans for the markers
and takes each block to end at the next one. A marker can also turn up inside a block.
The parts before and after it then do not decode, and the ordinary decoder takes the
whole block. A job decodes through the magic at its end, so that `bz2` refuses a block
that does not end exactly there. The ordinary decoder does the same (`_at_candidate`),
because the block after it can come from a thread.

**lzip.** A member's trailer gives its packed and unpacked size, so `LzipMemberFinder`
looks for a header with a trailer in front of it that leads back to the header before.
`plzip` and `lzip -b` write such files; plain `lzip` writes one member, which nothing
splits. `_LzipState` checks the output's size and CRC against the trailer, as it does
for a member it decoded.

**xz.** `XzBlockFinder` steps from one block header to the next by the sizes in it.
`xz -T` writes them, and xz 5.6 uses threads by default. A block without them ends the
search until the decoder comes to a block with them. liblzma decodes only whole streams,
so each block decodes behind a stream header, index and footer made for it, which checks
its data, its sizes and its check. liblzma then has not seen the blocks behind the real
index, so `XzBlocksDecompressor` checks that index and its footer itself. After a seek
into the middle of an xz stream, the rest of the file is decoded without threads, until
the next seek.

Both formats say how large a block's output is, so a block is decoded ahead only when
two like it fit in each part of the bound of rule 4: 16 MiB of input and 40 MiB of
output for one block, with the default limits. That leaves out the 192 MiB blocks of
`xz -9` and the 64 MiB members of `plzip -9`. It takes the 24 MiB blocks of `xz -6` when
they compress to 16 MiB or less. Data that compresses less is stored for the most part,
and gains little from threads.

**When it is off.** Not for a source that cannot seek or has no known size, not under
`NATIVE_DECODERS` or a `max_decoder_memory` under 96 MiB, not while a format is being
detected, not for xz with a format policy that refuses one of its filters, since a
thread does not look at them, and not where rapidgzip decodes the stream, which is
several times faster on bzip2 for each core.

## 4. One pool for the process

The threads of §2 and §3 can be at work in one pass, such as one over a ZIP with
deflated and bzip2 members, and a program can read many archives at once. With one
thread for each CPU by default, separate limits would multiply. So both ask one
`DecodePool` (`streams/decode_pool.py`).

1. **Threads.** A thread takes a *turn* for each step of a unit (§2), or for as long as
   it has blocks to decode (§3). It gets one only while fewer than its reader's
   `decode_threads` turns are out, whoever has them. So the readers of a process never
   have more threads decoding than the largest `decode_threads` among them, plus one for
   each pass that waits for the unit it reads, whose own thread is idle then.
2. **Memory.** What is held for reads to come, decoded data and the input of blocks,
   stays within 128 MiB for the process. What a reader needs next may pass it: two steps
   of the unit being read, and the input that the ordinary decoder is fed next. A block
   may not, as the ordinary decoder can decode it. `InputAhead` counts the input there,
   and `BlockJobs` the output, each in a `Share` of its own.
3. **Nobody waits for the pool.** A reader that gets no turn or no room decodes on its
   own thread, as with `decode_threads=1`: a unit that is being waited for gets a turn
   in any case, and a block without a thread is the ordinary decoder's.
4. A reader that is dropped without a close gives back what it held. A forked child
   starts with an empty pool, since it has none of its parent's threads.
5. The pool has no lock. An interrupt could leave one held, which would stop the threads
   of every reader for good. A reader counts what it takes before it looks whether that
   fits, so two that ask at once may both be refused, and never both let past a limit.

The pool favours nobody. A stream that has the threads keeps them while it has blocks to
decode, and others read serially meanwhile. That costs no throughput, because every core
is busy.

## 5. Verify

| Rule | Test |
| --- | --- |
| §3, all | `tests/test_block_ahead.py` (bzip2), `tests/test_block_ahead_lzma.py` |
| §3, 4, the input | `test_the_input_held_stays_within_its_limit`, `test_a_job_holds_no_copy_of_its_input` (both files), `test_input_that_no_job_will_take_is_let_go` |
| §3, 4, the output | `test_the_output_of_the_jobs_stays_within_its_own_limit`, `test_a_block_taken_counts_until_the_decoder_comes_to_the_next`, `test_a_dropped_block_counts_until_its_thread_lets_go`, `test_a_block_whose_output_does_not_fit_gets_no_job` |
| §3, 4, both together | `test_all_that_is_held_stays_within_the_bound`, `test_what_is_allocated_stays_within_the_limit`, `test_a_decoder_with_a_large_block_of_its_own_leaves_the_limit_whole` |
| §3, 4, the dictionaries | `test_large_dictionaries_together_stay_within_the_limit`, `test_the_ordinary_decoders_dictionary_leaves_less_for_the_threads`, `test_a_block_whose_dictionary_is_not_known_gets_no_job` |
| §3, 5, after an error | `test_a_stream_that_failed_holds_nothing` (both files) |
| §3, 5, after an interrupt | `test_an_interrupt_beside_the_lock_leaves_no_thread_waiting`, `test_an_interrupt_on_any_line_costs_no_bytes_and_no_thread` (both files), `test_an_interrupted_start_allows_no_thread_too_many` |
| §3, 6 | `test_a_forked_child_reads_on` (both files) |
| 1 | `test_a_pass_gives_the_same_bytes`, `test_damage_gives_the_same_errors` and `test_a_pass_that_skips_members_gives_the_same_bytes` in `tests/test_decode_ahead.py` |
| 1, an error of the source | `test_an_error_of_the_source_that_lasts_is_raised_as_without_threads`, `test_an_error_of_the_source_that_passes_costs_no_bytes`, `test_a_unit_whose_source_raises_goes_serial`, `test_an_error_past_the_selected_members_does_not_reach_the_caller` |
| 1, beside a member or folder that is not a unit | `test_a_member_that_is_not_ahead_leaves_the_ones_after_it`, `test_a_folder_that_is_not_ahead_opens_as_without_threads` |
| 1, a damaged folder left out | `test_a_folder_the_pass_leaves_out_can_be_damaged` |
| 1, when a worker dies | `test_a_worker_that_dies_makes_the_pass_go_serial`, `test_the_window_changes_only_under_the_lock` |
| 1, after an interrupt | `test_an_interrupt_in_a_read_costs_no_bytes`, and `test_an_interrupt_on_any_line_under_a_pass_member_never_gives_a_wrong_answer` in `tests/test_read_after_failure.py` |
| 1, in a forked child | `test_a_forked_child_reads_on_without_threads`, and for blocks `test_a_forked_child_reads_on` |
| 2 | `test_the_source_is_read_on_the_callers_thread` |
| 3 | `test_decoded_bytes_held_stay_within_the_limit` |
| 4 | `test_dictionaries_past_the_memory_limit_together_use_no_threads`, `test_the_memory_limit_lowers_the_thread_count`, `test_dictionaries_of_different_folders_stay_within_the_limit_together`, `test_a_large_dictionary_is_not_held_beside_the_threads_decoders`, `test_a_step_of_a_skipped_unit_counts_as_a_decoder` |
| 5 | `test_leaving_a_pass_early_stops_the_threads` |
| 5, after an interrupt | `test_an_interrupt_beside_the_lock_leaves_no_thread_waiting`, `test_a_call_claim_that_an_interrupt_kept_leaves_no_thread`, `test_an_interrupt_on_any_line_as_a_pass_closes_leaves_no_thread`, `test_an_open_after_an_interrupted_close_of_a_pass_starts_at_the_first_byte`; for blocks, the test of the first name in `tests/test_block_ahead_lzma.py` |
| §4 | `tests/test_decode_pool.py` |
| 7 | `test_a_function_selector_is_asked_once_for_each_member_in_order`, `test_a_function_selector_sees_a_link_as_the_pass_yields_it` |
| 8 | `test_auto_is_one_thread_for_each_cpu` |

## 6. Open questions

- Members under 1 MiB gain nothing. Several could share one unit, which decodes them in
  one step.
- BCJ-filtered 7z folders have independent parts too, and so do BGZF streams.
