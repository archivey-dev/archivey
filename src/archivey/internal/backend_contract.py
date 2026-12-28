"""What a format reader may use of :class:`~archivey.internal.base_reader.BaseArchiveReader`.

``BaseArchiveReader`` has about two hundred private methods and eighty attributes. A
format reader (a subclass: the built-in readers in ``backends/``, the plugin adapters in
``format_adapter.py``) is written against the part of them listed here, and the rest is
the base class's own machinery. To read a backend, this page is what you need to know
of the base class; each name's full contract is its docstring in ``base_reader.py``.

Four lists:

- :data:`HOOKS`: methods a reader overrides. The first four are abstract.
- :data:`HELPERS`: methods a reader calls. It may also call a hook (``super()``'s, or
  its own).
- :data:`FLAGS`: class attributes a reader sets to describe itself, on the class or,
  when it learns the answer at open, on the instance.
- :data:`STATE`: instance attributes a reader reads. It assigns only those in
  :data:`SETTABLE_STATE`.

``tests/test_backend_contract.py`` holds every reader in ``src/`` to these lists, in
both directions: a reader that overrides, calls or reads a private name of the base
class that is not listed fails it, and so does a listed name no reader uses. So a new
use is a deliberate edit here, with a line saying what the name is for, and the lists
cannot drift from the code.

Nothing imports this module at run time.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

HOOKS: Mapping[str, str] = MappingProxyType(
    {
        # --- Abstract: every reader implements these ----------------------------------
        "_iter_members": "Yield every member once, in archive order.",
        "_open_member": "Open one FILE member's data, as _member_parts(...).",
        "_get_archive_info": "The archive-level facts served as reader.info.",
        "_close_archive": "Release what the reader built; called once at teardown.",
        # --- Errors and open --------------------------------------------------------------
        "_translate_exception": "Map a library's exception to an ArchiveyError, or None.",
        "_validate_at_open": "Check the source decodes, once open_archive has stamped it.",
        "_note_reader_backend": "Record what reads the format in backends_used.",
        # --- Archive facts ----------------------------------------------------------------
        "_archive_comment": "The archive comment, without a pass over the index.",
        "_cost_receipt": "ArchiveInfo.cost, without a pass over the index.",
        "_info_unpublished_in_callback": "info inside a callback, before it is published.",
        # --- The member walk --------------------------------------------------------------
        "_register_member": "Per-member work when the walk pulls a member.",
        "_refresh_member_levels": "Raise members a codec's block checks have covered.",
        "_streams_members_sit_in": "The compressed streams the walk decodes through.",
        "_stream_holds_member": "Whether a member's data is read through such a stream.",
        # --- Link targets -----------------------------------------------------------------
        "_ensure_link_target": "Fill link_target from the member's data.",
        "_prepare_link_target_reads": "Links are about to have their targets read.",
        # --- Opening and reading member data ----------------------------------------------
        "_open_member_handle": "_open_member as an open handle.",
        "_solid_run": "Where open(member) starts decoding, in a shared run.",
        "_small_members_supported": "Whether members may be read in one step.",
        "_small_member_data": "All of a small member's data, read and checked at once.",
        "_reports_member_read": "Whether a read of the member reports something first.",
        "_report_member_read": "Emit what a read of the member reports before its bytes.",
        "_member_data_is_stream_bytes": "Whether member data is the stream's own bytes.",
        "_will_read": "Tell the source which span is read next.",
        # --- Data passes ------------------------------------------------------------------
        "_iter_with_data": "The (member, stream) pairs behind stream_members().",
        "_pass_member_stream": "The stream a data pass yields for one member.",
        "_pass_reads_through_walk": "Whether a random-access pass reads through the walk.",
        "_open_member_in_walk": "A member's data for a pass that reads through the walk.",
        "_pass_listing": "The members a random-access data pass will yield, listed now.",
        "_decode_ahead_threads": "How many threads this pass may decode ahead on.",
        # --- verify_all() and checks that span members ------------------------------------
        "_outer_codec": "The codec stream the whole archive is read from, or None.",
        "_codec_covers": "Whether the outer codec's checksum covers a member.",
        "_unproven_checksum_ids": "Members at CHECKSUM that a spanning check must confirm.",
        "_awaiting_spanning_checks": "Members of each spanning check that has not passed.",
        "_run_spanning_passes": "Run the checks no member read reaches.",
        # --- Extraction -------------------------------------------------------------------
        "_check_extraction_dest": "Refuse a destination the reader's source reads back.",
        # --- A listing that settles after its one pass (the ZIP pipe reader) --------------
        "_iter_pass": "iter(reader), to hand out the reader's own copy of each member.",
        "_stream_members": "stream_members() with the file-copy handling given whole.",
        "_earlier_same_name": "The earlier member a duplicate name is reported against.",
        "_mark_superseded": "Stamp is_current over what the walk listed, at its end.",
        "_finalize_links": "Resolve link targets once the listing has ended.",
        "_stored_size_so_far": "The stored bytes read of a member sized after its data.",
    }
)

HELPERS: Mapping[str, str] = MappingProxyType(
    {
        # --- Errors and the shared handle -------------------------------------------------
        "_translated_errors": "Context manager: route errors through _raise_translated.",
        "_raise_translated": "Translate an exception, stamp its context, and raise.",
        "_stamp_error_context": "Stamp format, archive and member onto an ArchiveyError.",
        "_handle_guard": "Hold the shared-handle lock when the reader has one.",
        # --- Building member streams ------------------------------------------------------
        "_member_parts": "A raw member stream and how to serve it.",
        "_member_stream": "The handle that serves _member_parts.",
        "_wrap_member_stream": "A member stream that opens on its first read.",
        "_lazy_member_stream": "A stream that defers _open_member to the first read.",
        "_seek_declared": "Whether the caller asked for seekable member streams.",
        "_check_member_method": "Refuse a member whose method config.formats excludes.",
        "_watch_unverified_read": "Report an encrypted member abandoned unverified.",
        # --- Data passes ------------------------------------------------------------------
        "_drive_pass_streams": "The close-previous, open, yield loop of a data pass.",
        "_listed_members": "The listed members, for a reader's own data pass.",
        "_read_pass_link_target": "Read a link's target when a pass reaches it.",
        "_ensure_walked": "Finish the walk without resolving link targets.",
        "_reads_small_members_whole": "Whether small members are read in one step.",
        # --- Listing ----------------------------------------------------------------------
        "_listing_work": "Count a block's decodes and emits as the listing's.",
        "_listed_named": "The members listed so far under one name.",
        "_own_member": "The listed object a member or its replace() copy stands for.",
        "_record_once": "Run listing work so a repeat emits nothing twice.",
        "_watch_provider_of": "Guard the walk against re-entry from given passwords.",
        "_watch_provider_reentry": "Refuse a wait from inside a password provider.",
        # --- Member diagnostics -----------------------------------------------------------
        "_emit_timestamp_invalid": "Report MEMBER_TIMESTAMP_INVALID.",
        "_emit_directory_data_ignored": "Report MEMBER_DATA_IGNORED for a directory.",
        "_emit_special_file_has_data": "Report MEMBER_SPECIAL_FILE_HAS_DATA.",
        "_emit_name_fallback_encoding": "Report MEMBER_NAME_FALLBACK_ENCODING.",
        "_emit_name_encoding_mismatch": "Report MEMBER_NAME_ENCODING_MISMATCH.",
        "_emit_presentation_shapes": "Report a duplicate name or a hard link to a symlink.",
        # --- Link targets stored as member data -------------------------------------------
        "_resolve_link_target": "Run _ensure_link_target at most once per member.",
        "_link_target_from_data": "Fill link_target from the member's data.",
        "_link_data_refused_by_size": "Whether a link's data is refused unopened.",
        "_read_bounded_link_data": "The bytes a link-target read takes from the member.",
        "_settle_empty_reparse_point": "Settle a reparse point stored without data.",
        "_locked_link_target_report": "The report for a target encryption kept unread.",
        "_report_unreadable_link_target": "Leave a link listed, targetless and reported.",
        "_emit_link_target_unavailable": "Report why a link's target was not read.",
        "_emit_link_target_too_long": "Report a data-stored target over the size cap.",
        # --- Solid runs -------------------------------------------------------------------
        "_solid_starts": "Where in-flight opens of a member were judged to start.",
        "_solid_open_stopped": "A stream of a solid member closed at a position.",
        # --- Checks that span members -----------------------------------------------------
        "_note_unraised_spanning": "Keep a failed spanning check no read raised.",
        "_note_spanning_unreachable": "Keep the members of a check damage kept from running.",
        "_spanning_check_ran": "A spanning check has run to its end.",
        "_raise_members_the_codec_checked": "Raise files the outer codec's check covered.",
        # --- The source, its counters and limits ------------------------------------------
        "_track_decompressed": "Count a stream's decoded bytes and draw them from the nest.",
        "_member_ratio_check": "The ratio guard for data the reader decodes by itself.",
        "_budget_drawn": "Draw a decode stage's bytes from the nest account.",
        "_track_source_seeks": "Count the source's seeks when measurement is on.",
        "_seek_handle_wrapper": "The seek-counting wrapper for a SharedSource.",
        "_buffered_forward_source": "The buffer a streaming walk reads the archive through.",
        "_wrap_compressed_input": "Count a stream source's bytes for the live ratio.",
        "_codec_input": "What a codec decodes from a stream source.",
        "_open_outer_codec_stream": "The decoded bytes of an archive in a codec stream.",
        "_trusted_source_size": "The source size the ratio limit may divide by.",
        "_live_consumed": "The live ratio denominator, as a callable.",
        "_ratio_limits": "The ratio limits this reader's decodes are held to.",
    }
)

FLAGS: Mapping[str, str] = MappingProxyType(
    {
        "_MEMBER_LIST_UPFRONT": "The full member list needs no further scan.",
        "_LINK_TARGETS_IN_DATA": "A symlink's target can be stored as member data.",
        "_DECODES_AHEAD": "The reader's passes use _decode_ahead_threads.",
        "_SMALL_MEMBER_LEVEL": "What _small_member_data's checks prove of a member.",
        "_STREAM_HOLDS": "What a compressed stream is around, for a damage report.",
    }
)

STATE: Mapping[str, str] = MappingProxyType(
    {
        # --- What was opened, and how -----------------------------------------------------
        "_format": "The archive's format.",
        "_streaming": "Whether the reader is forward-only.",
        "_archive_name": "The archive's name, for messages and diagnostics.",
        "_archive_id": "The reader's identity token, stamped on its members.",
        "_config": "The ArchiveyConfig in force.",
        "_member_streams": "The member-stream mode the caller asked for.",
        "_source": "The archive's source; the reader's constructor records it.",
        "_handle_lock": "The lock around a handle member streams share, or None.",
        "_state": "ReaderState: who may call now, and when to close.",
        # --- Diagnostics, salvage and usage -----------------------------------------------
        "_diagnostics_collector": "Where the reader emits diagnostics.",
        "_listing_scope": "The scope the listing's emits belong to.",
        "_salvage_mode": "Whether the reader searches past damage, and its caps.",
        "_usage": "How close the reader came to each lifetime limit.",
        "_info_snapshot": "The last ArchiveInfo a live info returned.",
        # --- Limits and counters ----------------------------------------------------------
        "_listing_tracker": "The listing limits: members, metadata bytes, names.",
        "_listing_decode": "What one listing pass may decode, or None.",
        "_stage_draws": "What a decode stage draws from.",
        "_nest": "The reader's draws on its nest's totals.",
        "_nest_level": "How many archives sit above this one.",
        "_codec_guard": "The ratio guard on the archive's own decode.",
        "_measure": "Whether benchmark measurement is on.",
        "_decompressed_counter": "The decoded-byte counter, when measurement is on.",
        # --- The member walk --------------------------------------------------------------
        "_listed": "The members the walk has listed so far.",
        "_walk_done": "Whether the walk has ended.",
        "_walk_lock": "The lock every walk step and link finalization holds.",
        "_walk_run_length": "The longest run _iter_members may yield at once.",
    }
)

SETTABLE_STATE: frozenset[str] = frozenset(
    {"_source", "_handle_lock", "_info_snapshot"}
)
