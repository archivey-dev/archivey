## 1. Reader

- [x] 1.1 `tar/multivolume.py`: find the `V` / `M` headers each later volume of a GNU `tar -M` set opens with, check each `M` against the bytes before it, and refuse a missing first, middle or last volume and a POSIX-format set
- [x] 1.2 `volumes.py`: `ConcatenatedFile` drops a given number of bytes from the start of each volume; a joined list or split-part set that is such a set is stitched and read as one file

## 2. Tests

- [x] 2.1 `tests/test_tar_multivolume.py` over sets GNU tar 1.35 wrote (`tests/fixtures/external/tar_multivolume_gnu/`): spanning members, a long name, a label, cuts on a member boundary and after a header, the end marker split; missing, reordered and foreign volumes; streams and split-part names

## 3. Docs

- [x] 3.1 `docs/formats.md`, `docs/opening.md`, `CHANGELOG.md`, the TAR handbook §6

## 4. Archive

- [x] 4.1 `openspec archive read-gnu-tar-multivolume-sets --yes`
