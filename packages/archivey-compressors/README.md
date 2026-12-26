# archivey-compressors

Reads more compression formats with [archivey](https://pypi.org/project/archivey/), the
Python library for reading, streaming and safely extracting archives:

| Format | Files | Also install |
|---|---|---|
| lzop | `.lzo`, `.tar.lzo` | nothing |
| Snappy, in its framing format | `.sz` | nothing |
| LZ4 | `.lz4`, `.tar.lz4` | `lz4` |
| Firefox's mozlz4 | `.jsonlz4`, `.mozlz4` | `lz4` |
| Brotli | `.br`, `.tar.br` | `brotli` |
| bzip3 | `.bz3`, `.tar.bz3` | `bzip3` |

Each one opens as a single file, or as the archive inside it. 7z archives that hold LZ4
or Brotli data need this package too.

```bash
pip install archivey-compressors lz4 brotli
```

That installs archivey too, and archivey finds the package by itself, so there is
nothing to import or register. Leave out the libraries whose formats you do not read.
The `archivey` command comes with it (`archivey list backup.tar.lz4`,
`archivey extract backup.tar.lz4`).

```python
import archivey

with archivey.open_archive("backup.tar.lz4") as tar:
    for member in tar:
        print(member.name)
```

`pip install "archivey[recommended]"` brings this package, `lz4`,
archivey-speedups, which reads Brotli without `brotli` and makes lzop and Snappy faster,
and archivey's other optional parts. bzip3
is apart: `pip install "archivey[bzip3]"`.

Where a call takes a format, use `archivey_compressors.LZ4`, `.MOZLZ4`, `.BROTLI`,
`.LZOP`, `.BZIP3` or `.SNAPPY`. `archivey_compressors.LzopExtra` has the key a `.lzo`
file adds to its member's `extra`.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/) says what is supported.
