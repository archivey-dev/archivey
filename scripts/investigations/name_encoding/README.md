# Name-encoding guess: evaluation scripts

These scripts made the numbers in
[`dev-docs/investigations/name-encoding-guess.md`](../../../dev-docs/investigations/name-encoding-guess.md)
and the tables in `src/archivey/internal/_name_encoding_tables.py`.

| Script | What it does |
|---|---|
| `build_corpus.py` | Reads Wikipedia title lists. Writes the test archives (`*.jsonl`) and the character counts (`char_counts.json`). |
| `build_tables.py` | Writes `_name_encoding_tables.py` from `char_counts.json`. |
| `detectors.py` | The detectors under comparison. |
| `evaluate.py` | Runs the detectors on the corpus and prints the tables. |

The dumps and the corpus are not in the repository (about 1 GB). `build_corpus.py`
lists the languages it needs. For each, get `XXwiki-latest-all-titles.gz` from
`https://dumps.wikimedia.org/XXwiki/latest/`. Each line is a namespace number, a tab
and a title. Split it into article titles and uploaded file names, with `_` as space:

```sh
zcat XXwiki-latest-all-titles.gz | awk -F'\t' '$1==0{print $2}' | tr _ ' ' > DUMPS_DIR/XX-ns0.txt
zcat XXwiki-latest-all-titles.gz | awk -F'\t' '$1==6{print $2}' | tr _ ' ' > DUMPS_DIR/XX-ns6.txt
```

## Corpus format

One file per set, one archive per line:

```json
{"lang": "ja", "codec": "cp932", "raw": ["<hex of name 1>", "..."], "truth": ["name 1", "..."]}
```

`raw` holds the stored name bytes in archive order. `truth` holds the right text of
each name. To evaluate on a different corpus, write it in this format with file names
`<group>.<lang>.<codec>.<label>.jsonl` and give its directory to `evaluate.py`. The
groups are `target`, `target-short`, `other`, `utf8`, `utf8-cut` and `ascii`.
`evaluate.py` also needs a `char_counts.json` there, for the PR 1663 scorer.

## Run

```sh
pip install chardet charset-normalizer faust-cchardet
python build_corpus.py DUMPS_DIR CORPUS_DIR
python evaluate.py CORPUS_DIR test
```

The `proto` detector needs `name_guess.py` and `_alphabets.py` from the branch
`prototype/legacy-name-scoring` on `PYTHONPATH`. To leave it out, name the detectors:
`python evaluate.py CORPUS_DIR test cp437,archivey,chardet`.
