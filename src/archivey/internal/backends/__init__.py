"""Format backends: one reader module per archive format, registered from core's table.

No module here registers itself, and importing this package imports none of them. The
registry registers every format of core's table (``internal/format_table.py``) on its
first use (``registry.get_registry``). For a format written against
``BaseArchiveReader`` it imports the module of its ``*ReadBackend`` class then: what
the format declares to detection and to an open. For ZIP, TAR, 7z and RAR that is the
small ``backend`` module of their package, and the first open of the format imports the
reader, which takes a while to load. A module written against
``archivey.formats`` loads later, on the first open, probe or check of its format: the
table entry carries what the registry needs before that.

Module map. These are written against ``BaseArchiveReader``. A reading backend usually
has a ``*ReadBackend`` (registry / ``open_read``; ``zip.backend`` and so on) and a
``*Reader``. The extra modules on a bullet are that reader's helpers:

- :mod:`.zip.reader` / ``zip.parser`` — ZIP (native central-directory parser;
  codecs/crypto for member data); ``zip.local_walk`` / ``zip.forward_reader`` read a
  ZIP front to back from a source that cannot seek
- :mod:`.tar.reader` — TAR / compressed TAR (native :mod:`.tar.parser`)
- :mod:`.directory_reader` — filesystem directory as a pseudo-archive
- :mod:`.single_file_reader` — bare ``.gz`` / ``.xz`` / … as a one-member archive
- :mod:`.sevenzip.methods` / ``sevenzip.parser`` / ``sevenzip.pipeline`` /
  ``sevenzip.reader`` — native 7z (method registry → header parse → folder decode → ABC)
- :mod:`.rar.parser` / ``rar.unrar`` / ``rar.reader`` — native RAR metadata + ``unrar``
  data; ``rar.unar`` — the RAR refusals and pipe layout for the opt-in ``unar`` data
  path

The readers written against the public plugin API, ``archivey.formats``, are in packages
of archivey's own (``packages/``), and core keeps a hint for each
(``internal/format_table.py``).

Format-specific helpers that are not readers live here too, next to the parser they share
logic with: the scan-hit validators :mod:`.zip.detect`, :mod:`.sevenzip.detect` and
:mod:`.rar.detect`, which the readers pass to ``internal/sfx.py``'s scan as
``HitValidator`` callbacks (the dependency runs from here to ``sfx.py``, never back;
``zip.detect`` also carries the split-segment name check ``core.py`` uses), and the ZIP
ciphers :mod:`.zip.zipcrypto` and :mod:`.zip.aes`. The axis is per format, not per
phase: everything that supports one format sits together so it can be read and kept in
sync at once. Format-agnostic detection (``detection.py``, ``detection_workspace.py``,
``sfx.py``) stays at the top of ``internal/``.

Native 7z and RAR also split parse from decode.
"""
