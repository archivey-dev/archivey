# ADR 0014 — investigation, trade-offs, and implementation notes

Split out of `dev-docs/decisions/0014-integrity-verdicts-from-reads-not-close.md`
(review/docs `DECISIONS.md` D5). That ADR was 615 lines — 59% of the whole ADR
corpus and roughly 25× the median — and carried an `## Open questions` section while
marked `Status: accepted`. The record itself is now ADR-shaped; everything that made
it long is here, unedited.

The user-facing half — the guarantee and its call × failure matrix — is published on
`docs/reading-members.md`, which is the only copy a caller needs.


## Context

When a member carries a stored checksum (CRC32 / digest) or, for encrypted members,
an authentication tag, archivey verifies it **as the member is read** — incrementally,
in the default (streaming) mode. Two facts make the *timing* of the verdict a real
design question rather than an implementation detail:

1. **A checksum/auth verdict is only known after the last content byte is consumed.**
   We hash bytes as they flow; pass/fail is decided at the end.
2. **A single `read()` call cannot both return bytes and raise.** So if the chunk that
   completes the member is the one that reveals the checksum is bad, we must choose
   between returning those bytes and raising.

A third fact governs how callers *reach* the end, and it forced an explicit contract
choice (see the **full-count `read`** decision below):

3. **In general, `read(n)` may return fewer than `n` bytes on non-terminal data** —
   the stream contract for `n ≥ 1` guarantees *at least one* byte; only `b""` means
   EOF. A short return, in the general contract, is *not* an end-of-stream signal.

This came to a head in review. An earlier iteration verified on `close()` when the
member had been fully consumed. Making `close()` teardown-only then reintroduced a
**silent-acceptance regression** for the most ordinary full-member read:

```python
with archive.open(member) as f:   # member.size == 500, stored CRC is wrong
    data = f.read(member.size)     # returns 500 bytes; nothing raises
process(data)                      # acts on corrupt data — no verdict, ever
```

A checksum library must never silently hand back content it knows (or could know) is
corrupt. So we must decide, precisely, **which call raises** — and, because fact (3)
means `read(member.size)` might not even reach the end, **what our own `read`
contract guarantees.**

### Options considered

- **A — raise on the read that reaches the end.** The read that completes the member
  and finds damage raises (returning no bytes for that call); `close()` never raises a
  content fault. Same *failure surface* as stdlib `zipfile` / `gzip` (fault on read,
  not close) — not byte-identical timing (their large-read / EOF shapes differ).
- **B — deliver every byte, then raise on the next read; `close()` as a backstop.**
  Uniform for corruption and truncation, but makes a *safety* guarantee depend on
  `close()` actually running — unreliable (GC-driven close is not guaranteed and
  swallows exceptions), and a content error from `close()` can mask or be masked by an
  exception already unwinding a `with` body.
- **C — verify only when the caller reads to `b""` / `read(-1)`; silent otherwise.**
  Simplest `close()` semantics, but silently skips verification on
  `read(member.size)` — the most natural whole-member read. Silent false confidence is
  the one outcome a checksum library must not produce.

### Two distinctions that resolve it

**Corruption vs. truncation (labels, not proofs).** These are not the same *reported*
failure, and the labels are often **best-effort guesses** about what went wrong:

- **`TruncatedError` / a short return** means the stream ended before the declared size
  (or before a clean decoder end) — the member appears *incomplete*. The bytes already
  returned are a **salvageable prefix on a best-effort basis**: a corruption that still
  produces a valid-looking shorter decode is easily mistaken for truncation, so we
  **cannot guarantee** that prefix is bit-correct relative to the author's intent.
- **`CorruptionError`** means we observed positive evidence of wrongness — a checksum /
  auth mismatch, an over-run past the declared size, or a mid-stream structural decode
  failure. Withholding the final chunk of a member whose checksum just failed is still
  right: those bytes are known-bad. When only a checksum mismatch is known, prior
  chunks are also untrustworthy as a whole (the digest covers them).

> **Sharpened 2026-08-04 (maintainer).** "Prior chunks are untrustworthy *as a whole*"
> is a statement about the member not being verifiable end to end — it is **not** a
> claim that the bytes are wrong. On a compressed member that fails mid-stream, some of
> what was already delivered is probably correct; we cannot say which part or how much.
> The published wording on `docs/reading-members.md` was rewritten to say exactly that,
> because the bolded "none of it is trustworthy" in the original ADR read as the
> stronger claim even though the qualifier that followed narrowed it.
>
> Two related corrections, same source: the `CorruptionError` / `TruncatedError` split
> is a **best-effort label, not a diagnosis** — damage that decodes shorter is
> indistinguishable from truncation — and the promise is that we *try* to raise on
> every error we can detect, which is not the same as detecting every error.

So "deliver the apparent prefix before failing" is right for the *truncation label* and
pointless for a known checksum / auth failure. Option A is correct *for corruption*;
truncation-shaped failures naturally serve their apparent prefix and fail on a later
read. Callers that need cryptographic certainty use `VerificationMode.STRICT` (and
still treat exception labels as labels).

**Full-count vs. up-to-`n` `read`.** The regression example only reaches the end — and
is therefore verifiable — if our `read(n)` returns the full count. Under an "up-to-`n`"
`read`, `f.read(500)` could hand back 400 on *healthy* data; a single-call caller stops
at 400, never reaches the declared size, and gets no verdict — the regression, intact.
The guarantee "read the declared size → verified" is real only if `read(n)` coalesces
up to `n` (like `io.BufferedReader`), returning short **only** at a terminal boundary.
We therefore commit to full-count `read`, which is also what `DecompressorStream`
already implements.

### Why leaving early stops unverified is sound

Under full-count `read`, a caller who wants the whole member reaches its end (they read
`member.size`, or read until `b""`) and gets the verdict there. A caller who stops
before the end deliberately opted out of checksum / auth verification.

Truncation is observed only when a read **asks for more than the decoder can still
produce**. If only 110 bytes are available of a `size=500` member, `read(109)` and
`read(110)` both succeed with a full-count return and no error — the caller never
tried to go past what exists (a prior pass that discovered the available length and
then rereads exactly that far is intentional and correct). `read(111)` is the first
call that crosses the cut: it returns a short 110, and a following read raises
`TruncatedError`. The same cut relative to the *declared* size is what
`read(member.size)` reports via `len < size`. Stopping short of both the declared size
and the available decoder output (e.g. `read(50)` then `close()`) is an early stop: no
checksum verdict, no truncation verdict, `close()` stays silent on content.

## Decision

### Full-count `read` — a committed contract, not an accident

archivey's public stream `read(n)` (for `n ≥ 1`) is **full-count**: it returns
**exactly `n` bytes** unless it reaches a terminal boundary — clean end-of-stream,
truncation, or a raised content error. It does **not** return short on healthy,
non-terminal data (unlike a raw `io.RawIOBase.read`; like `io.BufferedReader`). Two
consequences the rest of this ADR depends on:

- a **short return is a terminal signal** — clean EOF, or a truncation-shaped prefix;
  never "healthy data, ask again";
- **`read(member.size)` reaches the declared size in one call**, which is what makes it
  a verifying event and closes the motivating regression.

This is a **library-wide contract delta**, not something already true everywhere. Today
`DecompressorStream.read` coalesces, but `MemberVerifier.read` issues a single
`inner.read(want)`, and an unverified `ArchiveStream` passes `read(n)` straight to its
inner (e.g. ZIP's `ZipExtFile`). Adopting this ADR makes full-count part of the
`compressed-streams` stream contract: **every public `read(n)` path must coalesce to
`n`-or-terminal** (or document an explicit exception). `read(0)` is a no-op, never EOF.
The contract binds the public `ArchiveStream` / codec-stream surface; arbitrary *inner*
`BinaryIO` objects need not be full-count — the wrapper coalesces over them.

**Stop-on-short (not RawIO `read_exact`).** The coalesce helper is
`streamtools.read_full_count`: loop while each piece returns the full ask, and
**stop on the first short non-empty return** (or empty). That is deliberate —
`DecompressorStream` deferred truncation returns a short recoverable prefix on the
completing call and raises on the *next* empty `read`; continuing after a short
(as `read_exact` does) would pull that deferred `TruncatedError` into the same
call and collapse the deliver-then-raise shape. Archivey's real inners are
fill-or-EOF (`DecompressorStream`, typical `ZipExtFile`, `BytesIO`), so
stop-on-short is full-count for healthy data. It is **not** a promise to keep
pulling over a RawIO that shorts mid-stream; such an inner needs a buffer in
front if a caller needs true `BufferedReader` mid-stream coalesce. The public
contract still holds: a healthy archivey stream does not return short except at
a terminal boundary.

> **Correction (2026-09).** `read_full_count` never looped: it asked for the whole
> remainder every pass, so a full piece ended the loop by satisfying `n` and a short
> one broke out — the helper was `stream.read(n)` with an unreachable guard, from the
> commit that introduced it (#183, the change this document investigates) to its
> removal. Nothing in between touched the loop: #317 simplified the return expression
> and #329 rewrote the docstring. The *policy* above is right and is what the code
> does; "coalesce" was only ever the inner's fill-or-EOF guarantee, never a gather in
> the helper. It was removed and its call sites now read `inner.read(n)` directly,
> with the stop-on-short reasoning stated where the decision is made
> (`SlicingStream.read`, `ArchiveStream.read`, `MemberVerifier.read`). `read_exact`
> stays for the one case that must gather — a declared-length `read(-1)` drain. Later
> mentions of `read_full_count` in this document refer to that removed helper.
>
> It also never changed behaviour at any call site: every adoption replaced a plain
> single read (`inner.read(n)` in `ArchiveStream.read`, `inner.read(want)` in
> `MemberVerifier.read`, both #183; `self._stream.read(n)` on `SlicingStream`'s sized
> path, #219), and none ever replaced a `read_exact`. So the full-count contract this
> document argues for was already satisfied at those three surfaces when it was
> written — by the inners being fill-or-EOF, which the paragraph above says outright.
> The removal restores the pre-#183 lines. The one surface where an inner genuinely
> shorts mid-stream never got the helper at all, and is still open as
> `full-count-non-seekable-sources`, where the fix is `read_exact` — a real gather,
> in the one place that needs one.

### Where the verdict fires

Content-integrity verdicts (stored checksum / digest, encrypted-member authentication
tag, truncation, and declared-size over-run) are delivered from a **`read()` call,
never from `close()`**. The **target contract** is uniform across formats:
`close()` is teardown-only and does **not** raise a content fault
(`CorruptionError` / `TruncatedError` / `EncryptionError` from verification or
backend finalization).

**Today that target is best-effort; the intention is complete parity.** The verifier
path already meets it. WinZip AES HMAC-on-close is closed: `close()` is
teardown only; HMAC still fires from the completing read. Compressed members already
skipped the drain (S1-F1); removing it made STORED match them rather than wiring
compressed members to authenticate on close.

One known gap remains and is **debt to close**, not a blessed carve-out:

- **`unrar` / subprocess backends** may only surface wrong-password or CRC exit codes
  when the process is reaped. **Eager-finalize on the completing/empty read** (reap
  and map the exit there) is the parity path — #183 does this for
  `_UnrarOwnedStream` so RAR4 encrypted empty exit 2/3 becomes `EncryptionError` on
  `read()`, not only on `close()`. Early-stop `close()` still maps if no completing
  read ran; the longer-term follow-up is to **suppress** teardown-only content-class
  faults on early-stop close (emit the suppressed-fault diagnostic instead). Until
  that lands, a content error from early-stop `close()` on those paths remains a
  known inconsistency, not the contract.

`close()` MAY still propagate a true resource teardown signal (`OSError` closing a
file descriptor, and similar non-content failures).

A member is verified at the moment a read **reaches its end** — whichever comes first:

- the read that consumes the member's **declared** size, or
- the read that reaches the **decoder's end-of-stream** (its in-band end marker, or the
  underlying source returning `b""`).

At that moment:

- **Corruption** (checksum / auth mismatch, or a mid-stream structural error): the
  reaching read raises `CorruptionError` and returns no bytes. The final chunk of a
  member known to be corrupt is **withheld** for **size-declared** members. For
  **size-unknown** members (e.g. standalone gzip, where the CRC lives in a trailer
  *after* the last plaintext byte), the verdict surfaces on the read that **observes
  end-of-stream** — possibly after the final data chunk was already released. We do
  **not** require a one-chunk delayed-release lookahead for uniform withhold timing;
  `read(-1)` / read-to-`b""` still honors the top-level guarantee, and
  "detection, not prevention" already permits pre-verdict bytes.
- **Over-run** (decode output exceeds the declared size — a corrupt length field): the
  read that would cross the declared size raises `CorruptionError`, **independent of
  the checksum** (the over-run itself is the corruption, even if the hash-so-far would
  pass). This is the same stop-at-declared-size → `CorruptionError` bound that
  `gzip-zlib-truncation-recovery` already specifies as the decompression-bomb cap.
- **Truncation / short** (decoder end-of-stream before the declared size, or an
  incomplete decode): every byte the decoder could produce was delivered on the
  preceding full-count reads; the first read that **asks past** the available output
  returns the remaining prefix (a **short return**, not an exception), and the *next*
  read raises `TruncatedError`. A read that requests *exactly* the remaining available
  bytes succeeds with a full-count return and no error.

Reaching the declared size is **always** a verifying event — checksum *and* over-run —
regardless of how the caller got there (`read(n)` with `n == remaining`, or a chunked
loop). The verdict is a property of *reaching the end*, not of the call shape.

A read that **stops before the end** — at any offset short of both the declared size
and a past-available attempt — produces **no verdict**, and `close()` stays silent on
content (modulo the best-effort gaps above).

### Seek: keep length checks; lose only the checksum

A seek off the sequential frontier breaks *incremental hashing* (non-linear
consumption), so the **checksum** verdict is best-effort and forfeited for the rest of
that handle's life — a seek-forward-then-back-to-end must not re-enable a hash
comparison over a non-contiguous byte range (false-positive `CorruptionError`). The
**length / structural** verdict stays on after a seek, and it keys off the **furthest
position an actual read reached** (a read high-water mark), **not** a seek-updated
logical position alone.

The warning is about hashing out of order, not about seeking as such. The WinZip AES
stage (`zip.aes.WinZipAesDecryptStream`) keeps its HMAC across any seeks: it hashes
only reads that extend its in-order hashed prefix, and the read that returns the last
byte reads the rest of the ciphertext back from the source, in order, before comparing.
That is affordable there because the HMAC covers the ciphertext, which re-reads without
decoding. A plaintext CRC could keep the same in-order prefix (a read that starts
behind it hashes only the part past it), but it cannot close a gap without decoding
again, so it would reach a verdict only when the reads happened to cover the member in
order. That generalization is not built; see `dev-docs/IDEAS.md`, "Keep the checksum
across seeks".

This cuts **both** ways, and the second edge is the one that bites. Inners like
`BytesIO` (and many file objects) allow past-EOF seek:

- `seek(member.size)` (or past it) on a **truncated** body must not fabricate a clean
  end and silence `TruncatedError`; but
- the same seek on a **complete** body must return `b""` — the standard past-EOF read
  — and must **not** fabricate a `TruncatedError` merely because the high-water mark
  still lags the declared size (the caller *seeked* there, they did not read short).

Bytes-read alone cannot separate these after a blind seek: a complete member whose
tail the caller skipped and a genuinely short member both leave the high-water mark
below the declared size. So a seek that jumps the logical position **to/past the
declared size without reading the intervening bytes** is concluded by **reading that
skipped gap and then probing one byte past the declared size** (bounded by the declared
size — the checksum is already forfeited, so this only advances the length frontier),
rather than returning `b""` blind or raising from the lagging high-water mark. This
reproduces the *same* verdict a sequential reaching read runs — length **and**
over-run:

- a genuinely **short** member raises `TruncatedError` (reporting its true recoverable
  length);
- an **over-long** member (one that decodes past its declared size) raises
  `CorruptionError` — the trailing-byte over-run probe fires whether the size was
  reached by reading or by a seek-then-gap-fill;
- a **complete** member returns `b""`.

A member already read to its declared size is length- and over-run-verified and
short-circuits with **no** extra I/O — the common path pays nothing; only the rare
seek-past-end-without-a-prior-full-read re-reads. This is what makes the
`seek(member.size); read(1)` completeness idiom honest in all three directions.

Over-run therefore still requires having *delivered* the declared size before probing
for trailing data — but "delivered" includes the seek-conclusion gap read, not only a
sequential reaching read. A member that is not *truly* seekable — one satisfied by
rewinding / re-decoding from the start — preserves linear hashing, so the checksum is
not lost there either. Honest scope: **checksum detection is best-effort, forfeited
only on a genuine intra-stream seek of a truly-seekable member (itself an opt-in
capability); length / truncation / over-run detection is always on, measured by bytes
read — reading a seek-skipped gap (and probing past the declared size) when needed
rather than guessing from the high-water mark.**

### Short returns are never *known*-corrupt bytes

Because a checksum / auth mismatch *raises* rather than returning short, a short
return from a full-count `read` is only ever **clean-but-complete** (you asked for more
than the member holds) or **truncation-shaped** (an apparent incomplete prefix). It is
never "here are bytes we already know fail the digest." A single-call reader
distinguishes the two by length:

- size-declared member: `len(data) == member.size` → complete and checksum-verified;
  `len(data) < member.size` → truncation-shaped (the shortfall is the tell), and
  reading again raises `TruncatedError`;
- size-unknown member: a bare `read(n)` cannot self-certify — read `-1` or to `b""`.

The truncation-shaped prefix is **best-effort salvage**, not a proof of correctness
(see Context: corruption can look like truncation).

### `read_exact(n)` — rejected

A dedicated `read_exact` would kill the sized-read truncation footgun in one call, but
it adds a **non-standard method** to the stream surface. A core goal is that code
written against archivey streams also works against ordinary file objects (and vice
versa), so we do **not** add methods a plain `BinaryIO` lacks. The truncation-short
residual is handled with **standard means** instead: the guaranteed whole-member
idioms are `read()` / `read(-1)` / iterate-to-`b""` (all standard, all raise on
truncation-shaped failure); `read(member.size)` is a *bounded* read whose short return
the caller checks by length; and `extract()` / whole-member helpers use a completing
read.

### Diagnostics — raise vs advisory

This ADR does not invent a new diagnostic taxonomy; it draws the line against the
existing `diagnostics` model (`DIGEST_UNVERIFIABLE`, rewind / seek-index advisories as
data; digest mismatch and truncation as hard errors).

**Rule of thumb:** **raise** when the library knows the member is damaged (or
over-ran). **Diagnose** when the library could not or did not finish a check, or
*hid* a backend signal — especially when silence would look like success. Never demote
an integrity verdict to a diagnostic and hope `RAISE` disposition will stand in for
`CorruptionError` / `TruncatedError`.

| Situation | Raise? | Diagnostic? |
| --- | --- | --- |
| Checksum / auth mismatch, over-run, mid-stream decode failure | `CorruptionError` | No |
| Read past available / completing read short of declared size | `TruncatedError` (or short, then next read) | No |
| Expected digest present but algorithm / hasher unavailable | No (bytes still flow) | **Yes — already** `DIGEST_UNVERIFIABLE` |
| Early stop / partial read then `close()` | No (by design) | **No** (default) — deliberate opt-out; diagnosing every peek is noise |
| Seek forfeits checksum for the handle | No | **Yes — add** (name TBD, e.g. `CHECKSUM_FORFEITED_AFTER_SEEK`): once per handle when a true intra-stream seek drops incremental hashing; same honesty family as `STREAM_REWIND_REDECOMPRESSES` / `SEEK_INDEX_DEGRADED` |
| Early-stop `close()` suppresses a teardown-only content fault (`unrar` / AES-style parity path) | No (swallowed for close parity) | **Yes — add** (name TBD, e.g. `CONTENT_FAULT_SUPPRESSED_ON_CLOSE`): backend knew something; swallowing without a trace is the surprise |
| Completing read surfaces that fault via eager finalize | Exception on that `read()` | No extra diagnostic |
| Streaming released bytes before a later CRC / auth fail | Later `CorruptionError` | No (default) — detection-not-prevention is the mode |
| `read(member.size)` short; caller ignores length | No | No — idiom + length check; diagnostics are not a `len` substitute |
| “Could be corruption mislabeled as truncation” | Still `TruncatedError` | No for now — documented caveat; a confidence field waits until something consumes it |
| Every encrypted member under STREAMING | No | No — accepted default posture; STRICT is the opt-in |

The two new codes are **follow-ups** (emitter + `diagnostics` / OpenSpec delta when the
seek-forfeit and close-parity paths land) — not blockers for accepting this ADR or for
#183's implementation. Exact code names are TBD at implementation.

## Full-count `read`: rationale and trade-offs

Of everything in this ADR, the full-count `read` commitment has the **broadest blast
radius** — it changes a cross-cutting stream contract, not just the verifier — so it
gets its own accounting. The two candidate contracts:

- **up-to-`n`** (raw `io.RawIOBase` semantics): `read(n)` may return *any* number of
  bytes `1..n` on healthy data; only `b""` means end. A stream is free to "decode one
  compressed block and return whatever it yielded."
- **full-count** (`io.BufferedReader` / `BytesIO` / on-disk file semantics): `read(n)`
  returns *exactly* `n` bytes unless it reaches a terminal boundary (EOF, truncation,
  or a raised content error). We adopt this.

### Why full-count

- **It matches the file object users actually hold — the strongest reason.** The
  dominant binary file object in Python is `open(path, 'rb')`, an `io.BufferedReader`,
  and **`BufferedReader.read(n)` is full-count**: it issues multiple underlying reads to
  return exactly `n` unless EOF. So `data = f.read(known_size)` is a *correct, everyday*
  idiom, and an archivey stream is the thing people most often swap in for a file. The
  real question is therefore not "full-count vs. the stream contract" but **which
  standard we match** — `BufferedReader` (full-count) or raw `io.RawIOBase` (up-to-`n`).
  Matching `BufferedReader` makes archivey a **drop-in for file-reading code**; matching
  `RawIOBase` silently breaks it. Full-count is the *more* compatible choice, not less —
  and file-reading code is the single most likely thing to be pointed at our streams.
- **It keeps naive single-call reads safe on healthy data.** Under up-to-`n`, a stream
  free to "decode one block and return it" can hand back a *partial* buffer on a
  perfectly good member; a caller who reads once and trusts it **silently loses correct
  data on an undamaged archive** — the worst outcome, and a frequent one. Full-count
  eliminates it: a healthy `read(n)` always returns `n`. Its only silent-ish residual is
  genuine truncation-shaped ends, where the shortfall is length-checkable.
- **It makes the verification story true.** Under up-to-`n`,
  `data = f.read(member.size)` can return a prefix on healthy data; the single-call
  caller never reaches the declared size, and corruption is silently accepted — the
  exact regression this ADR closes. Only full-count guarantees `read(member.size)`
  reaches the end and therefore verifies.
- **Simpler contract, simpler docs.** "You get what you asked for; you get less only at
  the end (EOF or truncation)." One sentence replaces "a short read might mean
  anything," and a short return regains a single meaning: a terminal boundary.
- **Reviewers converged on it** as the right load-bearing fix once the sized-read
  guarantee was on the table.

### What it costs

- **A stream can no longer "read one block, decompress it, return those bytes."** Every
  public `read(n)` must **coalesce** to `n` or a terminal boundary. #183 does this via
  `read_full_count` (stop on short) on `MemberVerifier` / `ArchiveStream` — see the
  stop-on-short note under Decision. This is a **`compressed-streams` contract delta
  across backends**, not a local verifier tweak.
- **More work inside a single call for large `n`.** `read(n)` may decode several blocks
  before returning. The work is still **bounded by `n`** (the caller's output budget),
  so the `max_length` output cap and decompression-bomb bounds are unaffected — the same
  bound `BufferedReader` operates under.
- **Latency shift on pipe / non-seekable sources.** `read(n)` may wait for enough input
  to fill `n` rather than returning what is immediately available. Archives are almost
  always seekable files, so this is minor; a caller wanting incremental low-latency
  delivery can pass a small `n`.
- **A small buffer + fill loop in each wrapper.** Already carried by the decompressor
  engine; the cost is extending it to the verifier and passthrough paths.
- **Stop-on-short vs true RawIO coalesce.** Preserving deferred decompressor truncation
  means the wrapper does not keep pulling after a mid-stream short the way
  `BufferedReader` would over RawIO. That is acceptable because archivey inners are
  fill-or-EOF; document it rather than over-claim drop-in RawIO buffering.

**Verdict: worth it.** The cost is concentrated in wrapper plumbing that the
decompressor path already has, and the payoff is a simpler, `BufferedReader`-compatible
contract that makes the whole read-to-end verification guarantee — and the honest
`read(member.size)` idiom — actually true.

### `read(member.size)` — read the available prefix without raising

The worry with full-count is that `read(member.size)` on a **truncated** member returns
a short buffer with *no exception*, so a caller who neither checks the length nor reads
again never learns it was short. Rather than treat that as a trap to mitigate, we make
it a **deliberate, first-class archivey idiom** with a clear meaning:

> **`read(member.size)` = "give me the member's content; on a *truncation-shaped*
> member return the available prefix instead of raising."**

It still raises `CorruptionError` on *known-wrong* bytes (reaching the declared size
with a bad checksum), so it means **"return what is available; raise when we can prove
wrongness,"** never "return bytes we already know fail the digest." It is not a
convenience that hides damage: there is **no equivalent pattern for a plain file** — a
file has no member with a declared size — so `read(member.size)` appears only in
archivey-aware code, written by someone who already knows what a member size *is*, not
ported by habit from file-reading code. That is exactly why the sized-read asymmetry is
safe to expose: the people who write it are the people who understand it.

This is a **narrow first step** toward damaged-input salvage (VISION / `IDEAS.md`), not
the full salvage mode (e.g. recovering a truncated ZIP that lost its central
directory). No claims beyond sized-read / streaming prefix delivery for
truncation-shaped member bodies.

A caller who needs to know whether the member was whole has two standard ways — **no
extra method required**:

- **Length check** (cheap, weaker): `len(data) == member.size` → complete;
  `len(data) < member.size` → truncation-shaped.
- **A following `read()`** (authoritative for the *label*): on a healthy member it
  returns `b""` (you are at verified EOF — the checksum was already checked when the
  sized read reached the declared size); on a truncation-shaped member it raises
  `TruncatedError`.

So the whole-member idioms line up by **intent**, all using only standard `BinaryIO`
methods:

- `read()` / `read(-1)` / iterate-to-`b""` — *read the whole member and verify*; raise
  on **any** damage label (corruption or truncation);
- `read(member.size)` — *return the available prefix*; raise only on known corruption,
  return short on truncation-shaped ends, disambiguated by a length check or a
  following `read()`.

Either way, **known corruption is never silent.** Against up-to-`n` this is a strict
improvement: up-to-`n` would return a short buffer even on *healthy* data (silently
losing good bytes) and could accept corruption silently on a single call; full-count
does neither.

## Open questions

1. **Encrypted members — default posture, constrained by what STRICT can afford.**
   Streaming releases unauthenticated plaintext before the tag is checked — sharper than
   a bad CRC, and in tension with VISION's "no silent success." But "verify before
   releasing any plaintext" is **not free, and its cost depends on the member**, which
   is why a blanket `STRICT` default is not simply "buffer everything":
   - **Compressed + encrypted:** a wrong password almost always yields plaintext the
     decompressor rejects almost immediately (an early `CorruptionError`), so streaming
     already fails fast **without buffering**. (Confirm against the existing
     wrong-password tests.)
   - **Stored (uncompressed) + encrypted:** wrong-password plaintext is just bytes — no
     decompressor to reject it — so the authentication tag at the end is the **only**
     detector. This is the real streaming exposure.
   - **Very small members:** the stream may end before a decompression error can
     surface, so the tag is again the only tell.

   So a memory-safe "authenticate before release" cannot buffer arbitrarily. The viable
   shapes per member are: **buffer in memory only up to a bounded size**; **decrypt
   twice** (verify pass → rewind → re-decrypt) for a **seekable** stored member (cheap
   for a local file, costly over a network); and **refuse to stream / require an explicit
   opt-in** for a **non-seekable** stored member above the buffer bound. Decision: keep
   STREAMING the default (accepting the stored / tiny residual, which this ADR still
   surfaces on the completing read / `read(-1)`), or default authenticated members to
   STRICT with the per-shape strategy above? **Leaning: STREAMING default** — compressed
   wrong-password fails fast and a blanket STRICT is not implementable memory-safely — but
   document the stored/tiny exposure sharply and make STRICT the easy opt-in.

## Consequences

- **Settles the contract that #183 implements.** This ADR exists *because* #183's
  review surfaced the read-vs-close / sized-read hole. #183's earlier Decision 8 — a
  bounded `read(n)` on a digest mismatch delivers every byte and raises on the
  terminal empty read ("do not withhold the last data chunk") — is **revised** here
  for size-declared corruption: the reaching read raises and **withholds** that
  chunk. #183 is the implementation vehicle (no longer on hold): its delta, tests,
  and OpenSpec prose match this ADR. **Truncation-shaped delivery is unchanged** —
  recoverable-prefix delivery stands (with the best-effort correctness caveat
  above). Size-unknown timing is decided: verdict on the EOS-observing read, no
  mandatory lookahead withhold.
- **`read(member.size)` on a corrupt size-declared member raises from that read** and
  returns nothing — closing the silent-acceptance regression, without depending on
  `close()`.
- **High-level helpers read to the true end.** `extract()` and any whole-member helper
  MUST consume each member with a *completing* read (`read(-1)`, or a sized read plus a
  drain to `b""`), so the default extraction path raises `TruncatedError` on a short
  member rather than silently writing a truncated file. The non-raising short return is
  the deliberate `read(member.size)` **prefix** idiom for callers who opt into it,
  never the default `extract` behavior.
- **STRICT is proposed, not shipped (sequencing).** The escape hatch for "never release
  unverified / unauthenticated bytes" is `VerificationMode.STRICT`
  (`verification-integrity-mode`, still proposed). This ADR's STREAMING default is
  accepted now; STRICT is sequenced after. Until it lands, STREAMING —
  detection-not-prevention — is the only posture, so **encrypted members stream
  unauthenticated plaintext by default** in the interim.
- **Full-count `read` becomes part of the `compressed-streams` contract** — a
  cross-backend delta, not a local tweak. Public paths use stop-on-short coalesce
  (`read_full_count`) so deferred `DecompressorStream` truncation stays deferred;
  see *Full-count `read`: rationale and trade-offs* and the stop-on-short note under
  Decision.
- **`close()` never raises a content fault — target contract, best-effort today.**
  Cleanup is safe when the target holds; a content error can neither mask nor be masked
  by an exception unwinding a `with` body; safety does not hinge on `close()` running.
  WinZip AES HMAC-on-close is closed. Unrar eager-finalize on
  completing/empty read is partially landed in #183; early-stop close
  suppression is still follow-up.
- **Detection, not prevention, in streaming mode.** Any bounded read returns some bytes
  before the final verdict; the guarantee is "you are told before you can conclude the
  member is complete-and-intact," not "you are told before you touch any bytes."
  Prevention is `VerificationMode.STRICT`.
- **Size-declared vs. size-unknown timing differs** (decided). Size-declared: verdict
  on the read that reaches the declared size (the decoder must also consume the
  trailing CRC/tag to validate before that read returns or raises). Size-unknown:
  verdict on the read that observes end-of-stream — not a mandatory lookahead withhold
  of the final data chunk.
- **Encrypted members are a sharper case** (open question 1). With a single tag over
  the whole member, streaming *must* release unverified plaintext; segment-authenticated
  (per-chunk AEAD) formats could verify each chunk before release, but archivey's
  current formats do not.
- **Exception labels are best-effort trust signals.** `CorruptionError` ⇒ positive
  evidence of wrongness; trust **nothing** already read from this member as intact.
  `TruncatedError` ⇒ the member appears **incomplete**; the bytes already returned are
  a **best-effort** salvageable prefix (not proven correct — corruption can look like
  truncation). Documented on the exceptions and in the streaming guide.
- **Narrow salvage, not full salvage.** Sized-read / streaming prefix delivery for
  truncation-shaped bodies is a first step toward VISION's damaged-input salvage story;
  it makes **no** claims about recovering archives that lost structural metadata (e.g.
  truncated ZIP without a central directory).
- **Diagnostics stay advisory; integrity verdicts stay exceptions.** Early stops and
  STREAMING pre-verdict byte release are silent by design. Follow-up codes (when those
  paths land): checksum forfeited after seek, and content fault suppressed on
  early-stop close — so capability loss and swallowed backend signals stay queryable.
  `DIGEST_UNVERIFIABLE` is unchanged. See *Diagnostics — raise vs advisory*.

## Implementation notes

- **Trailer consumption on exact-size reads.** For a size-declared member,
  `read(member.size)` must pull the underlying CRC/auth trailer and validate *before*
  the call returns or raises — the read that reaches the declared size finalizes the
  hash.
- **Seek-state tracking.** Once a seek off the sequential frontier disables the checksum
  verdict, it stays disabled for that handle (the WinZip AES HMAC excepted, above; the
  hashed-frontier generalization is in `dev-docs/IDEAS.md`). Length / over-run /
  truncation key off the **furthest position an actual read reached** (a read high-water
  mark), not seek-updated `tell` alone. When a seek jumps to/past the declared size
  without reading the gap, concluding reads that gap (bounded by the declared size)
  **and probes one byte past the declared size** to decide completeness — so past-EOF
  `seek(declared_size)` neither silences truncation (short → `TruncatedError`) or
  over-run (long → `CorruptionError`) nor fabricates either on a complete one
  (`seek(size); read(1)` returns `b""`). A member already read to its declared size
  short-circuits with no extra I/O.
- **Full-count coalescing.** Bounded `read(n)` on the verifier/wrapper uses
  `streamtools.read_full_count` (stop on short) so deferred decompressor truncation
  stays on the next empty `read`. Do not use `read_exact` here. Opaque accelerator
  EOF on the sized `read(-1)` drain may become `TruncatedError`; `OSError` /
  `MemoryError` must propagate.
- **Eager finalize on completing reads (parity path).** Where a backend only reports
  content faults at process/resource teardown (`unrar` exit codes, similar), the
  completing/empty-read path should reap/finalize immediately so the fault raises on
  that `read()` (#183 for `_UnrarOwnedStream`). Early-stop `close()` should eventually
  not promote those teardown-only content faults into the caller's close — emit the
  suppressed-fault diagnostic instead (when that code lands).
- **Seek-forfeit diagnostic.** When a true intra-stream seek disables the checksum
  verdict for the handle, emit the forfeited-checksum diagnostic once; length /
  over-run / truncation checks remain active without a diagnostic of their own.
