# archivey-disk-images

Reads disc and filesystem images with [archivey](https://pypi.org/project/archivey/),
the Python library for reading, streaming and safely extracting archives:

- CD and DVD images (`.iso`), in ISO 9660 with Joliet and Rock Ridge names, or in UDF
- raw CD images (`.bin`), with or without their `.cue` sheet
- SquashFS images (`.squashfs`, `.sqfs`), such as a `.snap` package

```bash
pip install archivey-disk-images
```

That installs archivey too, and archivey finds the package by itself, so there is
nothing to import or register. The `archivey` command comes with it
(`archivey list debian-12.iso`, `archivey extract debian-12.iso`).

```python
import archivey

with archivey.open_archive("debian-12.iso") as image:
    for member in image:
        print(member.name)
```

A SquashFS image may need more, depending on how it was compressed:
`archivey-compressors` for LZO, `archivey-compressors` and `lz4` for LZ4, and
`backports.zstd` for Zstandard before Python 3.14. LZO is read 20 to 30 times faster
with `archivey-speedups`. `pip install "archivey[recommended]"` brings those, this package
and archivey's other optional parts. Where a call takes a format, use
`archivey_disk_images.ISO` or `.SQUASHFS`. `IsoExtra` and `SquashfsExtra`, beside them,
have the keys the readers add to `extra`.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/) says what is supported.
