# archivey-package-formats

Reads RPM packages with [archivey](https://pypi.org/project/archivey/), the Python
library for reading, streaming and safely extracting archives.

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
Fedora's packages need before Python 3.14. Use `archivey_package_formats.RPM` where a
call takes a format.

It is released together with archivey, under the same version number. The [formats
page](https://archivey-dev.github.io/archivey/formats/#rpm) says what is supported.
