# archivey-legacy-formats

Reads formats from the 1980s and 1990s with
[archivey](https://pypi.org/project/archivey/), the Python library for reading,
streaming and safely extracting archives:

- LHA and LZH archives (`.lzh`, `.lha`)
- ARJ archives (`.arj`), password-protected and split into volumes too
- Zoo archives (`.zoo`)
- Unix `compress` files (`.Z`), and TAR and other archives inside them (`.tar.Z`)
- files that old ZIP archives store with Shrink, Reduce, Implode or PKWARE's DCL Implode

```bash
pip install archivey-legacy-formats
```

That installs archivey too, and nothing else is needed: archivey finds the package by
itself, so there is nothing to import or register. The `archivey` command comes with it
(`archivey list gcc-1.42.tar.Z`, `archivey extract gcc-1.42.tar.Z`).

```python
import archivey

with archivey.open_archive("gcc-1.42.tar.Z") as tar:
    for member in tar:
        print(member.name)
```

`pip install "archivey[recommended]"` brings this package and archivey's other optional
parts. Where a call takes a format, use `archivey_legacy_formats.LHA`, `.ARJ`, `.ZOO` or
`.Z`.
`LhaExtra`, `ArjExtra` and `ZooExtra`, beside them, have the keys the readers add to a member's
`extra`.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/) says what is supported.
