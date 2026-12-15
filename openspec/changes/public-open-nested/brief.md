# public-open-nested — one call to open an archive stored inside another

**Status:** Blocked on a decision: two open questions, each with a recommendation.
Depends on nothing. Blocks nothing. Not breaking. Effort: medium, one code PR after the
rulings. Target 0.7.0.

**Why it matters:** Every agent in the December agent evaluation, eleven of eleven,
wrote its own helper to open a nested archive, and so did both example apps. Doing it
right takes four things the call shape does not suggest: seekable members on the outer
reader, again on each inner reader, the parent argument, and keeping the member stream
open. The hand-written version also has a cost trap: an inner ZIP inside a bzip2 or LZMA
member took 25 and 62 seconds to read in reverse order, against about half a second
through a temporary copy.

**What it does:** Adds reader dot open nested, taking a member. It returns a reader that
has joined the outer reader's nest, exactly like opening with parent today, and owns its
source, so the caller closes one thing. The outer reader needs no seekable members. The
keywords are open archive's usage keywords plus config. The member is read in place, and
when it cannot seek back cheaply its decoded bytes are kept in a temporary file as they
are decoded, so nothing is decoded twice.

**Decided:** No new limits on open nested, and one new config field, a spool limit for
seeks; the nest totals, the nine-archive chain and the errors are the existing ones. A
member that is not an archive raises the usual format detection error and leaves no
temporary file. Closing the outer reader closes the inner ones, whatever the member's
compression. Detection sees the member's name, as it would for a file.

**Your call later:** The source question is ruled: copy as you go, and every seekable
member stream gets it, keeping decoded ranges after its first costly backward seek,
under a new spool limit for seeks. Also ruled: the outer password is not tried on the
inner archive, and the name is open nested. Still open: whether nesting inside a stream
members pass is in this change, recommended not; and whether the nest cap overrun must
be fixed first, recommended not.

**Bottom line:** The most-requested missing call, now with a faster seekable member
stream for everyone.
