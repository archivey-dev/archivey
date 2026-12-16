# Searching an archive inside an archive

**Next session.** Implement a small comparison outside the public API first.
Find a named file two levels down and return its contents. Compare an explicit
[recipe](../../docs/recipes.md) with a context manager that owns the inner
reader and its backing stream. Report code size, reads, temporary storage,
cleanup on failure and what the caller learns when a subtree cannot be searched.

## What the trial exposed

All eleven 0.6.0 solutions wrote 30–60 lines for recursive search. They chose
different depth and byte budgets. Three package-only agents closed a source too
early and repaired the raised error. A different solution made only the outer
reader's members seekable. At the next level, `StreamNotSeekableError` reached
`except ArchiveyError: continue`. A search that skipped a whole subtree returned
the same result as a completed search with no match.

[The hierarchy](../../src/archivey/exceptions.py) puts both `FormatDetectionError`
and `StreamNotSeekableError` under `OpenError`. Narrowing the catch to
`OpenError` still loses that distinction. Restrict the handling of a detection
miss to the probe. Errors raised while reading a recognized child must escape
or be reported as an incomplete search. Review where caller misuse ends and
input failure begins before changing exception inheritance.

## Smallest useful abstraction

Illustrative code only. `open_nested` is a proposed method.

```python
with archivey.open_archive(path) as outer:
    with outer.open_nested(member) as inner:
        with inner.open_nested(child) as grandchild:
            ...
```

Here `member` and `child` stand for occurrences selected from their respective
parents. Use real entry objects in the prototype so duplicate names stay distinct.

- Establish the parent relationship at **each** level. Preserve inherited
  settings and accounting. Test an explicit child override. Do not choose a
  universal recursion depth or search order based on this trial.
- Arrange seekability where needed at each level. Compare opening the outer
  and inner readers with `seekable_members=True` against staging just the
  chosen member. Explain when the latter consumes disk or reads the full file.
- Keep the backing stream alive until the inner reader closes. Unwind in reverse
  order on success, early return, failed open and parser exception. Leave the
  parent usable under its documented access rules.
- Start with random access. For a forward pass, decide whether the helper must
  accept the current stream. A design that reopens an already consumed member
  cannot support a true pipe. Document ownership before extending the method.
- Defer `try_open_nested()` until a probe can distinguish a genuine negative
  from insufficient evidence. If detection cannot distinguish an unknown
  format from an ordinary file, describe the narrower result precisely.

## What to test

| Fixture | Required observation |
| --- | --- |
| Plain file next to a valid nested archive | Search proceeds to the recognized child. |
| Match only in a grandchild | Correct bytes returned, no premature close, budgets shared through all levels. |
| No match in fully searched children | The caller can report absence. |
| Child recognized but damaged, unavailable decoder, failed seek or exhausted budget | The caller can distinguish incomplete search from absence and identify the affected path. |
| Duplicate inner names and an exception after a partial read | Correct occurrence, deterministic cleanup, parent reuse where supported. |

Try separate tasks for finding the first match and proving absence. A caller
who found a file may stop early. A caller claiming absence must account for
every relevant subtree. A recursive walker can wait until a real application
shows which traversal and reporting choices belong in the library.
