import io, os, shutil, subprocess, sys, tarfile, tempfile
from pathlib import Path
import archivey

def tar(path, kind):
    with tarfile.open(path, "w") as tf:
        if kind == "hardlink":
            i = tarfile.TarInfo("h"); i.size = 1; tf.addfile(i, io.BytesIO(b"h"))
        m = tarfile.TarInfo("L")
        if kind == "symlink": m.type = tarfile.SYMTYPE; m.linkname = "real"; tf.addfile(m)
        elif kind == "hardlink": m.type = tarfile.LNKTYPE; m.linkname = "h"; tf.addfile(m)
        elif kind == "dir": m.type = tarfile.DIRTYPE; tf.addfile(m)
        elif kind == "file": m.size = 1; tf.addfile(m, io.BytesIO(b"f"))
        if kind == "under":
            m = tarfile.TarInfo("L/x"); m.size = 1; tf.addfile(m, io.BytesIO(b"u"))

def kindof(p):
    try: st = os.lstat(p)
    except OSError as e: return type(e).__name__
    if os.path.islink(p): return "symlink"
    if os.path.isjunction(p): return "junction"
    return "dir" if os.path.isdir(p) else "file"

for link in ("junction", "symlink"):
  for full in (True, False):
    for kind in ("symlink", "hardlink", "dir", "file", "under"):
      for overwrite in ("error", "skip", "replace", "rename"):
        for spelling in ("plain", "through", "unc"):
            root = Path(tempfile.mkdtemp()); out = root / "out"; (out / "real").mkdir(parents=True)
            if full: (out / "real" / "inside.txt").write_text("old")
            if link == "junction":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(out/"L"), str(out/"real")], check=True, stdout=subprocess.DEVNULL)
            else: os.symlink("real", out/"L", target_is_directory=True)
            a = root / "a.tar"; tar(a, kind)
            dest = {"plain": str(out), "through": str(out/"L"/".."), "unc": "\\\\localhost\\C$" + str(out)[2:]}[spelling]
            r = []
            for dry in (True, False):
                with archivey.open_archive(a) as reader:
                    try: r.append([(x.status.value, str(x.error)[:110] if x.error else None) for x in reader.extract_all(dest, dry_run=dry, overwrite=overwrite, on_problem="continue").results])
                    except Exception as e: r.append(repr(e)[:150])
            same = [x[0] if isinstance(x, tuple) else x for x in r[0]] == [x[0] if isinstance(x, tuple) else x for x in r[1]]
            print("OK  " if same else "DIFF", link, "full" if full else "empty", kind, overwrite, spelling, "| L now", kindof(out/"L"), "real", sorted(os.listdir(out/"real")), "|", r[1] if same else r, flush=True)
            shutil.rmtree(root, ignore_errors=True)
