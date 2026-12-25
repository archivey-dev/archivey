# archivey-package-formats

Reads software packages and installers with
[archivey](https://pypi.org/project/archivey/), the Python library for reading,
streaming and safely extracting archives:

- RPM packages (`.rpm`)
- Debian packages (`.deb`, `.udeb`), and ar archives (`.a`, `.lib`)
- CPIO archives (`.cpio`)
- macOS installer packages (`.pkg`, `.mpkg`, `.xip`) and XAR archives (`.xar`)
- Microsoft cabinets (`.cab`)
- makeself installers (`.run`)

```bash
pip install archivey-package-formats
```

That installs archivey too, and archivey finds the package by itself, so there is
nothing to import or register. The `archivey` command comes with it
(`archivey list hello-2.12-1.x86_64.rpm`, `archivey extract hello-2.12-1.x86_64.rpm`).

```python
import archivey

with archivey.open_archive("hello-2.12-1.x86_64.rpm") as rpm:
    for member in rpm:
        print(member.name)
```

Before Python 3.14, a package compressed with Zstandard, as Fedora's and Ubuntu's are,
also needs `pip install backports.zstd`. `pip install "archivey[recommended]"` brings
that, this package and archivey's other optional parts. Where a call takes a format, use
`archivey_package_formats.RPM`, `AR`, `CAB`, `CPIO`, `DEB`, `MAKESELF`, `PKG` or `XAR`.
`RpmExtra`, `DebExtra` and the other classes beside them have the keys the readers add
to the archive's `extra`.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/#packages-and-installers) says
what is supported.
