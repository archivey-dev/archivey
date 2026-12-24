# How it is built

Almost all of archivey's code, tests and documentation are written by AI coding agents, and agents
review it too. Claude Code does most of the work today, Cursor did a good part of it earlier, and
OpenAI's Codex and Google's Antigravity give most of the second opinions. The maintainer designed
the library, sets the rules the agents follow and makes the decisions that matter to users, but
doesn't read most changes before they're merged.

If you're deciding whether to trust a library built this way, this page explains who decides what,
how a change gets made and tested, and what that does and doesn't promise. Archivey is a work in
progress, and so is the process described here.

## Who decides what

The maintainer designed the building blocks and the public API: one opener, one reader and one
member model for every format; reading as a stream, with a member's bytes decoded as you read them;
and the modes you choose at open, such as `seekable_members=True` and
`concurrent_operations=True`. [Philosophy](philosophy.md) explains the thinking behind them.

The maintainer also sets the scope, the architecture and the
[design rules](https://github.com/archivey-dev/archivey/blob/main/dev-docs/design-rules.md) the agents
follow. The rules are mostly past decisions written down with their reasons, such as "a wrong answer
is the worst failure" or "the same archive gives the same result however you open it". Once a rule
exists, the agents can settle the next similar question without asking.

Agents make most of the day-to-day decisions and list them in the pull request, where the maintainer
can reverse them. The maintainer used to be asked about far more. After they had taken the agents'
recommendation on about 85% of some 120 decisions ([counted in the design
rules](https://github.com/archivey-dev/archivey/blob/main/dev-docs/design-rules.md)), the routine
ones moved to the agents. These still go to the maintainer:

- **What users see.** Adding, removing or renaming something in the public API, changing a default
  or a limit, or making a common operation noticeably slower.
- **When formats disagree.** Archivey weighs following each format's official tool, such as `unrar`
  for RAR and GNU tar for TAR, against being the same across formats. When the two conflict on real
  archives, neither wins automatically. Device files that store no data are one case where being the
  same won: they are listed as "other" in every format.
- **Scope and risk.** New features and formats, what goes in a release, accepting a known security
  limit, removing a reviewer or a check from the review process, and reversing an earlier decision.

Decisions are recorded in the repository, in the design rules, the [architecture decision
records](https://github.com/archivey-dev/archivey/tree/main/dev-docs/decisions), the [behaviour
specs](https://github.com/archivey-dev/archivey/tree/main/openspec/specs) and a [handbook page for
each format](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/README.md), which
says what callers can rely on and why.

## How a change gets made

AI makes mistakes, so every change is reviewed before it's merged. How much review it gets depends
on what it touches. The most goes to security-sensitive code, such as extraction, path checks and
resource limits, and to new parsers and decoders, the public API and the code every format shares.

1. An agent writes the change, with tests. For a bug, it also looks for the same mistake in the
   other formats.
2. A separate AI session reviews it, starting from the diff and the repository, not from the session
   that wrote the code. Each finding gets a fix or a stated reason, and fixes that could go wrong
   are reviewed again.
3. For the riskiest changes, a new session then lists what the change has to guarantee and tries to
   prove each point from the code. Where it can't, it writes a script that tries to break it.
4. Many of those changes are also read by a model from another company, because reviewers of the
   same kind miss the same things. In a study of 123 pull requests that got this kind of read, it
   found at least one real bug in 72 of them.
5. The change is merged once its reviews approve it and the automated tests pass. An agent does
   that, except for changes the maintainer wants to see: releases, changes users would notice (such
   as a public name removed or a default changed), a weaker security guarantee, a new required
   dependency, and changes to what the automation itself may do.

The [review workflow](https://github.com/archivey-dev/archivey/blob/main/dev-docs/review-loop.md),
the
[study](https://github.com/archivey-dev/archivey/blob/main/dev-docs/review-eval/external-gate-2026-12-16.md)
and the instructions the agents follow to
[review](https://github.com/archivey-dev/archivey/blob/main/.claude/skills/code-review-skill/SKILL.md)
and to [address
findings](https://github.com/archivey-dev/archivey/blob/main/.claude/skills/address-review-findings/SKILL.md)
are in the repository.

Bugs still get through. So agents also review the whole codebase rather than one change, each time
with one goal, such as finding bugs, finding dead, redundant or unclear code, or evaluating the
public API. One full review ([PR 315](https://github.com/archivey-dev/archivey/pull/315)) produced
nearly 700 comments. A bug hunt ([PR 512](https://github.com/archivey-dev/archivey/pull/512)) found
about 40 bugs, each reproduced with a test and later fixed. A later one split the code into 30 areas
and found more than 130 more. Its fixes are in a series of pull requests, such as [the RAR
ones](https://github.com/archivey-dev/archivey/pull/2227) and [the disk image
ones](https://github.com/archivey-dev/archivey/pull/2244).

## How it is tested

Review catches mistakes in the reasoning. These checks catch the rest, and each one finds things the
others miss.

- **Tens of thousands of test cases.** They run on Linux with Python 3.11 to 3.15, on macOS and
  Windows with 3.11 and 3.15, on free-threaded builds, on PyPy, with no optional packages installed,
  and with both the oldest and the newest versions of the packages archivey uses. A code change runs
  on a selection of these, including all three systems, before it merges. All of them run every day
  and before every release.
- **A test for every fix.** Every bug that has been fixed has a test, and so do many corner cases
  that were only worried about, so a fixed problem can't quietly come back.
- **One set of test archives, built in every format.** Each test archive is described once and then
  written in every format that can hold it, never by archivey itself: by other libraries (`zipfile`,
  `tarfile`, py7zr and pycdlib) and, for RAR and encrypted ZIP, by the `rar` and `7z` programs.
  Every copy must open, list, read back and extract safely. Hand-built hostile archives sit beside
  them: path traversal, links that point outside the destination, decompression bombs, and forged
  sizes and counts.
- **Other libraries as a reference.** Tests check what archivey reads against zipfile, tarfile,
  py7zr and rarfile. Archivey doesn't use them to read archives itself, so a mistake in one side
  shows up as a difference.
- **Test archives from outside the project.** The
  [tar-minefield](https://github.com/haampie/tar-minefield) collection has 81 tricky TAR files, each
  with a verdict on what a careful reader should do. The
  [results](https://github.com/archivey-dev/archivey/blob/main/dev-docs/tar-minefield-results.md)
  list every case where archivey does something else, and why.
- **Fuzzing.** Every test archive is cut short, bit-flipped, zeroed and padded, and reading it must
  either succeed or raise an `ArchiveyError`. A coverage-guided fuzzer (Atheris) also runs over
  every format's parser and every decoder, on nights after recent changes and before each release.
  It fixes up checksums so its changes reach the code behind them, and it checks that the optional
  fast decoders give the same result as the standard ones.
- **Rules checked on random archives.** Some tests generate archives, damage them and make random
  sequences of calls, and check that [rules that must always
  hold](https://github.com/archivey-dev/archivey/blob/main/dev-docs/invariants.md) do hold. For
  example, reading from a file and from a pipe must give the same members and the same bytes. Others
  check name handling, extraction safety and link resolution on random input.
- **Benchmarks.** Code changes are checked against numbers that shouldn't change by accident, such
  as how many seeks a read takes and that a solid archive is decoded only once. A nightly run
  measures time and fails if things get noticeably slower.
- **A threat model.** Known attacks and gaps are written down with their status, including the
  limits archivey accepts rather than fixes. [Security](security.md) covers what you need to know as
  a user, and the [full threat
  model](https://github.com/archivey-dev/archivey/blob/main/dev-docs/threat-model.md) has the rest.
- **Problems in other libraries.** In our testing we've come across cases where other libraries
  crash or return incorrect results. Sometimes archivey works around them, and sometimes it has its
  own implementation instead, with the features and checks it needs.

## What this makes practical

AI changes what is practical to do.

- **Breadth.** Archivey reads ZIP, TAR, 7z, RAR and ISO, about a dozen less common archive and
  package formats, and more than a dozen single-file ones ([Formats](formats.md) has the list). It
  also reads encrypted archives, multi-volume sets, self-extracting executables and
  archives inside archives. Each of these has corner cases that libraries usually leave unsupported.
  Here most of them have a test.
- **Hostile input.** Agents are good at the tedious question "what if this field is wrong?", asked
  of every field in every format. Many entries in the threat model are attacks the maintainer
  wouldn't have thought of alone. Two examples are a 7z archive that sizes a memory allocation from
  a count nobody checked, and a password check where the archive chooses how much work each attempt
  costs.
- **Review as routine.** Reviewing every change from zero, and reading the whole codebase again and
  again, would take a team of people. With agents, both are part of the normal workflow.
- **Measurement over memory.** Claims about speed, memory use and seeks are measured, and the
  benchmarks above catch a change that makes them worse.

## Versioning and stability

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
- The experimental plugin interface: the `archivey.formats` module and the name that exists
  only for it, `FormatPolicy.replace`. Any release may change or
  remove them, with no deprecation warning first, until the interface is declared stable. See
  [Adding a format](adding-a-format.md).
- The experimental verification level: `Verification`, `ArchiveMember.verified`,
  `ArchiveMember.verifiable`, `ArchiveStream.verified`, `ArchiveStream.verifiable`,
  `ArchiveStream.verify()` and `verify_all()` on readers. Any release may change or remove
  them, their names, levels or meaning, with no deprecation warning first. The checks they
  report on are not experimental: a failed checksum or a cut member raises as before. See
  [Damaged archives](errors-and-diagnostics.md#damaged-archives).
- Where a compressed stream can resume after a backward seek, which
  `ArchiveStream.nearest_resume_offset()` reports, and so which seeks report
  `STREAM_REWIND_REDECOMPRESSES`. It depends on the decoder. A seek back into bytes the stream
  kept (`SpoolLimits.max_seek_bytes`) decodes nothing and reports nothing.

The same promise covers the `archivey` command's verbs, options and exit codes, as listed on
the [command-line page](cli.md): a removed or renamed one keeps working for one more minor
release and prints a deprecation warning. The text it prints for people to read, such as
messages and summaries, may change in any minor release, so a script should rely on the exit
code and the options rather than on that text. A patch release may add a line of that text, but
it doesn't change or remove one. A minor release may also add a verb, and from
then on that word runs the verb rather than naming a file. A script that passes a path should
write `archivey list <path>` or `./<path>`, which always reach the file.

1.0 comes once early users have run archivey for a while and the API has held up. After that,
breaking changes wait for 2.0. The larger open questions, such as a stable plugin interface
for new formats, writing archives and an async API, would each add to the API rather than change the
reading API that exists today.

## What this does not promise

- Most changes are merged without a person reading them. The maintainer decides the questions listed
  above and looks at some of the code, but the line-by-line reading is done by agents.
- The code hasn't had an independent audit. The reviews find real bugs and the fixes are tested,
  but that doesn't show how many bugs are left.
- AI reviews have overlapping blind spots, even with models from different companies.
- The fuzzing doesn't run at OSS-Fuzz scale. That waits until archivey has more users.
- Nobody can promise that archivey has no security bugs. If you process untrusted archives, take the
  precautions you would with any other library, such as running it with limited privileges or [in a
  process you can stop](security.md#where-the-guarantees-stop).

## Checking it yourself

You don't have to take this page's word for it. The history is public: every [pull
request](https://github.com/archivey-dev/archivey/pulls?q=is%3Apr), its review threads and the decisions
behind it are on GitHub, next to the decision records, specs and threat model linked above.

Reviews are welcome, whether you read the code yourself or point an agent at it. So are bug reports,
questions and pull requests; see
[CONTRIBUTING.md](https://github.com/archivey-dev/archivey/blob/main/CONTRIBUTING.md). If you find a
security problem, please report it privately as [Security](security.md#reporting-a-vulnerability)
describes, not in a public issue.
