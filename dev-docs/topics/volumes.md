# Archives in several files

**In one minute.** There are two kinds of set. Some tools cut a finished file into
slices (`x.7z.001`, `x.tar.gz.part01`), and archivey joins them and reads the result as
the file it was. Others write volumes that know their place (RAR, ARJ, CAB, `tar -M`),
and the format's reader walks from one to the next. Give any part, and archivey finds
the others beside it, or give the list. A set with a part missing must never look like a
whole archive. `internal/volumes.py` has the names and the joining. Users read
[`docs/opening.md`](../../docs/opening.md#what-you-can-open).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/` change only together with it. Everything else on
this page describes how it works today and may change. What RAR, ARJ
and CAB volumes hold is on [`rar.md`](../formats/rar.md), [`arj.md`](../formats/arj.md)
and [`cab.md`](../formats/cab.md), and a set behind
URLs is on [`remote-archives.md`](remote-archives.md).

| Guarantee | Why |
| --- | --- |
| The path of any part opens the whole set, as one archive with `info.is_multivolume` | People double-click the part they see first |
| A list of paths, files or `OpenFile`s opens as a set in the order given | The parts can be in different folders, or have no names |
| **A set of slices is read as the file that was cut**, in any format. A set named `.partN` is read under the name without it, so `x.tar.gz.part01` is a `.tar.gz` | `split` and download sites cut any file, and the slices mean nothing alone |
| **Missing parts are not passed over.** In a set of slices or a `zip -s` set, a gap in the numbers, and a later part without the first, raise `TruncatedError` with the names of the missing ones before anything is read. A set of RAR, ARJ or CAB volumes opens, lists the members of the volumes that are there, and then raises `TruncatedError`. A missing last part shows when the reading gets there, if the format can tell | A slice means nothing without the ones before it, while a volume has headers of its own. Numbers say nothing about how many there should be. A `.gz` cut between two of its members ends like a whole one, and then nobody can tell |
| A lone first part is read as the start of its file: the members it holds, and then the error for a cut archive | It may be all that is left. A whole file that is only named like a part then just opens |
| Parts that are named after two sets, in one list, raise `ArchiveyUsageError` with both names | `alpha.zip.001` and `beta.zip.002` count 1, 2, and would give bytes of neither |
| Streams in a list, and names that are no parts, open only as a format that has volumes (7z, RAR, ZIP, ARJ, CAB, or a `tar -M` set) | Nothing says that they are one file, and joining two archives would hide the second |
| **A part that archivey found by itself is not read through a symbolic link:** `OpenError`. The path that the caller gave may be one, and so may the paths in a list | In a shared folder, someone could plant `x.part2.rar` as a link to a file that only the caller can read |
| `discover_volumes=False` opens no other file than the one named, and then `detect_format()` looks at that file only | For a folder where others can write. A hard link cannot be told from a file |
| A self-extracting program that holds no archive itself leads to the first volume beside it (`x.exe` with `x.7z.001`). Two possible sets raise `UnsupportedFeatureError` | 7-Zip and WinRAR write them so. Choosing one would be a guess |

## 1. The names

| Scheme | Example | Joined how |
| --- | --- | --- |
| Numbered | `x.7z.001`, `x.zip.001`, `x.exe.001` | Slices |
| Split | `x.tar.gz.part01`, `x.iso.part1` (any extension, number at the end) | Slices |
| `zip -s` | `x.zip` with `x.z01` | Slices, the `.zip` last |
| RAR, new | `x.part1.rar`, `x.part1.sfx` | Volumes |
| RAR and ARJ, old | `x.rar` with `x.r00`, `x.arj` with `x.a01`, `x.exe` with `x.r00` | Volumes |
| CAB | Any names ending in `.cab`: each cabinet's header names its neighbours | Volumes |

A numbered set must count from 1, a split one from 1 or 0 (`split -d`). A set from 0
whose part 0 is gone looks like one that counts from 1, so it is joined, and fails as
damaged.

**Two files for one number** (`q.part2.rar` and `q.part02.rar`, or another case): the
one spelled like the name that was opened, as `unrar` and 7-Zip choose. It never depends
on the order in which the folder lists them.

**A list is checked by names only.** All parts that have a number must be in one scheme
and have the same base, whatever the case. `x.rar`, `x.exe` and `x.sfx` are the first
volume of a set that goes on with `x.r00`, and are refused beside any other parts. One
exception: an `.exe` or `.sfx` passes beside a numbered set, as the stub 7-Zip writes.
Any other name with no number passes, and switches the check for gaps off. A list with a
stream in it is not checked. `x.part1.rar` can be a new name or the first volume of an
old set, and the other names in the list decide.

**A part read alone.** With discovery on, a later part is refused by its name, unless
`format=` says how to read it: any format for a split part, one other than ZIP and 7z
for a numbered one. With discovery off, `x.zip.002` is still refused as a slice of a
ZIP, and any other part is read as the file it is, under its own name.

**When a joined TAR has no end marker**, the walk raises `TruncatedError` with the last
part's name. For a single file that is only a diagnostic. In a set it most likely means
that a part is missing.

## 2. `tar -M`

GNU tar starts each volume after the first with a label, if there is one, and a header
that says which member goes on and from where. archivey drops these and reads the rest
as one TAR. Each such header is checked when the members are listed: it must name the
member it falls in, and its offset and size must add up to that member's size. A set
that fails raises `TruncatedError` with the volume. Two whole archives in a list
(`a.tar`, `b.tar`) have no such header and are refused with `UnsupportedFeatureError`,
and so is a set in GNU tar's POSIX variant.

What the check cannot see, and GNU tar cannot either: a missing volume that began and
ended exactly between two members, or that was followed only by members without data.
Labels close that gap, since they carry the number of the volume. The rules for sparse
members and for volumes that begin inside a header, with the measurements behind them,
are in [`tar.md`](../formats/tar.md) (the row on GNU `tar -M` sets).

## 3. Decisions

- **Links are refused, not followed**
  ([`threat-model.md`](../threat-model.md#volume-discovery-trusts-the-folder)). The
  check is made once, when the part is found. Someone who can swap the file afterwards
  is not stopped.
- **A lone first part is read** (maintainer, 2026-12-20). Refusing it by its name also
  refused whole files with such a name.
- **Remote folders are never searched** (maintainer, 2026-11-11).

## 4. Verify

```bash
./scripts/test.sh tests/test_volumes.py tests/test_split_parts.py \
    tests/test_tar_multivolume.py tests/test_volume_missing_part.py \
    tests/test_rar_volume_gaps.py tests/test_rar_missing_last_volume.py \
    packages/archivey-package-formats/tests/test_cab_sets.py
```
