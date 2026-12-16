# When does a second model's first read find a bug? (2026-12-16)

Evidence for the external-review gate (`dev-docs/review-loop.md`, "The external-review
gate"; `scripts/review/external_gate.py`). The maintainer asked, on 2026-12-16, for a
step that judges per pull request whether a Codex or Antigravity read is worth its
credit, based on past pull requests.

## Data

Every pull request from #1650 to #2139 with a Codex or Antigravity review: 123 code
pull requests, 634 findings (462 Codex, 172 Antigravity). Each finding was classed by
hand-checked rules as a real bug (285), nit (158), quality (107), caller misuse with a
clean error (61), introduced by an earlier fix (20) or disproven (3). "Bug on the first
read" means a real-bug finding in the model's first cold review of the pull request.
72 of the 123 had one, 202 bugs in all (Codex 57 of 73 pull requests it read first,
Antigravity 26 of 41).

## What predicts a bug on the first read

| Signal | Bug when true | Bug when false |
|---|---|---|
| `risk: deep` label | 63 of 110 (57%) | 9 of 13 (69%) |
| 300+ non-test code lines | 53 of 65 (82%) | 19 of 58 (33%) |
| Opus raised 3+ distinct 🔴/🟡 | 47 of 51 (92%) | 25 of 72 (35%) |
| Proof pass asked for changes | 24 of 33 (73%) | 9 of 30 (30%) |

The tier does not discriminate. By area, every area had a bug on 54% to 85% of its pull
requests, so an area alone does not justify a skip; but among small pull requests
(under 300 lines, Opus under 3) the 6 that touched none of the study's areas had no
bug, and all 9 bugs the other signals missed were in the 39 that touched one. The
study's areas were wide: concurrency, salvage, extraction, streams and codecs,
backends, Rust kernels, the plugin and format surface, fsspec and the CLI. The gate
ships a narrower set (`DEEP_SECURITY`, extraction, remote sources), which is why it
skips 14 rather than 6, and loses 2 bugs rather than none (below).

## Back-test of the gate as built

`evaluate()` run on all 123 (series sizes, concurrency by title, path and added code,
risky areas):

- read needed on 109, skipped 14: #1848, #1978, #2016, #2018, #2027, #2028, #2030,
  #2031, #2033, #2034, #2035, #2043, #2081, #2087;
- keeps 200 of 202 bugs; loses #2016 (bzip2 stream code) and #2081 (makeself port,
  stream crypto), both 🟡, none 🔴, both outside the gate's areas and inside the
  study's wider ones;
- 5 of the 14 carry a `Review-Tier: deep` trailer (#2031, #2033, #2034, #2035, #2043);
  the gate does not read the trailer, and none of the 5 had a first-read bug;
- precision 0.64, recall 0.97 (pull requests with a bug);
- December alone: 71 pull requests, 13 skipped, 2 of 36 bugs lost;
- 2 of the 14 would have been picked by the one-in-five audit.

The back-test reads each pull request's final state, with no cutoff at the first
external read, so it also counts Opus findings, proof passes and code that came after
that read. The live gate sees less. Checked on 18 of these pull requests (all 14
skipped among them) against their state just before the first external review: no
decision flipped (round-1 review of the gate's pull request).

## Rejected: an Opus risk check

Three blind Opus sessions judged the 29 pull requests a simpler rule skipped. They
flagged all 6 with a bug, but cleared only 7 of the 23 clean ones, so they sent most of
the savings back. The deterministic area check replaced it.

## Re-fit

The audited pull requests (one in five skipped, by number) give fresh data. Re-run the
back-test monthly; move a threshold only with the maintainer (`external_gate.py` is in
`MAINTAINER_FILES`).
