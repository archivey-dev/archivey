"""Password helpers for the CLI."""

from __future__ import annotations

import codecs
import getpass
import sys

from archivey.cli.errors import CliError
from archivey.cli.exit_codes import EXIT_USAGE
from archivey.config import PasswordInput, PasswordRequest
from archivey.terminal import quoted

# What the command line gave: --password, or the lines of --password-file.
CliPassword = str | list[bytes] | None

_UTF16_MARKS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def read_password_file(path: str) -> list[bytes]:
    """The passwords in the file at ``path``: one on each line, in order.

    Only the line ending is taken off, since a password can start or end with a space.
    Empty lines are ignored. The lines stay bytes, because a password need not be UTF-8.
    A byte order mark is not part of the first password, and a file that has a UTF-16
    one, as Windows PowerShell writes, is read as UTF-16.
    """
    try:
        with open(path, "rb") as file:
            data = file.read()
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise CliError(
            f"cannot read --password-file {quoted(path)}: {reason}", code=EXIT_USAGE
        ) from exc
    if data.startswith(_UTF16_MARKS):
        try:
            text = data.decode("utf-16", "surrogatepass")
        except UnicodeDecodeError:
            raise CliError(
                f"{quoted(path)} starts with a UTF-16 byte order mark, but is not valid "
                "UTF-16",
                code=EXIT_USAGE,
            ) from None
        data = text.encode("utf-8", "surrogatepass")
    data = data.removeprefix(codecs.BOM_UTF8)
    lines = [line.removesuffix(b"\r") for line in data.split(b"\n")]
    passwords = [line for line in lines if line]
    if not passwords:
        raise CliError(f"no password in {quoted(path)}", code=EXIT_USAGE)
    return passwords


def resolve_password(cli_password: CliPassword) -> PasswordInput:
    """Return the password or passwords given, or a TTY ``getpass`` provider when none was given."""
    if cli_password is not None:
        return cli_password

    def provider(request: PasswordRequest) -> str | None:
        # No terminal, or no stdin at all: ``None`` when fd 0 is closed.
        if sys.stdin is None or not sys.stdin.isatty():
            return None
        # A later ask always follows a failed answer, so say so: otherwise a person who
        # typed the wrong password sees the same prompt again with no reason why.
        prompt = "Password: " if request.attempt == 1 else "Wrong password, try again: "
        try:
            return getpass.getpass(prompt)
        except EOFError:
            # Ctrl-D / end-of-input at the prompt → treat as "no password given".
            return None

    return provider
