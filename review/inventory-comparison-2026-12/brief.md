# Two independent archive inventory implementations

Compare the preserved first attempts and the revised consumers in
[#2066](https://github.com/archivey-dev/archivey/pull/2066) and
[#2069](https://github.com/archivey-dev/archivey/pull/2069). Which mistakes
survive ordinary tests? Which safeguards catch incorrect code on ordinary
inputs? Which parts of each tool should we keep?

This retrospective covers the public Python consumer API, JSON identity,
comparison semantics and workload measurements. It excludes extraction and
security assessment. The unit of comparison is the consumer at a pinned commit.
Both agents saw the same assignment. Two solutions cannot estimate the error
rate for agents in general.

Use [the reproduction notes](reproduce.md) to repeat the focused probes.
They ran against the released 0.6.0 core on Linux, Python 3.12.14. No full
repository baseline, coverage or optional dependency matrix was run for this
comparison. The application authors' own suites cover different cases.
See [findings](SUMMARY.md) and [questions](QUESTIONS.md).
