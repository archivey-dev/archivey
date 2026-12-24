# Guessing the encoding of legacy member names

**Date:** 2026-12-11, revised 2026-12-22 for `fallback_encoding="auto"`. **Status:**
shipped as an opt-in; the rules are in `openspec/specs/archive-reading/spec.md`, "Guess
an undeclared name encoding on request". **Code:**
`src/archivey/internal/name_encoding.py`. **Scripts:**
[`scripts/investigations/name_encoding/`](../../scripts/investigations/name_encoding/)

## Answer

A likelihood model with a rule against early decisions, with no dependency. On archives
built from Wikipedia file names it gets 98% to 99% of CJK names, 88% of German and 74%
of French names right, with a wrong guess in 0.0% to 0.3% of archives, and it never
guesses on ASCII or UTF-8 names. On 267 real archives it guesses wrong in 2 (one
archive, as found and stored again). No established package comes near that wrong-guess
rate: the best one, chardet, is wrong in 3% to 34% of the built archives per language.

It is opt-in because a wrong guess looks like a right name (DR-1), while the default's
cp437 text or escapes are visibly wrong.

The scorer is not what limits the result. The evidence rule is. A reader of a pipe
must name each member before it reads the next, and design rule DR-5 says a file and
a pipe give the same names. So the first name is decided alone. That costs up to 17
points of "every name right" against a decision from all names.

A caller who can read the archive twice gets that back: list it, then open it again with
the codec most of its names were guessed in (`docs/opening.md`). On the real archives
that is 229 fully right instead of 182. The alternative, holding a directory's name
until the first file after it is met, gives 221 in one read. It is not built: ZIP and
TAR readers would have to look ahead one header on a pipe, in the code that also handles
damage, limits and salvage.

## Real archives

267 archives from archive.org whose names are not UTF-8 and whose right text is known:
the ZIP Unicode Path field gives it, or the archive's names were UTF-8 and were stored
again in a legacy code page of their language. They hold 38,012 names. Most are
Japanese, then Korean, Chinese and Western European. The names are not in the
repository.

| Model | every name right | archives with a wrong guess | the same, directories wait |
|---|---|---|---|
| First version (below) | 175 | 7 | 227 right, 5 wrong |
| **Shipped** | 182 | 2 | 221 right, 0 wrong |

What the first version got wrong, and the change that fixed each:

- **Japanese names stored as GBK** by a Chinese Windows read as other Chinese text. The
  Japanese table now also scores GBK, which holds the kana and most kanji.
- **One German word in 30 names** (`dreißig…`, cp437) switched the archive to cp1250.
  The evidence counted the same word 30 times. Now each word counts once per archive.
- **`ausführen` as `ausfьhren`.** An ASCII letter beside a letter of another script now
  costs a single-byte codec 3 nats.
- **One accented letter, alone or repeated**, no longer gives a single-byte codec any
  margin: two different high bytes are needed.
- **Greek names in capitals** read as lower-case Cyrillic (KOI8) or Hebrew. Capitals are
  now scored as their lower case, at one cost per name. This came from the built
  archives.

The archive still wrong names its first folder `「ゆ」/`, which cp775 reads as `üuéõüv/`.

These rules also cost right answers. A few very large archives have one non-ASCII word
in all of their names (`REØHD` in 25,000 names): the first version guessed those right
from one repeated letter, and the shipped one leaves them to the default. By names, not
archives, the shipped model is therefore well behind there (14,847 against 37,844).

## The built corpus

- The names are file names that people uploaded to each language's Wikipedia, and
  article titles with an extension where a wiki has no uploads.
- An archive is 1, 3 or 10 names drawn at random from one language. 40% get a root
  directory, whose name is a random article title. A real root directory is related
  to its files; a random one is harder.
- Each (language, code page, size) cell has 150 test archives, so one archive is 0.7
  points in Table 3.
- The character tables in the model come from article titles. The test names are
  uploaded file names, or titles that the tables never saw. The archives at even
  positions tuned the constants. The numbers below are from the archives at odd
  positions.

## The approaches

1. **cp437 always.** ZIP's default.
2. **Alphabet score on the first name** (branch `prototype/legacy-name-scoring`). It
   scores the first legacy name against per-codec alphabets and uses that codec for
   the archive. Its code ran unchanged.
3. **Share of the 1000 most frequent characters, CJK only** (draft PR 1663). A strict
   decode per candidate, then the share of characters in a top-1000 list, a 0.5
   threshold and a 0.15 margin. The scorer is written again from its `design.md`. It
   runs twice: on all names at once (its best case), and on the names met so far (its
   own evidence rule).
4. **chardet 7.7.0, charset-normalizer 3.5.3, faust-cchardet.** Each gets all
   legacy names of the archive joined by newlines, which is their best case.
5. **Likelihood model** (this one). Three evidence rules: names in order (what
   ships), names in order with directories waiting for a file, and all names at once.

## Results

Table 1. Archives with every name right % / archives with a wrong guess %.

| Approach | ja | ko | zh | de | fr | UTF-8, one name cut: guessed % | ASCII / UTF-8 names handed over directly: wrong % | µs per archive |
|---|---|---|---|---|---|---|---|---|
| cp437 always (today) | 0 / 0.0 | 0 / 0.0 | 0 / 0.0 | 64 / 0.0 | 46 / 0.0 | 0.0 | never handed over | 0 |
| alphabet score, first name only (`prototype/legacy-name-scoring`) | 84 / 13.3 | 99 / 0.4 | 93 / 3.3 | 94 / 2.4 | 88 / 2.9 | 8.8 | 0.0 / 31.4 | 25 |
| top-1000 share, CJK only (PR 1663's scorer), all names at once | 98 / 0.1 | 99 / 0.0 | 96 / 0.1 | 64 / 0.1 | 46 / 0.0 | 0.2 | 0.0 / 13.0 | 45 |
| top-1000 share, CJK only (PR 1663's scorer), names in order | 94 / 0.7 | 96 / 0.0 | 83 / 2.0 | 64 / 0.2 | 46 / 0.0 | 0.2 | never handed over | 233 |
| chardet 7.7.0, all names at once | 66 / 34.0 | 94 / 6.0 | 97 / 3.4 | 91 / 8.6 | 86 / 13.6 | 21.7 | 0.0 / 0.0 | 1315 |
| charset-normalizer 3.5.3, all names at once | 81 / 19.2 | 94 / 6.2 | 80 / 18.9 | 51 / 49.0 | 41 / 58.7 | 62.9 | 0.0 / 0.2 | 450 |
| faust-cchardet 3.2.0 (uchardet), all names at once | 19 / 39.9 | 67 / 31.6 | 83 / 15.1 | 42 / 67.4 | 60 / 40.1 | 25.9 | 0.0 / 0.0 | 80 |
| **likelihood, names in order (this change)** | 93 / 0.3 | 97 / 0.0 | 93 / 0.1 | 70 / 0.0 | 51 / 0.2 | 0.0 | never handed over | 318 |
| likelihood, names in order, directories wait for a file | 97 / 0.3 | 98 / 0.0 | 97 / 0.0 | 78 / 0.0 | 56 / 0.2 | 0.0 | never handed over | 271 |
| likelihood, all names at once | 98 / 0.0 | 94 / 0.0 | 97 / 0.0 | 86 / 0.0 | 68 / 0.0 | 0.0 | never handed over | 393 |

How to read Table 1:

- *Every name right* counts an archive when each name's text is the truth. It does
  not matter which codec gave the text, so "cp437 always" scores on German names that
  were stored as cp437.
- *Wrong guess* counts an archive when a guessed codec gave some name a text that is
  not the truth. The cp437 fallback is not a guess.
- *UTF-8, one name cut*: all names are valid UTF-8 except one that a field length cut
  in the middle of a character. The right result is no guess.
- *Handed over directly*: the detector gets names that archivey never gives it,
  because valid UTF-8 wins first. This shows what happens if a later change loses
  that gate. The packages are safe here. The two earlier scorers are not.
- *µs per archive* is the scorer only, on archives of the five languages.

Table 2. Names right %, same sets.

| Approach | ja | ko | zh | de | fr |
|---|---|---|---|---|---|
| cp437 always (today) | 0 | 0 | 0 | 66 | 48 |
| alphabet score, first name only (`prototype/legacy-name-scoring`) | 84 | 99 | 92 | 95 | 89 |
| top-1000 share, CJK only (PR 1663's scorer), all names at once | 99 | 100 | 99 | 66 | 48 |
| top-1000 share, CJK only (PR 1663's scorer), names in order | 98 | 99 | 95 | 66 | 48 |
| chardet 7.7.0, all names at once | 74 | 94 | 98 | 95 | 92 |
| charset-normalizer 3.5.3, all names at once | 92 | 99 | 91 | 70 | 56 |
| faust-cchardet 3.2.0 (uchardet), all names at once | 23 | 71 | 90 | 41 | 57 |
| **likelihood, names in order (this change)** | 98 | 99 | 98 | 88 | 74 |
| likelihood, names in order, directories wait for a file | 99 | 99 | 99 | 89 | 75 |
| likelihood, all names at once | 99 | 96 | 99 | 92 | 80 |

Table 1 is hard on a rule that decides in order: one wrong first name fails the
archive. Table 2 shows that the rest of the names are then right.

Table 3. By code page and number of files (every name right % / wrong guess %).

| Names | files | proto | pr1663-all | pr1663-order | chardet | charset-normalizer | cchardet | archivey | archivey-dirs | archivey-all |
|---|---|---|---|---|---|---|---|---|---|---|
| de cp1252 | 1 | 89 / 2.0 | 0 / 0.0 | 0 / 0.0 | 93 / 6.7 | 67 / 33.3 | 87 / 12.7 | 12 / 0.0 | 38 / 0.0 | 29 / 0.0 |
| de cp1252 | 3 | 91 / 1.3 | 0 / 0.7 | 0 / 0.7 | 91 / 8.7 | 64 / 36.0 | 85 / 14.7 | 10 / 0.0 | 33 / 0.0 | 63 / 0.0 |
| de cp1252 | 10 | 89 / 0.7 | 0 / 0.0 | 0 / 0.0 | 98 / 2.0 | 77 / 22.7 | 82 / 18.0 | 13 / 0.0 | 31 / 0.0 | 86 / 0.0 |
| de cp437 | 1 | 99 / 0.7 | 100 / 0.0 | 100 / 0.0 | 86 / 14.0 | 17 / 82.7 | 35 / 86.7 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| de cp437 | 3 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 | 93 / 7.3 | 44 / 56.0 | 19 / 98.0 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| de cp437 | 10 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 | 95 / 4.7 | 57 / 43.3 | 11 / 96.7 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| de cp850 | 1 | 97 / 1.3 | 99 / 0.7 | 99 / 0.7 | 85 / 15.3 | 23 / 76.7 | 29 / 88.0 | 99 / 0.0 | 100 / 0.0 | 99 / 0.0 |
| de cp850 | 3 | 92 / 4.7 | 93 / 0.0 | 93 / 0.0 | 87 / 13.3 | 47 / 53.3 | 21 / 95.3 | 96 / 0.0 | 97 / 0.0 | 95 / 0.0 |
| de cp850 | 10 | 87 / 10.7 | 88 / 0.0 | 87 / 0.7 | 95 / 5.3 | 63 / 36.7 | 9 / 96.7 | 98 / 0.0 | 99 / 0.0 | 100 / 0.0 |
| fr cp1252 | 1 | 85 / 0.0 | 0 / 0.0 | 0 / 0.0 | 91 / 8.7 | 63 / 37.3 | 85 / 12.7 | 7 / 0.0 | 18 / 0.0 | 8 / 0.0 |
| fr cp1252 | 3 | 83 / 0.0 | 0 / 0.0 | 0 / 0.0 | 93 / 7.3 | 56 / 44.0 | 80 / 20.0 | 5 / 1.3 | 16 / 1.3 | 33 / 0.0 |
| fr cp1252 | 10 | 83 / 0.7 | 0 / 0.0 | 0 / 0.0 | 90 / 10.0 | 46 / 54.0 | 75 / 24.7 | 3 / 0.0 | 11 / 0.0 | 77 / 0.0 |
| fr cp850 | 1 | 98 / 0.7 | 98 / 0.0 | 98 / 0.0 | 81 / 19.3 | 17 / 83.3 | 64 / 37.3 | 98 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| fr cp850 | 3 | 91 / 6.0 | 91 / 0.0 | 91 / 0.0 | 81 / 19.3 | 27 / 73.3 | 39 / 61.3 | 93 / 0.0 | 94 / 0.0 | 93 / 0.0 |
| fr cp850 | 10 | 87 / 10.0 | 88 / 0.0 | 88 / 0.0 | 83 / 16.7 | 40 / 60.0 | 16 / 84.7 | 99 / 0.0 | 99 / 0.0 | 98 / 0.0 |
| ja cp932 | 1 | 99 / 1.3 | 99 / 0.0 | 96 / 0.0 | 73 / 26.7 | 72 / 28.0 | 23 / 4.7 | 99 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| ja cp932 | 3 | 99 / 0.7 | 99 / 0.0 | 95 / 0.0 | 87 / 13.3 | 89 / 10.7 | 23 / 4.7 | 99 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| ja cp932 | 10 | 97 / 0.7 | 100 / 0.0 | 94 / 0.0 | 97 / 3.3 | 98 / 1.3 | 26 / 6.7 | 97 / 0.0 | 99 / 0.0 | 100 / 0.0 |
| ja euc_jp | 1 | 74 / 21.3 | 95 / 0.7 | 91 / 0.7 | 37 / 62.7 | 41 / 58.7 | 11 / 82.7 | 87 / 0.0 | 94 / 0.0 | 91 / 0.0 |
| ja euc_jp | 3 | 63 / 31.3 | 97 / 0.0 | 92 / 3.3 | 43 / 56.7 | 85 / 15.3 | 14 / 78.0 | 86 / 0.7 | 94 / 0.7 | 99 / 0.0 |
| ja euc_jp | 10 | 73 / 24.7 | 99 / 0.0 | 93 / 0.0 | 59 / 41.3 | 99 / 1.3 | 20 / 62.7 | 87 / 1.3 | 95 / 1.3 | 98 / 0.0 |
| ko cp949 | 1 | 99 / 0.0 | 97 / 0.0 | 96 / 0.0 | 96 / 4.0 | 82 / 18.0 | 53 / 45.3 | 96 / 0.0 | 97 / 0.0 | 93 / 0.0 |
| ko cp949 | 3 | 99 / 1.3 | 100 / 0.0 | 97 / 0.0 | 92 / 8.0 | 99 / 0.7 | 73 / 25.3 | 97 / 0.0 | 100 / 0.0 | 95 / 0.0 |
| ko cp949 | 10 | 99 / 0.0 | 100 / 0.0 | 97 / 0.0 | 94 / 6.0 | 100 / 0.0 | 75 / 24.0 | 97 / 0.0 | 98 / 0.0 | 96 / 0.0 |
| zh-hans gbk | 1 | 91 / 6.0 | 88 / 0.7 | 83 / 2.7 | 95 / 4.7 | 45 / 54.7 | 42 / 56.7 | 93 / 0.0 | 97 / 0.0 | 92 / 0.0 |
| zh-hans gbk | 3 | 94 / 4.0 | 99 / 0.0 | 84 / 4.0 | 97 / 3.3 | 86 / 14.0 | 87 / 9.3 | 93 / 0.0 | 98 / 0.0 | 100 / 0.0 |
| zh-hans gbk | 10 | 91 / 8.0 | 99 / 0.0 | 83 / 5.3 | 99 / 0.7 | 97 / 2.0 | 89 / 10.7 | 90 / 0.7 | 95 / 0.0 | 100 / 0.0 |
| zh-hant big5 | 1 | 94 / 0.7 | 93 / 0.0 | 84 / 0.0 | 90 / 10.0 | 71 / 28.7 | 89 / 6.0 | 94 / 0.0 | 96 / 0.0 | 93 / 0.0 |
| zh-hant big5 | 3 | 95 / 0.0 | 99 / 0.0 | 84 / 0.0 | 99 / 1.3 | 87 / 12.7 | 93 / 6.0 | 93 / 0.0 | 98 / 0.0 | 99 / 0.0 |
| zh-hant big5 | 10 | 93 / 1.3 | 100 / 0.0 | 83 / 0.0 | 99 / 0.7 | 96 / 1.3 | 97 / 2.0 | 95 / 0.0 | 98 / 0.0 | 100 / 0.0 |

Table 4. Three names of 1 to 4 characters and an extension (every name right % /
wrong guess %).

| Names | proto | pr1663-all | pr1663-order | chardet | charset-normalizer | cchardet | archivey | archivey-dirs | archivey-all |
|---|---|---|---|---|---|---|---|---|---|
| ja cp932 | 90 / 5.3 | 100 / 0.0 | 79 / 0.0 | 87 / 12.7 | 71 / 28.7 | 23 / 4.7 | 93 / 0.0 | 93 / 0.0 | 100 / 0.0 |
| ja euc_jp | 49 / 36.0 | 95 / 0.0 | 70 / 4.7 | 46 / 54.0 | 42 / 58.0 | 16 / 66.7 | 63 / 3.3 | 63 / 3.3 | 92 / 0.0 |
| ko cp949 | 99 / 0.7 | 100 / 0.0 | 95 / 0.0 | 95 / 4.7 | 99 / 0.7 | 71 / 20.7 | 94 / 0.0 | 94 / 0.0 | 99 / 0.0 |
| zh-hans gbk | 76 / 16.0 | 95 / 0.0 | 65 / 3.3 | 92 / 8.0 | 41 / 58.7 | 30 / 58.7 | 75 / 0.0 | 75 / 0.0 | 100 / 0.0 |
| zh-hant big5 | 90 / 5.3 | 96 / 0.0 | 65 / 2.0 | 97 / 3.3 | 55 / 44.7 | 68 / 10.7 | 80 / 0.0 | 80 / 0.0 | 100 / 0.0 |

<details>
<summary>Table 5. More code-page families, 1, 3 and 10 files pooled</summary>

| Names | proto | pr1663-all | pr1663-order | chardet | charset-normalizer | cchardet | archivey | archivey-dirs | archivey-all |
|---|---|---|---|---|---|---|---|---|---|
| ar cp1256 | 0 / 15.8 | 0 / 0.2 | 0 / 0.4 | 98 / 1.8 | 92 / 8.4 | 99 / 0.7 | 99 / 0.2 | 100 / 0.0 | 100 / 0.0 |
| ar cp720 | 0 / 98.7 | 0 / 0.2 | 0 / 0.4 | 100 / 0.0 | 92 / 7.8 | 0 / 83.1 | 97 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| be cp1251 | 0 / 10.0 | 0 / 0.2 | 0 / 0.2 | 99 / 1.3 | 96 / 4.2 | 98 / 0.4 | 97 / 0.0 | 98 / 0.0 | 99 / 0.0 |
| bg cp1251 | 0 / 13.3 | 0 / 0.2 | 0 / 0.2 | 97 / 3.3 | 82 / 18.0 | 100 / 0.0 | 95 / 0.0 | 96 / 0.0 | 97 / 0.0 |
| bg cp866 | 99 / 0.0 | 0 / 0.0 | 0 / 0.9 | 99 / 1.1 | 93 / 7.1 | 93 / 4.2 | 85 / 0.2 | 90 / 0.2 | 95 / 0.0 |
| ca cp1252 | 58 / 2.0 | 0 / 0.0 | 0 / 0.0 | 72 / 28.2 | 31 / 68.9 | 72 / 28.0 | 12 / 0.4 | 24 / 0.4 | 45 / 0.2 |
| ca cp850 | 85 / 9.6 | 88 / 1.1 | 87 / 2.4 | 60 / 40.0 | 50 / 50.4 | 16 / 87.8 | 95 / 0.2 | 95 / 0.2 | 97 / 0.0 |
| cs cp1250 | 5 / 34.2 | 0 / 0.0 | 0 / 0.2 | 90 / 10.4 | 84 / 16.0 | 91 / 9.3 | 22 / 0.4 | 33 / 0.4 | 48 / 0.0 |
| cs cp852 | 11 / 28.2 | 11 / 0.7 | 11 / 2.4 | 86 / 13.8 | 38 / 61.6 | 89 / 10.7 | 63 / 0.7 | 70 / 0.7 | 81 / 0.0 |
| da cp1252 | 90 / 0.4 | 0 / 0.0 | 0 / 0.0 | 88 / 12.4 | 28 / 72.4 | 72 / 26.9 | 9 / 0.2 | 24 / 0.2 | 50 / 0.0 |
| da cp850 | 25 / 25.3 | 25 / 0.2 | 25 / 0.2 | 81 / 19.3 | 20 / 80.0 | 66 / 35.1 | 62 / 0.0 | 71 / 0.0 | 84 / 0.0 |
| el cp1253 | 0 / 9.1 | 0 / 0.0 | 0 / 0.2 | 94 / 6.2 | 79 / 21.1 | 97 / 3.1 | 90 / 1.6 | 93 / 1.6 | 94 / 0.0 |
| el cp737 | 0 / 93.6 | 0 / 0.0 | 0 / 1.1 | 95 / 5.1 | 87 / 12.4 | 97 / 2.9 | 87 / 0.4 | 90 / 0.4 | 93 / 0.4 |
| es cp1252 | 80 / 1.1 | 0 / 0.2 | 0 / 0.2 | 92 / 8.2 | 57 / 43.3 | 87 / 12.4 | 8 / 0.0 | 27 / 0.0 | 47 / 0.0 |
| es cp850 | 84 / 13.6 | 84 / 0.2 | 84 / 0.2 | 81 / 18.9 | 48 / 51.8 | 49 / 51.6 | 94 / 0.4 | 95 / 0.4 | 93 / 0.0 |
| et cp1257 | 38 / 21.1 | 0 / 0.0 | 0 / 0.0 | 73 / 26.9 | 20 / 80.4 | 72 / 26.0 | 7 / 2.2 | 19 / 2.2 | 43 / 0.4 |
| et cp775 | 22 / 57.1 | 22 / 0.2 | 22 / 0.4 | 65 / 35.1 | 46 / 54.2 | 7 / 92.2 | 49 / 0.7 | 54 / 0.7 | 65 / 0.0 |
| fa cp1256 | 0 / 22.9 | 0 / 0.0 | 0 / 1.3 | 90 / 10.4 | 66 / 23.6 | 46 / 45.3 | 92 / 0.2 | 94 / 0.2 | 95 / 0.0 |
| fi cp1252 | 78 / 1.6 | 0 / 0.0 | 0 / 0.2 | 96 / 4.0 | 44 / 56.0 | 88 / 11.1 | 19 / 0.2 | 35 / 0.2 | 55 / 0.0 |
| fi cp850 | 96 / 1.6 | 96 / 0.4 | 95 / 0.7 | 96 / 3.6 | 10 / 89.8 | 11 / 92.7 | 99 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| he cp1255 | 0 / 8.7 | 0 / 0.0 | 0 / 0.0 | 95 / 4.7 | 52 / 47.6 | 98 / 1.6 | 79 / 0.0 | 88 / 0.0 | 88 / 0.0 |
| he cp862 | 0 / 93.1 | 0 / 0.0 | 0 / 0.4 | 99 / 1.1 | 58 / 41.6 | 100 / 0.0 | 93 / 0.0 | 97 / 0.0 | 94 / 0.0 |
| hr cp1250 | 1 / 52.9 | 0 / 0.0 | 0 / 0.2 | 93 / 7.3 | 82 / 17.8 | 85 / 15.1 | 7 / 0.4 | 21 / 0.4 | 48 / 0.0 |
| hr cp852 | 0 / 49.6 | 0 / 0.0 | 0 / 0.2 | 84 / 15.3 | 36 / 64.2 | 86 / 13.6 | 26 / 0.4 | 45 / 0.4 | 66 / 0.0 |
| hu cp1250 | 39 / 21.8 | 0 / 0.0 | 0 / 0.2 | 98 / 1.8 | 79 / 21.1 | 99 / 1.1 | 41 / 0.0 | 52 / 0.0 | 65 / 0.0 |
| hu cp852 | 46 / 38.9 | 46 / 0.0 | 46 / 0.0 | 97 / 2.9 | 35 / 64.7 | 32 / 67.6 | 78 / 0.0 | 80 / 0.0 | 80 / 0.0 |
| is cp1252 | 52 / 2.2 | 0 / 0.0 | 0 / 0.0 | 92 / 7.8 | 18 / 81.8 | 24 / 72.7 | 28 / 0.2 | 40 / 0.2 | 55 / 0.0 |
| is cp850 | 19 / 35.3 | 20 / 0.4 | 20 / 1.8 | 89 / 10.7 | 22 / 78.0 | 11 / 89.3 | 78 / 0.4 | 84 / 0.4 | 83 / 0.0 |
| it cp1252 | 41 / 1.6 | 0 / 0.0 | 0 / 0.0 | 60 / 40.2 | 28 / 72.0 | 38 / 60.0 | 1 / 0.4 | 12 / 0.4 | 29 / 0.0 |
| it cp850 | 85 / 8.4 | 87 / 0.0 | 87 / 0.0 | 62 / 38.0 | 30 / 70.2 | 27 / 91.3 | 94 / 0.7 | 95 / 0.7 | 96 / 0.0 |
| lt cp1257 | 2 / 34.9 | 0 / 0.0 | 0 / 0.0 | 89 / 11.1 | 28 / 71.8 | 86 / 12.9 | 14 / 3.3 | 29 / 3.3 | 48 / 0.4 |
| lt cp775 | 2 / 44.2 | 2 / 0.0 | 2 / 0.0 | 90 / 9.8 | 74 / 25.8 | 2 / 98.0 | 40 / 1.1 | 58 / 1.1 | 76 / 0.4 |
| lv cp1257 | 1 / 63.1 | 0 / 0.0 | 0 / 0.2 | 95 / 5.3 | 14 / 85.8 | 92 / 7.8 | 19 / 0.7 | 35 / 0.7 | 55 / 0.0 |
| lv cp775 | 0 / 51.3 | 0 / 0.0 | 0 / 0.0 | 95 / 5.3 | 70 / 30.2 | 0 / 96.4 | 27 / 0.2 | 50 / 0.2 | 69 / 0.0 |
| nl cp1252 | 64 / 2.4 | 0 / 0.0 | 0 / 0.0 | 79 / 20.7 | 49 / 50.9 | 45 / 54.0 | 6 / 0.9 | 15 / 0.9 | 32 / 0.0 |
| nl cp850 | 80 / 11.8 | 82 / 0.2 | 82 / 0.7 | 67 / 33.3 | 30 / 70.2 | 23 / 81.6 | 92 / 0.4 | 93 / 0.4 | 95 / 0.2 |
| no cp1252 | 88 / 0.9 | 0 / 0.0 | 0 / 0.0 | 85 / 14.9 | 23 / 77.1 | 64 / 34.2 | 6 / 0.7 | 19 / 0.7 | 42 / 0.2 |
| no cp850 | 23 / 22.7 | 23 / 0.2 | 23 / 0.2 | 77 / 22.7 | 21 / 79.3 | 57 / 43.6 | 52 / 0.2 | 62 / 0.2 | 75 / 0.0 |
| pl cp1250 | 5 / 42.0 | 0 / 0.2 | 0 / 0.7 | 96 / 4.2 | 72 / 28.2 | 79 / 20.2 | 27 / 0.2 | 49 / 0.2 | 72 / 0.0 |
| pl cp852 | 8 / 60.9 | 8 / 0.0 | 8 / 0.7 | 84 / 15.6 | 50 / 49.6 | 69 / 30.0 | 35 / 0.2 | 50 / 0.2 | 71 / 0.0 |
| pt cp1252 | 51 / 2.2 | 0 / 0.0 | 0 / 0.0 | 91 / 8.7 | 38 / 62.0 | 89 / 10.4 | 6 / 0.4 | 20 / 0.4 | 29 / 0.2 |
| pt cp850 | 39 / 33.3 | 40 / 0.0 | 40 / 0.2 | 86 / 13.8 | 46 / 53.8 | 20 / 80.0 | 82 / 0.0 | 86 / 0.0 | 84 / 0.0 |
| ro cp1250 | 10 / 17.3 | 0 / 0.0 | 0 / 0.0 | 88 / 12.4 | 77 / 22.7 | 66 / 32.7 | 6 / 0.0 | 17 / 0.0 | 11 / 0.0 |
| ro cp852 | 3 / 26.4 | 9 / 0.2 | 9 / 0.2 | 56 / 44.2 | 56 / 43.6 | 31 / 68.7 | 33 / 0.4 | 42 / 0.2 | 38 / 0.0 |
| ru cp1251 | 0 / 13.3 | 0 / 0.0 | 0 / 0.2 | 98 / 2.4 | 91 / 8.2 | 100 / 0.2 | 96 / 0.0 | 98 / 0.0 | 99 / 0.0 |
| ru cp866 | 99 / 0.0 | 0 / 0.0 | 0 / 0.2 | 99 / 0.9 | 97 / 2.7 | 100 / 0.0 | 93 / 0.0 | 98 / 0.0 | 97 / 0.0 |
| ru koi8_r | 0 / 14.7 | 0 / 0.0 | 0 / 0.4 | 99 / 0.9 | 81 / 18.2 | 99 / 1.3 | 97 / 0.0 | 98 / 0.0 | 98 / 0.0 |
| sk cp1250 | 11 / 30.0 | 0 / 0.0 | 0 / 0.0 | 86 / 14.2 | 76 / 23.6 | 89 / 10.9 | 20 / 0.9 | 33 / 0.9 | 54 / 0.0 |
| sk cp852 | 18 / 38.0 | 18 / 0.0 | 18 / 0.2 | 81 / 19.3 | 28 / 72.4 | 85 / 15.1 | 55 / 0.7 | 64 / 0.7 | 75 / 0.0 |
| sl cp1250 | 3 / 57.6 | 0 / 0.9 | 0 / 1.3 | 92 / 8.0 | 86 / 13.8 | 88 / 12.2 | 11 / 0.9 | 24 / 0.9 | 47 / 0.2 |
| sl cp852 | 3 / 64.0 | 3 / 0.0 | 3 / 0.2 | 84 / 16.2 | 25 / 74.9 | 80 / 20.2 | 15 / 0.7 | 33 / 0.7 | 64 / 0.0 |
| sr cp1251 | 0 / 17.1 | 0 / 0.0 | 0 / 0.0 | 96 / 4.4 | 83 / 16.7 | 99 / 0.2 | 94 / 0.0 | 96 / 0.0 | 97 / 0.0 |
| sr cp855 | 0 / 6.2 | 0 / 0.0 | 0 / 0.4 | 99 / 0.7 | 92 / 8.0 | 94 / 4.9 | 98 / 0.0 | 99 / 0.0 | 100 / 0.0 |
| sv cp1252 | 88 / 0.2 | 0 / 0.0 | 0 / 0.0 | 93 / 6.9 | 44 / 56.4 | 87 / 12.4 | 18 / 0.2 | 40 / 0.2 | 64 / 0.0 |
| sv cp850 | 90 / 6.2 | 91 / 0.0 | 91 / 0.0 | 85 / 15.1 | 23 / 76.9 | 16 / 87.1 | 98 / 0.2 | 98 / 0.2 | 99 / 0.0 |
| th cp874 | 0 / 26.7 | 0 / 0.7 | 0 / 4.9 | 97 / 2.7 | 88 / 11.8 | 84 / 7.1 | 95 / 0.4 | 97 / 0.0 | 98 / 0.0 |
| tr cp1254 | 5 / 16.4 | 0 / 0.0 | 0 / 0.0 | 84 / 15.8 | 19 / 80.7 | 84 / 16.0 | 18 / 0.4 | 29 / 0.4 | 52 / 0.2 |
| tr cp857 | 6 / 43.1 | 6 / 0.0 | 6 / 0.4 | 91 / 8.9 | 43 / 57.1 | 3 / 94.2 | 45 / 1.1 | 57 / 1.1 | 75 / 0.4 |
| uk cp1251 | 0 / 12.7 | 0 / 0.0 | 0 / 0.2 | 97 / 3.1 | 94 / 6.0 | 99 / 0.2 | 96 / 0.0 | 98 / 0.0 | 99 / 0.0 |
| uk koi8_u | 0 / 15.1 | 0 / 0.2 | 0 / 1.1 | 96 / 4.2 | 76 / 23.6 | 11 / 87.6 | 98 / 0.2 | 98 / 0.2 | 98 / 0.0 |
| vi cp1258 | 47 / 20.4 | 0 / 0.0 | 0 / 0.0 | 76 / 24.0 | 30 / 70.4 | 46 / 49.8 | 11 / 4.0 | 24 / 4.0 | 38 / 1.3 |
| **all** | 29 / 25.7 | 12 / 0.1 | 12 / 0.5 | 88 / 12.3 | 55 / 45.2 | 65 / 34.8 | 54 / 0.5 | 63 / 0.5 | 73 / 0.1 |

</details>

## The model

A hypothesis is a (codec, language) pair: 25 codecs, 38 languages. The module docstring
of `name_encoding.py` states how each scores a word and how a codec is decided. Why it
is built that way:

- **Runs.** Greek, Russian or Japanese words are long non-ASCII runs. German words have
  single accented letters. The start and continue costs separate "the bytes are letters
  of a script" from "the bytes are accents".
- **Two "no model fits" hypotheses**, uniform noise and damaged UTF-8. A valid UTF-8
  name with non-ASCII characters adds to the second, so a UTF-8 archive with one cut
  name gets no guess.
- **Twins.** A twin is a codec that decodes the evidence so far to the same text, such
  as cp1250 and cp1252 for `ü`, or GBK and EUC-JP for kana. It does not stop a name from
  being decoded, since the text is the same either way, but it keeps the codec open.
- **Two thresholds.** 8 nats fix the codec for the archive, 4.5 decode one name. At 4
  the real archives had one more wrong guess; at 5, nine fewer were fully right.
- **A cap of 256 names or 32 KiB of evidence**, so an archive of a million names costs
  the same as one of 256. 64 was too few: a Portuguese archive was still between two
  twins.

## Failure cases, and why they happen

**1. The first name is short or rare.** This is the largest group. Three hanzi are 6
bytes. Under GBK they are three plausible characters; under Big5, EUC-KR and Shift-JIS
the same bytes are often three valid characters too, only rarer. The model then
abstains, the name gets cp437, and the archive fails "every name right" although names 2
to 10 are right. Table 4 is this case alone. No scorer fixes this from the first name
only. The alphabet score does guess from it, and pays with a wrong guess in 5% to 36% of
those archives with Japanese or Chinese names.

**2. A lone directory comes first.** A root directory is one short name with no
extension and no sibling. It is case 1, and it is in 40% of the built archives. A
directory has no data, so a reader can hold its name until the next file's name
without reading ahead of any data. That rule ("directories wait") is worth 39 of the 267
real archives, and the last wrong guess. "Answer" says why it is not built.

**3. EUC-JP names made only of kanji.** EUC-JP, GBK and EUC-KR use the same byte layout:
two bytes, both 0xA1 to 0xFE. Each pair is a valid character in all three. A name of
kanji only is decided by frequency alone, and a rare kanji and a rare hanzi score alike.
EUC-JP is the weakest CJK row for every detector in the table. Shift-JIS does not have
the problem: its lead bytes and its half-width kana make other codecs fail to decode.

**4. Western names in a Windows code page (cp1252, cp1250, cp1254, cp1257).** These
are the lowest rows: 3% to 20% of archives with every name right, in order.

- One accented letter is about 3 nats of evidence, and `Müller.txt` has one.
- The Windows pages are twins. `ü` is the same byte in cp1250, cp1252, cp1254 and
  cp1257, and some pairs never part: `õ` in cp1252 and `ő` in cp1250 are the same byte,
  and both are letters.

The alternative is to prefer cp1252 by prior. That raises German and French and breaks
Polish, Czech and Turkish names with a confident wrong answer. chardet and the alphabet
score do well on these rows because they take that bet; their wrong-guess columns are
the price. A caller who knows the archives are Western can name `cp1252`.

The DOS pages do not have this problem. cp850 text read as cp1252 has box-drawing
bytes in the middle of words, which no language model accepts.

**5. Languages that share almost every byte.** Lithuanian and Estonian in cp1257 against
cp1252, Vietnamese in cp1258. These rows have the highest wrong-guess rates of the model
(Table 5: vi 4.0%, lt 3.3%, et 2.2%).

**6. A language the model does not know.** The bytes get the nearest language it
does know, or no guess. 38 languages cover the common code pages; they do not cover,
for example, Georgian or Armenian pages, or Mac encodings.

**7. Archives in two code pages** cannot be fully right: there is one codec per archive.

**8. Names that are valid UTF-8 by accident.** The cp949 bytes of `홈` are also the
valid UTF-8 for `Ȩ`. UTF-8 wins by rule (DR-7), so the guess never sees the name.

**9. Text the guess does not reach.** A symlink's target stored as member data (ZIP,
CPIO) is read as UTF-8 under every `fallback_encoding`. A `.deb`'s `md5sums` paths are
read as other text, so a digest whose path is not UTF-8 finds no guessed member. A
plugin that decodes member names with `ReaderContext.decode_name` gets no guess for
them.

## Why no extra dependency

- **chardet** has the best accuracy of the three, because it always answers. It is wrong
  in 34% of Japanese archives (EUC-JP read as other codecs) and 14% of French ones, and
  guesses on 22% of UTF-8 archives with one cut name.
- **charset-normalizer** is wrong in 6% to 59% of archives per target language. It
  is built for documents and treats a few short names as too little text.
- **faust-cchardet** is wrong in 15% to 67%.

They are document detectors. They have no way to say "not sure" that is usable at
the size of a file name, and no rule for two code pages that give the same text.

PR 1663's scorer is the closest rival. On all names at once it matches the model on
CJK (and is cheaper). In order, on its own evidence rule, it drops to 83%
on Chinese with 2.0% wrong, because a share of a top-1000 list has no memory of how
strong the evidence was. It does not try Western names.

## Cost

- Nothing for a caller who does not ask for the guess, and no import of the tables.
- The first legacy name in a process builds the tables: about 40 ms, once.
- About 170 µs to score a name of new words and 35 µs for one of repeated words, and at
  most 256 names are scored, so an archive costs at most about 45 ms.
- The tables are 60 KB of source.

## Table provenance

`_name_encoding_tables.py` holds character frequencies counted from the article
titles of 38 Wikipedias (dumps of December 2026). It holds counts, not text.
`build_tables.py` writes it from the output of `build_corpus.py`.
