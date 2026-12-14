# Guessing the encoding of legacy member names

**Date:** 2026-12-11 **Status:** prototype. The code is in the same pull request as this
note. The specs are not changed yet (see "Not done"). **Scripts:**
[`scripts/investigations/name_encoding/`](../../scripts/investigations/name_encoding/)

## Read this first: the corpus is a stand-in

The task named a corpus of real archive names in
`investigations/encoding-guess-2026-11-18/`. That directory is not in the repository:
not on `main`, not on a branch, not in a pull request. The maintainer chose a
stand-in corpus built from public data. **Every number in this note comes from the
stand-in.** Run `evaluate.py` on the real corpus before a decision that depends on a
few points of accuracy. The README of the scripts gives the file format.

How the stand-in differs from real archives:

- The names are file names that people uploaded to each language's Wikipedia, and
  article titles with an extension where a wiki has no uploads. Real archives have
  more short names, more names that repeat one word, and more names in two languages.
- An archive is 1, 3 or 10 names drawn at random from one language. 40% get a root
  directory, whose name is a random article title. A real root directory is related
  to its files; a random one is harder.
- Each (language, code page, size) cell has 150 test archives, so one archive is 0.7
  points in Table 3.

The character tables in the model come from article titles. The test names are
uploaded file names, or titles that the tables never saw. The archives at even
positions tuned the constants. The numbers below are from the archives at odd
positions.

## Answer

Ship a likelihood model with a rule against early decisions. It has no dependency.
In the five languages it gets 98% of CJK names and 86% to 90% of German and French
names right, with a wrong guess in 0.0% to 0.7% of archives, and it never guessed on
ASCII or UTF-8 names. No established package comes near that wrong-guess rate: the
best one, chardet, is wrong in 3% to 33% of archives per language.

The scorer is not what limits the result. The evidence rule is. A reader of a pipe
must name each member before it reads the next, and design rule DR-5 says a file and
a pipe give the same names. So the first name is decided alone. That costs up to 20
points of "every name right" against a decision from all names. Half of that loss
comes back if a directory's name waits for the next file's name. That is the next
step, and it is not in this change.

## The approaches

1. **cp437 always.** Today's ZIP behaviour.
2. **Alphabet score on the first name** (branch `prototype/legacy-name-scoring`). It
   scores the first legacy name against per-codec alphabets and uses that codec for
   the archive. Its code ran unchanged.
3. **Share of the 1000 most frequent characters, CJK only** (draft PR 1663). A strict
   decode per candidate, then the share of characters in a top-1000 list, a 0.5
   threshold and a 0.15 margin. Its `detectors.py` was not available, so the scorer is
   written again from its `design.md`. It runs twice: on all names at once (its best
   case), and on the names met so far (its own evidence rule).
4. **chardet 7.7.0, charset-normalizer 3.5.3, faust-cchardet 3.2.0.** Each gets all
   legacy names of the archive joined by newlines, which is their best case.
5. **Likelihood model** (this change). Three evidence rules: names in order (what
   ships), names in order with directories waiting for a file, and all names at once.

## Results

| Approach | ja | ko | zh | de | fr | UTF-8, one name cut: guessed % | ASCII / UTF-8 names handed over directly: wrong % | µs per archive |
|---|---|---|---|---|---|---|---|---|
| cp437 always (today) | 0 / 0.0 | 0 / 0.0 | 0 / 0.0 | 65 / 0.0 | 46 / 0.0 | 0.0 | never handed over | 0 |
| alphabet score, first name only (`prototype/legacy-name-scoring`) | 84 / 12.8 | 99 / 0.7 | 93 / 2.3 | 95 / 2.0 | 88 / 3.3 | 9.8 | 0.0 / 32.4 | 22 |
| top-1000 share, CJK only (PR 1663's scorer), all names at once | 98 / 0.1 | 99 / 0.0 | 96 / 0.1 | 65 / 0.0 | 46 / 0.0 | 0.2 | 0.0 / 12.2 | 32 |
| top-1000 share, CJK only (PR 1663's scorer), names in order | 94 / 0.2 | 97 / 0.0 | 85 / 1.6 | 65 / 0.1 | 46 / 0.0 | 0.2 | never handed over | 138 |
| chardet 7.7.0, all names at once | 67 / 32.8 | 94 / 5.6 | 97 / 2.7 | 92 / 8.4 | 78 / 21.7 | 22.1 | 0.0 / 0.0 | 942 |
| charset-normalizer 3.5.3, all names at once | 81 / 18.8 | 93 / 6.7 | 81 / 18.6 | 52 / 48.1 | 39 / 61.4 | 63.8 | 0.0 / 0.1 | 264 |
| faust-cchardet 3.2.0 (uchardet), all names at once | 20 / 40.0 | 70 / 28.0 | 84 / 14.3 | 42 / 66.4 | 59 / 40.8 | 26.2 | 0.0 / 0.0 | 52 |
| **likelihood, names in order (this change)** | 93 / 0.3 | 97 / 0.0 | 93 / 0.1 | 69 / 0.7 | 57 / 0.7 | 0.0 | never handed over | 184 |
| likelihood, names in order, directories wait for a file | 97 / 0.3 | 98 / 0.0 | 96 / 0.1 | 78 / 0.7 | 69 / 0.7 | 0.0 | never handed over | 174 |
| likelihood, all names at once | 98 / 0.0 | 98 / 0.0 | 97 / 0.0 | 89 / 0.4 | 81 / 0.1 | 0.0 | never handed over | 405 |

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
- *µs per archive* is the scorer only, on archives of the five languages. Listing a
  ZIP of 10 small members takes about 550 µs in archivey.

Table 2. Names right %, same sets.

| Approach | ja | ko | zh | de | fr |
|---|---|---|---|---|---|
| cp437 always (today) | 0 | 0 | 0 | 66 | 48 |
| alphabet score, first name only (`prototype/legacy-name-scoring`) | 84 | 99 | 93 | 96 | 89 |
| top-1000 share, CJK only (PR 1663's scorer), all names at once | 99 | 100 | 98 | 66 | 48 |
| top-1000 share, CJK only (PR 1663's scorer), names in order | 98 | 99 | 96 | 66 | 48 |
| chardet 7.7.0, all names at once | 75 | 95 | 99 | 95 | 86 |
| charset-normalizer 3.5.3, all names at once | 92 | 98 | 91 | 70 | 55 |
| faust-cchardet 3.2.0 (uchardet), all names at once | 24 | 73 | 91 | 42 | 57 |
| **likelihood, names in order (this change)** | 98 | 99 | 98 | 90 | 86 |
| likelihood, names in order, directories wait for a file | 99 | 99 | 99 | 92 | 88 |
| likelihood, all names at once | 100 | 99 | 99 | 94 | 92 |

Table 1 is hard on a rule that decides in order: one wrong first name fails the
archive. Table 2 shows that the rest of the names are then right.

Table 3. By code page and number of files (every name right % / wrong guess %).

| Names | files | proto | pr1663-all | pr1663-order | chardet | charset-normalizer | cchardet | archivey | archivey-dirs | archivey-all |
|---|---|---|---|---|---|---|---|---|---|---|
| de cp1252 | 1 | 92 / 1.3 | 0 / 0.0 | 0 / 0.0 | 90 / 10.0 | 67 / 32.7 | 87 / 12.0 | 11 / 0.0 | 41 / 0.0 | 35 / 0.0 |
| de cp1252 | 3 | 93 / 0.7 | 0 / 0.0 | 0 / 0.0 | 93 / 6.7 | 67 / 33.3 | 85 / 14.7 | 8 / 0.7 | 39 / 0.7 | 79 / 0.0 |
| de cp1252 | 10 | 89 / 2.0 | 0 / 0.0 | 0 / 0.0 | 97 / 3.3 | 75 / 25.3 | 88 / 11.3 | 13 / 0.7 | 35 / 0.7 | 92 / 0.7 |
| de cp437 | 1 | 99 / 1.3 | 100 / 0.0 | 100 / 0.0 | 85 / 15.3 | 23 / 77.3 | 31 / 86.7 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| de cp437 | 3 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 | 92 / 8.0 | 43 / 56.7 | 22 / 96.7 | 99 / 0.7 | 99 / 0.7 | 100 / 0.0 |
| de cp437 | 10 | 100 / 0.0 | 100 / 0.0 | 100 / 0.0 | 95 / 4.7 | 59 / 41.3 | 9 / 96.0 | 99 / 1.3 | 99 / 1.3 | 99 / 1.3 |
| de cp850 | 1 | 97 / 1.3 | 99 / 0.0 | 99 / 0.0 | 85 / 15.3 | 25 / 74.7 | 25 / 88.0 | 99 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| de cp850 | 3 | 95 / 2.7 | 95 / 0.0 | 95 / 0.0 | 91 / 8.7 | 45 / 54.7 | 19 / 97.3 | 97 / 0.7 | 97 / 0.7 | 97 / 0.0 |
| de cp850 | 10 | 88 / 8.7 | 89 / 0.0 | 89 / 0.7 | 96 / 4.0 | 63 / 36.7 | 11 / 95.3 | 96 / 2.7 | 97 / 2.7 | 98 / 2.0 |
| fr cp1252 | 1 | 85 / 0.7 | 0 / 0.0 | 0 / 0.0 | 87 / 12.7 | 62 / 38.0 | 85 / 12.7 | 20 / 0.0 | 40 / 0.0 | 26 / 0.0 |
| fr cp1252 | 3 | 89 / 0.0 | 0 / 0.0 | 0 / 0.0 | 87 / 12.7 | 52 / 48.0 | 80 / 20.0 | 17 / 0.7 | 41 / 0.7 | 67 / 0.0 |
| fr cp1252 | 10 | 81 / 0.0 | 0 / 0.0 | 0 / 0.0 | 83 / 17.3 | 42 / 58.0 | 71 / 28.7 | 17 / 1.3 | 41 / 1.3 | 95 / 0.0 |
| fr cp850 | 1 | 97 / 2.0 | 97 / 0.0 | 97 / 0.0 | 75 / 25.3 | 16 / 84.0 | 64 / 36.7 | 98 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| fr cp850 | 3 | 92 / 4.7 | 93 / 0.0 | 93 / 0.0 | 74 / 26.0 | 24 / 76.0 | 40 / 60.7 | 97 / 0.7 | 97 / 0.7 | 97 / 0.7 |
| fr cp850 | 10 | 84 / 12.7 | 87 / 0.0 | 87 / 0.0 | 64 / 36.0 | 35 / 64.7 | 14 / 86.0 | 95 / 1.3 | 96 / 1.3 | 99 / 0.0 |
| ja cp932 | 1 | 99 / 1.3 | 98 / 0.0 | 96 / 0.0 | 83 / 17.3 | 72 / 28.0 | 25 / 5.3 | 97 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| ja cp932 | 3 | 97 / 0.7 | 99 / 0.0 | 93 / 0.0 | 90 / 10.0 | 89 / 10.0 | 23 / 6.0 | 97 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| ja cp932 | 10 | 95 / 0.7 | 100 / 0.0 | 95 / 0.0 | 99 / 1.3 | 97 / 2.0 | 29 / 8.0 | 97 / 0.0 | 99 / 0.0 | 100 / 0.0 |
| ja euc_jp | 1 | 73 / 23.3 | 95 / 0.7 | 93 / 0.7 | 35 / 65.3 | 42 / 58.0 | 9 / 84.0 | 89 / 0.0 | 93 / 0.0 | 91 / 0.0 |
| ja euc_jp | 3 | 68 / 28.0 | 98 / 0.0 | 91 / 0.7 | 39 / 60.7 | 87 / 12.7 | 14 / 76.0 | 89 / 0.7 | 93 / 0.7 | 99 / 0.0 |
| ja euc_jp | 10 | 74 / 22.7 | 99 / 0.0 | 95 / 0.0 | 58 / 42.0 | 97 / 2.0 | 21 / 60.7 | 89 / 1.3 | 94 / 1.3 | 100 / 0.0 |
| ko cp949 | 1 | 99 / 0.7 | 97 / 0.0 | 97 / 0.0 | 95 / 4.7 | 81 / 18.7 | 65 / 34.0 | 98 / 0.0 | 98 / 0.0 | 93 / 0.0 |
| ko cp949 | 3 | 97 / 1.3 | 100 / 0.0 | 97 / 0.0 | 93 / 6.7 | 99 / 1.3 | 71 / 26.0 | 98 / 0.0 | 99 / 0.0 | 100 / 0.0 |
| ko cp949 | 10 | 100 / 0.0 | 100 / 0.0 | 97 / 0.0 | 95 / 5.3 | 100 / 0.0 | 75 / 24.0 | 96 / 0.0 | 98 / 0.0 | 99 / 0.0 |
| zh-hans gbk | 1 | 94 / 3.3 | 89 / 0.7 | 87 / 0.7 | 97 / 2.7 | 48 / 52.0 | 47 / 51.3 | 95 / 0.0 | 96 / 0.0 | 93 / 0.0 |
| zh-hans gbk | 3 | 94 / 4.0 | 97 / 0.0 | 84 / 4.7 | 98 / 2.0 | 86 / 14.0 | 84 / 12.7 | 90 / 0.7 | 97 / 0.7 | 100 / 0.0 |
| zh-hans gbk | 10 | 94 / 4.0 | 99 / 0.0 | 85 / 2.0 | 100 / 0.0 | 97 / 2.0 | 91 / 8.7 | 91 / 0.0 | 93 / 0.0 | 100 / 0.0 |
| zh-hant big5 | 1 | 95 / 0.7 | 92 / 0.0 | 85 / 0.0 | 90 / 10.0 | 71 / 28.7 | 89 / 6.0 | 93 / 0.0 | 95 / 0.0 | 92 / 0.0 |
| zh-hant big5 | 3 | 90 / 2.0 | 99 / 0.0 | 82 / 0.7 | 99 / 0.7 | 85 / 14.0 | 94 / 4.0 | 93 / 0.0 | 97 / 0.0 | 100 / 0.0 |
| zh-hant big5 | 10 | 94 / 0.0 | 99 / 0.0 | 85 / 1.3 | 99 / 0.7 | 97 / 0.7 | 96 / 3.3 | 94 / 0.0 | 98 / 0.0 | 100 / 0.0 |

Table 4. Three names of 1 to 4 characters and an extension (every name right % /
wrong guess %).

| Names | proto | pr1663-all | pr1663-order | chardet | charset-normalizer | cchardet | archivey | archivey-dirs | archivey-all |
|---|---|---|---|---|---|---|---|---|---|
| ja cp932 | 92 / 5.3 | 99 / 0.0 | 83 / 0.0 | 90 / 10.0 | 67 / 32.7 | 21 / 6.0 | 85 / 0.0 | 85 / 0.0 | 100 / 0.0 |
| ja euc_jp | 55 / 33.3 | 95 / 0.0 | 71 / 6.0 | 51 / 48.7 | 35 / 64.7 | 16 / 70.0 | 59 / 1.3 | 59 / 1.3 | 95 / 0.7 |
| ko cp949 | 99 / 0.0 | 100 / 0.0 | 96 / 0.0 | 98 / 2.0 | 99 / 0.7 | 68 / 25.3 | 89 / 0.0 | 89 / 0.0 | 100 / 0.0 |
| zh-hans gbk | 85 / 10.7 | 92 / 0.0 | 76 / 6.7 | 91 / 9.3 | 39 / 61.3 | 26 / 66.7 | 79 / 0.0 | 79 / 0.0 | 100 / 0.0 |
| zh-hant big5 | 89 / 6.0 | 97 / 0.0 | 73 / 2.0 | 99 / 1.3 | 57 / 42.7 | 67 / 8.7 | 79 / 0.0 | 79 / 0.0 | 99 / 0.0 |

<details>
<summary>Table 5. Fifteen more code-page families, 1, 3 and 10 files pooled</summary>

| Names | proto | pr1663-all | pr1663-order | chardet | charset-normalizer | cchardet | archivey | archivey-dirs | archivey-all |
|---|---|---|---|---|---|---|---|---|---|
| ar cp1256 | 0 / 41.6 | 0 / 0.2 | 0 / 1.3 | 98 / 2.2 | 91 / 8.7 | 98 / 1.6 | 99 / 0.0 | 100 / 0.0 | 100 / 0.0 |
| ar cp720 | 0 / 99.1 | 0 / 0.2 | 0 / 0.2 | 100 / 0.2 | 94 / 6.2 | 0 / 86.7 | 98 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| be cp1251 | 0 / 18.2 | 0 / 0.2 | 0 / 0.2 | 99 / 0.9 | 96 / 4.0 | 99 / 0.4 | 97 / 0.0 | 99 / 0.0 | 100 / 0.0 |
| bg cp1251 | 0 / 26.7 | 0 / 0.0 | 0 / 0.2 | 98 / 2.0 | 84 / 15.6 | 99 / 0.4 | 94 / 0.7 | 96 / 0.7 | 98 / 0.2 |
| bg cp866 | 99 / 0.0 | 0 / 0.2 | 0 / 1.6 | 98 / 1.6 | 95 / 4.7 | 96 / 2.0 | 87 / 0.2 | 93 / 0.2 | 94 / 0.0 |
| ca cp1252 | 60 / 0.9 | 0 / 0.0 | 0 / 0.0 | 70 / 30.0 | 34 / 65.8 | 72 / 27.8 | 7 / 0.9 | 27 / 0.9 | 52 / 0.0 |
| ca cp850 | 83 / 10.2 | 87 / 0.9 | 86 / 2.7 | 54 / 45.8 | 42 / 57.8 | 18 / 86.9 | 96 / 0.4 | 96 / 0.4 | 97 / 0.2 |
| cs cp1250 | 7 / 38.4 | 0 / 0.0 | 0 / 0.0 | 93 / 6.9 | 82 / 18.2 | 90 / 9.3 | 18 / 1.1 | 33 / 1.1 | 57 / 0.0 |
| cs cp852 | 11 / 25.1 | 12 / 0.7 | 12 / 2.2 | 90 / 10.2 | 37 / 63.3 | 88 / 11.8 | 61 / 0.7 | 70 / 0.7 | 83 / 0.2 |
| da cp1252 | 90 / 0.7 | 0 / 0.0 | 0 / 0.0 | 86 / 13.6 | 22 / 78.4 | 73 / 27.1 | 11 / 0.9 | 31 / 0.9 | 54 / 0.0 |
| da cp850 | 23 / 26.0 | 23 / 0.0 | 23 / 0.0 | 82 / 18.0 | 18 / 81.6 | 68 / 31.8 | 80 / 0.2 | 85 / 0.2 | 90 / 0.0 |
| el cp1253 | 0 / 22.9 | 0 / 0.0 | 0 / 0.2 | 94 / 6.0 | 78 / 22.0 | 96 / 3.8 | 90 / 5.1 | 92 / 5.1 | 93 / 3.6 |
| el cp737 | 0 / 93.1 | 0 / 0.0 | 0 / 1.3 | 95 / 5.3 | 88 / 11.3 | 96 / 2.9 | 87 / 3.6 | 90 / 3.3 | 94 / 1.3 |
| es cp1252 | 76 / 0.9 | 0 / 0.0 | 0 / 0.2 | 90 / 9.6 | 57 / 43.3 | 89 / 11.3 | 9 / 1.3 | 34 / 1.3 | 54 / 0.0 |
| es cp850 | 84 / 12.9 | 85 / 0.2 | 84 / 0.7 | 79 / 20.7 | 44 / 56.2 | 47 / 53.8 | 96 / 0.7 | 97 / 0.7 | 97 / 0.4 |
| et cp1257 | 37 / 19.8 | 0 / 0.0 | 0 / 0.0 | 77 / 23.3 | 18 / 81.3 | 78 / 21.6 | 6 / 3.1 | 23 / 3.1 | 51 / 0.7 |
| et cp775 | 24 / 52.0 | 23 / 0.4 | 23 / 0.9 | 61 / 38.2 | 48 / 51.8 | 6 / 92.7 | 48 / 4.4 | 56 / 4.4 | 69 / 1.6 |
| fa cp1256 | 0 / 39.1 | 0 / 0.2 | 0 / 1.8 | 88 / 12.2 | 68 / 22.2 | 44 / 49.6 | 94 / 0.2 | 94 / 0.2 | 95 / 0.0 |
| fi cp1252 | 81 / 1.3 | 0 / 0.0 | 0 / 0.0 | 95 / 4.7 | 40 / 60.2 | 90 / 9.6 | 20 / 0.0 | 43 / 0.0 | 66 / 0.0 |
| fi cp850 | 96 / 2.2 | 96 / 0.2 | 96 / 0.7 | 97 / 2.7 | 11 / 89.1 | 10 / 93.6 | 99 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| he cp1255 | 0 / 16.7 | 0 / 0.0 | 0 / 0.0 | 92 / 8.0 | 52 / 48.2 | 98 / 1.8 | 79 / 0.0 | 88 / 0.0 | 90 / 0.0 |
| he cp862 | 0 / 94.9 | 0 / 0.4 | 0 / 1.8 | 98 / 2.4 | 60 / 39.3 | 100 / 0.0 | 99 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| hr cp1250 | 0 / 52.9 | 0 / 0.2 | 0 / 0.7 | 93 / 6.9 | 82 / 18.2 | 83 / 16.2 | 8 / 2.0 | 32 / 2.0 | 59 / 0.7 |
| hr cp852 | 0 / 56.4 | 0 / 0.0 | 0 / 0.2 | 87 / 13.3 | 36 / 64.0 | 87 / 13.1 | 23 / 0.9 | 46 / 0.9 | 72 / 0.2 |
| hu cp1250 | 37 / 21.6 | 0 / 0.0 | 0 / 0.0 | 99 / 1.3 | 78 / 21.6 | 98 / 1.8 | 39 / 0.9 | 55 / 0.9 | 69 / 0.4 |
| hu cp852 | 49 / 35.8 | 49 / 0.0 | 49 / 0.0 | 98 / 2.0 | 34 / 65.6 | 33 / 66.4 | 81 / 0.9 | 84 / 0.9 | 87 / 0.4 |
| is cp1252 | 53 / 2.2 | 0 / 0.0 | 0 / 0.0 | 92 / 8.0 | 18 / 81.3 | 25 / 72.9 | 22 / 0.7 | 44 / 0.7 | 65 / 0.2 |
| is cp850 | 20 / 31.1 | 20 / 0.7 | 20 / 1.8 | 89 / 11.3 | 27 / 72.7 | 9 / 91.1 | 70 / 0.7 | 78 / 0.7 | 84 / 0.0 |
| it cp1252 | 40 / 2.0 | 0 / 0.0 | 0 / 0.0 | 61 / 38.9 | 24 / 76.2 | 39 / 56.9 | 2 / 2.4 | 15 / 2.4 | 37 / 1.1 |
| it cp850 | 84 / 7.8 | 84 / 0.9 | 84 / 0.9 | 54 / 45.8 | 26 / 73.6 | 26 / 90.2 | 92 / 2.4 | 93 / 2.4 | 95 / 1.3 |
| lt cp1257 | 1 / 34.2 | 0 / 0.0 | 0 / 0.0 | 87 / 12.7 | 25 / 74.9 | 84 / 14.9 | 11 / 5.8 | 29 / 5.8 | 55 / 2.0 |
| lt cp775 | 3 / 50.2 | 3 / 0.0 | 3 / 0.0 | 93 / 7.3 | 71 / 29.1 | 2 / 97.3 | 43 / 1.3 | 62 / 1.3 | 78 / 0.7 |
| lv cp1257 | 1 / 64.2 | 0 / 0.0 | 0 / 0.0 | 94 / 6.0 | 14 / 86.0 | 92 / 8.0 | 11 / 0.7 | 33 / 0.7 | 59 / 0.0 |
| lv cp775 | 0 / 48.4 | 0 / 0.0 | 0 / 0.2 | 93 / 6.9 | 72 / 28.4 | 0 / 95.1 | 28 / 0.2 | 51 / 0.2 | 73 / 0.2 |
| nl cp1252 | 70 / 2.7 | 0 / 0.0 | 0 / 0.0 | 80 / 20.2 | 43 / 56.9 | 46 / 52.2 | 8 / 2.2 | 20 / 2.2 | 40 / 0.2 |
| nl cp850 | 72 / 16.9 | 75 / 0.0 | 75 / 0.2 | 60 / 40.0 | 30 / 70.0 | 20 / 83.8 | 87 / 2.7 | 88 / 2.7 | 91 / 1.3 |
| no cp1252 | 86 / 0.4 | 0 / 0.0 | 0 / 0.0 | 88 / 11.8 | 24 / 76.0 | 70 / 28.9 | 4 / 0.0 | 25 / 0.0 | 52 / 0.0 |
| no cp850 | 18 / 28.7 | 18 / 0.2 | 18 / 0.2 | 70 / 29.3 | 22 / 78.2 | 53 / 46.7 | 84 / 0.2 | 87 / 0.2 | 85 / 0.4 |
| pl cp1250 | 5 / 36.9 | 0 / 0.4 | 0 / 0.7 | 94 / 6.0 | 62 / 38.0 | 78 / 22.0 | 24 / 1.3 | 47 / 1.3 | 69 / 0.2 |
| pl cp852 | 8 / 61.6 | 8 / 0.0 | 8 / 0.9 | 85 / 14.9 | 48 / 52.0 | 73 / 26.4 | 30 / 1.6 | 47 / 1.6 | 71 / 0.4 |
| pt cp1252 | 51 / 2.2 | 0 / 0.0 | 0 / 0.0 | 90 / 9.6 | 37 / 63.1 | 89 / 10.2 | 5 / 1.1 | 23 / 1.1 | 39 / 0.0 |
| pt cp850 | 41 / 32.2 | 42 / 0.0 | 42 / 0.0 | 81 / 18.9 | 47 / 53.1 | 21 / 79.1 | 82 / 1.8 | 86 / 1.8 | 86 / 0.9 |
| ro cp1250 | 9 / 18.9 | 0 / 0.0 | 0 / 0.0 | 84 / 16.0 | 74 / 26.0 | 65 / 34.4 | 6 / 4.2 | 22 / 4.2 | 24 / 3.1 |
| ro cp852 | 2 / 30.0 | 8 / 0.9 | 8 / 1.3 | 68 / 32.0 | 54 / 45.6 | 34 / 65.8 | 36 / 3.6 | 46 / 3.6 | 64 / 3.1 |
| ru cp1251 | 0 / 24.7 | 0 / 0.0 | 0 / 0.2 | 99 / 1.3 | 90 / 8.9 | 100 / 0.2 | 95 / 0.9 | 97 / 0.7 | 99 / 0.7 |
| ru cp866 | 99 / 0.2 | 0 / 0.0 | 0 / 0.2 | 100 / 0.4 | 96 / 3.1 | 100 / 0.0 | 92 / 0.0 | 96 / 0.0 | 96 / 0.0 |
| ru koi8_r | 0 / 31.3 | 0 / 0.0 | 0 / 0.2 | 99 / 0.9 | 80 / 18.4 | 98 / 1.6 | 97 / 0.4 | 98 / 0.4 | 98 / 0.2 |
| sk cp1250 | 13 / 34.4 | 0 / 0.4 | 0 / 0.7 | 88 / 11.6 | 78 / 21.8 | 90 / 10.0 | 22 / 1.6 | 39 / 1.6 | 63 / 0.7 |
| sk cp852 | 16 / 44.2 | 16 / 0.0 | 16 / 0.4 | 89 / 11.1 | 28 / 72.0 | 86 / 13.1 | 48 / 0.4 | 60 / 0.4 | 77 / 0.2 |
| sl cp1250 | 3 / 52.2 | 0 / 0.4 | 0 / 0.4 | 93 / 7.3 | 85 / 13.8 | 90 / 10.2 | 9 / 1.6 | 37 / 1.6 | 61 / 0.0 |
| sl cp852 | 2 / 68.4 | 2 / 0.0 | 2 / 0.0 | 83 / 17.3 | 25 / 74.4 | 80 / 20.0 | 16 / 0.2 | 33 / 0.2 | 64 / 0.0 |
| sr cp1251 | 0 / 34.7 | 0 / 0.0 | 0 / 0.0 | 94 / 6.4 | 84 / 15.1 | 100 / 0.2 | 93 / 0.0 | 95 / 0.0 | 97 / 0.0 |
| sr cp855 | 0 / 10.7 | 0 / 0.0 | 0 / 0.4 | 99 / 0.7 | 91 / 8.4 | 94 / 4.4 | 97 / 0.0 | 99 / 0.0 | 99 / 0.0 |
| sv cp1252 | 90 / 1.1 | 0 / 0.0 | 0 / 0.0 | 91 / 8.7 | 41 / 59.3 | 85 / 14.7 | 20 / 0.4 | 44 / 0.4 | 63 / 0.0 |
| sv cp850 | 86 / 8.9 | 89 / 0.0 | 88 / 0.7 | 83 / 16.9 | 25 / 75.1 | 13 / 88.7 | 96 / 0.7 | 96 / 0.7 | 96 / 0.7 |
| th cp874 | 0 / 31.8 | 0 / 0.7 | 0 / 3.8 | 98 / 2.2 | 87 / 12.2 | 86 / 6.9 | 96 / 0.2 | 98 / 0.0 | 98 / 0.0 |
| tr cp1254 | 4 / 16.9 | 0 / 0.0 | 0 / 0.0 | 86 / 14.0 | 20 / 80.2 | 85 / 14.2 | 17 / 0.9 | 37 / 0.9 | 62 / 0.2 |
| tr cp857 | 5 / 42.0 | 5 / 0.0 | 5 / 0.9 | 93 / 7.1 | 42 / 57.8 | 2 / 94.0 | 46 / 3.8 | 58 / 3.8 | 75 / 1.8 |
| uk cp1251 | 0 / 25.1 | 0 / 0.0 | 0 / 0.2 | 96 / 3.6 | 94 / 5.6 | 100 / 0.2 | 95 / 0.0 | 97 / 0.0 | 99 / 0.0 |
| uk cp866 | 87 / 0.7 | 0 / 0.4 | 0 / 0.4 | 97 / 3.1 | 69 / 29.8 | 96 / 3.1 | 87 / 0.0 | 93 / 0.0 | 96 / 0.0 |
| uk koi8_u | 0 / 28.9 | 0 / 0.2 | 0 / 1.1 | 97 / 2.9 | 78 / 21.8 | 12 / 86.9 | 97 / 0.2 | 98 / 0.2 | 99 / 0.0 |
| vi cp1258 | 48 / 19.1 | 0 / 0.0 | 0 / 0.0 | 78 / 22.2 | 31 / 69.1 | 48 / 48.0 | 7 / 3.8 | 25 / 3.8 | 43 / 2.0 |
| **all** | 30 / 28.3 | 12 / 0.2 | 12 / 0.5 | 88 / 12.3 | 54 / 45.6 | 65 / 34.1 | 55 / 1.2 | 65 / 1.2 | 77 / 0.5 |

</details>

## The model

A hypothesis is a (codec, language) pair: 25 codecs, 38 languages. For each
hypothesis the model computes the log-probability of the name bytes:

- ASCII bytes cost the same under every hypothesis, so they decide nothing.
- A non-ASCII character costs the log of its frequency in that language's titles.
  The tables hold up to 3000 characters per language. A character outside the table
  costs a floor value.
- The start of a non-ASCII run has one shared cost. Its continuation has the
  language's own probability. Greek, Russian or Japanese words are long non-ASCII
  runs. German words have single accented letters. This feature separates "the bytes
  are letters of a script" from "the bytes are accents".
- An upper-case letter borrows the frequency of its lower-case form, at a cost. DOS
  names are often all capitals.
- A lower-case letter followed by an upper-case one is penalized in single-byte
  codecs. The wrong code page makes text like `gr▌Ie`; the right one seldom does.
- Two hypotheses stand for "no model fits". One says each high byte is uniform noise.
  One says the name is damaged UTF-8. A valid UTF-8 name with non-ASCII characters
  adds to the second, so a UTF-8 archive with one cut name gets no guess.

The decision, per archive, in archive order:

- Evidence adds up name by name. The margin is the leader's score minus the best
  score of a hypothesis that decodes the evidence to *different text*.
- Margin of 8 nats or more, and 4 or more over "twins": the codec is fixed for the
  rest of the archive. A twin is a different codec that decodes the evidence so far
  to the same text, such as cp1250 and cp1252 for `ü`.
- Margin of 5 or more: this one name decodes with the leader. Nothing is fixed.
- Else the format's fallback: cp437 in ZIP, `surrogateescape` in the others.
- After 16 names or 4096 bytes of evidence, the model stops learning. An archive of
  a million names costs the same as one of 16.
- The answer for a name is kept, so a second decode of the same bytes gives the same
  text.

The result depends on the name bytes and their order, and on nothing else. `encoding=`
(or `fallback_encoding`) turns the guess off.

## Failure cases, and why they happen

**1. The first name is short or rare.** This is the largest group. Three hanzi are
6 bytes. Under GBK they are three plausible characters; under Big5, EUC-KR and
Shift-JIS the same bytes are often three valid characters too, only rarer. The
margin is real but below 8, and often below 5. The model then abstains, the name
gets cp437, and the archive fails "every name right" although names 2 to 10 are
right. Table 4 is this case alone: 59% to 89% in order, 95% to 100% with all names.
No scorer fixes this from the first name only. The earlier prototype does guess
from the first name, and pays with a wrong guess in 5% to 33% of those archives.
I chose to abstain: a cp437 name is visibly wrong and is reported with its codec,
while a name in plausible wrong hanzi looks right (DR-1).

**2. A lone directory comes first.** A root directory is one short name with no
extension and no sibling. It is case 1, and it is in 40% of the corpus archives. A
directory has no data, so a reader can hold its name until the next file's name
without reading ahead of any data. That rule ("directories wait") recovers 3 to 12
points in Table 1 at no accuracy cost.

**3. EUC-JP names made only of kanji.** EUC-JP, GBK and EUC-KR use the same byte
layout: two bytes, both 0xA1 to 0xFE. Each pair is a valid character in all three.
Kana settle it at once, because the kana rows are rare text in GBK. A name of kanji
only is decided by frequency alone, and a rare kanji and a rare hanzi score alike.
EUC-JP is the weakest CJK row for every detector in the table. Shift-JIS does not
have the problem: its lead bytes and its half-width kana make other codecs fail to
decode.

**4. Western names in a Windows code page (cp1252, cp1250, cp1254, cp1257).** These
are the lowest rows: 8% to 20% of archives with every name right, in order. Two
reasons add up:

- One accented letter is about 3 nats of evidence. `Müller.txt` has one. The commit
  threshold is 8.
- The Windows pages are twins. `ü` is the same byte in cp1250, cp1252, cp1254 and
  cp1257. The bytes cannot say which page it is until a byte comes that is a likely
  letter in one page only. Some never do: `õ` in cp1252 and `ő` in cp1250 are the
  same byte, and both are letters. So the model decodes name by name and does not
  fix a codec.

The cost is low in names, as Table 2 shows (86% to 90% of names right), because a
name decodes with the leading codec when the margin allows, even while no codec is
fixed. But the first names of an archive often fall back, and that shows in the
"every name right" count. The alternative is to prefer cp1252 by
prior. That raises German and French and breaks Polish, Czech and Turkish names with
a confident wrong answer. I did not do it. chardet and the first-name prototype do
well on these rows because they take that bet; their wrong-guess columns are the
price.

The DOS pages do not have this problem. cp850 text read as cp1252 has box-drawing
bytes in the middle of words, which no language model accepts.

**5. Languages that share almost every byte.** Hungarian `ő`/`ű` in cp1250 are
Portuguese `õ` and French `û` in cp1252. Romanian `ș`/`ț` in old files are stored as
`ş`/`ţ`, which are also Turkish. Lithuanian and Estonian in cp1257 against cp1252.
These rows have the highest wrong-guess rates of the model (Table 5: lt 5.8%, el
5.1%, ro 4.2%, et 3.1% to 4.4%, vi 3.8%, tr cp857 3.8%). I did not find the cause
of the Greek rate. These rows are outside the five target languages and I did not
tune for them.

**6. A language the model does not know.** The bytes get the nearest language it
does know, or no guess. 38 languages cover the common code pages; they do not cover,
for example, Georgian or Armenian pages, or Mac encodings.

**7. Archives in two languages.** A German root directory and Japanese files: the
directory is decided first and alone, then the Japanese evidence must overcome it. I did
not measure this case apart from the others. One codec per archive is an assumption; an
archive that mixes two legacy code pages cannot be fully right.

**8. Repeated noise adds up.** Evidence is a sum, so 16 names that repeat the same
two meaningless bytes can reach the threshold for some codec. The names must be not
valid UTF-8 and must agree with each other. I could build this by hand (a repeated
`\x81\x9f` commits to cp857); the corpus has no case. A cap on the evidence per
distinct byte sequence would close it.

**9. Names that are valid UTF-8 by accident.** The cp949 bytes of `홈` are also the
valid UTF-8 for `Ȩ`. UTF-8 wins by rule (DR-7), so the guess never sees the name.
This is rare: most legacy text is not valid UTF-8. It is the stated constraint, not
a defect of the guess.

**10. Order of decoding.** The guess for a name depends on the names before it. A
ZIP read from a file decodes names in central-directory order; a ZIP read from a
pipe decodes them in local-header order. The two orders are the same in nearly all
archives. Where they differ, and the first names are undecided, the two readings can
give different names for those members. DR-5 does not hold for such an archive. One
fix is the order rule both readers can compute: sort the evidence, not the output.
I have not built it.

## Two real names in the test suite

The repository has few fixtures with legacy names, too few to measure with. Two
existing tests did change, and both now read the right text with no
`fallback_encoding`: libarchive's `test_read_format_cab_filename_cp932.cab`
(`表だよ/漢字.txt`, before: escaped bytes) and a ZIP test name stored as cp866
(`Привет.txt`, before: `Åα¿óÑΓ.txt`).

## Why no extra dependency

The task allows an optional established package if it clearly wins. None does.

- **chardet** has the best accuracy of the three and is right on other-language
  archives more often than the model (88% against 55%, pooled, because it always
  answers). It is wrong in 33% of Japanese archives (EUC-JP read as other codecs),
  22% of French ones, and guesses on 22% of UTF-8 archives with one cut name. It
  costs 5 times more per archive.
- **charset-normalizer** is wrong in 19% to 61% of archives per target language. It
  is built for documents and treats a few short names as too little text.
- **faust-cchardet** is wrong in 14% to 66%.

They are document detectors. They have no way to say "not sure" that is usable at
the size of a file name, and no rule for two code pages that give the same text. A
wrong name that looks plausible is the worst outcome in this library, so the wrong-
guess column decides.

PR 1663's scorer is the closest rival. On all names at once it matches the model on
CJK (and is 5 times cheaper). In order, on its own evidence rule, it drops to 85%
on Chinese with 1.6% wrong, because a share of a top-1000 list has no memory of how
strong the evidence was. It does not try Western names, which are most of what the
cp437 fallback gets wrong in German and French archives today.

## Cost

- No cost for an archive whose names are all ASCII or UTF-8, apart from one `if`.
- The first legacy name in a process builds the tables: about 40 ms, once.
- About 64 µs to score a name; about 180 µs per archive with legacy names, because
  scoring stops when the codec is fixed and never passes 16 names.
- The tables are 58 KB of source.

## Recommendation

1. Take the likelihood model with the in-order rule as it is in this change.
2. Next, make directories wait for the next file's name. Table 1 gives the gain:
   ja 93 to 97, zh 93 to 96, de 69 to 78, fr 57 to 69, no change in wrong guesses.
3. Do not add a detection package as an extra.
4. Before release, run `evaluate.py` on the real corpus, and decide whether the
   guess is on by default (as built here) or opt-in (as PR 1663 proposed). On by
   default changes the names of existing archives from cp437 mojibake to text, and
   in a small share of archives to wrong text.

## Not done

- **Specs.** `openspec/specs/` still says an unflagged ZIP name that is not UTF-8
  decodes as cp437. This change contradicts that. It needs an OpenSpec change before
  it can merge.
- **Readers with their own name decoding** (RAR, ISO and others that do not use
  `ReaderContext.decode_name`) do not guess. ZIP, TAR and the readers on
  `ReaderContext` do.
- **Diagnostic wording.** A guessed name is reported through
  `MEMBER_NAME_FALLBACK_ENCODING` with the guessed codec in `name_encoding`. The
  message does not say that the codec was guessed.
- **User docs** still describe the cp437 fallback.
- **Decoding order** (failure case 10) and **directories wait** (recommendation 2).
- PR 1663 is untouched.

## Table provenance

`_name_encoding_tables.py` holds character frequencies counted from the article
titles of 38 Wikipedias (dumps of December 2026). It holds counts, not text.
`build_tables.py` writes it from the output of `build_corpus.py`.
