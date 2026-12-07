"""CLI error and ``--details`` output: cases the S80 sweep found (#1974)."""

from __future__ import annotations

import errno
import io
from collections.abc import Iterator
from pathlib import Path

import pytest

from archivey.cli import sources
from archivey.cli.exit_codes import EXIT_OK
from archivey.cli.format import format_error_detail
from archivey.cli.main import _format_os_error, build_parser, main
from tests.test_sevenzip_surrogate_names import _surrogate_7z

PLAIN = "https://example.com/releases/data.zip"
SIGNED = "http://user:pw@10.255.255.1/d.zip?X-Amz-Signature=s3cr3t&a=b"


@pytest.fixture
def remote_run(request: pytest.FixtureRequest) -> Iterator[str]:
    """A run whose remote source is ``request.param``, without any network."""
    url: str = request.param

    class _Stub:
        path = url

    sources.begin_remote(url)
    sources._run.resolved[url] = _Stub()
    try:
        yield url
    finally:
        sources.reset()


@pytest.mark.parametrize("remote_run", [PLAIN], indirect=True)
def test_an_os_error_naming_a_plain_url_keeps_its_slashes(remote_run: str) -> None:
    """A URL with nothing to redact is still a URL: ``//`` is not folded to ``/``."""
    exc = FileNotFoundError(errno.ENOENT, "No such file", remote_run)
    assert remote_run in _format_os_error(exc)


def test_an_os_error_naming_a_local_path_is_shown_with_forward_slashes() -> None:
    exc = FileNotFoundError(errno.ENOENT, "No such file", "dir/sub/../a.zip")
    assert "'dir/sub/../a.zip'" in _format_os_error(exc)


@pytest.mark.parametrize("remote_run", [SIGNED], indirect=True)
def test_a_member_read_error_from_the_remote_source_names_its_cause(
    remote_run: str,
) -> None:
    """fsspec raises ``FileNotFoundError(url)`` for a refused connection; the cause
    is what ``test``, ``extract`` and ``cat`` report, as ``list`` does at open."""
    wrapped = FileNotFoundError(remote_run)
    wrapped.__cause__ = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    text = format_error_detail(wrapped)
    assert "Connection refused" in text, text
    assert "s3cr3t" not in text and "pw@" not in text


def test_list_details_shows_a_name_with_a_lone_surrogate(tmp_path: Path) -> None:
    """A 7z name may hold a lone UTF-16 surrogate, which has no UTF-8 spelling: the
    details show its stored bytes instead of crashing."""
    path = tmp_path / "surrogate.7z"
    path.write_bytes(_surrogate_7z([("hi\ud800.txt", b"ok")]))
    out, err = io.StringIO(), io.StringIO()
    assert main(["list", "--details", str(path)], out=out, err=err) == EXIT_OK
    assert "hi\\ud800.txt" in out.getvalue()
    assert "raw_name:" in out.getvalue()


def test_dry_run_help_names_the_destination_as_it_is() -> None:
    """A dry run checks against what the destination holds now, not an empty one."""
    parser = build_parser()
    extract = next(
        action.choices["extract"]
        for action in parser._actions
        if getattr(action, "choices", None) and "extract" in action.choices
    )
    help_text = extract.format_help()
    assert "empty destination" not in help_text
    assert "as it is" in help_text
