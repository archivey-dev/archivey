# salvage-zip

Salvage mode reads ZIP. It searches the bytes that no listed member, the directory or the
end records account for, and lists the local headers it finds: past damage with
`MEMBER_FOUND_BY_SCAN`, and in an archive that reads whole with the new `MEMBER_HIDDEN`.
Every rule was settled by the maintainer's rulings of 2026-11-20 (salvage design §0).
