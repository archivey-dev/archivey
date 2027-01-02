# 0024 — bzip3 decodes in the caller's process, and no decoder child but rapidgzip's

- **Status:** accepted
- **Date:** 2027-01-01 (davi); built for 0.9.0
- **Provenance:** [`formats/bzip3.md`](../formats/bzip3.md) §4 (the fuzzing run)

## Context

archivey had a child process that ran one native decoder object at a time, with a pool,
a protocol, and a second run of a member whose reused child had crashed. It was built
for pyppmd. [ADR 0023](0023-pyppmd-in-process-from-1-3-3.md) brought pyppmd back into
the caller's process, and the setting that put every decoder in the child
(`ProcessIsolation.NATIVE_DECODERS`) went in the same release. libbzip3 was the one
library left in it, and a plugin could ask for it (`CodecHandler.native_isolation`);
none was known to.

libbzip3 was there as a precaution, for seven memory-safety CVEs in 2023, not for a
crash archivey had seen. Before this decision, bzip3 0.1.11 was fuzzed: about 2.7
million inputs on Linux x86-64, with three sanitizers and as published. Nothing crashed,
hung, or read or wrote outside its memory. The run did find a bug in 0.1.10, which
returns uninitialized memory as file data, and a child process did nothing against that.

## Decision

- libbzip3 decodes in the caller's process, from 0.1.11. archivey reads the installed
  version when it first asks whether `bzip3` is there, and an older one counts as not
  installed, with a reason that names the upgrade.
- The generic decoder child is removed, for plugins too. `CodecHandler.native_isolation`
  is gone; a plugin that still sets it works, and archivey ignores it.
- rapidgzip keeps its own child, with its own worker: it does crash, and its child also
  caps its memory.

## Rejected

- **Keeping the child for bzip3 alone.** About 2,000 lines, and every codec went through
  an object that chose the process, for a library with no known crash.
- **Keeping it for plugins.** An installed plugin already runs its Python code in the
  caller's process. A plugin whose library crashes can start a process itself, or the
  caller can read the archive in one.

## Consequences

- A crash nobody has found in libbzip3 now ends the caller's process, as in zlib, lzma
  or zstd. A caller who cannot accept that reads the archive in a process of their own.
- `.bz3` files read where no child process can start, and many small ones read faster.
- `process_isolation` decides only whether rapidgzip may be used.
- **Reopen if** a library that archivey needs crashes on damaged input, with no fixed
  release to require. The child's code is in git history, up to version 0.8.1.
