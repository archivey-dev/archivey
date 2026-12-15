# Debian packages: what the separation checks cost

Measurements taken on 2026-11-17 while the symlink rules of
[`formats/deb.md`](../formats/deb.md) §2.2 "Separation rules" were written (PR #1607).
They are a record of that day, on one machine, at the default limits
(`ListingLimits.max_members` of 262,144). They explain why the work is capped and why
it is counted in path steps. The handbook page carries the rules and the reasons, not
these numbers.

## Rechecks when a later symlink moves earlier targets

A symlink may not replace another, so the hostile shape is N symlinks through
`a0/a1/.../aR`, then `a0 -> .`, `a1 -> .` and so on. Each later symlink can move every
earlier one. Measured on the link tree alone:

| Shape | With the cap | With no limit |
| --- | --- | --- |
| 600 x 600 | stops in 0.98 s | 21.9 s |
| 1,000 x 1,000 | stops in 2.9 s | not measured |
| 20,000 ordinary `usr/lib` symlinks | lists in 0.26 s, no recheck | the same |

## Steps inside followed targets

One resolution can follow up to 40 symlinks, and each follow walks the whole target. N
short symlinks routed through 40 long ones cost N x 40 x K steps from a tar of N + 40 K
segments, which xz shrinks to almost nothing. Before these steps were charged, an 11 KB
package listed for 49 s. Measured with `reader.members()`:

| Package | Result |
| --- | --- |
| That 11 KB package | refused in 0.25 s |
| 100,000 symlinks that each follow `lib -> usr/lib` | lists in 11.8 s, most of it tar parsing, using 200,000 of the 262,144 steps |
| 50,000 symlinks through a 40-symlink route | 4.9 s and 293 MiB before the cap stops the rechecks |

The last row shows a cost the cap does not bound directly: the dependency index keeps
memory per recorded path step, linear in the stored target text.

## A node for every directory

To see a symlink over a directory that only a member's parent made, the tree keeps a
node for every directory and member parent. On 10,000 directories of 10 files each this
cost 1.9 MiB and 0.49 s, against 0.35 s for the walk alone (the tree only).

## Which entry survives at a shared path

Measured on file and pipe sources: when a directory and a symlink share a path,
`overwrite="replace"` keeps the second, and `skip` and `rename` keep the first. This is
why the rules refuse the shape rather than predict the survivor.
