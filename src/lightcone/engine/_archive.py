"""Verify an archive file over SSH using only Python's standard library.

Registration can bind a new file version to a digest. A release only opens
and stats the file. The SSH host runs this source on stdin without installing lc.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys


def version(st: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identify a file and changes to it, including writes that restore its mtime."""
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


if __name__ == "__main__":
    descriptor = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        stamp = version(info)
        digest = None
        if len(sys.argv) > 2 and list(stamp) not in json.loads(sys.argv[2]):
            hashed = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                hashed.update(block)
            if version(os.fstat(descriptor)) != stamp:
                raise ValueError("file changed while hashing")
            digest = "sha256:" + hashed.hexdigest()
        print(json.dumps([stamp, digest]))
