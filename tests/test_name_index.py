"""The listing's name index: one member per name, a list only for duplicates."""

from __future__ import annotations

import io
import warnings
import zipfile

import archivey


def _zip(names: list[str]) -> bytes:
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # zipfile warns on duplicates
        with zipfile.ZipFile(buf, "w") as zf:
            for i, name in enumerate(names):
                # A fixed timestamp: writestr(name) stamps the current time, so two
                # same-named members written across a 2-second DOS-time boundary
                # differ in `modified` and the equality the tests rely on fails.
                zf.writestr(zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0)), f"{i}")
    return buf.getvalue()


def test_index_holds_duplicates_in_listing_order() -> None:
    with archivey.open_archive(io.BytesIO(_zip(["a", "b", "a", "a"]))) as reader:
        members = reader.members()
        first, second, third = (m for m in members if m.name == "a")
        held = reader._listed_named("a")
        assert len(held) == 3
        assert held[0] is first and held[1] is second and held[2] is third
        assert reader._last_by_exact_name("a") is third
        assert list(reader._listed_named("b")) == [members[1]]
        assert reader._listed_named("missing") == ()
        # A name listed once holds the member itself: no list object per member.
        assert reader._listed_by_name["b"] is members[1]
