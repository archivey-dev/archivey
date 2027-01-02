# The `archivey` command

**In one minute.** The command is a thin front end over the public API, written so that
a script can trust its exit code and a person can trust what the terminal shows. What
each command and option does is in the user docs, [`docs/cli.md`](../../docs/cli.md),
and that page is the contract. This page has the promises that go across commands, and
the reasons behind the behaviour that is not obvious, above all where `extract` puts the
files.

## Guarantees

**For scripts**

| Guarantee | Why |
| --- | --- |
| Lists, summaries of `info` and the bytes of `cat` go to stdout. Progress, warnings, errors and the counts of `test` and `extract` go to stderr | Output can be piped without cleaning it |
| `0` means that everything asked for was done. `test` with something it could not test or could not check exits with `1`, and so does a listing that ended on damage, after it printed what it found | A script that checks only for `0` must not take half an answer for a whole one |
| `3` means that `extract` ran to its end, wrote every member it may write, and refused at least one. A run that stopped early is never `3` | "The safe files are there" is worth telling apart from a failure |
| With `--json`, stdout holds only JSON: one object per line for `list`, `hash`, `test` and `extract`, one for `info`. `test` and `extract` end with an object whose one key is `summary`. Every key is always there, `null` means unknown, and a key goes or changes its meaning only as a name of the Python API does | A script can rely on `.size` without asking first which format it has. One object per line is read without loading a million members |
| `hash` prints a line only for a file it read to the end without an error, and one line for each path. `sha256sum -c` accepts the lines in a folder where `extract` wrote every file under its own name | A checksum of damaged data looks like any other. A second line for an older copy of a file would fail the check |
| `hash --git-tree` prints the tree hash that git gives the selected files, or an error and no hash. It never leaves a file out in silence: not a damaged one, not one that git cannot hold, and not one outside the folders that `--strip-components` drops, where `tar` would skip it or merge two folders | An equal hash is read as "the archive holds what the tag holds" (maintainer, 2026-12-30, asked for the function and approved its names on a decision card in the project thread) |
| With `--exact`, the `name` that `list --json` prints selects that member and no other name, and a folder, whose name ends in `/`, its contents, whatever `*`, `?`, `[` or `\` it holds. For the root `.` that a TAR can list, `./` brings the contents, since a file can be called `.` too. The exceptions are a name that is not valid text, which has `�` there and selects only a member whose stored name really has `�`, and a name with a NUL, which no process can take as an argument | `a[1].txt` as a pattern selects `a1.txt`: a script would read the wrong file. The plain listing escapes some characters, so its names are not for scripts. An archive can hold a file `d` and a folder `d/`, so `d` alone does not mean the folder |
| When the reader of the output goes away, the command stops quietly with `141`, on Windows too, and also when it was only printing help or an error | A `test` cut off by `head` has not passed |
| `4` to `127` are not used | They stay free for later meanings |
| A pattern that matches nothing is named on stderr. When the patterns select no member at all, `test`, `extract`, `hash` and `cat` exit with `1` | A typo in a script would otherwise do nothing and look fine |
| An empty archive name or `-d ""` is a usage error | An unset variable must not mean the current directory |
| `extract --dry-run` ends with the same exit code and the same lines per member as the real run. It does not check that the move of §2 is allowed: a real one that is refused exits with `1` | It is asked for to know what will happen |

The maintainer approved the design of `--json` and `--exact` on 2026-12-25 (recorded in
[PR 2385](https://github.com/archivey-dev/archivey/pull/2385)): the keys are the names
of the Python API, and a change to them follows its rules. `found_by_salvage`, the mark
that the plain listing prints with `--salvage`, is the one key with no such name. It
follows the same rules. The maintainer approved the design of `hash` on the same day
(recorded in [PR 2386](https://github.com/archivey-dev/archivey/pull/2386)).

**For people**

| Guarantee | Why |
| --- | --- |
| **Text from an archive never reaches the terminal as control codes.** Names, comments and error messages show them as `\x1b` and the like. `hash` alone writes them exactly when its output is a file or a pipe | An archive could erase the line that reports it |
| Without `-d`, `extract` never replaces or deletes something in the current directory, whatever `--overwrite` says. The exception is a single compressed file: `--overwrite replace` on `notes.txt.gz` replaces `notes.txt`, as `gunzip -f` does | The user did not choose the place. For a compressed file the name comes from the one that was typed. From stdin nobody typed one, so an existing `data` is not replaced |
| A folder that the command makes for the files is always new | Files from two archives must not mix because of a name |
| Without `--password`, the password of an encrypted archive is asked for without showing it, when there is a terminal to ask on | It would stay on the screen |
| `--password-file` tries each line in order, and no message shows one | A script needs a way that the process list does not show. `password=` takes a list, so a file can give one |
| A URL is printed without its `user:password@` part, and an `http` or `https` one without its query and fragment | A signed address is a secret, and terminals are logged |
| `archivey list FILE` and `archivey ./FILE` always reach a file, also when its name is a command | New commands may be added in a minor release |

## 1. Words, options and files

The first word is a command when it is exactly the name of one, and else an archive to
list. Commands are never options (`-x` is refused with a hint), and there is one archive
for each call. `create` (`c`) and `convert` write an archive; their first word is the
output for `create` and the source for `convert`.

Patterns are `archivey.paths.match_glob(pattern, with_contents=True)`, for selecting and
for the warning alike. `--exclude` uses it too, but `compile_patterns` puts `**/` before
a pattern that has no `/`, and takes the `/` off the start of `/docs`. With an index,
patterns are checked before anything is written. Without one they are checked in the
same pass, because a pass of its own would decompress a `.tar.gz` twice. A pass that
ends early says nothing about patterns, since the match could have come later.

A pipe, a character device or a socket opens in one pass, by itself, because the command
line has no option for it. A format that has to seek is refused with "copy it to a file
first", and never with advice that only a Python program can follow. `info` detects
once, inside the open. After a failed open it detects again for what it can still say,
but not on a pipe, where a second open could wait forever.

Every command opens its archives with `decode_threads="auto"`, where the library's
default is 1 ([decoding ahead](decode-ahead.md)). The command has its process to itself,
and nobody would find a flag for it. The maintainer chose this on 2026-12-26.

`--password-file` takes off only the line ending, and skips an empty line. A line of
spaces is a password, since the file format has no other way to say it. The lines go to
the library as bytes, because an old archive's password need not be UTF-8. `--max-ratio`
is the one limit of the reader with an option: a blank file crosses it in an honest
archive, and the others have to be crossed on purpose. The library's error names
`DecoderLimits.max_ratio`, and the command writes the option in its place.

`-` is stdin for every command. A redirect from a file can seek and opens as the file it
is. `extract` calls the new folder `stdin`, and every command calls a single compressed
file that stores no name `data`, since those names can come from nowhere else.

## 2. Where `extract` puts the files

This is the most involved part, in `cli/smart_dest.py` and `cli/hoist.py`. The aim is
that an archive never spreads over the current directory, and that no `foo/foo/`
appears.

| Archive, after the patterns | Goes to |
| --- | --- |
| Has an index, and one folder or file at the top | The current directory, or the next free name when its own is taken |
| Has an index, and several entries at the top | `./<archive name>/` |
| A single compressed file | The current directory, by `--overwrite`. From stdin, when `data` is taken there: the next free name |
| Has no index (TAR, a pipe) | `./<archive name>/`, and one entry alone is then moved up |

With `--strip-components` the table goes by the names that are left. Without the
wrapping folder the files are several entries again, so they go into a new folder.

The second way, *wrap and then move up*, is also used with an index when it is not clear
that writing to the current directory is safe: the one name is taken there, the archive
holds links, or a name starts with a root that a looser policy drops.

**A name that is taken.** The one entry at the top moves up whole, as `proj (1)/` when
`proj` exists, under every `--overwrite` policy. It never merges into the folder that is
there, whether or not a file in it would clash. `-d .` is how to ask for a merge. A
ruling (maintainer, 2026-12-30, on a decision card in the project thread): a silent
merge mixes the files of two versions and nothing separates them again, and tools that
choose the folder themselves do not merge either (`unar`, `dtrx`, GNOME's Files, and
Ark, where it was reported as a risk to data). It replaces an earlier one (2026-10-17),
by which folders merged, and a file that clashed kept the content in the new folder
unless the policy was `rename`. The part that stays from it: nothing of the user's is
replaced or deleted here, as the user named no place. A single compressed file that the
user names keeps to `--overwrite`, as the name comes from what was typed. What would
reopen it: users who extract an update over an older copy without `-d .` and expect a
merge.

**When the content stays in the new folder.** The command prints why, and exits with
`0`:

- The move could change what a link points to: the entry is itself a link, or a link
  leads out of it. Extraction checked those links inside the new folder.
  `top/k -> ../../.ssh/authorized_keys` from `.ssh.tar` is harmless there and leaves the
  current directory after a move.
- A part of the entry could not be listed, since it could hold such a link.
- Its name is taken and so long that no number fits after it.

After a move the lines printed for each member name the place where it now is, as an
extraction straight into the current directory would. The move is one rename, so it
happens whole or not at all: when it fails, the content is in the new folder and the
exit code is `1`. A dry run names the same places.

## 3. Text from outside

Escaping happens where a text *becomes a message*: archivey's exceptions and diagnostics
escape themselves, and the command escapes what it formats itself. Its log handler does
not, because that would double every backslash. So an uncaught traceback is safe too. Of
exceptions from elsewhere (an `OSError` with a file name), the command escapes the text.
A path is written with `/` before it is escaped, or each Windows separator would be
doubled. Files on disk and values in the API are never changed by this.

`hash` writes exact names to a file or a pipe, since `sha256sum -c` looks for the file
by that name. Only the backslash, line feed and carriage return are escaped, by the rule
that coreutils has for them. The other commands escape in both places: their output is
for people.

`--json` (`cli/json_output.py`) needs no escaping of its own: the output is ASCII, so
JSON writes each control character as `\u001b`. It has the names of the fields in the
API, not those of `list --details`, so there is one vocabulary. `extract` adds the
fields of `ExtractionResult`, with its paths as they are after the move of §2. The
summary of `test` and `extract` is an object of its own because damage to the archive
belongs to no member, and because a reader that gets no summary knows that the run was
cut off. An extraction that stopped early has no list of results, so it prints the
summary alone. A lone surrogate in a name becomes U+FFFD, because parsers disagree about
it, and `raw_name` has the bytes.

For a URL the secrets are removed first. What an fsspec backend prints is cleaned of the
exact text that was typed, and of each link in a chain. `aiohttp` writes the address in
its own way, so its message is built from the status. A backend that rewrites the URL
can still show it, and the user docs say so.

## 4. URLs

In this order: an existing local file wins; then something that looks like a URL
(`scheme://`, or a `::` chain) is given to fsspec, exactly as typed; and an unknown
scheme is a path again. A scheme has two letters or more, so `C:\` is none. fsspec is
imported only for that. The library itself takes no URLs as text
([`docs/remote.md`](../../docs/remote.md)).

The folder name comes from the last part of the URL's path, not decoded and never from a
redirect. When that is not one safe name on this system, it is `archive`.

Errors of the transport (`OSError`, `aiohttp.ClientError`, a missing backend) exit with
`1`. Others are not caught: they are bugs, or belong to a backend we do not know.

## 5. Rules for changing it

- **Only the public API.** Nothing in `src/archivey/cli/` imports from
  `archivey.internal`, reads a private attribute or decides by the text of an exception.
  `tests/test_cli_uses_public_api.py` holds the exceptions: `--track-io`, which measures
  the library itself, and three fields of the extraction report. A dry run
  writes nothing that the command could look at instead, and the numbers on resource use
  stay private until it is clear which ones deserve a public name. The command is what
  others copy, so a gap that it finds is a gap in the API.
- **No extra package is needed.** Without `tqdm` there is no progress, and without
  fsspec no URLs.
- **Progress** is shown only on a terminal, after half a second, and is cleared before
  any other line is printed.
- **`list` is what `members_report()` says**, so it shows what was found before the
  damage.
- **`test` counts each fault once.** A stream that ends right after a member failed does
  not add a second failure, and members it never reached are "not tested".
- **`hash --git-tree` is `archivey.hashing.git_tree_hash()`.** The hash is not a SWHID
  (`swh:1:dir:…`), although both ids are computed the same way: Software Heritage's own
  tool counts an empty folder, which git drops. They are equal only for an archive with
  no empty folder. Git's SHA-256 repositories are not covered.

## 6. Decisions

- **Commands are bare words, with one letter as a short form, and never options.** So an
  option is always an option. Rejected: `-x` and `-l` as in `unzip` and `tar`, beside
  the words or in their place, which would leave two spellings for one thing.
- **`list` is what happens without a command, because it only reads.** The worst that a
  file named like a command can cause is a listing nobody asked for. A command that
  writes always has to be typed.
- **The destination is always `-d`.** In `extract a.zip out '*.py'` nothing says whether
  `out` is a folder or a pattern, and looking on the disk for the answer would make one
  command mean two things on two machines.
- **One archive for each call.** The words after it are patterns, so a second archive
  could not be told from one. A shell loop does the same job.
- **`--exclude` has no short form, and there is no `--include`.** `x` is `extract`, and
  the patterns already include.
- **`2` is a usage error, because `argparse` exits with it.** The other codes are chosen
  around that.
- **`argparse`, not Click or Typer.** The command comes with every install, and the core
  has no dependencies ([ADR 0011](../decisions/0011-zero-dependency-core.md)). One of
  them would end one of the two.
- **`-d .` is the way to spread an archive over the current directory.** Rejected:
  making that the default, as `unzip`, `tar` and `7z` do, and an option of its own for
  it.
- **The command renames by default where the library raises.** A person at a terminal
  wants the files. A program should say what it wants.

## 7. Where the tests are

`test_cli.py` and the `test_cli_*.py` files: `extract_smart_dest` for §2, `error_output`
`json` and `hash` for §3, `reading_options` for the options of §1, `urls` for §4,
`uses_public_api` for §5. `test_strip_components.py` has that option and its function.
`test_hashing.py` compares `hash --git-tree` and `git_tree_hash()` with real git.
`test_extraction_dry_run.py` compares `--dry-run` with the real run.
