# archivey-legacy-formats

Reads formats from the 1980s and 1990s with
[archivey](https://pypi.org/project/archivey/), the Python library for reading,
streaming and safely extracting archives:

- LHA and LZH archives (`.lzh`, `.lha`)
- ARJ archives (`.arj`), password-protected and split into volumes too
- Unix `compress` files (`.Z`), and TAR and other archives inside them (`.tar.Z`)
- files that old ZIP archives store with Shrink, Reduce, Implode or PKWARE's DCL Implode

```bash
pip install archivey-legacy-formats
```

```python
import archivey

with archivey.open_archive("gcc-1.42.tar.Z") as tar:
    for member in tar:
        print(member.name)
```

There is nothing to import or register: archivey finds the package when it is installed.
`pip install "archivey[recommended]"` brings it too. Where a call takes a format, use
`archivey_legacy_formats.LHA`, `.ARJ` or `.Z`.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/) says what is supported.
