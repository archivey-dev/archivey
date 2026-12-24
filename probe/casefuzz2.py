"""Throwaway: extraction on a case-ignoring folder against a case-keeping one."""
import collections, io, logging, os, random, shutil, sys, tarfile, time, traceback
from pathlib import Path
from archivey import ExtractionPolicy as P, open_archive
from archivey.types import OverwritePolicy as O
logging.disable(logging.CRITICAL)
CS, CI, N, SEED = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
NAMES = ["a", "A", "b", "B", "B/x", "b/X", "s/x", "S/X", "s/x/y", "S/x/Y", "s", "S", "é", "e\u0301", "É"]
SYM = ["a", "A", "b", "x", "../x", "a/..", ".", "B/x"]
def gen(r):
    specs, files = [], []
    for i in range(r.randint(2, 6)):
        n = r.choice(NAMES); k = r.choice(["file", "file", "dir", "sym", "hard"])
        if k == "hard" and not files: k = "file"
        if k == "file": specs.append((k, n, f"f{i}".encode())); files.append(n)
        elif k == "dir": specs.append((k, n, None))
        elif k == "sym": specs.append((k, n, r.choice(SYM)))
        else: specs.append((k, n, r.choice(files)))
    return specs
def tar(specs):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w", format=tarfile.PAX_FORMAT) as t:
        for k, n, p in specs:
            i = tarfile.TarInfo(n)
            if k == "file": i.size = len(p); t.addfile(i, io.BytesIO(p)); continue
            i.mode = 0o755
            i.type = {"dir": tarfile.DIRTYPE, "sym": tarfile.SYMTYPE, "hard": tarfile.LNKTYPE}[k]
            if k != "dir": i.linkname = p
            t.addfile(i)
    return b.getvalue()
def setup(d, caller):
    d.mkdir()
    if caller:
        (d / "B").mkdir(); (d / "B" / "keep").write_text("caller"); (d / "A").write_text("caller"); (d / "S").symlink_to("B")
def tree(d):
    out = {}
    for root, ds, fs in os.walk(d):
        for n in ds + fs:
            p = Path(root) / n; rel = p.relative_to(d).as_posix()
            out[rel] = ("link", os.readlink(p)) if p.is_symlink() else ("dir",) if p.is_dir() else ("file", p.read_bytes())
    return out
def run(data, real, dest, pol, ov, streaming):
    with open_archive(io.BytesIO(data), streaming=streaming) as rd:
        rep = rd.extract_all(dest, overwrite=ov, policy=pol, on_problem="continue")
    return [(r.member.type.name, r.member.name, r.status.name, None if r.path is None else r.path.relative_to(dest).as_posix()) for r in rep.results], tree(real)
def untrue(res, specs, dest, tr):
    """Results that say EXTRACTED for content that is not at their path."""
    bad = []
    by = collections.Counter()
    for (kind, name, status, path), (k, n, p) in zip(res, specs):
        if status != "EXTRACTED" or path is None: continue
        q = dest / path
        if not os.path.lexists(q): bad.append(("gone", name)); continue
        if k == "file" and (q.is_symlink() or not q.is_file() or q.read_bytes() != p): bad.append(("other content", name))
        if k == "dir" and not q.is_dir(): bad.append(("not a dir", name))
        if k == "sym" and not q.is_symlink(): bad.append(("not a link", name))
        if k != "dir" : by[path] += 1
        if path not in tr: bad.append(("spelling", name))
    return bad
r = random.Random(SEED); counts = collections.Counter(); ex = collections.defaultdict(list); t0 = time.time()
for n in range(N):
    specs = gen(r); data = tar(specs); ov = r.choice(list(O)); pol = r.choice(list(P)); caller = r.random() < .8; streaming = r.random() < .4
    ctx = (specs, pol.name, ov.name, "caller" if caller else "", "stream" if streaming else "")
    dirs = [CS / f"s{n}", CI / f"i{n}", CI / f"j{n}"]
    for d in dirs: setup(d, caller)
    alias = CI / f"J{n}"
    got = []
    for real, dest in [(dirs[0], dirs[0]), (dirs[1], dirs[1]), (dirs[2], alias)]:
        try: got.append(run(data, real, dest, pol, ov, streaming))
        except Exception as e: got.append((type(e).__name__ + ": " + str(e)[:90], None))
    def note(what, *extra):
        key = (what, pol.name, ov.name); counts[key] += 1
        if len(ex[what]) < 4 or (len(specs) < len(ex[what][-1][0][0])): ex[what].append((ctx, *extra)); ex[what].sort(key=lambda x: len(x[0][0])); del ex[what][4:]
    counts[("runs", pol.name, ov.name)] += 1
    for which, g in zip(["case-keeping", "case-ignoring", "alias dest"], got):
        if g[1] is None: note("raised on " + which, g[0])
    if got[1][1] is not None and got[2][1] is not None and got[1] != got[2]: note("dest spelled OUT differs from out", got[1][0], got[2][0])
    if got[0][1] is not None and got[1][1] is not None:
        b0 = untrue(got[0][0], specs, dirs[0], got[0][1]); b1 = untrue(got[1][0], specs, dirs[1], got[1][1])
        for kind in {k for k, _ in b0}: note(f"report untrue on case-keeping: {kind}", got[0][0])
        for kind in {k for k, _ in b1} - {k for k, _ in b0}: note(f"report untrue only on case-ignoring: {kind}", got[1][0], got[1][1])
        if not caller and pol is not P.TRUSTED:
            if [x[2] for x in got[0][0]] != [x[2] for x in got[1][0]]: note("statuses differ between disks", [x[2:] for x in got[0][0]], [x[2:] for x in got[1][0]])
            elif got[0] != got[1]: note("paths or tree differ between disks", got[0], got[1])
    for d in dirs: shutil.rmtree(d, ignore_errors=True)
print("seconds", round(time.time() - t0))
for k, v in sorted(counts.items()): print(v, *k, sep=" | ")
for w, l in ex.items():
    print("\n##", w)
    for e in l: print("  ", *e, sep="\n     ")
