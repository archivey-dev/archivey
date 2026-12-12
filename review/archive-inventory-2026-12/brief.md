# Archive Inventory evaluation

Build a standalone tool to compare backup snapshots, migrations and software
distributions. Evaluate Archivey as a consumer against the latest PyPI release
before reading its source or prior reviews. Keep the example, fixtures and
benchmarks outside the library package. The application performs no extraction
to a destination directory.

The external phase used Archivey 0.6.0, Python 3.12 and the published Opening,
Reading, Errors and Diagnostics, Recipes, and API reference pages. The
[development journal](journal.md) records observations before the repository
phase. The first PR commit preserves the ordinary implementation and its
first passing independent test. Later commits add and fix the unusual cases.

[Correctness](correctness.md) records reproduced behavior and test limits.
[API findings](api-findings.md) describes the initial code and corrections.
[Proposed improvements](proposed-improvements.md) compares open work with
experiments. [Performance](performance.md) describes measured workloads.
[Adoption](adoption.md) identifies an audience and demo.
