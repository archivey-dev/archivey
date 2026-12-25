# Windows findings for archivey

> **Closed 2026-12-17.** The report below says each finding stays open, because it changed
> no code. Since then: findings 1 and 3 were fixed in #2134, 2 in #2136, 4 in #2137, 6 in
> #2122 and 7 in #2138. Finding 5 keeps its behaviour, which the extraction spec asks for
> (`"trusted"` keys entries by their exact path); #2137 corrected the docs that said
> otherwise.

Checked against `main` at `cdc47ce2` (`archivey 0.6.3.dev0`), except case 8. Case 8 used `archivey 0.6.2` in a separate venv. The library was not changed.

Machine settings touched, then put back:

- `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem\LongPathsEnabled` was set to 0 for the long-path probes and restored to 1.
- `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock\AllowDevelopmentWithoutDevLicense` was set to 0 for the symlink probes and restored to 1.
- One directory was marked case-sensitive for case 4, then removed. A second probe directory was marked case-sensitive and then had the attribute turned off.

## Environment

| Item | Value |
|---|---|
| Windows | Server 2022 Datacenter, 21H2, build 20348, UBR 6019 (`10.0.20348.0`) |
| Python under test | 3.11.18, 64-bit, MSC v.1944, from the repo venv (`uv sync --group dev --extra all`) |
| Dependency config | `[all]` (recommended and seekable) plus the dev group. `[all-lowest]` and `[core-only]` were not run. Every row except case 8 used this config |
| Speedups venv | CPython 3.12.10, 64-bit, MSC v.1943, scratch venv, not the repo venv. It holds `archivey 0.6.2` and `archivey-speedups 0.1.0`. The three case-8 rows, including the missing `_speedups.pyd` row, used this venv |
| Shell elevated | No |
| Developer Mode | On at the start and at the end (registry value 1). Off only during the symlink probes below |
| LongPathsEnabled | 1 at the start and at the end. 0 only during the long-path probes below |
| Test drive | `C:`, NTFS, max component length 255. Supports case-sensitive names, hard links, named streams, reparse points |
| 8.3 names | `fsutil 8dot3name query C:` (elevated): volume state 0, 8.3 name creation ENABLED. Registry state 2 (per volume) |
| Case-sensitive attribute | `fsutil file setCaseSensitiveInfo <dir> enable` works without admin |
| 7-Zip | `C:\Program Files\7-Zip\7z.exe`, 26.06, on `PATH` |
| unrar | Not on `PATH`. No `UnRAR.exe`. WinRAR is not installed |
| Rust | `rustc` / `cargo` are not installed |

## Baseline

```
uv run pytest tests/test_extraction.py tests/test_windows_reparse.py tests/test_link_parity_property.py -q -p no:randomly
```

763 passed, 213 skipped, 0 failed, 51.21s. Exit code 0.

`tests/test_link_parity_property.py` is skipped on Windows (`pytestmark` reason `"POSIX symlinks"`), so the command does not run its examples. The soak command with `ARCHIVEY_LINK_PARITY_EXAMPLES=5000` skips the same module and also runs no examples.

A copy of that file with the Windows skip removed was run outside the repo. The explicit example failed in 5.25s, before any of the 5000 generated examples. A second copy that skipped the explicit examples and generated its own failed with two failures; Hypothesis stopped there, so the 5000-example budget did not finish. Hypothesis 6 printed `Failing test case:` and the specs. It did not print `@reproduce_failure` and it did not print the archive bytes. See finding 7.

## Results

| Id | Result | What happened |
|---|---|---|
| 1a LPE=0 | FINDING | Dry-run scratch deeper than MAX_PATH is left in `%TEMP%`. `scratch_tree` returns `None` for a long link name. Confirmed, twice |
| 1a LPE=1 | PASS | Same dry-run removes the scratch. `scratch_tree` reads a 266-character link |
| 1b | FINDING | A 0444 member whose final rename fails leaves a read-only `.archivey-tmp-*`. Confirmed by an injected `os.replace` and by a file held open, twice each |
| 1c `extended()` | FINDING | A path of 152 code points and 267 UTF-16 units is not given the `\\?\` prefix. Runs with long paths on or off |
| 1c extract, LPE=0 | FINDING | That emoji path fails with WinError 3. The file is not written. Twice |
| 1c extract, LPE=1 | PASS | The same emoji path extracts and reads back |
| 2 deep ZIP/TAR, library and CLI, LPE=1 | PASS | A ~400-character tree extracts. Result paths have no `\\?\`. Bytes match |
| 2 relative dest | PASS | Same tree, relative destination |
| 2 UNC `\\localhost\C$\...` | PASS | Same tree. The share was readable without a separate elevation |
| 2 one component of 256 | PASS | That member fails with `ExtractionError` ("cannot be represented on the destination filesystem", WinError 123). `ok.txt` extracts. A 255-character component extracts |
| 2 warning on a deep path | PASS | The warning names the folder with no `\\?\` prefix. The staging file it could not delete is finding 1b |
| 2 dry-run, LPE=1 | PASS | Report matches the real run. No scratch left |
| 2 deep ZIP/TAR, LPE=0 | PASS | An ASCII tree whose Python length is past 200 extracts, relative destination included. Bytes match. Plain paths |
| 3 strict/standard reserved and invalid names | PASS | ZIP and TAR. Refused or rewritten as the table in `docs/extracting.md` says. Nothing written for a refused name. No hang and no device opened |
| 3 `a\b` in a ZIP | PASS | `zipfile` stores that name as `a/b`. Not an archivey miss |
| 3 standard and trusted `notes.` / `notes ` | FINDING | The result path keeps the trailing dot or space. The file on disk is `notes` |
| 3 trusted, other names | OBSERVATION | See below. No alternate data stream, no AUX/NUL write, no hang |
| 3 COM0 / LPT0 | OBSERVATION | `open("COM0.txt")`, `open("COM0")`, `open("LPT0.txt")` and `open("LPT0")` each create a normal file. They are not in `filters.py` |
| 4 strict/standard README, café NFC/NFD, notes/notes. | PASS | Second member fails, is skipped, is renamed, or replaces, per `overwrite`. Disk matches the report |
| 4 trusted replace of a case or trailing-dot pair | FINDING | Both results stay `extracted`. One file on disk, holding the second member's bytes |
| 4 trusted, other overwrite values | OBSERVATION | `error` and `skip` keep the first file. `rename` writes a second name. NTFS does not keep both spellings |
| 4 PR 2075 shapes, replace + trusted | FINDING | A case-variant symlink that is refused removes the earlier file or directory. The destination is empty |
| 4 directory landing on a case-variant file | OBSERVATION | Both results stay `extracted`. The path is the directory |
| 4 casefold vs NTFS | OBSERVATION | See below. No pair produced two `extracted` results for one file except the replace cases above |
| 4 8.3 `longfilename.txt` then `LONGFI~1.TXT` | PASS | Strict and standard: second fails, one inode. Short name from `GetShortPathNameW` was `LONGFI~1.TXT` |
| 4 trusted README/readme in a case-sensitive directory | PASS | Both names written |
| 5 read-only file already in the dest, replace | PASS | Member fails, old bytes unchanged, no staging file. Twice |
| 5 second member replaces a 0444 member this run wrote | PASS | Second bytes win. The file is not left read-only |
| 5 0444 file, hard link, later replace of the first name | PASS | Replace works. The surviving link name is still read-only and still holds the original bytes |
| 5 directory mode 0o555 | PASS | Files land. Strict leaves the directory writable (policy forces `rwxr-xr-x`). Standard and trusted leave it read-only |
| 5 file held open (read, write, mmap) | PASS | Member fails, original bytes unchanged, no staging file. Twice each. Error text below |
| 5 destination directory `attrib +R` | OBSERVATION | The member extracts. Windows does not block creates in a read-only directory |
| 5 ACL denies create | OBSERVATION | The member fails with `PermissionError` `[Errno 13]`. `docs/extracting.md` says a failed write raises `OSError` |
| 5 Defender, 2000 `.exe` names, replace, twice | PASS | Real-time protection is on. Zero members failed. No staging file |
| 6 TAR, ZIP, and pipe symlink to a later directory | PASS | With Developer Mode on, each link ends as a directory symlink and resolves |
| 6 Developer Mode off, not elevated | PASS | Each symlink fails with the documented privilege message. Other members extract. No staging file. Twice |
| 6 escaping symlink targets, strict and standard | PASS | Blocked. `ok` extracts. Nothing written outside the destination |
| 6 escaping targets, trusted | OBSERVATION | Also blocked, including `C:\Windows`, `\\?\C:\`, `\\server\share`, and `C:x` |
| 6 hard links `a/f` and `b/g` | PASS | Same `st_ino`, same bytes |
| 6 1100 hard links | PASS | 1101 names. One file has 1024 names, a copy has 77 |
| 6 those links with `max_extracted_bytes=1500` | PASS | Stops with `AlwaysStopResourceLimitError` after 1000 bytes, because the next copy would make 2000 |
| 6 7-Zip `-snl` junction and directory symlink | OBSERVATION | Listed as symlinks with no target. Extract status `link_target_unavailable`. `plain.txt` extracts. Nothing escapes |
| 6 folder source with a junction and a symlink | OBSERVATION | Listed with `//?/` targets. Reading them raises `LinkTargetNotFoundError`. Extract blocks them. The outside file is unchanged |
| 6 split 7z, one part a symlink to another file | PASS | `OpenError`: the part is a symbolic link and archivey will not follow it |
| 6 split 7z, one part a junction to a directory | OBSERVATION | `TruncatedError`: missing part 2. A junction cannot target a file. The junction was not followed |
| 7 CLI Ctrl-C | PASS | `archivey extract` prints `interrupted` and exits 130. No `.archivey-tmp-*`. No python child left |
| 7 library Ctrl-C during a PPMd read | PASS | `KeyboardInterrupt` from the decoder read. Not `CorruptionError` or `ReadError` |
| 7 `taskkill /F` of the PPMd child | PASS | `ReadError` saying something outside the decoder ended the process and the data may be valid. Twice |
| 7 `close()` during a PPMd read | PASS | Returns in under 2 seconds with `ArchiveyUsageError`. No process left afterwards |
| 7 unrar | NOT RUN | unrar is not installed |
| 7 `.gz` with `NATIVE_DECODERS` | NOT RUN | The gzip decode finished before a Ctrl-C or `taskkill` could land mid-read |
| 8 speedups wheel (archivey 0.6.2) | PASS | `archivey_speedups-0.1.0-cp311-abi3-win_amd64.whl`. Bytes and damaged-copy errors match with the package on, off, and under `NATIVE_DECODERS` |
| 8 `archivey --version -v` (archivey 0.6.2) | OBSERVATION | Does not name `archivey-speedups`. The install page does not say that it does |
| 8 missing `_speedups.pyd` (archivey 0.6.2) | PASS | One warning, then a BCJ2 member still reads (64 bytes) |
| 8 `.Z`, local Rust build | NOT RUN | See the last section |
| 9 ZIP NTFS times | PASS | Files and the directory get the member modification time and birth time (`st_ctime` on Python 3.11) |
| 9 times the system accepts or refuses | PASS | `-1` and year 2040 are stored. Year 1500 and year 10000 still extract; the disk time stays the write time |
| 9 7z creation time | OBSERVATION | This 7z stores a modification time only. Birth time on disk is the extract time |
| Link parity, Windows skip removed | FINDING | Streaming and random-access extracts leave a different spelling of the same file |

Ctrl-C was sent with a helper. The CLI was started with `CREATE_NEW_CONSOLE`. The helper called `FreeConsole`, `AttachConsole`, and `GenerateConsoleCtrlEvent(CTRL_C_EVENT, 0)`. `CREATE_NEW_PROCESS_GROUP` was not used.

## Findings

Seven differences from the docs or from the code those cases name. This report does not change the library, so each one stays open.

- **1** · 🟡 leftover directory · `src/archivey/internal/dry_run.py:142` · open
- **2** · 🟡 leftover file · `src/archivey/internal/extraction.py:5434` · open
- **3** · 🟡 wrong result · `src/archivey/internal/long_paths.py:61` · open
- **4** · 🟡 result path · `src/archivey/internal/long_paths.py:63` · open
- **5** · 🟡 wrong result · `src/archivey/types.py:2446` · open
- **6** · 🔴 data loss · `src/archivey/internal/extraction.py:5339` · open
- **7** · 🟡 spelling differs · `tests/test_link_parity_property.py:467` · open

### 1. A dry-run scratch tree past MAX_PATH is left in the temp directory

- Severity: 🟡 a directory left behind
- Environment: `LongPathsEnabled=0`. With the setting on, this case passes.
- Expected: `docs/extracting.md:155` says the dry-run temporary folder is deleted before the call returns. `remove_scratch` (`src/archivey/internal/dry_run.py:142`) deletes that directory. `scratch_tree` (`dry_run.py:89`) reads each link at line 117 and returns `None` when that read fails (line 120).
- Actual: `extract_all(..., dry_run=True)` reports the member `extracted` and logs `Could not remove dry-run scratch directory 'C:\Users\Docker\AppData\Local\Temp\archivey-dry-run-1f67uqpr': [WinError 3] The system cannot find the path specified: '...\d5xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'`. The warning path has no `\\?\` prefix. The directory `archivey-dry-run-1f67uqpr` is still in `%TEMP%` afterwards (also `archivey-dry-run-glc3vbrp` on the second run). `scratch_tree` on a directory that holds one symlink whose full path is 266 characters returns `None`. With `LongPathsEnabled=1` the same call returns the target `target-text`.
- Repro:

```python
import os
import zipfile
from pathlib import Path

import pytest

import archivey
from archivey.internal.dry_run import DRY_RUN_PREFIX


def _long_paths_off() -> bool:
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
        return winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows")
@pytest.mark.skipif(not _long_paths_off(), reason="LongPathsEnabled is on")
def test_dry_run_removes_a_scratch_past_max_path(tmp_path: Path) -> None:
    member = "/".join("d" + str(i) + "x" * 33 for i in range(8)) + "/file.txt"
    archive = tmp_path / "deep.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(member, b"deep")
    before = {entry.name for entry in os.scandir(os.environ["TEMP"]) if entry.name.startswith(DRY_RUN_PREFIX)}
    with archivey.open_archive(archive) as reader:
        reader.extract_all(tmp_path / "out", dry_run=True)
    after = {entry.name for entry in os.scandir(os.environ["TEMP"]) if entry.name.startswith(DRY_RUN_PREFIX)}
    assert after - before == set()
```

- Confidence: reproduced twice.

### 2. A failed landing of a read-only member leaves the staging file

- Severity: 🟡 a file left behind
- Environment: any. Reproduced with `LongPathsEnabled=1`.
- Expected: `docs/extracting.md:322` names a killed process as a cause of a leftover `.archivey-tmp-` file. It does not say that is the only cause. `_write_file_atomic` (`src/archivey/internal/extraction.py:5348`) applies the stored mode, then `os.replace`. If that fails, the handler at line 5434 unlinks the temp. That cleanup is what should remove the temp when the replace fails.
- Actual: a member stored as mode `0o444` is chmod'd on the temp before the rename. The temp's mode is `0o100444`. When `os.replace` fails, the unlink fails too. The warning is `Could not remove '<dest>\.archivey-tmp-...', staged for 'file': [WinError 5] Access is denied`. The same leftover remains when the destination file is held open by another process (`open(..., "rb")`) and the member is extracted with `overwrite="replace"`. The original file's bytes are unchanged. The result error is `PermissionError`: `[WinError 5] Access is denied: '<temp>' -> '<file>'`. That is an `OSError`, which the extracting page allows for a failed write. The file left behind is the failure.
- Repro:

```python
import os
import stat
import zipfile
from pathlib import Path

import pytest

import archivey


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_failed_readonly_landing_leaves_no_staging_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("file")
        info.create_system = 3
        info.external_attr = (stat.S_IFREG | 0o444) << 16
        zf.writestr(info, b"data")
    real = os.replace

    def fail(src, dst):
        if os.path.basename(dst) == "file":
            raise PermissionError(13, "injected landing failure", src, 5, dst)
        return real(src, dst)

    monkeypatch.setattr(os, "replace", fail)
    dest = tmp_path / "out"
    dest.mkdir()
    with archivey.open_archive(archive) as reader:
        report = reader.extract_all(dest, overwrite="replace", on_problem="continue")
    assert report.results[0].status == "failed"
    assert list(dest.glob(".archivey-tmp-*")) == []
```

- Confidence: reproduced twice with the injected replace, and twice with a real process holding the destination file open.

### 3. The long-path check counts code points, so an emoji name skips the prefix and fails

- Severity: 🟡 wrong result
- Environment: the `extended()` check fails with long paths on or off. The extract fails only with `LongPathsEnabled=0`. With the setting on, the same file extracts.
- Expected: `docs/extracting.md:334` says a tree deeper than 260 characters extracts in full whatever `LongPathsEnabled` says, because archivey uses the `\\?\` form. `extended()` (`src/archivey/internal/long_paths.py:53`) decides that from `len(path)` at lines 61 and 64 against `_SHORT_LIMIT` (line 35, value 200).
- Actual: `extended(r"C:\<29 a's>\<115 camera emoji>.txt")` returns the path unchanged. Python `len` is 152. UTF-16 length is 267. Extracting `photos/` plus 115 camera emoji plus `.txt` into `C:\Users\Docker\w\emoji-out` (full path length 154, UTF-16 length 269) reports `failed` with `[WinError 3] The system cannot find the path specified: '<temp>' -> '<emoji path>'`. The file is absent. No staging file remains, because this temp was not read-only. An ASCII tree whose Python length is past 200 still extracts with the setting off, so the prefix is applied once `len(str)` crosses 200.
- Repro:

```python
import os
import zipfile
from pathlib import Path

import pytest

import archivey
from archivey.internal.long_paths import extended


def _long_paths_off() -> bool:
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
        return winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_extended_counts_utf16_units() -> None:
    path = "C:\\" + ("a" * 29) + "\\" + ("\U0001f4f7" * 115) + ".txt"
    assert len(path) < 200
    assert len(path.encode("utf-16-le")) // 2 >= 260
    assert extended(path).startswith("\\\\?\\")


@pytest.mark.skipif(os.name != "nt", reason="Windows")
@pytest.mark.skipif(not _long_paths_off(), reason="LongPathsEnabled is on")
def test_emoji_name_extracts_when_long_paths_are_off(tmp_path: Path) -> None:
    name = "photos/" + ("\U0001f4f7" * 115) + ".txt"
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("x")
        info.filename = name
        info.flag_bits |= 0x800
        zf.writestr(info, b"photo")
    dest = tmp_path / "out"
    dest.mkdir()
    with archivey.open_archive(archive) as reader:
        report = reader.extract_all(dest, on_problem="continue")
    assert report.results[0].status == "extracted"
    written = dest / "photos" / (("\U0001f4f7" * 115) + ".txt")
    assert written.read_bytes() == b"photo"
```

- Confidence: `extended()` checked on both settings. The failed extract reproduced twice with the setting off.

### 4. A trailing dot or space is reported, and the file on disk does not have it

- Severity: 🟡 the report names a file the disk does not have
- Environment: any. `LongPathsEnabled=1`.
- Expected: `docs/extracting.md:199` says `standard` and `trusted` write `notes. ` as is. An `extracted` result's path is the file that was written. `extended()` (`src/archivey/internal/long_paths.py:53`) builds the extended form from `ntpath.abspath` (line 63). The module docstring (lines 17–20) says that normalization strips a trailing dot or space on purpose, so the extended form names the file the short form would.
- Actual: for a member `notes.` or `notes `, status `extracted`, the result path's last component is `notes.` or `notes `, and `os.listdir` of the destination is `['notes']`. The bytes are the member's bytes. Same for ZIP and TAR, `standard` and `trusted`. The trailing mark is gone because Win32 normalizes the path, and `extended()` keeps that normalization. Adding the `\\?\` prefix through that helper would not keep `notes.`. Strict rewrites both names to `notes` before the write, and the disk name matches that. Whether to change the docs, the result path, or the write is a later decision.
- Repro:

```python
import io
import os
import tarfile
from pathlib import Path

import pytest

import archivey


@pytest.mark.skipif(os.name != "nt", reason="Windows")
@pytest.mark.parametrize("policy", ["standard", "trusted"])
@pytest.mark.parametrize("name", ["notes.", "notes "])
def test_trailing_mark_on_disk_matches_the_result(tmp_path: Path, policy: str, name: str) -> None:
    archive = tmp_path / "a.tar"
    with tarfile.open(archive, "w") as tf:
        info = tarfile.TarInfo(name)
        info.size = 3
        tf.addfile(info, io.BytesIO(b"dot"))
    dest = tmp_path / "out"
    dest.mkdir()
    with archivey.open_archive(archive) as reader:
        report = reader.extract_all(dest, policy=policy, on_problem="continue")
    row = report.results[0]
    assert row.status == "extracted"
    assert os.listdir(dest) == [Path(row.path).name]
    assert (dest / os.listdir(dest)[0]).read_bytes() == b"dot"
```

- Confidence: reproduced twice, ZIP and TAR, both policies.

### 5. A trusted replace of two spellings of one file reports both members extracted

- Severity: 🟡 wrong result
- Environment: case-insensitive NTFS. Developer Mode does not matter.
- Expected: `ExtractionStatus.OVERWRITTEN` (`src/archivey/types.py:2446`) says the earlier result changes when a later member replaces it, so two members never both report `extracted` at one path, as when two names differ only in case. `docs/extracting.md:215` says that under `trusted` both are written if the disk tells them apart, which NTFS normally does not.
- Actual: ZIP or TAR members `README` then `readme`, `policy="trusted"`, `overwrite="replace"`. Both results are `extracted`. The directory contains one file, `readme`, with the second member's bytes. The same pair of `extracted` results happens for `notes` then `notes.`. Under `strict` and `standard` the first result is `overwritten` and the second is `extracted`.
- Repro:

```python
import io
import os
import tarfile
from pathlib import Path

import pytest

import archivey


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_trusted_replace_of_a_case_variant_marks_the_first_overwritten(tmp_path: Path) -> None:
    archive = tmp_path / "a.tar"
    with tarfile.open(archive, "w") as tf:
        for name, data in (("README", b"ONE"), ("readme", b"TWO")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    dest = tmp_path / "out"
    dest.mkdir()
    with archivey.open_archive(archive) as reader:
        report = reader.extract_all(dest, policy="trusted", overwrite="replace", on_problem="continue")
    assert [row.status for row in report.results] == ["overwritten", "extracted"]
    assert os.listdir(dest) == ["readme"]
    assert (dest / "readme").read_bytes() == b"TWO"
```

- Confidence: reproduced twice, ZIP and TAR.

### 6. A refused case-variant symlink removes the file it was replacing

- Severity: 🔴 the earlier member's file is gone and nothing is written in its place
- Environment: case-insensitive NTFS. Happens with Developer Mode on and with it off.
- Expected: a symlink that is not created fails that member. The file already written stays, unless a later member really replaces it. `docs/extracting.md:327` says that without Developer Mode or an elevated process the symlink fails with an `ExtractionError` and the rest extract. `_prepare_destination` (`src/archivey/internal/extraction.py:5251`) unlinks an existing file before it creates a symlink (line 5339). The comment at line 5267 says a symlink uses unlink-then-create, unlike a file, which is replaced in place.
- Actual, Developer Mode on: TAR members file `a` = `ONE`, then symlink `A` -> `a`, `policy="trusted"`, `overwrite="replace"`. Results: `a` is `overwritten`, `A` is `blocked` with `Symlink target is part of a symlink loop (member='A', target='a')`. `os.listdir` of the destination is empty. The same empty destination happens for file `b`, file `B`, symlink `B` -> `b` (`b` overwritten, `B` superseded, `B` blocked) and for directory `a`, symlink `A` -> `a` (`a/` overwritten, `A` blocked).
- Actual, Developer Mode off, process not elevated: the same file-then-symlink archive. `os.symlink` itself fails with WinError 1314. The symlink member fails with `This process does not hold a privilege the write needs; on Windows, creating a symlink needs Developer Mode or an elevated process`. The file result is `overwritten`. The destination is empty. A plain symlink to a different name fails with that message and the other members stay; the loss is the case-variant replace.
- Repro:

```python
import io
import os
import tarfile
from pathlib import Path

import pytest

import archivey


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_refused_case_variant_symlink_does_not_delete_the_file(tmp_path: Path) -> None:
    archive = tmp_path / "a.tar"
    with tarfile.open(archive, "w") as tf:
        info = tarfile.TarInfo("a")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"ONE"))
        link = tarfile.TarInfo("A")
        link.type = tarfile.SYMTYPE
        link.linkname = "a"
        tf.addfile(link)
    dest = tmp_path / "out"
    dest.mkdir()
    with archivey.open_archive(archive) as reader:
        reader.extract_all(dest, policy="trusted", overwrite="replace", on_problem="continue")
    assert (dest / "a").is_file()
    assert (dest / "a").read_bytes() == b"ONE"
```

- Confidence: the file-then-symlink shape was reproduced twice with Developer Mode on and twice with it off. The file-file-symlink and directory-symlink shapes were reproduced twice with Developer Mode on.

### 7. Streaming and random-access extracts keep different spellings

- Severity: 🟡 the directory entry's case differs. The bytes match.
- Environment: case-insensitive NTFS. The test module skips this platform, so CI does not run it here.
- Expected: `tests/test_link_parity_property.py:12` says the streaming run and the random-access run leave the same tree. The comparison is the assert at line 467. The module is skipped on Windows (line 60), so this is not a failed CI job. It is a difference the skip hides.
- Actual: there is no `@reproduce_failure` line and no archive blob. The explicit example, `overwrite=REPLACE`, `policy=STRICT`, specs:

```
('file', 'src1', b'1')
('file', 'src2', b'2')
('file', 'b', b'f0')
('file', 'B', b'f1')
('dir', 'a', None)
('hard', 'B', 'B')
('file', 'a', b'f4')
('file', 'a', b'f5')
```

Hypothesis: `Failing explicit example`, `the streaming run differs`, tree `{'a': ('file', b'f5'), 'b': ('file', b'f1')}` against `{'a': ('file', b'f5'), 'B': ('file', b'f1')}`. An independent extract of that archive leaves `B` and `a` for random access, and `b` and `a` for `streaming=True`.

Two generated failures, both `TRUSTED` + `REPLACE`:

- streaming vs reference: `file a`, `hard a -> a`, `hard A -> a`, `file b`. Stream keeps `a`, reference keeps `A`.
- held vs reference: `hard a -> src2`, `hard A -> src2`, `file b`. Held keeps `A`, reference keeps `a`.

- Repro:

```python
import io
import os
import tarfile
from pathlib import Path

import pytest

import archivey


def _names(dest: Path) -> list[str]:
    found = []
    for root, dirs, files in os.walk(dest):
        for name in dirs + files:
            found.append(str((Path(root) / name).relative_to(dest)))
    return sorted(found)


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_streaming_and_random_access_keep_the_same_spelling(tmp_path: Path) -> None:
    specs = [
        ("file", "b", b"f0"),
        ("file", "B", b"f1"),
        ("dir", "a", None),
        ("hard", "B", "B"),
        ("file", "a", b"f4"),
        ("file", "a", b"f5"),
    ]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for kind, name, payload in specs:
            if kind == "file":
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            elif kind == "dir":
                info = tarfile.TarInfo(name + "/")
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            else:
                info = tarfile.TarInfo(name)
                info.type = tarfile.LNKTYPE
                info.linkname = payload
                tf.addfile(info)
    data = buf.getvalue()
    trees = {}
    for streaming in (False, True):
        dest = tmp_path / ("stream" if streaming else "ref")
        dest.mkdir()
        with archivey.open_archive(io.BytesIO(data), streaming=streaming) as reader:
            reader.extract_all(dest, policy="strict", overwrite="replace", on_problem="continue")
        trees[streaming] = _names(dest)
    assert trees[False] == trees[True]
```

- Confidence: the property test failed once on the explicit example, and the script above reproduced the `B` / `b` split once more.

## Observations

Trusted names, ZIP and TAR, one member each, `overwrite="error"`. Nothing was written except where noted. No run hung, and `file:ads` did not create an alternate data stream.

- `CON`, `con`, `Con.txt`, `aux.txt`, `NUL`, `NUL.tar.gz`, `PRN`, `COM1`, `COM9.log`, `LPT1`, `COM¹`, `LPT³`, `CONIN$`, `CONOUT$`, `CON ` (trailing space), `CON .txt`: status `failed`, `Destination already exists: ...\<name>`. The directory is empty. Windows treats the stripped name as the device, so archivey thinks the destination exists and does not open it.
- ` CON` (leading space): `extracted`. The file on disk is ` CON`.
- `dir/CON/file`: `failed`, `[WinError 267] The directory name is invalid` on `...\dir\CON`. The `dir` directory is left.
- `file:ads`, `file::$DATA`, `what?.txt`, `a<b`, `a|b`, a name containing a tab: `failed`, `Member name or link target cannot be represented on the destination filesystem`. Nothing on disk.
- `a\b`: `extracted` as the path `a\b` (a directory `a` and a file `b`). On Windows the backslash is a separator, so this is that path, not a file whose name contains a backslash.
- `a/.../b` and `a/ /b`: `failed`, `[Errno 2]` while creating a temp under `a\...\` or `a\ \`. The `a` directory is left. No staging file.

`COM0`, `COM0.txt`, `LPT0`, and `LPT0.txt` all create ordinary files. This build does not treat them as devices. archivey's reserved list does not include them, which matches that.

`attrib +R` on the destination directory does not stop the extract. Windows allows creating a file in a directory with the read-only attribute. An ACL that denies create fails the member with `PermissionError` `[Errno 13] Permission denied` on the staging file. That is the `OSError` the extracting page describes for a failed write.

A locked file's error, for a read handle, a write handle, and a memory map, is `PermissionError`: `[WinError 5] Access is denied: '<temp>' -> '<file>'`. The words say access is denied. The number is there as well.

Trusted symlink targets `../../x`, `C:\Windows`, `\\?\C:\`, `\\server\share`, and `C:x` are blocked with the same filter errors as strict and standard. The `\\?\` in one error is the member's own target string, quoted. Nothing was written outside the destination.

A 7-Zip archive made with `7z a -snl` of a junction and a directory symlink lists both as symlinks with `link_target` unset, warns `the writer stored no reparse data`, and extracts them as `link_target_unavailable`. The plain file extracts.

A folder opened as an archive lists a junction and a symlink that point outside it. The targets archivey returns start with `//?/`. Reading them raises `LinkTargetNotFoundError`. Extract blocks both. The outside file is unchanged. `docs/security.md` describes this limit.

A junction used as a volume part cannot point at a file. Pointed at a directory, archivey reports `TruncatedError: Incomplete multi-volume set ... missing part 2`. The docs require `OpenError` for a symbolic link, which is what the symlink part produced.

`café` in NFC and NFD are two files on this NTFS (two inodes), so trusted replace reports two `extracted` results and both names exist. `ß` and `ss`, `σ` and `ς`, `K` and `K`, `i` and `İ`, `I` and `ı` are also two files. `Σ` and `σ` are one file; under trusted and `overwrite="error"` the second fails. Strict and standard collide pairs their casefold key shares, including pairs NTFS can store separately. That is what the policy table says.

With Developer Mode on, the PR 2075 directory-over-file shape (file `ab`, then directory `AB`) reports both `extracted` and leaves the directory. The file bytes are gone. The path still exists, which is the shape the repo test describes as the file result staying `extracted` while the directory holds the entry.

`archivey --version -v` in the venv that has `archivey 0.6.2` and `archivey-speedups 0.1.0` does not mention the speedups package. The install section says archivey uses it when it is installed. It does not say the version report names it. LZO is still listed under "slower without optional packages".

The 7z written here stores a modification time (`7z l` shows `Modified` and no creation time). archivey applies that time and leaves `created` as `None`. The file's birth time is the extract time. The ZIP NTFS extra does carry both, and those were applied.

## Not run

- unrar Ctrl-C and `taskkill`. `unrar` and `UnRAR.exe` are not on `PATH`, and WinRAR is not installed. Installing `UnRAR.exe` on `PATH`, or WinRAR under Program Files, would make those two cases runnable.
- A `.gz` read with `ProcessIsolation.NATIVE_DECODERS`, interrupted or killed mid-read. A 32MB gzip of repeated text finished before the console event or `taskkill` reached the child. A slower member, or a child that blocks until released, would make it runnable. The PPMd child covers the same Ctrl-C and `taskkill` expectations and was run.
- Unix compress (`.Z`). No `.Z` fixture is in `tests/fixtures`. The `ncompress` extension in the repo venv does not load (`DLL load failed while importing ncompress_core`). 7-Zip was not asked to write one. A `.Z` file from a working `compress` would make the comparison runnable.
- `uv pip install -e packages/archivey-speedups`. `rustc` and `cargo` are not installed.
- The 5000-example link-parity budget. The module skips on Windows. With the skip removed, Hypothesis stopped after two failures, so the rest of the budget was not run.
