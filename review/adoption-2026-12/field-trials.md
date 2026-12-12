# Three ways to find the first repeat users

**Question for an adoption session.** Which real task makes someone keep
Archivey in a project after one trial? Start with one working example on the
published wheel. Bring back the example, the user's existing alternative,
one observed obstacle and the smallest change that would remove it. No one
has been contacted for this review.

The [agent evaluation](https://github.com/archivey-dev/archivey/pull/2055)
changes what the examples need to demonstrate. It measured how agents solve
assigned tasks. It cannot tell us how often people have those tasks. Keep
the [product priorities](SUMMARY.md) separate from the API risk ranking.

## First trial · an inventory someone can compare

A backup owner asks which files changed across ZIP, compressed TAR and solid
7z. Start with local files. Ship a tiny generated example, expected output,
an installation command and a single script using only published calls.
Show the same job using the reader the person uses now. Count elapsed time
and repeated decoding. Show where the simpler tool already suffices.

Give every occurrence a row. Include path, occurrence, type, observed byte
count, SHA-256 where requested, and the read outcome. State whether the view
includes superseded copies. Record listing status separately from each read.
A computed digest supports comparison. It cannot prove that the source
matched a stored checksum. A failed read must never produce a normal row.

The independent trial found four solutions that hashed a piped ZIP link as
a file. Treat pipe input as a separate exercise. Stage digest observations
until the index settles types and occurrence membership. Include a duplicate,
a link and a cut archive in the expected-output tests. Do not advertise the
local script as a pipe solution until both inputs give equivalent final rows.
Ask whether callers need immediate bytes, final rows or just a comparison.
Use those answers to choose between a recipe, an inventory API and CLI output.

## Second trial · a nested search

A package maintainer wants the location of a file in a bundle of archives.
Demonstrate today's recipe on two nested levels with a plain file alongside.
Repeat with a recognized child that cannot be opened. A search that skipped
a subtree must report that gap. Show the context managers and seekability
settings the caller has to coordinate. Ask for the smallest real project
where that code could be removed. Eleven agents wrote their own traversal.
A first-class child reader would help if real applications share that work.
Keep the proposed `open_nested()` out of examples for released versions.

## Third trial · one remote CSV

Show a data engineer how many requests and bytes it takes to read one CSV
from a ZIP using the existing fsspec integration. Include a compressed TAR
and a full download as controls. Record whether the source supports ranges,
whether caches were warm and what optional packages were installed. Ask what
latency or transfer budget would change the decision to adopt.

## Reach users before inclusion in package lists

1. Give the winning example a task title people search for. Put its short
   version on PyPI and in the README. Link to a runnable page and expected
   output. Check a clean install with both core and recommended extras.
2. Pick one place where people already discuss that task and welcome project
   examples. A Python showcase, preservation forum, data newsletter or an
   integration's examples discussion each has a different audience. Lead
   with the reproducible result and disclose authorship. The maintainer
   decides what to publish and where.
3. Offer a short feedback prompt. What did you try? Which format and source?
   What did you use before? What got in the way? Would you use it again?
   Ask for shape and timings without requiring private archives.
4. Distinguish discovery, successful first run and repeat use. If nobody
   reaches the example, change distribution. If installs fail, fix packaging.
   If people finish once and go back, ask what the incumbent does better.
   Repeat use and removed application code justify an API investment more
   directly than stars, page views or a successful generated solution.

Keep the first working scripts as downstream upgrade checks. Run them against
the old wheel and the candidate, including the split packages. Compare results,
warnings, installation advice and exception paths before changing examples.
