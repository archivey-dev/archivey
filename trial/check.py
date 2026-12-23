"""usage: trial.py <repo tree for samples>   (run in a fresh environment, cwd elsewhere)"""
import sys, io, zipfile, importlib.metadata as md
from pathlib import Path
import archivey
T=Path(sys.argv[1])/"tests/fixtures"; E=T/"external"
have={d.metadata["Name"].lower() for d in md.distributions()}
print(sys.version.split()[0], sys.platform, "archivey", archivey.__version__, sorted(h for h in have if h.startswith("archivey")))
PF,LF,DI,DM,CO=("archivey-package-formats","archivey-legacy-formats","archivey-disk-images","archivey-dmg","archivey-compressors")
C=E/"dmg_hdiutil"
S=[(f,(PF,)) for f in (T/"rpm/payload-gzip.rpm",T/"deb/hello-xz.deb",T/"cpio/gnu-newc.cpio",T/"ar/gnu.a",E/"xar_bsdtar/gzip.xar",E/"cab_libarchive/test_read_format_cab_3.cab",T/"makeself/gzip-2.2.0.run")]
S+=[(f,(LF,)) for f in (E/"lha_lhasa/lha_unix114i_h2_subdir.lzh",E/"arj_310/method1.arj",E/"arj_310/sfx_junior")]
S+=[(T/"squashfs/gzip.sqfs",(DI,)),(T/"squashfs/lz4.sqfs",(DI,CO,"lz4")),(T/"squashfs/lzo.sqfs",(DI,CO))]
S+=[(f,(DM,)) for f in (C/"hfs-UDZO.dmg",C/"hfs-ULFO.dmg",C/"hfs-ULMO.dmg",C/"apfs-UDBZ.dmg",C/"hfs-UDCO.dmg")]
S+=[(E/"lzop/files.tar.lzo",(CO,)),(E/"lzop/text.txt.lzo",(CO,)),(E/"bzip3/files.tar.bz3",(CO,"bzip3")),(T/"sevenzip/lz4.7z",(CO,"lz4"))]
bad=0
for f,needs in S:
    lacks=[n for n in needs if n not in have]
    try:
        with archivey.open_archive(f) as r:
            n=0
            for m in r.members():
                n+=1
                if m.is_file: r.read(m)
        got=f"read {n}"
    except archivey.PackageNotInstalledError as e: got="needs: "+str(e)
    ok=got.startswith("read") if not lacks else "pip install" in got and lacks[0] in got
    bad+=not ok
    print("ok " if ok else "BAD",f.name,got[:200])
b=io.BytesIO(); z=zipfile.ZipFile(b,"w"); z.writestr("a.txt","hi"); z.close(); b.seek(0)
assert archivey.open_archive(b).read("a.txt")==b"hi"
print("FAILED" if bad else "ALL OK"); sys.exit(bool(bad))
