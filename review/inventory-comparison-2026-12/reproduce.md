# Reproduce the consumer comparison

Use a clone with both PR histories. Each tree exports the same package name.
Run each in a separate process from a scratch directory. The application
snapshots used here are pinned even if the PRs have since changed.

```sh
git fetch origin refs/pull/2066/head refs/pull/2069/head
work=$(mktemp -d)
for rev in 5cbeb41e 3943a166 97546d6 c607a3d3; do
    mkdir "$work/$rev"
    git archive "$rev" examples/archive-inventory |
        tar -x -C "$work/$rev" --strip-components=2
done
cd "$work"
uv venv --python 3.12 v
uv pip install --python v/bin/python archivey==0.6.0 jsonschema mypy==2.4.1
```

## Scan and compare

Save the following as `probe.py` in that scratch directory. This tests the
scanner and comparison functions in memory. The pipe fixture refuses seeks.
The tuple fields are name, type, finality flag and presence of a digest.
The two schemas use different finality fields.

```python
import io
import stat
import struct
import tarfile
import zipfile
from importlib.util import find_spec
from pathlib import Path


class Pipe(io.BytesIO):
    def seekable(self):
        return False

    def seek(self, *args):
        raise io.UnsupportedOperation()

    def tell(self):
        raise io.UnsupportedOperation()


if find_spec("archive_inventory.scanner"):
    from archive_inventory.scanner import scan_archive as scan
    from archive_inventory.compare import compare_inventories

    def compare(a, b):
        return compare_inventories(a, b).status

    def show(i):
        print(i.completeness.status, [
            (ascii(e.name), e.member_type, e.is_current_final, bool(e.observed.sha256))
            for e in i.entries
        ])
else:
    from archive_inventory.scan import scan
    from archive_inventory.compare import compare as diff

    def compare(a, b):
        return diff(a, b, content_only=True)["status"]

    def show(i):
        print(i["status"], [
            (ascii(e["name"]), e["type"], e["metadata_final"], bool(e["content"]["sha256"]))
            for e in i["members"]
        ])


for name in ("empty", "a", "b"):
    path = Path(name + ".tar")
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tf:
        if name != "empty":
            entry = tarfile.TarInfo("caf" + ("\udce9" if name == "a" else "?") + ".txt")
            entry.size = 3
            tf.addfile(entry, io.BytesIO(b"abc"))
    show(scan(path))
print(compare(scan(Path("a.tar")), scan(Path("b.tar"))))
show(scan(Pipe(Path("b.tar").read_bytes()[:1024])))

buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("live", b"hi")
    link = zipfile.ZipInfo("link")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    z.writestr(link, b"live")
raw = buf.getvalue()
offset = raw.index(b"PK\x01\x02")
length = 46 + len(b"live")  # first directory record, no extras or comment
end = bytearray(raw[-22:])
struct.pack_into("<HHI", end, 8, 1, 1, length)
for data in (raw, raw[:offset], raw[:offset + length] + end):
    show(scan(Pipe(data)))
```

```sh
for rev in 5cbeb41e 3943a166 97546d6 c607a3d3; do
    echo "$rev"
    PYTHONPATH="$rev/src" v/bin/python probe.py
done
```

## Try to use a provisional predicate

```sh
for rev in 3943a166 c607a3d3; do
    if [ "$rev" = 3943a166 ]; then
        echo 'from pipe_api import Observation as Item' > bad.py
    else
        echo 'from api_prototypes import ProvisionalMember as Item' > bad.py
    fi
    cat >> bad.py <<'PY'
def check(m: Item) -> bool:
    if m.is_file and m.is_current:
        return True
    return False
PY
    MYPYPATH="$rev/examples:$rev/experiments:$rev/src" \
        v/bin/mypy --strict --follow-imports=silent bad.py || echo "Inspect diagnostics above"
done
```

Expect two `attr-defined` errors for #2066 and no errors for #2069. In a
future design both invalid predicates should fail. Check the actual codes.

## Timing protocol

Use #2069's `benchmarks/bench.py` 10k ZIP and TAR.GZ fixtures and
`_bench_archivey_raw_stream` versus `_bench_stdlib_zip` or `_bench_stdlib_tar`.
In a fresh process with tracing initially off, disable `tracemalloc.start`
for three pairs per format. Alternate the first implementation in each
pair starting with stdlib. Check 10,000 entries and compare median `scan_ms`.
Restore tracing and run one pair per format. Run hashes and output
equivalence checks outside timing when extending this experiment.
