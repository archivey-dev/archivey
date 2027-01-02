# Prefixed and embedded archives

**In one minute.** An archive can sit after something else: a self-extractor's program
stub, a shell script, a JPEG it was appended to. archivey finds such an archive by
scanning a bounded window at the front for format signatures, checks each hit before
trusting it, and then reads the archive from where it starts. This page is that scan in
depth. The guide's [formats and plugins](../guide/05-formats-and-plugins.md) and
[pipes and files](../guide/07-pipes-and-files.md) pages show where it fits.

An archive does not have to start at byte 0. Something can sit in front of it — an
executable stub, a shell launcher, an unrelated file it was appended to — and the archive
is still a perfectly good archive. This page covers the machinery shared by every format
that can be found that way, and the places where a format's own structure changes the
answer.

The detector as a whole, with its step order, budget and tie rule, is on
[`detection.md`](detection.md); this page is the SFX step in depth. Format pages keep
their own half: [`formats/zip.md`](../formats/zip.md) §3 has ZIP's two offset
conventions, which are ZIP's and nobody else's.

## 1. Shapes in the wild

| Shape | Example | What is in front |
| --- | --- | --- |
| Self-extracting archive | `rar a -sfx`, `7z -sfx7zCon.sfx`, Windows installer stubs | A real executable that unpacks the payload |
| AppImage (type 2) | A Linux desktop program in one file: a small runtime, then a SquashFS image | An ELF program of up to about 1 MB, which mounts the image. The image starts where the program ends |
| Script launcher | `zipapp` / `.pyz`, pex, shiv, Spring Boot executable JAR, CPack `.sh`, makeself `.run` | A `#!` line and usually a few lines of shell or Python |
| Concatenation / polyglot | `cat stub payload.zip`, a JPEG with a ZIP appended | Anything at all |
| Embedded | An archive inside a firmware or disk image | Anything at all, usually far in |
| Program resource | Squirrel's `Setup.exe` (GitHub Desktop, Slack, Discord): the app's ZIP is a resource in `.rsrc` | The program's image; other resources, `.reloc` and the certificate follow |
| Program section | Microsoft's update packages (the Visual C++ 2008 and 2010 redistributables): the cabinet is in `.rsrc` after the last resource, in none of them | The program's image; a checksum, zero padding and the certificate follow |

The first two are meant to be *run*; the last two are not. Nothing in the bytes says which,
so the machinery below reports what it found and does not classify intent.

## 2. Ways to find one

The cued forward scan and the uncued scan that runs last are shipped today.

| Tier | How it works | Bound | Status |
| --- | --- | --- | --- |
| **Tail probe** | Some formats locate themselves from the end, so no search is needed — only the willingness to look. | Set by the format (ZIP: 65 558 bytes before the payload end) | **Shipped for a PE's overlay only** (`pe-aware-sfx-location`): after a cued scan misses, when the PE's layout says its overlay runs past the window. Not for any other source |
| **Cued forward scan** | Leading bytes look like a prefix → search forward for each backend's declared needle. For a PE, ELF or Mach-O program whose layout parses (`sfx.executable_layout`), the candidate at its overlay start is judged first, and a `VALID` or `VALID_SHORT` hit there wins over every other needle; the RAR and 7z parsers' scans and the forward ZIP walk do the same, up to `SFX_MAX` whatever the budget: past the window, one seek reads the candidate's first 512 bytes (a longer header costs a read for each further peek), and a source that cannot seek gives up rather than answer from the image. | `min(size, SFX_MAX)`, `SFX_MAX` = 2 MiB | **Shipped** |
| **Uncued scan, last** | Every other detection step declined, the leading bytes raise no cue and carry no known non-archive signature, and the name has no known extension → the same scan, every needle held to its validator. | Same window; on a forward-only source, only the bytes detection already holds | **Shipped** (2026-10-29) |
| **Exhaustive scan** | Search the whole source, for a caller who knows they are holding a firmware image. | Caller's `max_scan_bytes` | Designed, not shipped |
| **Prefix analysis** | Do not search at all: read the stub, which for some families states where the payload begins and what made it. | None — one seek to the stated offset | **Shipped for makeself**, as its own format read from byte 0 ([`formats/makeself.md`](../formats/makeself.md)); not planned for other families |

**Prefix analysis is not a tier, which is why it is last.** A makeself `.run` is a shell
script that exports `SKIP` (the header's line count) and `COMPRESS`, so the payload offset is
`head -n $SKIP | wc -c` and the compressor is named outright — no window, no needle, and no
false `1f 8b 08` picked up from the script's own text. It also names compressors archivey
cannot read (`bzip3`, `lzo`) instead of reporting a needle miss. But it works only for stub
families somebody taught it, so it can never replace the scan; it can only short-circuit it.
The cost of another family is a corpus of its current and old installers and a
definition of "looks like it" that does not turn into a second shell parser.

The cued scan runs second in the detector's order — near magic → **SFX scan** → far
magic → trailer → self-checking header → content probes → **leading-bytes scan** →
extension — and the uncued one runs last but for the extension. Both report `PROBABLE`
with `detected_by="sfx_scan"` and a `payload_offset`.

`SFX_MAX` is shared by four call sites on purpose: the detector, the RAR walks' own scan
(`rar.headers`), `sevenzip.parser`'s, and the forward ZIP walk's (`zip.local_walk`, for
a ZIP read from a stream it cannot seek). The walk keeps its own scan loop because it
must put back every byte after the header it finds, which `scan_for_magic` does not
return; it uses the same window, `VALIDATOR_PEEK_MAX` allowance and validator. Separate
bounds drift, and a stub the RAR parser accepts but the detector does not is a file that
opens under `format=RAR` and fails under auto-detect.

**The cue is two-tiered.** `WEAK` is the bare prefix — `MZ`, `\x7fELF`, or `#!`. `STRONG`
means the header structurally parses: a DOS header whose `e_lfanew` actually points at
`PE\0\0`, an ELF identification block whose class, encoding and version are all valid, or a
Mach-O header whose `cputype`/`filetype` or fat arch table parse. A strong cue with no
needle hit suppresses the content probes; a weak one does not.

**The cue does two jobs, and only one of them is about cost.** Deciding whether to spend
the scan window is a cost question (§3). Suppressing the content probes, which only a
`STRONG` cue does, is a correctness one, a guarantee on
[`detection.md`](detection.md) ("A program with no archive inside is not taken for a
compressed stream") and settled by measurement in the
archived `sfx-format-detection` design. The failure that one prevents is not a wrong *error* but
a wrong *success*: a content probe claims a stream codec on a stub, and `open_archive`
returns a fabricated single-file member — `installer.uncompressed` — with no complaint. So
a structurally confirmed executable that contains no archive suppresses the probes
outright: it is not a compressed stream, and saying so costs nothing.

It has to be graded rather than a flat "skip probing executables", because two or four
bytes are not proof. Refusing a probe on a bare `MZ` would reject a genuine Brotli stream
whose first bytes happen to look executable, and tightening the probe instead costs real
files: measured, a 16× larger prefix moves the false-positive rate 8.27% →
8.13%, and demanding decoded output loses real streams roughly one for one.

Worth knowing what the measurements did **not** show. Real PE binaries do not trip the
Brotli probe at all — 0 of 100 across MSVC, Go's own linker, MinGW-w64 and every `MZ` file
on the survey machine, because the canonical `MZ\x90\x00` DOS-stub prologue fails Brotli's
nibble check (97 of 100 carry `90 00`). The one measured collision between a probe and an
executable is a different probe: a zero-filled Mach-O stub came back `LZMA_ALONE`, since
`cf fa ed fe` passes the LZMA-Alone properties gate. So strong-cue suppression is an
invariant held on principle, not a patch for a common collision — the probes' real
false-positive problem is arbitrary data, tracked as threat-model O10.

Mach-O has no weak tier: its header either parses, giving `STRONG`, or it raises **no cue
at all** and the file is never scanned. It is never `WEAK`, because `ca fe ba be` is also
the Java class-file magic and a weak cue there would put every `.class` file through the
scan.

## 3. Cost is what tiers this, not false positives

Deciding *whether to scan* is about not reading 2 MiB from every file a caller opens — it
is not about keeping wrong answers out, which is the validator's job (§4) and, for the
probes, the `STRONG` tier's (§2). That distinction is easy to lose and was reasoned about
backwards in review, so it is worth stating plainly: **widening the cue is a cost decision;
hit validation is the correctness decision**.

The numbers behind the current gate, measured on a `/usr` tree:

- Widening the cue from "executable" to "prefix-shaped" (adding Mach-O and `#!`) enrolled
  **742 more files against 2 868 already scanned**, about 26% more. The newly enrolled ones
  are mostly small scripts — median 2 959 bytes, one file in 734 large enough to reach the
  window at all — so the whole tree cost **10.3 MiB** more, not the 2 MiB per script the
  bound alone suggests.

**The uncued scan is gated by order, not by a cue.** It runs only on a source that every
other step declined and whose name names no format, so files that are archives, and files
whose name says what they are, pay nothing. An unrecognised extension-less file pays the
window: 7 ms for 2 MiB of random bytes, 285 ms for 2 MiB of sparse invalid ZIP local
headers, and about 2.4 s for 2 MiB of back-to-back `PK\x03\x04` decoys, the uncapped-ZIP
cost §7 accepted for cued sources, now reachable with no cue. `max_scan_bytes=0` turns
off both scans; there is no setting that keeps the cued scan and drops this one. On a
forward-only source it scans only the bytes detection already holds, so an unrecognised
stream whose writer keeps it open fails at once instead of waiting for 2 MiB.

**The tail probe is gated the other way round.** Nothing can cue it: the front of a
prefixed ZIP looks like whatever the stub is, and a ZIP whose front *does* say `PK\x03\x04`
was already found by near magic. So it would cost one tail read on every source — free when
it finds a ZIP, since the reader goes on to read the EOCD anyway, and wasted otherwise,
which is most files. What that wasted seek costs on a cold cache or over a network is
unmeasured, and that is the open question. Which entry point the caller used is not:
`open_archive` and `detect_format()` run the same detection and waste the same read.

**A PE cues it after all.** A Windows executable's own header says where its image ends
(the *overlay start*) and where its certificate table starts. So the probe runs only when
the cued scan missed and the overlay runs past the window: a large installer that already
paid for a 2 MiB scan, for one more 64 KiB read and two small record reads. A program or
DLL with nothing appended past its sections other than a certificate never pays; one with
other bytes there (an unstripped MinGW build's symbol table, padding, debug data) pays the
read and is declined. The six `PK\x05\x06`
false positives of §4 are ELF, so the gate excludes them, and the record checks
(`zip.parser.confirm_tail_record`) reject them anyway: one disk, equal entry counts
above zero, no ZIP64 placeholder, a central header where the record says the directory
starts, and a local header at or past the overlay start where that central header
points. A remote source pays one more round trip on a gated file. The hit reports the
base the end record implies as `payload_offset`, which is 0 for a ZIP whose offsets
count from the start of the file, so `FormatInfo.prefixed`, not the offset, says that
detection found a prefix. It is `False` for an answer taken from the name, which comes
with no search on a file that gives no cue, and after a search that was off or missed on
an executable. ELF, Mach-O and non-executables (a JPEG with a ZIP appended) still get no
tail probe.

The probe needs a known length and a cheap read of the end.
`FormatInfo.unavailable_tiers` names it `sfx_tail`, and only for a source that passes
the gate: *not enabled by policy* when `max_scan_bytes` is 0, and *capability
unavailable* on a pipe that runs past the window and on a member stream that would have
to be decoded again to reach its end.

## 4. Validate the hit, do not trust the magic

Four bytes in a stub are not an archive. Every format that declares a scan needle also
declares a validator, and both the detector and the native parser scans report a hit
only after it passes. Forced `format=RAR` / `format=SEVEN_Z` used to take the first
structural match and open at a decoy; they now call the same validators.

| Format | Needle | Validator |
| --- | --- | --- |
| ZIP | `PK\x03\x04` only | Cheap LFH sanity: version-needed in range, no reserved general-purpose bits, known method id, non-empty name, name+extra inside the source. Rejects `PK\x03\x04` plus the zero-fill an ELF or PE stub pads with. EOCD confirmation is the tail probe's job, not this tier's |
| 7z | `37 7A BC AF 27 1C` | `StartHeaderCRC` over the 20-byte StartHeader, plus `offset + 32 + NextHeaderOffset + NextHeaderSize` landing at EOF |
| RAR | RAR3 and RAR5 markers | The CRC-checked main header that follows the marker |

ZIP's other two magics are deliberately **not** needles;
[`formats/zip.md`](../formats/zip.md) §2.1 has the reasoning, which is ZIP's own. The survey
below is the evidence behind it.

A validator sees the candidate from its own first byte, not from the start of the
source, so its offsets are the format's own.

Validators return a `HitOutcome` rather than a boolean, so a later policy can treat a
damaged-but-identified payload as identified without changing any signature. `VALID_SHORT`
is a valid 7z hit whose declared end falls short of the known end of source: the scan keeps
it only as a fallback, so an archive that ends at end of file beats a decoy embedded in the
stub.

**Validation makes a hit trustworthy, not cheap.** It justifies reporting high confidence on
a hit; it does not justify removing the gate.

Evidence that this tier needs validating rather than locating: across **3 320 ELF and PE
files** under `/usr/bin`, `/usr/lib`, `/usr/local` and `/opt`, **zero** carried a real
appended ZIP, and all **six** `PK\x05\x06` tail matches were false positives — `zip`,
`zipnote`, `zipsplit`, `zipcloak`, `libzip.so` and `librevenge-stream.so`, each carrying the
signature as a string constant, every one parsing to nonsense (entry counts 19 280–55 381,
central-directory offsets past EOF).

## 5. Where the formats differ

The mechanism is shared; what a hit *means* is not.

**ZIP locates itself.** Its central directory is found from the end and its entry offsets are
corrected through the EOCD's own known position, so a prefixed ZIP needs no offset from the
detector to be readable. Two consequences follow. It is the only format the tail probe can
serve. And when the forward scan lands on a decoy needle, the reader usually still succeeds,
because it finds the real EOCD from the tail of the slice anyway. The two write conventions
that make its stored offsets differ, and what `payload_offset` means for a ZIP (a start
never after the first member, exact when the detection step saw that member, and 0 as a
real answer for a ZIP written in place), are on [`formats/zip.md`](../formats/zip.md) §3.

**7z and RAR need the offset.** Their native parsers accept a start offset and read in place
with no copy. The parser scan (`scan_for_magic`) takes the same hit validator the
detector uses, so an invalid decoy is skipped rather than opened; if nothing
validates, the first identified candidate is the origin so a damaged payload still
reaches the parser. A 7z hit whose declared end falls short of the source is graded
`VALID_SHORT`: the scan keeps the first one as a fallback and looks on for a `VALID` hit
that ends exactly at EOF, so a CRC-valid decoy in a stub loses to the real payload
behind it.

**Compressed streams are a different search.** A shell installer (CPack STGZ, a
hand-rolled `tail -n +N "$0" | tar xz`) wraps a compressed *stream*, not a container, so
there is no container magic to find: the needle is a codec header. Those needles are
searched under the `#!` cue only, because a script plus a bare compressed stream is a
real shape and an executable plus one is not. Each codec that sets
`StreamCodec.script_payload_check` (`streams/codecs/script_payload.py`: gzip, bzip2, xz,
zstd, LZ4 frame, lzip) adds its magic with a check of the header fields after it, so
script text passes by chance less often than once in 2**32. bzip2's block magic is
printable (`BZh91AY&SY` is text), so its check reads on to the byte after the block's
CRC, whose top five bits no real stream sets and every printable byte does. The registry
collects the checks (`script_payload_entries`). A stream hit is then probed for an inner
container from its offset (`detection._script_stream_payload`), charged to
`max_decode_input` like a stream at byte 0, and answers `TAR_GZ` or the bare `GZ`. The
TAR and single-file backends open at that offset (`base_reader.open_at_script_payload`):
a seekable source becomes the stream from there and drops its path
(`ArchiveSource.start_at`), a pipe reads past the script. makeself is not this path: its
header names the payloads, and it is its own format at byte 0
([`formats/makeself.md`](../formats/makeself.md)).

## 6. Sharp edges

**format** — inherent · **library** — upstream's · **archivey** — ours.

| What you see | Where | More |
| --- | --- | --- |
| A prefixed archive behind bytes that fire no cue (a JPEG polyglot, a plain concatenation) is detected only when it starts within the window, and only when the name has no known extension; `open_archive(..., format=ZIP)` reads one further in | **archivey** | The uncued scan (§2, §3); the tail probe is the tier that would find a ZIP at any distance |
| An unrecognised extension-less file of 2 MiB of `PK\x03\x04` decoys takes about 2.4 s to reject | **archivey** | The uncued scan with ZIP uncapped (§3, §7) |
| `detected_by="sfx_scan"` on a `zipapp`, a JPEG polyglot, or junk prepended to a tar | **archivey** | The name asserts intent the tier cannot know. `prefix_kind` is the field designed to report what the prefix actually is, and it is not shipped; `FormatInfo.prefixed` (`pe-aware-sfx-location`) ships its yes-or-no part. Resolved 2026-09-25: kept, not renamed; `detected_by` is documented as an open set and `sfx_scan` as covering every prefixed hit |
| Under a budget below 2 MiB, an executable read from a pipe whose overlay starts past the window is not detected, even when the window holds an archive | **archivey** | Reading on to the overlay start would pass the budget, and answering from the image would list what the default budget and a forced `format=` do not (§2). A seekable source reads the overlay start by seeking to it. Ruled 2026-11-08 (#1335): give up; this pipe-only difference between budgets is accepted |
| An uncompressed TAR behind a `#!` script is not found | **archivey** | `ustar` is five bytes of text; it waits for a TAR header check as a scan validator (§5) |
| `format=TAR_GZ` on a script installer fails at byte 0, where detection finds the stream | **archivey** | The TAR backend declares no SFX magic, so the forced-format locator does not run for it |
| A prefixed archive on a non-seekable source may be missed entirely | **format** | The tail probe needs a seek; the cued scan needs a cue in the first bytes, and the uncued one sees only the bytes detection already read |

A defect worth remembering because it shows what the cue gate is really protecting: before
Mach-O was added, a macOS SFX stub matched no cue, and `cf fa ed fe` is *structurally
guaranteed* to parse as a Brotli uncompressed meta-block header. A PE stub and an ELF stub
both opened their real 7z members while the Mach-O one returned `BROTLI` with a single
fabricated `.uncompressed` member. A missing cost gate did not produce a missing answer; it
produced a confidently wrong one.

## 7. Decisions

| Choice | Why | Rejected |
| --- | --- | --- |
| A ZIP tail probe gated on the PE's layout, with no budget field (`pe-aware-sfx-location` §1, the IRPF 2026 installer: a ZIP at 35 MB behind a 34 MB block) | The PE header says for free whether anything was appended, so only a large installer pays, and the gate does the cost work a budget field would | A probe on every strong cue (pays on every large signed program); an installer allowlist; a `max_tail_bytes` field (can come later, additively) |
| One shared `SFX_MAX` for the detector and the native parsers' scans | Separate bounds drift into a file that opens under `format=` and fails under auto-detect | A bound per call site |
| `scan_for_magic` takes an optional `HitValidator` (same `(peek_more, remaining)` shape as the detector), returns earliest VALID, else earliest VALID_SHORT, else earliest identified, and caps rejected candidates at 256 | Parser scans had no hook, so a decoy ahead of the real payload made forced `format=` fail. Peek is served from the scan window (forward-only; source need not be seekable) | Seeking back to the origin to validate |
| The detector's scan uses the same 256-rejection cap (`MAX_VALIDATED_CANDIDATES`) for the formats whose parsers scan (RAR, 7z, LHA, ARJ, CAB and SquashFS; `ReadBackend.SFX_PARSER_SCANS`), counted per format. Once a format is capped the scan stops searching for its needles, and a capped scan records `sfx_scan` as *budget exhausted* even when it answers. ZIP is never capped | Uncapped, a window of RAR decoys each declaring a 60 KB header cost 4-5 s per detection, and a file of decoys meant one thing to detection and another to forced `format=` (DR-23a). Each parser counts only its own format, so a pooled count let 256 ZIP decoys hide a RAR that `format=RAR` opens. The seekable ZIP reader finds the end of central directory from the tail and runs no scan, and the forward walk's scan is bounded by the window alone (its validator reads only the header and computes no CRC), so a ZIP cap refused a file `format=ZIP` lists. The cost: 2 MiB of back-to-back `PK\x03\x04` decoys still takes about 2 s per detection, one validation each, as before the cap existed. Skipping a capped format's hits one by one walked a one-format carpet hit by hit (0.19-0.25 s for 2 MiB of RAR decoys); not searching for its needles takes 0.015 s. A capped scan holding a short 7z hit answers with it, as the 7z parser does, but candidates past the cap were never judged | A budget field charging validator bytes; leaving the detector uncapped because its needle search is linear; one cap pooled across formats; capping ZIP too and accepting that detection refuses what `format=ZIP` opens |
| The window bounds where a magic may *start*; a validator may read `validator_allowance(budget)` past it, the smaller of `VALIDATOR_PEEK_MAX` (132 KiB) and `max_scan_bytes`, charged to the prefix | A view clamped at the window end made RAR accept a header it could not CRC, so the same bytes were `RAR` at the window end, rejected 1 MiB earlier, rejected on a pipe, and then `CorruptionError` at open. With every header in hand, no validator needs a "clamped, not evidence" branch. Scaling with `max_scan_bytes` keeps the budget field a bound (`detection.md` §4.1): a header that does not fit a small budget is rejected and the tier recorded as cut short | Treating a short peek as a clamp when `remaining` covers it; a constant allowance, which let an 8 KiB scan budget read 68 KB |
| Every backend gets the region from the payload's start to its end, where the end is a signed program's certificate table, and reads nothing outside it. A seek to the start is not enough, because 7z seeks to 0 by itself. With `format=ZIP`, `7Z` or `RAR` named, or a format taken from the name, `open_archive` reads the same end from the first 4096 bytes, of the joined parts for a volume set. A pipe has no end, since its size is not known, and there the certificate is reported as trailing data | What an archive holds must not depend on whether its format was named, and a second ZIP planted in the certificate table must not be listed instead of the first | A backend that looks for the end by itself; a copy of the payload in a temporary file |
| An archive that ends inside one PE resource's data has its trailing-data check skip the rest of the program from that resource's end, in ZIP, 7z, RAR and CAB: it goes on from the last section to the certificate table, and past that table (`openspec/changes/archive/2026-11-11-program-resource-archives`; `internal/pe_resources.py`). A cabinet that ends in the resource section past every resource has it skip from the cabinet's end | Squirrel's ZIP fills a resource exactly, and the icons, `.reloc` and certificate after it are the program's own: reporting them made `STRICT` refuse every Squirrel installer. Bytes after the program are nobody's, so they are reported as after any archive (DR-3); until December 2026 the check ended at the resource and hid them. The resource table comes from the program's headers, so detected and forced opens agree, and it is read only after a reader found non-zero bytes | A Squirrel special case; "any byte inside the program image is the program's" (an archive in `.text` is not a deliberate container); LHA, whose reader does not ask yet, though `first_nonzero(archive_end=)` lets it. CAB's reader says where the cabinet ends (`ReaderSource.first_nonzero(archive_end=)`). The section rule needs a cabinet past every resource, since inside a resource the resource says where the room ends; Microsoft's update packages leave a checksum there, and `STRICT` refused each of them without the rule. ZIP, 7z and RAR do not have it: no installer is known to put one of those there |
| Every offset an error or diagnostic names counts from the file's first byte, stub included. RAR's parser reads in place, so its offsets always did. The LHA and ARJ readers see the archive alone through a `ReaderSource` and add where it starts (`ReaderSource.file_offset`); the ZIP reader adds its region's start (`ZipReaderBase._at`), except in `OffsetWrapContext`, whose two offsets are values the archive stores. The 7z messages name no position in the file: a 7z offset is a stored distance, and its message says from where. A compressed stream behind a `#!` script is decoded from a source that starts at the stream, and its codec adds where that is (`StreamConfig.source_origin`, from `ArchiveSource.payload_origin`) to every compressed offset it names: trailing data, a damaged stream, an xz, lzip or zstd index scan. Ruled 2026-11-12, for every format | A person who checks a message opens the file in a hex editor, where "offset 0" of a self-extractor's payload can be 17 KB in. One rule for every format, so a message never says which origin it counts from | Naming both ("offset N in the archive, file offset M"): longer messages, and two numbers to pick from; a public `ReaderSource.origin`, which invites a reader to use it for more than messages |
| Cue is a cost gate; validators are the correctness gate | Keeps two different questions from being answered by one mechanism, which is how the gate got reasoned about as false-positive defence | Treating the cue as the filter and skipping validation |
| Two-tier cue, with `STRONG` suppressing content probes | `MZ` is two bytes; a real Brotli stream may start with it. Only a structurally confirmed executable is strong enough to overrule a probe | One boolean cue |
| Mach-O raises no weak cue | `ca fe ba be` is Java class-file magic; a weak cue would scan every `.class` | Treating the magic as a weak cue like `MZ` |
| Opening an embedded archive is the right default | A caller who opens a file has a reason to think it is an archive; a sweep can filter on the prefix instead | Refusing anything that is not an archive end to end |
| Report what was found, do not classify the stub | The same tier finds an installer, a program and a polyglot; intent is not in the bytes | Deciding whether a file "is" self-extracting |
| Stub-only `vol.exe` follows every 7-Zip first-volume name (`exe.001`, `7z.001`, `zip.001`) | Opening the stub is what a caller does; supporting only the Linux name would make the same producer flag work on one OS and fail on the other | Following `exe.001` only; leaving the stub as `FormatDetectionError` |
| Old-scheme SFX `name.exe` + `name.r00` is volume 1 of that `.rNN` set | Same discovery as `name.rar` + `.r00`; a 7-Zip numbered stub has no `.r00` and still follows `.001` | Treating every `.exe` as maybe-volume (would `iterdir` on random executables) |
| The scan also runs with no cue, last, over the same window, on a source every other step declined and whose name names no format; on a forward-only source it scans only the bytes already held | 7-Zip, unrar and unzip find an archive behind any leading bytes, and an upload scanner must see a nested archive. Running it last means archives and named files pay nothing. Holding a pipe to its buffered bytes keeps an unrecognised held-open stream from blocking. It widens the uncapped-ZIP cost in the row above to cue-less files: about 2.4 s for 2 MiB of decoys | Gating it on `THOROUGH` only; running it on named files too (the readers already find their own prefixed archives); waiting for 2 MiB on a pipe |

## 8. Verify

```bash
./scripts/test.sh tests/test_sfx.py tests/test_sfx_scan.py tests/test_detection.py \
    tests/test_detection_workspace.py
```

Corpus counts in §3 and §4 are measurements, not assertions — their provenance is the
investigation linked in §9, and the machine they were taken on is gone. Everything below is
behaviour a test holds.

| Claim |
| --- |
| One shared `SFX_MAX` across the detector and the native parsers' scans (§2, §7) |
| The forward ZIP walk's scan caps no rejected candidates and judges a header that crosses the window end on its whole length (§2, §7) |
| The scan is bounded, and a magic counts only when wholly inside the window |
| The cue is graded rather than boolean, and `STRONG` means the header structurally parses |
| Mach-O parses or raises no cue at all, so a `.class` file is never scanned |
| A fat Mach-O 64 header is read as `fat_arch_64` (cputype, cpusubtype, 64-bit offset and size, align, reserved) |
| The magic search is linear in the window and finds the same hits, in the same order, as a from-scratch search |
| A `STRONG` cue suppresses the content probes; a `WEAK` one does not, and a real Brotli stream still answers |
| The Mach-O defect in §6 is closed: a stub of each kind opens its real 7z members |
| A shebang non-archive costs at most the window, and detection leaves a non-seekable stream replayable |
| Each format's validator rejects its own decoy under every cue (§4) |
| Magic bytes quoted in script *text* are not a hit |
| The scan continues past a failed validation rather than giving up on the source |
| Forced `format=7z` / `format=RAR` skip an invalid decoy the same way |
| `scan_for_magic` validator: decoy then valid; fallback on reject-all; cap; no-validator unchanged |
| Forced-format scan falls back to a damaged or empty payload so the parser names the damage |
| 7z's declared end is checked against the source length, not the peek window, and costs one 32-byte peek |
| A candidate near the window end is judged on its whole header: a decoy is rejected there as it is inside the window and on a pipe, a real payload is found within budget, and every validator's largest peek fits `VALIDATOR_PEEK_MAX` |
| Detection and forced `format=` stop at the same per-format rejected-candidate cap for RAR, 7z, LHA, ARJ, CAB and SquashFS; ZIP decoys never cap the scan, so a real RAR or ZIP after 256 of them is found as the forced format opens it; a capped scan holding a short 7z hit answers with it and records the scan as cut short; a capped format's needles are no longer searched |
| A held short 7z hit is displaced only by a later 7z that ends at end of source; a real ZIP after it does not displace it, since the end-of-source preference never reorders formats |
| Under a small scan budget the validator reads at most `max_scan_bytes` past the window |
| ZIP self-corrects from the tail, so a decoy hit does not move the answer (§5) |
| 7z and RAR are opened *at* the offset, and a format with no stub story refuses one (§5) |
| The shapes in §1 detect end to end: `zipapp`, a shebang concatenation, a real SFX |
| An uncued prefix (JPEG polyglot) is detected inside the window, and not past it (§6) |
| Among CRC-valid 7z hits, one that ends exactly at EOF beats an earlier one that ends short |

**Building fixtures.** Most stubs here are synthetic — `MZ` plus filler, a seven-byte ELF
ident, a hand-built Mach-O header — because the cue only reads the leading bytes and a real
binary would add megabytes for nothing. Where the *payload* has to be real the tests build
one with `py7zr` or read a committed RAR fixture. Real end-to-end SFX artifacts are
generated rather than committed where the tool exists: `7z a -sfx7zCon.sfx` and
`rar a -sfx` both produce one in a few seconds, and both are on CI. PE and Mach-O stubs
cannot be produced on Linux, which is why those two are hand-built rather than generated —
the full stub matrix is task 4.3 of `prefixed-archive-detection`.

## 9. References

- What callers can rely on, and the budget: [`detection.md`](detection.md) Guarantees
  and §4.1
- Archived undone: `openspec/changes/archive/2026-11-05-prefixed-archive-detection/` (the four implementation blocks;
  Block 1 ships today; Block 2 and `prefix_kind` were struck on 2026-09-25) · shipped:
  `openspec/changes/archive/2026-11-11-pe-aware-sfx-location/` (a PE's layout: `prefixed`,
  `payload_end`, a PE-gated ZIP tail probe, and the overlay start first, for ELF and
  Mach-O too) · decided against:
  `openspec/changes/archive/2026-09-25-detection-evidence-ledger/`
- Archived: `openspec/changes/archive/2026-08-21-sfx-format-detection/` ·
  `2026-08-31-detection-prefix-workspace/` · `2026-08-30-detection-format-gaps/`
- Investigation: [`archive-format-detection-algorithm.md`](../investigations/archive-format-detection-algorithm.md)
  — evidence classes, the tail-tier cost argument, the corpus counts above
- Code: `internal/sfx.py` (bound, cue, scan, `HitOutcome`) · `internal/detection.py` (tier
  order) · `internal/backends/zip/detect.py`, `internal/backends/sevenzip/detect.py`,
  `internal/backends/rar/detect.py` · `internal/volumes.py` (sibling discovery)
