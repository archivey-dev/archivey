# Archive Inventory evaluation summary

The standalone CLI inventories archives and compares live inputs and saved
JSON. It uses released public APIs. The work reproduced multiple ways for a
consumer to obtain plausible but wrong answers on archives that a simple
ZIP smoke test would miss.

## Five findings

1. A complete listing pass can conceal a TAR cut between entries. Archivey's
   cumulative diagnostics showed the missing end marker. The first working
   app copied it into JSON and still accepted a false identical comparison.
2. A ZIP pipe can expose a symlink as a file until the central directory
   arrives. Hash candidate bytes once and publish after reconciliation.
   Closing an interrupted reader freezes values on 0.6.0 without proving them.
3. A central directory can pick an earlier physical duplicate as the current
   occurrence. It can also omit a local record that a pipe already yielded.
   Reader-scoped IDs made the join reliable. A cached listing alone lost data.
4. File SHA-256, a stored CRC, and archive verification coverage are separate
   evidence. An earlier hash can remain useful after a shared checksum fails.
5. One-pass nested reads cannot seek, even on a seekable outer source. A
   bounded per-member spool supports 7z children and preserves the parent
   hash. The caller must choose that storage policy.

## Three changes to prioritize before 1.0

1. Provide a post-pass structure and integrity assessment, with reasons and
   coverage independent of whether a listing or hash call returned normally.
2. Offer a typed pipe opener and a provisional observation type that make
   premature file and current predicates fail during ordinary development.
3. Land the finality correction in #2054 and give one-pass callers an explicit
   reconciliation result for confirmed, unindexed and unresolved observations.

Deprioritize mandatory prelisting and a raising-only verification change.
Prelisting added 235 ms to the 10,000-file TAR projection and nearly doubled
its sampled source reads. Raising on existing report failures still accepts
the warning-only TAR. Keep nested staging explicit. The nested ownership
helper is useful for indexed reads after these changes.

## Performance and adoption

The full 10,000-member ZIP scan took 680 ms seekable and 1.56 s on a true
pipe with zero app staging. The 100,000-member scan took 7.95 s and peaked at
406 MiB RSS. #2053 saved about 8% of full-process peak RSS at 100,000 files.
Large three-file workloads ran within the same range as the standard library
on this host. Entry count and rich JSON dominate large inventories.

Keep it as an installable Archivey example for now. The cross-format backup
and release demo is useful enough for a standalone package once verification
semantics stabilize and the schema has more user feedback. No package was
published and adoption was not measured.

## Remaining limits

The app preserves per-member metadata in memory, has no password prompt, and
compares nested archives by the containing file's hash. TAR detection cannot
infer all empty archives without an explicit hint. RAR pipes, multipart
archives, more legacy filesystems, and cross-platform behavior were not
verified. The adapters establish runtime and typing differences. Discoverability
with fresh agents and migration costs remain hypotheses.

[Correctness](correctness.md) · [API findings](api-findings.md) ·
[Performance](performance.md) · [Proposals](proposed-improvements.md) ·
[Adoption](adoption.md) · [Journal](journal.md)
