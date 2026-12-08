# How ZIP writers replace a member, and which copy readers take (2026-12-07)

Why: the rule for which copy of a duplicate name is current (`is_current`, the copy the
central directory lists last) and the order `MEMBER_NAME_DUPLICATE` pairs copies in
(listing order). Asked by davi on PR 1980.

Tools: Info-ZIP zip 3.0, 7-Zip 23.01, OpenJDK jar, Python zipfile, bsdtar (libarchive),
unzip 6.0. Method: build each archive with the tool, then list its local headers (data
order) and central directory entries by offset; for a directory out of data order,
rewrite the central directory records of a Python-written ZIP in another order.

## Replacing a.txt in a normal ZIP
| Writer | What it does |
| --- | --- |
| Info-ZIP `zip` (also `-g`) | Rewrites the archive; one copy, old data gone |
| 7-Zip `u` | Rewrites; one copy |
| jar `uf` | Rewrites; one copy |
| bsdtar `-r` | Refuses (no append for ZIP) |
| Python `ZipFile(mode="a")` | Appends a second copy after the old data and after the old directory entry (old stays listed) |

## Directory out of data order (crafted)
- No duplicates (data a,b,c; directory c,a,b): Info-ZIP rewrites in directory order
  (orders become equal); 7-Zip refuses (E_NOTIMPL); jar rewrites in data order; Python
  appends a second a.txt, last in both orders.
- Duplicates (data FIRST, b, SECOND; directory SECOND, b, FIRST): Info-ZIP replaces the
  FIRST directory match (SECOND) and keeps FIRST last, so every reader still reads
  FIRST: the update is lost. 7-Zip refuses (duplicate filename). jar fails, file
  unchanged. Python appends a third copy, last in both orders.

## Which copy readers take (duplicates, directory out of data order)
| Reader | Takes |
| --- | --- |
| unzip, 7-Zip, Java jar, Python zipfile | Last in the directory (FIRST) |
| bsdtar (streams local headers) | Last in data (SECOND) |
| archivey (file) | Last in the directory (FIRST), is_current |

## Conclusion
The only writer that leaves two copies (append-style, Python) puts the newer copy last
in both data and directory, so last-wins picks the newest whichever order you use. Data
order and directory order disagree on duplicates only in crafted files; there the
directory-based readers (the majority, and the ones that read the file the way the
format says) take the copy last in the directory. archivey's is_current already follows
that.
