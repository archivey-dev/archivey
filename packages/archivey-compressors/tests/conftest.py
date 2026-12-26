"""The leak check and the stacks of a hung test, as archivey's own tests have them."""

from archivey.internal.registry import get_registry

pytest_plugins = ("leak_oracle", "timeout_stacks")

# Tests that ask archivey's codec table for one of this package's codecs do so before any
# open, which is what loads the packages.
get_registry()
