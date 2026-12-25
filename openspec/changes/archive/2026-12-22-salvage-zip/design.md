# Design

- **Search only unclaimed bytes.** The ruling scopes hidden content to the regions the
  directory does not account for. So an inner ZIP stored as a member is not listed beside
  it, and an intact ZIP costs one read of each local header and no search.
- **What an entry claims** follows the read: the header at the listed offset, or at the
  stored one where a read takes that. Data that nothing confirms (the last member a walk
  passed, or an overlapping size) is not claimed, since its size may be the damage.
- **Bit-3 ends.** A descriptor is accepted only where its compressed size is the distance
  from the data's start and a ZIP record follows. The candidates are the positions before
  each ZIP signature, collected in one read of the gap for all its members. Comparisons
  that fail are bounded by the bytes searched.
- **Two codes, one search.** The code depends on whether the default reads the archive
  whole: damage may be why nothing lists the member, so `MEMBER_HIDDEN` would claim too
  much there.
- **Which copy is current.** Salvage adds, so a listed copy keeps its place. The one
  exception is a current listed copy that cannot be read (its offset points at no header,
  its local signature is damaged, or its data overlaps the next member): extraction
  writes only the current copy, so a found one takes its place. Which of two listed
  copies is current never changes.
- **Lost start.** An archive refused at open is searched once for a first header, quietly,
  before salvage opens it, so a file with none is refused as without salvage.
