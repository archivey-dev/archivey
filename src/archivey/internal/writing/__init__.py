"""Writing archives and compressed streams, behind :mod:`archivey.writing`.

* ``destination``: where the bytes go, and what a failed write leaves there.
* ``encoders``: one incremental compressor per codec.
* ``names``: the rules for names the caller gives.
* ``backend``: what a format's writer implements; ``tar`` and ``zip`` are the two.
"""
