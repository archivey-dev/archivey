"""usage: trial.py <repo tree for samples>   (run in a fresh environment, cwd elsewhere)"""
import sys, io, zipfile, importlib.metadata as md
from pathlib import Path
import archivey
T=Path(sys.argv[1])/"tests/fixtures"; E=T/"external"
have={d.metadata["Name"].lower() for d in md.distributions()}
print(sys.version.split()[0], sys.platform, "archivey", archivey.__version__, sorted(h for h in have if h.startswith("archivey")))
S={"archivey-package-formats":[T/"rpm/payload-gzip.rpm",T/"deb/hello-xz.deb",T/"cpio/gnu-newc.cpio",T/"ar/gnu.a",E/"xar_bsdtar/gzip.xar",E/"cab_libarchive/test_read_format_cab_3.cab",T/"makeself/gzip-2.2.0.run"],
"archivey-legacy-formats":[E/"lha_lhasa/lha_unix114i_h2_subdir.lzh",E/"arj_310/method1.arj",E/"arj_310/sfx_junior"],
"archivey-disk-images":[T/"squashfs/gzip.sqfs"]}
bad=0
for pkg,files in S.items():
    for f in files:
        try:
            with archivey.open_archive(f) as r:
                n=0
                for m in r.members():
                    n+=1
                    if m.is_file: r.read(m)
            got=f"read {n}"
        except archivey.PackageNotInstalledError as e: got="needs: "+str(e)
        want="read" if pkg in have else "pip install "+pkg
        if pkg=="archivey-disk-images" and pkg not in have and got.startswith("read"): want="read"
        ok=want in got; bad+=not ok
        print("ok " if ok else "BAD",f.name,got[:170])
b=io.BytesIO(); z=zipfile.ZipFile(b,"w"); z.writestr("a.txt","hi"); z.close(); b.seek(0)
assert archivey.open_archive(b).read("a.txt")==b"hi"
print("FAILED" if bad else "ALL OK"); sys.exit(bool(bad))
