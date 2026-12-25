# archivey-dmg

Reads Apple disk images (`.dmg`) with [archivey](https://pypi.org/project/archivey/),
the Python library for reading, streaming and safely extracting archives. It works on
Linux, Windows and macOS, and needs no `hdiutil`, no mounting and no administrator
rights:

- images with an HFS+, HFSX or APFS volume
- every compression `hdiutil` writes: ADC, zlib, bzip2, LZFSE and xz
- password-protected images

```bash
pip install archivey-dmg
```

That installs archivey too, and archivey finds the package by itself, so there is
nothing to import or register. The `archivey` command comes with it
(`archivey list app.dmg`, `archivey extract app.dmg`).

```python
import archivey

with archivey.open_archive("app.dmg") as image:
    for member in image:
        print(member.name)
```

A password-protected image also needs `pip install cryptography`, and its password:
`archivey.open_archive("secret.dmg", password="...")`. `pip install
"archivey[recommended]"` brings that, this package and archivey's other optional parts.
Where a call takes a format, use `archivey_dmg.DMG`. `archivey_dmg.DmgExtra` has the
keys the reader adds to a member's and the archive's `extra`.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/#disk-images) says what is
supported.
