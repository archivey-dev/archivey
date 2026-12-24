# Windows findings for archivey, before 0.7.0

This report does not change the library. Packages were `0.7.0.dev2` from TestPyPI, judged against `docs/` at `01882986c76abe27e99ef41ee0fcce18f7f4667e`. `main` was `29d54752f46ffffd482193cf767e48eb426d6416`. Pull request 2248 was tested at `fa22e954b8db8fb1af46fdf4d23c724c81dc046a`. Pull request 2239 was tested at `e91a7672b90e81ccadd3aace5bdcb6f4c91b086d`. Both pull requests were still open.

Machine settings touched, then put back:

- `LongPathsEnabled` was set to 0 for the earlier long-path findings and for the recheck of this report's finding 3, then restored to 1.
- Developer Mode stayed on. It was not changed.
- Defender real-time protection stayed on.

The earlier Windows round is `review/outside-windows-2026-12-15/SUMMARY.md`. Its cases were repeated only where this round asked for them. The six parts are named in [`brief.md`](brief.md). A row such as `3 finding 1` is finding 1 of that earlier report, not a finding of this one. A hang is a finding in this round.

## Environment

| Item | Value |
|---|---|
| Windows | Server 2022 Datacenter, build 20348, UBR 6019 |
| CPU | Intel Xeon Platinum 8488C, 4 cores, 4 logical processors |
| RAM | 16773164 KB |
| Shell elevated | No. `HKLM\SOFTWARE\Anyrun\ConsoleUser` `Elevation` is `AdminApproval` |
| Developer Mode | On at the start and at the end (registry value 1) |
| LongPathsEnabled | 1 at the start and at the end. 0 only during the long-path probes |
| Disk | `C:`, NTFS |
| Defender real-time protection | On |
| 7-Zip | 26.06 |
| unrar | RARLAB UNRAR 7.23, `C:\Tools\UnRAR` on `PATH`. The same folder has the WinRAR trial `Rar.exe` |
| tar | bsdtar 3.8.9, the Windows `tar.exe` |
| Python, packages | 3.12.10 for the TestPyPI environments. Also 3.11.18 and 3.15.3 |
| Python, `main` | 3.11.18 from the repo venv, `uv sync --group dev --extra all` |
| Python, part 6 | 3.15.3, editable install of `main`, plus pytest, pytest-xdist, pytest-timeout and pytest-cov |
| Code page | 65001. `PYTHONUTF8` was unset |

## Results

| Id | Result | What happened |
|---|---|---|
| 1 v1 install | PASS | `archivey[recommended]==0.7.0.dev2` installed from the TestPyPI wheels. `archivey --version` printed `0.7.0.dev2` |
| 1 archivey alone | PASS | Each missing format raised `PackageNotInstalledError` naming the package and the pip command. That command, with `--find-links wheels`, opened the format |
| 1 five packages alone | PASS | Each package opened the formats it owns. LZ4 and Brotli also needed `lz4` and `brotli` |
| 1 archivey-cli with pip | PASS | The command ran |
| 1 archivey-cli with uv tool | OBSERVATION | `uv tool install` without `--python` used 3.15 and failed to build `lz4`. `--python 3.12` worked |
| 1 upgrade from 0.6.2 | PASS | Upgrade to `0.7.0.dev2` worked. After removing `archivey-dmg`, ZIP and RPM still opened, and DMG named `archivey-dmg` |
| 1 path with spaces and non-English letters | PASS | The environment path held spaces, `café` and Japanese. The command ran |
| 1 Python 3.11 | PASS | `archivey[recommended]` installed on 3.11.18 |
| 1 Python 3.15 | OBSERVATION | `archivey` alone installed and opened ZIP, 7z and TAR. `archivey[recommended]` failed: no wheels for `lz4` 4.4.5 or `inflate64` 1.0.4, and no MSVC |
| 1 PyInstaller | OBSERVATION | A default onefile freeze failed with `ModuleNotFoundError` for `directory_reader`. Collecting archivey submodules opened ZIP. RPM and DMG opened only after the plugin packages and their metadata were collected too. The docs promise nothing about a frozen program |
| 2 Compress-Archive | PASS | List, test and extract matched. Compress-Archive omitted the empty folder |
| 2 tar.exe, non-English names | OBSERVATION | `tar.exe` exited `-1073741819` twice and left 0-byte archives. ASCII tar and zip from `tar.exe` listed, tested and extracted, and the bytes matched |
| 2 makecab, 7-Zip, WinRAR | PASS | List, test and extract matched, including non-English names, a read-only file, and an empty folder where the tool stored one |
| 2 Explorer ZIP | NOT RUN | `Shell.Application` `CopyHere` did not produce a complete archive |
| 2 file over 4 GiB | PASS | 7-Zip and WinRAR stored 4294967297 bytes. The default extract stopped at `max_extracted_bytes` of 2 GiB, which `docs/security.md` states. `ExtractionLimits.UNLIMITED` wrote the full member and the hash matched. Compress-Archive refused the member with `Stream was too long` |
| 2 package fixtures | PASS | One fixture of each packaged format listed. CAB, ISO, LHA and ARJ hashes matched 7-Zip. RPM, CPIO and SquashFS blocked special files. DMG blocked `Applications` -> `/Applications`. No `.archivey-tmp-*` was left |
| 2 encodings | PASS | cmd, Windows PowerShell 5.1 and PowerShell 7 printed and saved `café`, `日本語` and an emoji as UTF-8, with the default code page and without `PYTHONUTF8`. Under `chcp 437` the saved list was still UTF-8 |
| 2 cat redirect and pipe | PASS | `archivey cat a.zip photo.jpg > out.jpg` and `type a.zip \| archivey cat - photo.jpg > out.jpg` wrote the same 267 bytes, including under `chcp 437` |
| 2 files released | PASS | Every format tried could be renamed and deleted after `close()` and after a failed open, including RAR through unrar, a nested ZIP, and a directory. Nothing archivey made stayed in `%TEMP%`. Deleting the directory copy failed only because `readonly.txt` is read-only. The rename succeeded |
| 2 concurrent reads | PASS | 8 threads read different members of a ZIP, a 7z and a RAR. The bytes matched a single-threaded read |
| 2 Ctrl-C during RAR extract | PASS | Twice, exit 130, `interrupted`, destination empty, no UnRAR left, no temporary file |
| 2 kill UnRAR | PASS | Twice, exit 1, `Decompressed content ended after ... expected bytes`. No output file. The short data was not accepted |
| 3 finding 1, LPE=0 | PASS | Dry-run left no scratch. Twice |
| 3 finding 2 | PASS | An injected replace failure and a destination file held open both failed the member and left no `.archivey-tmp-*`. Twice each |
| 3 finding 3, LPE=0 | PASS | The emoji path is 300 UTF-16 units. Extract reported `extracted`. `Path.exists()` was false, and the `\\?\` path held `photo`. Twice. `docs/extracting.md` says other programs may fail to open such a path when long paths are off |
| 3 finding 4 | PASS | The result path and the name on disk were both `notes`. Twice |
| 3 finding 5 | PASS | The old example still fails, as expected. Both results say `extracted`, and one file `readme` holds `TWO`. Current docs say that. Twice |
| 3 finding 6 | PASS | `a` stayed `ONE`, and `A` was blocked. Twice |
| 3 finding 7 | PASS | Streaming and random access both left `B` and `a`. Twice |
| 3 extraction tests | PASS | 1068 passed, 752 skipped, 37.79s |
| 3 link parity | PASS | 1 passed in 19.53s. With `ARCHIVEY_LINK_PARITY_EXAMPLES=5000`, 1 passed in 335.17s. The variable was cleared |
| 4 PR 2248 tests | PASS | `tests/test_extraction.py`: 772 passed, 224 skipped |
| 4 volume junction | PASS | A folder archive and a `Rar.exe -ol` archive both blocked the junction under strict, standard and trusted. The plain file extracted. Twice |
| 4 TAR `.\.` and `.\` | PASS | Both were refused. The destination folder stayed. `ok.txt` extracted. Twice |
| 4 skip twice, `max_entries` | PASS | The second extract finished. Members were `not_overwritten`. Twice |
| 4 PR 2239 tests | PASS | `tests/test_extraction.py`: 767 passed, 311 skipped |
| 4 destination spellings | PASS | `out\L\..` with a symlink, `OUT`, `C:out`, `\out`, the `\\?\` path, a junction used as the destination, a subst drive, and a drive root all kept the files in the folder that was asked for. `\out` is `C:\out` on this machine. Dry-run and the real run agreed on those spellings |
| 4 UNC destination, dry-run | FINDING | Dry-run reported `L` as `extracted`. The real run failed `L` with WinError 5. Twice on `main` and twice on 2239 |
| 4 junction `L\..`, dry-run | FINDING | Dry-run reported `L` as `extracted`. The real run failed `L` because the destination was not empty. Twice on `main` and twice on 2239 |
| 4 exFAT and FAT32 | OBSERVATION | `hello.txt` and a long name extracted. A symlink and a hard link failed with WinError 1. A TAR time of 0 stayed at the extract time. 1980 and 2000 were stored. `docs/extracting.md` says a time the system refuses does not fail the member |
| 4 ReFS | NOT RUN | `diskpart` refused to format a 64 MiB volume as ReFS because the volume was too small |
| 5 harness | PASS | The full realistic harness exited 0. Ratios are in the speed section |
| 5 5000 small ZIP files | OBSERVATION | archivey on `main` took a median 7.993 s. `zipfile` took 1.592 s |
| 5 start-up | OBSERVATION | Medians are in the speed section |
| 5 RAR copy threshold | OBSERVATION | Both routes ran. The numbers are in the speed section |
| 6 first loop, no cryptography | OBSERVATION | 12 runs, no crash. Each run failed `test_a_pipe_pass_over_many_volumes_reads_every_member[solid-hp]` with `PackageNotInstalledError`. Encrypted headers need `[recommended]`, which was not installed |
| 6 second loop, with cryptography | FINDING | 4 runs passed, 676 passed and 1 xfailed. Run 5 took 44 minutes. Three workers died after the 60 second timeout. The test named in the brief, `test_closing_does_not_wait_for_a_source_that_stopped_sending`, passed when run alone. The three ids that crashed were not run alone |

## Findings

Three differences from the docs, or a hang. This report does not change the library.

### 1. A RAR forward test run hung, then three workers died

- What goes wrong: `tests/test_rar_forward.py` under `-n auto` on Python 3.15 usually finished in about 2.5 minutes. The fifth run of the second loop took 2645.39 s. The stack dump from `tests/timeout_stacks.py` printed `Timeout (0:00:58)!` three times. The workers did not exit cleanly. pytest reported `node down: Not properly terminated` for three workers.
- What the docs say: the user docs do not describe the test suite. A hang is a finding in this round, as [`brief.md`](brief.md) says. `docs/formats.md` says archivey reads RAR and runs `unrar` for compressed members.
- Exact output:

```
Timeout (0:00:58)!
Thread 0x00000564 [archivey-unrar-volumes] (most recent call first):
[gw1] node down: Not properly terminated
[gw3] node down: Not properly terminated
[gw0] node down: Not properly terminated
worker 'gw1' crashed while running 'tests/test_rar_forward.py::test_a_pipe_pass_gives_what_the_seekable_pass_gives[wildcard_names__.rar-0.9-one-volume]'
worker 'gw3' crashed while running 'tests/test_rar_forward.py::test_a_pipe_pass_gives_what_the_seekable_pass_gives[many_list_store__.rar-0.9-many-volumes]'
worker 'gw0' crashed while running 'tests/test_rar_forward.py::test_a_pipe_pass_gives_what_the_seekable_pass_gives[stored_solid_member__.rar-0.5-one-volume]'
3 failed, 673 passed, 1 xfailed in 2645.39s (0:44:05)
```

The stack dump in the saved log stops at `src/archivey/internal/backends/rar/rolling.py`. The rest of the dump was not kept. The saved log has no times between the start and the end of run 5. Progress had reached 53% before the first `Timeout` line. After the three workers died, the same run continued to 100%. Where the other time went is unknown. While the run was still going, `UnRAR.exe` was running `p -vp -idq -cfg- -ver -p-` on a temporary volume. After the run, `%TEMP%\archivey-rar-gj1ono3y\v.part000001.rar` (96 bytes) and `%TEMP%\archivey-rar-msdzz66w\v.part000005.rar` (1974 bytes) were still there.

- What it needs: Python 3.15.3, unrar 7.23, `cryptography` installed, four CPU workers busy, and `pytest tests/test_rar_forward.py -q --no-cov -n auto`.
- How many times: once. The four runs before it passed. The run was not repeated after that, because the hang had already used 44 minutes and a further loop was stopped.
- Repro: no small script reproduced this. The command that hung once is the pytest command above. The brief named `test_closing_does_not_wait_for_a_source_that_stopped_sending` as the earlier Windows crash. That test passed on its own before the loop, in 2.49 s. It is not one of the three tests that crashed in run 5. Those three ids were not run alone.

### 2. A dry run reports a symlink as extracted when a UNC destination cannot create it

- What goes wrong: the destination is spelled `\\localhost\C$\...`. `dry_run=True` reports member `L` as `extracted`. The real extract fails `L` with WinError 5. `after.txt` extracts in both runs. Nothing was written outside the destination. No `.archivey-tmp-*` was left.
- What the docs say: `docs/extracting.md` says the dry-run report shows what extracting into the destination as it is now would do, with the path each member would be written to. `docs/cli.md` says `--dry-run` prints the same report as a real extraction.
- Exact output, from the self-contained script:

```
dry [('L', 'extracted'), ('after.txt', 'extracted')]
real [('L', 'failed', "[WinError 5] Access is denied: 'real' -> '\\\\localhost\\C$\\...\\out\\.archivey-tmp-...'"), ('after.txt', 'extracted', None)]
```

- What it needs: Windows, Developer Mode on, a destination already holding a directory symlink `L`, and the destination passed as a `\\localhost\C$` path. The same mismatch happened on `main` and on 2239.
- How many times: the first rechecks used an absolute symlink target, so `L` pointed at `real`. Those runs showed the mismatch twice on `main` and twice on 2239. The script first written in this report made a dangling link: `os.readlink` returned `repro-unc-dangling\out\real` and `(out / "L").exists()` was false. One run of that dangling setup showed the same mismatch. The script below uses `os.symlink("real", ...)`. Two runs from a clean folder showed the same mismatch. In those runs `os.readlink` returned `real` and `(out / "L").exists()` was true.
- Repro:

```python
import io
import os
import tarfile
from pathlib import Path

import archivey

root = Path("repro-unc")
out = root / "out"
(out / "real").mkdir(parents=True)
(out / "real" / "inside.txt").write_text("old\n", encoding="utf-8")
os.symlink("real", str(out / "L"), target_is_directory=True)
archive = root / "a.tar"
with tarfile.open(archive, "w") as tf:
    link = tarfile.TarInfo("L")
    link.type = tarfile.SYMTYPE
    link.linkname = "real"
    tf.addfile(link)
    info = tarfile.TarInfo("after.txt")
    info.size = 5
    tf.addfile(info, io.BytesIO(b"stay\n"))

dest = "\\\\localhost\\C$" + str(out.resolve())[2:]
with archivey.open_archive(archive) as reader:
    dry = reader.extract_all(dest, dry_run=True, overwrite="replace", on_problem="continue")
with archivey.open_archive(archive) as reader:
    real = reader.extract_all(dest, overwrite="replace", on_problem="continue")
assert [r.status for r in dry.results] == [r.status for r in real.results]
```

### 3. A dry run reports a symlink as extracted when the destination is `out\L\..` and `L` is a junction

- What goes wrong: `L` is a junction to `real`. The destination is `out\L\..`. Dry-run reports `L` as `extracted`. The real run fails `L` with `Destination is a directory that is not empty`. `after.txt` extracts. The files stay under `out`. No `.archivey-tmp-*` was left.
- What the docs say: the same dry-run sentences as finding 2. `docs/extracting.md` also says a link that was already in the destination is followed when it stays inside the destination.
- Exact output:

```
dry [('L', 'extracted'), ('after.txt', 'extracted')]
real [('L', 'failed', 'Destination is a directory that is not empty: .../out/L/../L (member=\'L\')'), ('after.txt', 'extracted', None)]
```

- What it needs: Windows, a junction named `L` already in the destination, and the destination spelled `out\L\..`. The same mismatch happened on `main` and on 2239. The symlink spelling of `L` did not show this mismatch.
- How many times: twice from a clean folder on `main` with the script below, and twice more in the earlier recheck on `main` and on 2239.
- Repro:

```python
import io
import subprocess
import tarfile
from pathlib import Path

import archivey

root = Path("repro-junc")
out = root / "out"
(out / "real").mkdir(parents=True)
(out / "real" / "inside.txt").write_text("old\n", encoding="utf-8")
subprocess.run(["cmd", "/c", "mklink", "/J", str(out / "L"), str(out / "real")], check=True)
archive = root / "a.tar"
with tarfile.open(archive, "w") as tf:
    link = tarfile.TarInfo("L")
    link.type = tarfile.SYMTYPE
    link.linkname = "real"
    tf.addfile(link)
    info = tarfile.TarInfo("after.txt")
    info.size = 5
    tf.addfile(info, io.BytesIO(b"stay\n"))

dest = str(out / "L" / "..")
with archivey.open_archive(archive) as reader:
    dry = reader.extract_all(dest, dry_run=True, overwrite="replace", on_problem="continue")
with archivey.open_archive(archive) as reader:
    real = reader.extract_all(dest, overwrite="replace", on_problem="continue")
assert [r.status for r in dry.results] == [r.status for r in real.results]
```

## Speed

The machine is virtual. Each timed comparison below is the median of 5 runs, alternating the order. The harness command was run once. Its own timing already alternates archivey with the peer and takes the median.

### Harness, `main`, against the 0.6.2 Linux ratios

`benchmarks/RESULTS.md` gives the 0.6.2 ratios from an `ubuntu-24.04` runner. This run is Windows. A case is listed as much worse when the Windows ratio is at least 1.25 times the Linux ratio.

| Case | Windows archivey | Windows ratio | Linux 0.6.2 ratio |
|---|---:|---:|---:|
| `gzip_read_all` | 55.6 ms | 0.99× | 1.07× |
| `tar_read_all` | 11.4 ms | 2.58× | 2.64× |
| `tarbz2_read_all_accel_off` | 249.6 ms | 1.10× | 1.18× |
| `targz_read_all_accel_off` | 27.9 ms | 1.74× | 1.76× |
| `zip_extract` | 143.8 ms | 3.22× | 2.27× |
| `zip_read_all` | 27.8 ms | 1.90× | 2.08× |
| `rar_many_open_list` | 293.9 ms | 2.11× | 2.29× |
| `rar_nonsolid_open_list` | 31.4 ms | 2.26× | 2.61× |
| `rar_open_list` | 3.3 ms | 16.63× | 11.04× |
| `sevenzip_many_open_list` | 139.9 ms | 1.55× | 1.61× |
| `sevenzip_nonsolid_open_list` | 22.0 ms | 1.42× | 1.58× |
| `sevenzip_open_list` | 2.6 ms | 3.13× | 2.93× |
| `tar_open_list` | 4.6 ms | 2.81× | 1.91× |
| `zip_open_list` | 2.1 ms | 9.61× | 9.37× |

Much worse on Windows by that 1.25 rule: `zip_extract` (3.22× against 2.27×), `rar_open_list` (16.63× against 11.04×) and `tar_open_list` (2.81× against 1.91×). `rar_open_list` lists a 366-byte archive, so the ratio is a gap of a few milliseconds. The harness also printed `zip_read_all_accel_on` at 5.010 s and `targz_read_all_accel_on` at 8.61×. Those accelerator rows are not in the 0.6.2 table. `.Z` cases were skipped because `ncompress` was not installed. The harness left `%TEMP%\archivey-bench-tqwddh68` with `ladder` and `realistic` inside.

### 5000 small files

| Tool | Median | Samples, seconds |
|---|---:|---|
| archivey `main` | 7.993 s | 8.082, 7.993, 8.027, 7.930, 7.904 |
| `zipfile` | 1.592 s | 1.724, 1.592, 1.627, 1.506, 1.516 |
| `tar.exe` | 1.077 s | 1.237, 1.035, 1.050, 1.077, 1.082 |
| 7-Zip | 1.434 s | 1.504, 1.374, 1.434, 1.482, 1.349 |
| archivey 0.6.2 | 8.204 s | 8.345, 8.138, 8.244, 8.204, 8.127 |
| archivey 2239 | 7.833 s | 8.216, 7.710, 7.833, 7.797, 7.927 |

archivey was about 5 times `zipfile`. A profile of one extract on `main` took 10.8 s under cProfile. The largest internal times were `nt.rename` 1.876 s for 5000 calls, `nt.open` 0.949 s, closing the file 0.553 s, `nt.lstat` 0.552 s, `nt._getfinalpathname` 0.461 s, `nt.utime` 0.346 s and `nt.chmod` 0.305 s. `_resolve_parent_within` took 1.604 s cumulative.

### Start-up

| Command | 0.7.0.dev2 median | 0.6.2 median |
|---|---:|---:|
| `archivey --version` | 459.6 ms | 629.0 ms |
| `archivey list` of a tiny ZIP | 594.4 ms | 625.0 ms |

### RAR copy threshold

`_SYNTHETIC_IN_PLACE_THRESHOLD` was set to 0 (read the original) or `1 << 62` (copy to a temporary archive). `SpoolLimits(max_bytes=None)`. The members are compressed text. Unpacked sizes are 8, 64 and 256 MiB. Packed sizes were about 1.6, 10.6 and 38.4 MiB, all under 64 MiB. A further member of 480 MiB packed to 70.7 MiB, over 64 MiB.

| Member | Alone, original | Alone, copy | After 20000 tiny members, original | After 20000, copy |
|---|---:|---:|---:|---:|
| 8 MiB | 0.061 s | 0.076 s | 0.851 s | 0.810 s |
| 64 MiB | 0.327 s | 0.353 s | 1.186 s | 1.142 s |
| 256 MiB | 1.230 s | 1.237 s | 1.974 s | 1.944 s |
| 480 MiB, packed 70.7 MiB | 2.147 s | 2.221 s | not run | not run |

Command lines confirmed the routes. Threshold 0 ran `unrar p ...` on the original `.rar`. The large threshold ran `unrar p ...` on `%TEMP%\archivey-rar-....rar`.

On this machine the copy was a little slower when the member was read alone, and a little faster after 20000 tiny members, including the member packed over 64 MiB. The gap was under 0.1 s except for the cold first sample. 64 MiB is not a sharp cutoff here. The 480 MiB member was not timed after 20000 tiny members.

## Observations

`uv tool install archivey-cli` on this machine picked Python 3.15 and failed while building `lz4`. The install page says archivey needs Python 3.11 or later. It does not say `uv tool install` pins a Python.

Python 3.15.3 installed `archivey` alone. `archivey[recommended]` did not, because `lz4` and `inflate64` had no wheel and the machine has no MSVC. The install page says releases are tested on Windows with 3.11 and 3.15. It also says `bzip3` has no wheel for 3.15. It does not say `[recommended]` fails to install on 3.15 without a compiler.

A PyInstaller onefile build needed archivey's submodules collected, then the plugin packages and their metadata, before an `.rpm` and a `.dmg` opened. The docs do not describe a frozen program.

`tar.exe` crashed on a tree with non-English names, twice, and wrote empty archives. That is the Windows tar, not archivey.

7-Zip extracted the DMG fixture's `hello.txt` as an empty file. archivey wrote `hello dmg`. The other compared hashes matched.

On exFAT and FAT32, creating a symlink or a hard link failed with WinError 1. A modification time of 1970 stayed at the extract time. 1980-01-01 was stored 8 hours off UTC on those volumes. NTFS stored 1970.

The benchmark harness left a folder in `%TEMP%`.

The first part 6 loop failed one header-encrypted test because `cryptography` was missing. That matches the docs: encrypted headers need `[recommended]`.

## Not run

- Explorer's ZIP. The shell copy did not finish a complete archive. A working Explorer "Compressed (zipped) folder" would make it runnable.
- ReFS. The 64 MiB virtual disk was too small for `diskpart` to format as ReFS. A larger volume would make the extract runnable.
- The 480 MiB RAR member after 20000 tiny members. The other RAR timings were run.
- A second reproduction of the part 6 hang. The first hang took 44 minutes, and the loop was stopped after that.
- The three test ids that crashed in that hang, run alone. The loop was stopped, and those ids were not run by themselves.
- `.Z` in the benchmark harness. `ncompress` was not installed in the repo venv. Part 2 did list and extract a `.Z` fixture with the TestPyPI packages.
- `fsutil fsinfo volumeinfo C:` needs elevation. `Get-Volume` reported NTFS.
