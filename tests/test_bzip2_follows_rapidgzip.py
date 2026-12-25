"""``use_rapidgzip`` decides bzip2 too.

rapidgzip's bundled bzip2 decoder and its gzip decoder come from one package and run
in one kind of child process, so one switch covers both.
"""

from __future__ import annotations

import pytest

from archivey import ArchiveyConfig
from archivey.config import AcceleratorMode
from archivey.internal.config import stream_config_from_archivey


@pytest.mark.parametrize("mode", list(AcceleratorMode))
def test_use_rapidgzip_decides_bzip2(mode: AcceleratorMode) -> None:
    config = ArchiveyConfig(use_rapidgzip=mode)
    assert (
        stream_config_from_archivey(config, streaming=False).use_indexed_bzip2 is mode
    )
