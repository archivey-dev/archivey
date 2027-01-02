# Command line

The `archivey` command lists, checks and extracts archives, and prints members to the terminal. It
comes with the base package. Progress bars need `tqdm`, which `[recommended]` installs; without it
the command works the same, just without the bars.

To run the command without setting up a project, use `uvx archivey-cli` (for example,
`uvx archivey-cli extract photos.zip`), or `pipx install archivey-cli` to keep it. The
`archivey-cli` package brings `[recommended]` with it, so the command reads every format that
installs everywhere, and `fsspec` and `aiohttp` for [HTTP and HTTPS URLs](#reading-from-a-url).
[Install](install.md) has the details.

```bash
archivey photos.zip                 # list the members (same as archivey list)
archivey test photos.zip            # read every member and check its checksum
archivey extract photos.zip         # extract safely, into ./photos/
archivey info photos.zip            # the format, and what reading it costs
archivey cat photos.zip notes.txt   # write one member to stdout
archivey hash photos.zip            # print the SHA-256 of each file
```

`list`, `test`, `extract` and `info` also answer to `l`, `t`, `x` and `i`, and `info` to `detect`.
`archivey <command> --help` lists every option.

`test`, `extract`, `cat`, `hash` and `convert` decompress the large files inside a ZIP, and most 7z
archives, on all the CPU cores they may use, which can take a few hundred MiB of memory. An archive
read from a pipe or a URL doesn't get the extra threads. In a container with a CPU quota, such as
`docker run --cpus`, the command still starts one thread for each core. A program using the library
[turns this on itself](reading.md#decoding-on-several-threads).

## Listing and inspecting

`archivey list` prints one line per member: its type, permissions, size, modification time and
name. Three options add more, and [`--json`](#json-for-scripts) prints the same facts for a script:

- `--long` adds columns for the compressed size, the space saved, the compression method and the
  CRC-32 checksum.
- `--details` prints everything archivey knows about each member, as `key: value` lines.
- `--digests` adds the checksums the archive stores, such as `[crc32=363a3020]`, without reading
  the members' data.

`--long`, `--details` and `--json` can't be used together.

`archivey info` describes the archive instead of its members: its format and how archivey
recognised it, whether it's encrypted, solid or split into volumes, how many members it has, and
what reading it costs. For a `.tar.gz`, it says that listing means decompressing the whole archive,
and that reading one member may mean decoding the ones before it.

`archivey --version -v` prints the version, then the archive formats and the compression formats
this install can read fully, partly or not at all, and those it reads more slowly without an
optional package. Installed [plugin packages](adding-a-format.md#a-package-archivey-finds-by-itself)
are listed too, with the reason when one isn't used. It ends with the commands that would add the
rest, written for how you installed the CLI: `uvx`, `uv tool`, `pipx` or `pip`. Run as
`uvx archivey`, it also points you to `uvx archivey-cli`, which comes with the recommended optional
packages. [Install](install.md#checking-what-an-install-can-read) explains what each one needs.

## Checking an archive

`archivey test` reads every member to the end and compares it with the checksum the archive
stores, without writing anything. It prints how many members passed and failed, and `-v` adds a
line for each member.

It exits with `1` when a member fails, and also when a member couldn't be tested or its checksum
couldn't be checked, even if nothing failed. That happens, for example, when the members after a
damaged spot can't be reached, or when a gzip file's checksum sits past the point where archivey
stops looking for it. Signs that the archive is damaged or cut short count too, such as a TAR with
no end marker, which is what a cut between two members leaves. A few programs write TARs without
that marker, so an archive that is whole can fail for it. The warning printed for each one says why.
A member whose format stores no checksum at all, such as a Brotli or `.Z` file, passes once it reads
to the end without an error.

`--outer` checks only the compression layer, as `gzip -t` does. For a `.tar.gz`, archivey reads the
whole decompressed tar and checks gzip's own checksum, without looking at the members inside. gzip,
lzip, bzip2 and zlib always carry that checksum, xz does unless it was written with `--check=none`,
zstd and LZ4 only when the program that wrote the file added one, and Brotli and `.Z` never do. A
ZIP, 7z, RAR, ISO or plain tar has no compression layer, so `--outer` refuses it.

## Extracting

`archivey extract photos.zip` puts the members in a new folder named after the archive, `photos/`,
so an archive with many top-level entries doesn't spread them over the current directory. If the
archive holds a single top-level folder, that folder lands in the current directory instead. The
new folder is always new: if something named `photos` is already there, archivey uses `photos (1)`.
To choose the folder yourself, pass `-d out/`, or `-d .` for the current directory.

??? note "When does a single folder stay inside `photos/`?"
    Without `-d`, archivey never replaces or deletes anything in the current directory, except that
    `--overwrite replace` on a single compressed file you name, such as `notes.txt.gz`, replaces
    `notes.txt`. If a name it needs is already taken, the default `--overwrite rename` gives the new
    entry a free name, such as `notes (1).txt`; with `error`, `skip` or `replace`, the folder stays
    in `photos/` instead.

    For an archive that doesn't list its members up front, such as a TAR, archivey extracts into
    `photos/` first and moves the folder out at the end. It does the same for any archive whose
    single folder holds a link, or whose member names start with `/`, `\` or a drive letter. It
    leaves the folder in `photos/`, and prints why, if the move could change what a link points to
    (the folder is a symlink, holds one that leads outside it, or holds one and would merge into a
    folder of the same name that is already there), or if part of it couldn't be listed.

Extraction uses the `strict` policy by default: a member that would land outside the destination,
or a link that points outside it, is refused and reported, and the rest are still extracted.
`--policy standard` and `--policy trusted` relax it, as
[What each policy does](extracting.md#what-each-policy-does-with-unusual-members) describes.

By default the command extracts everything it can, as the library's `extract_all()` does. They
differ in what they do about a file that's already there, and in how they tell you about a problem:

| When | `archivey extract` | `extract_all()` |
| --- | --- | --- |
| A file with the member's name is already there | writes the member as `photo (1).jpg` | raises an error |
| A member fails | reports it, carries on, and exits with `1` at the end | writes the rest, then raises that member's error |
| A member is refused | reports it, carries on, and exits with `3` at the end | writes the rest, then raises `FilterRejectionError` |

`--overwrite error` makes the command treat a file already there as the library does. `--overwrite`
also takes `skip` (keep the file that's there) and `replace` (write over it).

`--stop-on-error` stops at the first member that fails or is refused, as `on_problem="stop"` does
in the library. It is the safest choice for an archive you don't trust. Files written before the
stop stay on disk.

`--dry-run` runs every check and reads every member, but writes nothing. It prints the same report
and exits with the same code as a real extraction into the destination as it is now: a member that
would clash with a file already there is reported as renamed under the default
`--overwrite rename`, and fails under `--overwrite error`, as it would for real. Two things it
doesn't foresee: renames made when the files move into a folder that already exists
([Extracting](#extracting)), and that folder not being writable, which makes the real run exit with
`1`. Before the summary it adds one line, `peak use of the reader limits:`. It gives the largest
decoder allocation archivey checked and what it was for, the bytes spooled to a temporary file at
their peak, and two totals: the key-derivation rounds and the listing's members and metadata bytes.
These are the numbers to compare with [`DecoderLimits`, `SpoolLimits` and
`ListingLimits`](security.md) before you open an untrusted archive with tighter limits. The
listing's metadata bytes are what the listing holds at the end. Some formats also weigh paths or
tables of their own against `max_metadata_bytes`, such as an ISO image's UDF paths or a CAB file's
block tables, and what archivey holds only while it reads the member list is gone by the time the
line is printed. So an archive can still be refused with `max_metadata_bytes` set above this number.
A part that is zero is left out, and when every part is zero there is no line. A run that stops
before its summary, such as a limit refusal or `--stop-on-error`, prints no line either. Decoder
memory counts only the allocations archivey checks itself: xz, LZMA Alone and zstd leave that check
to their library.

`--strip-components N` drops the first `N` folders of each path, as `tar` does. For a source release
that wraps everything in one folder:

```bash
archivey extract project-1.2.tar.gz --strip-components 1 -d project
```

What has no name left is skipped, such as a file at the top of the archive, and the command says how
many there were. A leading `./`, which `tar` counts as a folder, isn't counted. Patterns and
`--exclude` match the full path. If nothing at all is left, the command exits with `1`.

`--outer` removes only the compression layer: `archivey extract data.tgz --outer` writes
`data.tar` and keeps the original, as `gunzip -k` does.

## Checksums of the files

`archivey hash` reads every file in the archive and prints its SHA-256, in the lines `sha256sum`
prints. `sha256sum -c` can then check a folder the archive was extracted to, and `diff` can compare
two archives, or an archive with a folder:

```bash
archivey hash photos.7z > SUMS
(cd photos && sha256sum -c ../SUMS)
diff <(archivey hash old.7z | sort) <(archivey hash new.zip | sort)
diff <(archivey hash photos/ | sort) <(archivey hash photos.7z | sort)
curl -s URL | archivey hash -          # - reads the archive from stdin
```

`-a sha1` or `-a md5` prints what `sha1sum` or `md5sum` would. The others are `sha224`, `sha384`,
`sha512`, `blake2b` and `crc32`. Give `-a` more than once to get several from one read. The lines
then name the algorithm, as `SHA256 (beach.jpg) = 2a21fe…`, and `--tag` asks for that form with one.

- A file whose data is damaged gets no line. Its error goes to stderr, the other files are still
  read, and `hash` exits with `1`.
- Folders, symlinks and special files have no line; `-v` names them. A hard link has the checksum of
  the file it points to, and one to a symlink counts as a symlink. From a pipe, a hard link needs
  the patterns to select its file too, because the file can't be read a second time.
- When an archive holds several copies of a path, only the one that extracting leaves gets a line.
  In a TAR, or an archive read from a pipe, that's known only at the end, so the lines come all at
  once there.
- A backslash or a line break in a name is written as `\\` or `\n` with a `\` at the start of the
  line, as `sha256sum` does. A file called `-` is written as `./-`, because `sha256sum -c` takes
  `-` for its standard input. On a terminal other control characters are escaped too, but in a file
  or a pipe they're exact.

`extract` can rename or refuse a file for safety, and `sha256sum -c` then reports that file as
missing. To see the checksums the archive itself stores, without reading the data, use
`archivey list --digests`.

### The hash git gives the files

`archivey hash --git-tree` prints one hash for the whole archive: the tree hash git gives a commit
with the same files. If the two are equal, the release archive holds exactly what the tag holds:

```bash
archivey hash --git-tree --strip-components 1 project-1.0.tar.gz
git rev-parse 'v1.0^{tree}'
```

`--strip-components 1` leaves out the folder that release archives usually put everything in. Unlike
in `tar`, a file outside that folder is an error, because leaving it out would hide it. The patterns
and `--exclude` work as usual, so `archivey hash --git-tree . --exclude .git` hashes a working
folder.

The hash covers what git records: paths, contents, symlinks, and whether a file is executable.
Dates, owners and empty folders don't count. When the hashes differ for an archive you expected to
match, the usual reasons are:

- The repository has submodules. Archives made by GitHub or `git archive` have an empty folder in
  their place.
- `.gitattributes` leaves files out of archives (`export-ignore`) or fills in values
  (`export-subst`).
- The archive was made on Windows, or by a tool that doesn't store which files are executable.
- The project adds files to its releases, such as a generated `configure`.
- The archive is a ZIP from `git archive`, and a file name has a backslash in it. Such a ZIP looks
  like one made on Windows, where a backslash separates folders, so `back\slash` is read as
  `back/slash`. The command prints "Member name normalized" for each such name. A TAR has no such
  problem.

A damaged archive, or one with something git can't hold, such as a device or a path with `..`, gives
an error and no hash. Git's hash is SHA-1, for which two different files with the same hash can be
made on purpose, so don't rely on it for an archive someone may have built to deceive you. From
Python, call [`git_tree_hash()`](api.md#hashing-an-archive).

## Writing members to stdout

`archivey cat` writes the selected members to stdout, one after another in archive order, as
`unzip -p` and `tar -xO` do. Directories and links are skipped, and with `-v` each member's name
goes to stderr.

```bash
archivey cat config.zip settings.ini     # one member
archivey cat logs.tar.zst '**/*.log'     # every .log file, at any depth
curl -s URL | archivey cat - '*.txt'     # - reads the archive from stdin
curl -s URL | archivey cat - --outer | tar t
```

With `--outer`, `cat` writes what's inside the compression layer unchanged: the tar inside a
`.tar.gz`, the file inside a `.gz`.

Data reaches stdout as it's decoded, so if a member's checksum fails at the end, its data is
already written. `cat` then prints the error and exits with `1`, as `zcat` does, so check the exit
code before you trust the output.

## Creating and converting archives

These two commands are experimental, like the `archivey.writing` module they use.

```bash
archivey create backup.tar.gz docs/ notes.txt
archivey create site.zip . --exclude .git --exclude '*.log'
archivey create notes.txt.gz notes.txt
archivey convert old.7z new.zip
```

`create` (or `c`) packs files and folders, each under the path you typed. The format comes from the
name: `.zip`, `.7z`, `.tar`, `.tar.gz`, `.tar.bz2`, `.tar.xz` or `.tar.zst`, or `--format`. A
`.gz`, `.bz2`, `.xz` or `.zst` name without `.tar` compresses one file. `convert`
writes the members of an archive that archivey can read into a new one, and takes the same patterns
as `extract`.

- The new file appears only once it's complete. If one is already there, the command stops, unless
  you pass `--overwrite replace`. `create` then refuses to pack that same file, since its contents
  would be lost. If `*` brought it in, leave it out with `--exclude`.
- `convert` can write over the archive it reads, with `--overwrite replace`. Then it leaves nothing
  out by itself: a member that can't be read, or that the new format can't hold, stops it, and the
  archive stays as it was. `--exclude` that member, or give the new archive another name. An
  archive that seems cut short, or that holds data it does not list, such as two TARs joined, always
  needs another name, and so does `--salvage`.
- `--exclude` works as it does [below](#choosing-members). `create` warns about one that matches
  nothing.
- A file that can't be read is left out with a warning, and the exit code is `1`. With
  `--stop-on-error` no file is written instead. If the error comes in the middle of a large file,
  such as a damaged member over 1 MB, no file is written either way. In a ZIP, and
  wherever each file is compressed on its own, `--exclude` that file to convert the rest. That
  doesn't help with a `.tar.gz` or another archive compressed as a whole, or with one that is cut
  short: the damage stops the files after it too. `--salvage` writes what is left of those
  ([Making a new archive from a damaged one](#making-a-new-archive-from-a-damaged-one)).
- A file that grows after it was listed, as a log does, goes into an archive with the size it had
  when it was listed, with a warning, and the exit code is `1`, as with GNU `tar`. A single
  compressed file, such as `log.gz`, gets everything up to the end.
- `convert` stops once the members hold more than 2 GiB together. `--max-size 50G` raises that, and
  `--max-size none` removes it. Archivey's other limits still apply.
- `--level` is `fast`, `default`, `max` or a number, and `--compression` picks the method of a
  ZIP or a 7z.
- A TAR stores who owns each file, your login name included. `create --no-owners` leaves that out.
- `--reproducible` gives the same bytes for the same files on another machine. A different version
  of the compression library can still change them.
- `-` as the output writes to standard output, and needs `--format`. What was written there can't be
  taken back, so a command that fails partway leaves part of an archive. Throw that away.
- Neither command encrypts. When the archive you convert is encrypted, `convert` says so.

## Choosing members

`list`, `test`, `extract`, `hash`, `cat` and `convert` take patterns after the archive name, and
work on the members that match:

- `*` matches within one folder: `'*.md'` matches `README.md` at the top level, not
  `docs/guide.md`.
- `**` matches any number of folders: `'**/*.md'` matches every `.md` file.
- A folder brings its contents: `docs` and `docs/` both match `docs/` and everything in it, but not
  `docs.txt`.

`--exclude PATTERN` leaves out the members it matches, even ones a pattern selected, and can be
given more than once. Without a `/`, it matches in every folder, as in `tar` and `.gitignore`:
`--exclude .git` leaves out each folder of that name, and `--exclude '*.pyc'` every `.pyc` file.
With a `/`, it matches from the top, like the patterns above. So `/docs` leaves out only the top
`docs`.

On Windows, `\` works in place of `/`. Quote patterns, so the shell doesn't expand them first.

With `--exact`, patterns and `--exclude` are names instead: `*`, `?` and `[` mean themselves.
`archivey cat a.zip 'a[1].txt'` prints `a1.txt`, and `archivey cat a.zip --exact 'a[1].txt'` prints
`a[1].txt`. A folder's name ends in `/` and brings its contents: `docs/` is the folder, and `docs`
is only a file with that name. An excluded name is then the whole name too, so
`--exact --exclude .git/` leaves out only the top `.git`. A TAR made with `tar -cf x.tar .` lists
its root folder as `.`, and `./` brings what is in it. Use `--exact` in a script that passes on
names, and take them from the `name` that [`list --json`](#json-for-scripts) prints, because the
plain listing escapes some characters.

Two kinds of name can't be selected this way. One that isn't valid text has `�` in its `name`, which
selects a different file if one really has `�` there. And no command can be given a name that holds
a NUL character (`\u0000` in the JSON).

If a pattern matches nothing, archivey says so. When nothing at all is selected, because no pattern
matches or `--exclude` leaves nothing, `test`, `extract`, `hash` and `cat` exit with `1`; `list`
exits with `0`. From Python, `members=match_glob(pattern, with_contents=True)` from `archivey.paths`
selects as the patterns do.

## JSON for scripts

`archivey list --json` prints one JSON object per member, one per line, and `archivey info --json`
prints one object about the archive. [`jq`](https://jqlang.org/) reads both as they come:

```bash
set -o pipefail                                                      # keep archivey's exit code
archivey list a.zip --json | jq -r 'select(.size > 1e8) | .name'     # files over 100 MB
archivey list a.zip --json | jq -s 'map(.size) | add'                # total size
archivey list a.zip --json | jq -r '[.name, .size, .hashes.crc32] | @tsv'
archivey info a.zip --json | jq -r .format
```

A member looks like this, on one line:

```json
{
  "name": "2024/beach.jpg", "raw_name": "323032342f62656163682e6a7067", "name_encoding": null,
  "type": "file", "size": 48213, "compressed_size": 47990,
  "modified": "2024-07-02T10:15:00Z", "accessed": null, "created": null, "ctime": null,
  "mode": "0644", "uid": 1000, "gid": 1000, "uname": null, "gname": null,
  "link_target": null, "compression": ["deflate"],
  "is_encrypted": false, "is_current": true, "is_sparse": false,
  "comment": null, "create_system": "unix", "windows_attrs": null,
  "hashes": {"crc32": "62d277af"}, "extra": {"zip.compress_type": 8},
  "diagnostics": [], "found_by_salvage": null
}
```

The keys are the fields of [`ArchiveMember`](api.md), so its reference explains each one. Every key
is always there, and `null` means the archive doesn't say. What `hashes` and `extra` hold depends on
the format.

- **Bytes** are hex digits, and `mode` is octal text.
- **Times** end in `Z` when they are UTC. Some formats, such as ZIP and RAR, can store a local time
  without its time zone, and that has no `Z`. `jq`'s `fromdate` needs whole seconds and a `Z`, so
  use `.modified[:19] + "Z" | fromdate`, which reads a local time as if it were UTC.
- **`name`** is always valid text. A byte that isn't becomes `�`, and `raw_name` has the bytes as
  stored. Keys in `extra` that become the same this way get a number, such as `user.a� (2)`.
- **`diagnostics`** lists the warnings about the member, each with a `code` and a `message`.
- **`found_by_salvage`** says how [`--salvage`](#reading-a-damaged-archive) found the member.

`archivey extract --json` and `archivey test --json` print the same object for each member with
what happened to it, and then one last object with a single key, `summary`:

```bash
archivey extract a.zip --json | jq -r 'select(.status == "extracted") | .path'
archivey extract a.zip --json | jq -r 'select(.error) | "\(.name): \(.error.message)"'
archivey test a.zip --json | jq -e 'select(.summary) | .summary.ok'
```

- **`extract`** adds the fields of [`ExtractionResult`](api.md) to each member. `status` is one of
  `extracted`, `blocked`, `failed`, `not_overwritten`, `overwritten`, `superseded` and
  `link_target_unavailable`. `path` is where the file is now, or `null` if it wasn't written, and
  `error` says why a member was blocked or failed. With `--dry-run`, `path` is where it would go.
- **`test`** adds `status`, one of `ok`, `failed`, `not_tested` and `no_data`, which is a folder or
  a link with nothing to read, and `error`. In a DMG, the checksum that covers a whole partition is
  checked last. If it fails, each member of that partition gets a second object, with `failed`.
- **`summary`** has `ok`, which is `true` when the exit code is `0`, the counts, the warnings about
  the archive in `diagnostics`, and in `error` what stopped the command before the end, or `null`.
  For `extract`, `dest` is the folder the files went into. If the files couldn't be moved out of the
  new folder that `extract` made for them, `error` says why and `dest` is the folder that still
  holds what didn't move. An extraction that stopped early, as
  `--stop-on-error` does, prints only the summary, without the members written before the stop, and
  the counts it doesn't know are `null`. When `--strip-components` leaves nothing to extract, `ok`
  is `false`, the counts are `0` and `error` is `null`. For `test`, `failed` can also count a stop
  that belongs to no single member, which only `error` describes.

If the command couldn't start, for example because the file isn't an archive or no member matched a
pattern, there's no `summary`: the reason is on stderr.

`archivey hash --json` prints the same object for each file, with two more keys: `computed` holds
the checksums it calculated, while `hashes` has the ones the archive stores, and `error` is `null`
or says why the file couldn't be read. A damaged file has an object here, with `computed` set to
`null`:

```bash
archivey hash a.zip --json | jq -r 'select(.error) | .name'          # the damaged files
archivey hash a.zip --json | jq -s 'group_by(.computed.sha256)[]
  | select(.[0].computed and length > 1) | map(.name)'               # files with the same contents
```

Only JSON goes to stdout. Warnings and errors go to stderr as without `--json`, and the exit code is
the same: a listing that ends on damage prints the members it found and exits with `1`. In a pipe
the shell reports the last command's code, which is why the example starts with `set -o pipefail`.
When `info` recognises the format but can't open the archive, it exits with `1` too, and the keys it
couldn't fill are `null`.

A new release can add keys. It removes or renames one only as it would a name in the
[Python API](versioning.md). The text of a `message` can change at any time.

## Passwords

When an archive needs a password and stdin is a terminal, archivey asks for it without showing what
you type. With no terminal, as in a pipe or a cron job, it doesn't ask, and the encrypted members
fail as if no password had been given.

`--password` passes it on the command line instead. If you use it, other users of the machine can
see the password in the process list, and your shell may keep it in its history.

In a script, use `--password-file PATH`, which reads the password from a file:

```bash
archivey extract backup.7z --password-file ~/.backup-password
```

If you aren't sure which password an archive has, put each one on a line of its own, and archivey
tries them in order. Put the likeliest one first: an older RAR archive has no quick password check,
so each wrong guess there costs a decode. Empty lines are ignored, and a space at the start or end
of a line belongs to the password. The list should be short: archivey limits how much work an
archive's passwords may cost, and for a 7z archive that is about 60 wrong ones.

## Reading a damaged archive

`--salvage` reads past damage that ends the normal listing. archivey searches the rest of the file
for the next header the format accepts and goes on from there:

```bash
archivey list damaged.tar --salvage
archivey extract damaged.tar --salvage -d recovered
```

`list` marks each member found this way with `(found by salvage)`, and `list --details` adds a
`found:` line that says how it was found. The mark adds `name unknown` when only the data was found
and archivey made up the name. `extract` keeps the bytes of a member whose data fails
part-way, rather than removing the file. With `--overwrite replace`, that partial file replaces a
file already at its name, so extract into an empty folder. The damage still ends the command with
the exit code it gives without `--salvage`. TAR (compressed or not), ZIP, CPIO, ar, `.deb`, RAR,
7z, `.gz`, `.lz`, `.zst`, `.lz4`, `.bz2` and `.xz` can search; other formats read as usual. In an
undamaged ZIP, `--salvage` also lists files that are in the archive but missing from its index, such
as one a tool deleted from the index alone.

In a damaged `.gz`, `.lz`, `.zst`, `.lz4`, `.bz2` or `.xz` file, each stretch that decodes again
after damage becomes a file of its own: `data.txt.bz2` gives `data.txt`, then
`data.txt.segment-0002`, and so on. A TAR or CPIO inside goes on listing its members from there. How
much comes back depends on the tool that wrote the file:

| File | Goes on past damage | Nothing after the damage |
| --- | --- | --- |
| `.bz2` | Any with more than one block (up to 900 kB of data each) | |
| `.xz` | Several blocks: `xz` 5.6 or later, or `xz -T0`, for a large file | One block: older `xz`, or one thread |
| `.gz` | Several `.gz` files joined, `bgzip`, mgzip | `gzip`, `pigz` |
| `.lz` | Several members: `plzip`, for a large file | `lzip`, unless split into members |
| `.zst` | Several frames: `pzstd` | `zstd` |
| `.lz4` | `lz4`, at the next block | `lz4 -BD` |

In a `.tar.gz`, or any TAR or CPIO compressed as a whole, a file past the damage can come out with
wrong contents and no error, because the only checksum is at the end of the archive. `extract
--salvage` still writes these files, and prints a warning for each. When that checksum is all that
fails, or the damage looks like the end of the TAR, nothing says where the damage is, so one
warning covers every file. In rare cases, a file that gets no warning is wrong too, because the
damage showed only later. In an archive of several parts, such as one from `bgzip`, a whole part
can also be missing or out of place. The file before the gap then gets a warning, unless what is
left is still a valid TAR. A plain `.tar` has no checksum for its files, so damage inside one never
shows, with any tool.

### Making a new archive from a damaged one

```bash
archivey convert damaged.tar.gz repaired.zip --salvage
```

This writes every file that can be read whole into a new archive, and the damaged one stays as it
is. The command reads the archive twice: once to find out which files are whole, and once to write
them. It leaves these out, with a warning for each:

- a file whose data is damaged or cut. `extract --salvage` keeps the part that can be read
- a file that may have wrong contents, as above. `--keep-unchecked` writes these too. When only the
  checksum at the end fails, which is common after damage as small as one bit, that is every file,
  so you get a new archive only with `--keep-unchecked`
- a file whose header is damaged, because its name may be wrong. `--keep-unchecked` writes these too
- an older copy of a file, such as one that a ZIP still holds after the file was replaced. This one
  is left out even when the current copy is damaged. Older copies that the archive itself lists are
  written, as without `--salvage`, but never without the current one

The last line says how many files were written and left out. The exit code is `1` when the archive
was damaged, and `0` when nothing was wrong with it. When no file is left, no archive is written.
With `--stop-on-error`, any problem stops the command and no archive is written. The new archive
always needs another name than the damaged one. To write to a named pipe or a device, such as
`/dev/stdout`, pass `--format`.

A RAR archive can hold a recovery record, which archivey doesn't use. If you have RARLAB's tools,
run `rar r damaged.rar` or WinRAR's repair first, and use `--salvage` on what that can't fix.

A found member may not belong to the archive: a header inside a member's data, or one planted
there, passes the same checks. Use `--salvage` to recover files from an archive you trust, never
to decide what an archive holds or whether it's safe ([Security](security.md)). It needs a file
that can seek, so a pipe or `-` is refused.

## Reading from a pipe

Every command that reads an archive takes it from stdin when you give `-` for its name:

```bash
curl -s https://example.com/backup.tar.gz | archivey extract -
```

There's no name to take the folder's name from, so `extract -` calls it `stdin/`. Pass `-d` to
choose another. A single compressed file has no name either, so it's written as `data`. If there's
already a `data` in the current directory, the new file is written as `data (1)`, or stays in
`stdin/` with `--overwrite replace`, `skip` or `error`.

A pipe can only be read once, from start to end, so archivey reads it in a single pass. That works
for TAR (compressed or not), cpio, ar, deb, RPM and makeself archives, and single compressed files
such as `.gz`. ZIP, RAR, 7z, ISO and the other formats need to jump around in the file, so from a
pipe they fail with exit `1` and a message to copy the input to a file first. `extract --outer` and
`test --outer` also need a file; for a pipe, use `archivey cat - --outer`. A redirect from a file,
as in `archivey list - < backup.7z`, isn't a pipe, so every format works that way.

## Reading from a URL

Every command also takes a URL in place of the archive's path, read through
[fsspec](https://filesystem-spec.readthedocs.io/) without downloading the whole file first
([Remote archives](remote.md)):

```bash
archivey list https://example.com/releases/data.zip
archivey x s3://bucket/backups/2026-11.tar.zst
archivey cat https://example.com/logs.tar.gz app.log
```

The `archivey-cli` package installs `fsspec` and `aiohttp`, so `http` and `https` URLs work as it
comes. With the `archivey` package alone, install `fsspec`, and `aiohttp` for `http` and `https`.
Other stores need their own package, such as `s3fs` or `gcsfs`. Credentials, regions and other
settings come from where that package normally finds them, such as the environment or its
configuration file; the command line has no option for them. HTTP and HTTPS requests send
`User-Agent: archivey/<version>`, unless your fsspec configuration sets its own. Without fsspec, a
URL fails with exit `1` and a message saying what to install.

A URL is one file, exactly as you typed it. `?`, `*` and `[` in it are not patterns, archivey
looks for no other volumes of a split archive beside it, and the member patterns after it keep
their usual meaning. fsspec's chained URLs work too, such as `simplecache::https://…` to keep a
local copy, or `zip://inner.tar::https://example.com/outer.zip` to read an archive that is a
member of a ZIP.

Some arguments look like URLs but are paths. An existing local file or folder always wins, a path
such as `C:\data.zip` is never a URL, and a URL whose protocol fsspec doesn't know is read as a
path.

Without `-d`, `extract` names a new folder after the last part of the URL's path, without its
query, so `https://example.com/data.tar.gz?signature=…` extracts into `data/` when it needs a
folder. A name that is not safe as one folder name on your system gives `archive/` instead. The
files are always written locally.

Archivey prints a URL without its `user:password@` part, and for `http` and `https` without the
query and the fragment, where a signed URL keeps its signature. It also removes the URL from the
errors fsspec and `aiohttp` raise, when they contain it as typed. A store library that rewrites the
URL in its message, or prints a credential on its own, can still show it: pass credentials through
the store's own configuration rather than in the URL.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success. |
| `1` | The command failed: a member failed, no member was selected, `test` couldn't check everything, or an extraction stopped early. |
| `2` | The command line was wrong. |
| `3` | `extract` finished, with every member written or refused, and at least one refused. |
| `130` | Interrupted with Ctrl-C. |
| `141` | The output was closed early, as with `archivey test -v big.zip 2>&1 \| head -1`. For `test`, that means you don't have the result. |

## File names and shared options

The first word after `archivey` is read as a command when it is one, so `archivey x a.zip`
extracts. A file named `x` is reached as `archivey ./x` or `archivey list x`. A file whose name
starts with `-` goes after `--`: `archivey -- -weird.zip`. An empty name is an error, not the
current directory; write `.` for that.

Options shared by every command can go before or after the command; a command's own options,
such as `-d` or `--exclude`, go after it. Besides `-v` and the [password options](#passwords), the
shared ones are:

- `--max-ratio N` lets data expand up to `N` times, or without limit with `none`. By default
  archivey refuses data that expands more than 800 times, because a small archive could otherwise
  [fill your disk](extracting.md#archives-you-trust). A blank disk image or log expands more than
  that too, so raise the limit for an archive you trust.

- `--hide-progress` turns off progress bars. Without it, on a terminal with `tqdm` installed,
  every command shows how far it has read the archive's file once that takes more than half a
  second; for a URL the line also counts the requests and the bytes they fetched. `test` and
  `extract` show a bar for the members' data instead, which counts the position in the file
  when the members' total size isn't known in advance, as for a `.tar.xz`.
- `--track-io` reports how many bytes archivey decompressed and read, and how often it seeked.
  For a URL it also reports how many range requests archivey made and how many bytes they
  fetched, in total and as a share of the archive's size. Each file also costs one size lookup
  when it's opened, which isn't counted. A server that redirects every request, as many download
  hosts do, also costs one redirect per request, and those aren't counted either.
- `--probe-content` recognises a raw LZMA, zlib or Brotli stream whatever the file is named. These
  have no signature at their start, so archivey normally knows them only by their extension
  (`.lzma`, `.zz`, `.br` and the like). With this option it tries decoding the start of the file
  instead. It's off by default because some unrelated files pass the trial. `--outer` always tries
  decoding, so it doesn't need this option.
- `--reader FORMAT=PACKAGE` reads one format with the installed plugin package you name, instead of
  the reader archivey would use: `--reader dwarfs=archivey-extra-formats-experimental`. Repeat it
  for more formats. [Choosing between two
  packages](adding-a-format.md#choosing-between-two-packages) has the rules.
