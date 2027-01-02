# archivey

[![CI](https://github.com/archivey-dev/archivey/actions/workflows/ci.yml/badge.svg?branch=main&event=schedule)](https://github.com/archivey-dev/archivey/actions/workflows/ci.yml?query=branch%3Amain+event%3Aschedule)

archivey is a Python library that lists, reads and safely extracts archives through one
interface, whatever the format: ZIP, TAR, 7z, RAR, ISO and [many
more](https://archivey-dev.github.io/archivey/formats/). It can also create ZIP, 7z and
TAR archives, which is new and experimental.

```python
import hashlib

import archivey

# Read every member in one pass, a piece at a time, whatever the format.
with archivey.open_archive("photos.tar.gz") as reader:
    for member, stream in reader.stream_members():
        if member.is_file:
            print(member.name, hashlib.file_digest(stream, "sha256").hexdigest())

# Extract safely: path traversal, link escapes and bombs are blocked by default.
with archivey.open_archive("untrusted.zip") as reader:
    reader.extract_all("out/")
```

## Install

```bash
pip install archivey                 # ZIP, TAR, common 7z and more; no other packages
pip install "archivey[recommended]"  # every format and codec that installs everywhere
```

Compressed RAR data also needs RARLAB's `unrar` or `rar`, or `unar`. archivey is tested
on Python 3.11 to 3.15 on Linux, macOS and Windows.

## From the command line

With [uv](https://docs.astral.sh/uv/), you can check an archive without installing
anything for good:

```bash
uvx archivey-cli photos.zip                  # list the members
uvx archivey-cli test photos.zip             # read everything and verify the checksums
uvx archivey-cli extract photos.zip -d out   # extract safely into out/
```

`pipx install archivey-cli` installs the same command as `archivey`. [Command
line](https://archivey-dev.github.io/archivey/cli/) lists everything it can do.

## What it does

- **Reads many formats the same way.** Besides the ones above: disk images (DMG,
  SquashFS), packages (RPM, `.deb`, macOS `.pkg`), CAB, CPIO, LHA, ARJ, Zoo and single
  compressed files such as `.gz`, `.xz` and `.zst`. The format is detected from the
  contents, so a misnamed file still opens.
- **Extracts safely by default.** Path traversal, links that lead outside the folder,
  special files and archive bombs are refused by default. Limits on size and memory make
  a hostile archive fail with an error. They don't limit time, but your program can
  [stop a slow
  operation](https://archivey-dev.github.io/archivey/security/#where-the-guarantees-stop).
- **Reports damage.** Reading a member that is cut short or fails its checksum raises an
  error. Salvage mode searches past the damage for more members.
- **Streams.** `stream_members()` goes through an archive in one pass, so a solid 7z or
  RAR is decompressed once and large members don't have to fit in memory. Many formats
  can also be read from a pipe.
- **Reads encrypted archives:** ZIP (ZipCrypto and WinZip AES), 7z and RAR.
- **Reads remote archives** on S3, HTTP or another
  [fsspec](https://filesystem-spec.readthedocs.io/) store without a full download.
  Listing a ZIP or 7z, or reading a member of a ZIP, fetches little more than the bytes
  it needs.
- **Creates archives.** It packs files into ZIP, 7z and TAR archives and [converts other
  archives into them](https://archivey-dev.github.io/archivey/writing/). This is
  experimental, and it can't change an existing archive.
- **Works from scripts in any language.** The command line can print JSON.
- **Can be extended.** A package can [add a
  format](https://archivey-dev.github.io/archivey/adding-a-format/), which then works
  with the same calls. This interface is experimental.

The API is not frozen until 1.0, but no large changes are expected. Until then, a
removed or renamed name warns for one minor release before it goes ([versioning and
stability](https://archivey-dev.github.io/archivey/versioning/)).

## Documentation

**<https://archivey-dev.github.io/archivey/>**

The [cheat sheet](https://archivey-dev.github.io/archivey/cheat-sheet/) has the main calls, their errors
and the zipfile and tarfile equivalents on one page.
Coding agents can read the docs as Markdown, starting from
[llms.txt](https://archivey-dev.github.io/archivey/llms.txt), or all in one file from
[llms-full.txt](https://archivey-dev.github.io/archivey/llms-full.txt).

[Install](https://archivey-dev.github.io/archivey/install/) ·
[Opening an archive](https://archivey-dev.github.io/archivey/opening/) ·
[Choosing how to read](https://archivey-dev.github.io/archivey/reading/) ·
[Remote archives](https://archivey-dev.github.io/archivey/remote/) ·
[Extracting](https://archivey-dev.github.io/archivey/extracting/) ·
[Security](https://archivey-dev.github.io/archivey/security/) ·
[Formats and extras](https://archivey-dev.github.io/archivey/formats/) ·
[Migrating from other libraries](https://archivey-dev.github.io/archivey/migrating/) ·
[API reference](https://archivey-dev.github.io/archivey/api/)

## How it is built

Almost all of archivey's code, tests and documentation are written by AI coding agents,
mostly Claude Code. The maintainer designed the library, sets the rules the agents
follow and makes the decisions that matter to users, but doesn't read most changes
before they are merged. Every change is reviewed by a separate AI session, and the
riskiest ones get more passes, many of them with a model from another company. Code
changes are tested on Linux, macOS and Windows, and agents regularly search the whole
codebase for bugs. If you are wary of AI-written code, that is reasonable: [How it is
built](https://archivey-dev.github.io/archivey/how-it-is-built/) says how changes are
made and checked, and what the process does not promise.

## Contributing and security

- **[CONTRIBUTING.md](https://github.com/archivey-dev/archivey/blob/main/CONTRIBUTING.md)** — coding / testing standards
- **[Why archivey](https://archivey-dev.github.io/archivey/philosophy/)** — what it is
  for and what it doesn't do; the rules behind each format live in the [maintainer
  handbook](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/README.md)
- **[SECURITY.md](https://github.com/archivey-dev/archivey/blob/main/SECURITY.md)** — private vulnerability reporting
- **[Issues](https://github.com/archivey-dev/archivey/issues/new/choose)** — bug reports and feature requests, each with its own form
