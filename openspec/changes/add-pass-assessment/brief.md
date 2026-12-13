# Assess an archive after one pass

**Status** — This proposal needs a decision on what the grades mean.
It has no prerequisite and blocks no other work. The design aims to preserve
existing calls. Implementation is medium to large because it spans readers.

**Why it matters** — Two backup tools independently accepted a TAR that
ended between files. Each then made a different list of warnings to watch.
One ended up rejecting a valid empty TAR.

**What changes** — A caller could finish hashing an archive and ask what
the reader established during that pass. The answer would distinguish a
complete listing from a successful checksum, and a stopped walk from a
damaged archive. The caller could retain useful files without claiming
that a missing file had been deleted.

**Existing decisions** — Archivey already distinguishes unsupported
features from damage. A full read can check things that a partial read
cannot. The proposal keeps the existing verification success flag and
uses evidence the reader already has. It requires no second read.

**Your call** — Should a complete ZIP directory with extra physical
records count as suspicious? Would callers understand a clean listing
when nobody checked the file contents? Should the same listing evidence
be available to callers who only request a member list?

**Next step** — Try both tools without their warning lists before
committing to the public names.
