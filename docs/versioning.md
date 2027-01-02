# Versioning and stability

What an upgrade may change, which parts of archivey you can rely on, and when 1.0 comes.

## What each release may change

Archivey follows [semantic versioning](https://semver.org/). Before 1.0, this is what each kind
of release may change:

- **A patch release (0.2.1)** fixes bugs and makes improvements that need no change in your
  code. It may read archives it used to refuse, report a new
  [diagnostic code](errors-and-diagnostics.md), or add a value to a type that says it is
  open-ended, such as `CompressionAlgorithm`. It doesn't add, remove or change a function,
  class, parameter or attribute. A new code that `DiagnosticPolicy.STRICT` raises waits for a
  minor release, unless it reports damage archivey should already have caught.
- **A minor release (0.3.0)** may change it. A removed or renamed name keeps working for one more
  minor release first and emits a `DeprecationWarning` that names its replacement. A change that
  can't be phased in that way, such as a different result for the same call, has a line starting
  with **Breaking:** in that release's entry in the
  [changelog](https://github.com/archivey-dev/archivey/blob/main/CHANGELOG.md).

Python shows a `DeprecationWarning` by default only when the deprecated call is in your
top-level script, so the changelog's "Deprecated" section is the place to look before upgrading.
To find deprecated calls anywhere in your code, run your tests with
`pytest -W error::DeprecationWarning`.

## What counts as the public API

The public API is what `archivey` and its public submodules export, as listed on the
[API page](api.md). Anything under `archivey.internal` can change in any release.

A few things you can see aren't part of the API either, and can change in any release:

- The text of messages: an exception's, a diagnostic's `message` and a log record's. Match on
  archivey's exception types and diagnostic codes, not on message text. A diagnostic's
  `occurrence_id` means something only within the process that made it.
- Which library or program decodes the data, such as rapidgzip, pyppmd or `unrar`, as
  long as the result stays the same. What follows from it can change with it:
  - the type and message of the library's exception that archivey chains to its own as
    `__cause__`, so catch archivey's exception types, not the cause;
  - `accelerator` in a stream rewind's diagnostic context, and `scan` and `error_type`
    in a seek index's. The diagnostic codes, and the other fields of those contexts, are
    part of the API.
- The experimental plugin interface: the `archivey.formats`, `archivey.speedups` and
  `archivey.testing` modules, and the name that exists only for it, `FormatPolicy.replace`. Any
  release may change or remove them, with no deprecation warning first, until the interface is
  declared stable. See [Adding a format](adding-a-format.md).
- The experimental writing module, `archivey.writing`, and the diagnostic codes that only it
  reports, such as `MEMBER_METADATA_DROPPED`, with their contexts. Any release may change or remove
  them.
- The experimental module `archivey.hashing`. Any release may change or remove it.
- The experimental verification level: `Verification`, `ArchiveMember.verified`,
  `ArchiveMember.verifiable`, `ArchiveStream.verified`, `ArchiveStream.verifiable`,
  `ArchiveStream.verify()` and `verify_all()` on readers. Any release may change or remove
  them, their names, levels or meaning, with no deprecation warning first. The checks they
  report on are not experimental: a failed checksum or a cut member raises as before. See
  [Damaged archives](errors-and-diagnostics.md#damaged-archives).
- The experimental `header_offset()` and `data_layers()` on readers, and `DataLayer` and `DataSpan`.
  Any release may change or remove them, with no deprecation warning first.
- Some tuning settings. Any release may change or remove these, with no deprecation warning first:
  - the fields of `DetectionBudget`, and the constants `FAST_BUDGET`, `BALANCED_BUDGET` and
    `THOROUGH_BUDGET`. The presets, `detection_budget="fast"`, `"balanced"` and `"thorough"`,
    are part of the API;
  - `DecoderLimits.ratio_activation_threshold`, `DecoderLimits.live_ratio_activation_threshold`
    and `DecoderLimits.max_ppmd_held_input`;
  - `SalvageLimits.max_reported_regions` and `SalvageLimits.max_search_bytes`;
  - `ArchiveyConfig.max_retained_diagnostic_references`;
  - `RarOptions.unar_path`.
- Where a compressed stream can resume after a backward seek, which
  `ArchiveStream.nearest_resume_offset()` reports, and so which seeks report
  `STREAM_REWIND_REDECOMPRESSES`. It depends on the decoder. A seek back into bytes the stream
  kept (`SpoolLimits.max_seek_bytes`) decodes nothing and reports nothing.

## The command line

The same promise covers the `archivey` command's verbs, options and exit codes, as listed on
the [command-line page](cli.md): a removed or renamed one keeps working for one more minor
release and prints a deprecation warning. The text it prints for people to read, such as
messages and summaries, may change in any minor release, so a script should rely on the exit
code and the options rather than on that text. A patch release may add a line of that text, but
it doesn't change or remove one. A minor release may also add a verb, and from
then on that word runs the verb rather than naming a file. A script that passes a path should
write `archivey list <path>` or `./<path>`, which always reach the file.

## Before and after 1.0

1.0 comes once early users have run archivey for a while and the API has held up. After that,
breaking changes wait for 2.0. The larger open questions, such as a stable plugin interface
for new formats, writing archives and an async API, would each add to the API rather than change the
reading API that exists today.
