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

```python
import archivey

with archivey.open_archive("hello-2.12-1.x86_64.rpm") as rpm:
    for member in rpm:
        print(member.name)
```

There is nothing to import or register: archivey finds the package when it is installed.
`pip install "archivey[recommended]"` brings it too, with the Zstandard support that
Fedora's packages need before Python 3.14. Where a call takes a format, use
`archivey_package_formats.RPM`, `AR`, `CAB`, `CPIO`, `DEB`, `MAKESELF`, `PKG` or `XAR`.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/#packages-and-installers) says
what is supported.
