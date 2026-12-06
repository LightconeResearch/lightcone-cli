"""What a file of the project holds: its content, or only a stand-in for it.

A large-file tool keeps a stand-in in place of content a clone has not
fetched, and a stand-in reads perfectly well: hashing one gives a
well-formed digest of the wrong bytes, and a recipe handed one reads a few
lines of text for its data. So every file whose bytes a record will name is
asked here first, and hashed here the way a record names content.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from lightcone.engine.project import ProjectError

#: The hash and size of a file's bytes, as a record gives them.
Digest = tuple[str, int]

#: No stand-in file is longer, as ASTRA's checker reads them: Git LFS's
#: pointer is under 1024 bytes by its specification, and git-annex's is one
#: line naming a key. A longer file is content, and is not read to see.
_POINTER_MAX = 1024

#: What Git LFS's pointer opens with, and the two fields it then gives.
_LFS_VERSION = "version https://git-lfs.github.com/spec/v1"
_LFS_OID = re.compile(r"sha256:[0-9a-f]{64}")
_LFS_SIZE = re.compile(r"[0-9]+")

#: Where git-annex keeps content: each of its stand-ins names a path here.
_ANNEX_OBJECTS = "/annex/objects/"


class ContentNotFetchedError(ProjectError):
    """A file whose content is not in this clone, only a stand-in for it."""


def require_fetched(path: Path) -> None:
    """Refuse a file whose content this clone does not hold.

    An annexed file takes one of two shapes, and a researcher can convert
    between them whenever they like — so both are checked rather than
    whichever one lc's own writes produce. An *unlocked* file without its
    content is a pointer file (:func:`standin`). A *locked* file is a
    symlink into the object store, which without the content dangles.

    Git LFS leaves a pointer file of its own, which is refused the same
    way: a recipe handed that file would read a few lines of text for its
    data. lc fetches nothing from LFS, so that refusal names the command
    that does; annexed content a run fetches itself, before any task looks.

    Args:
        path: A file whose bytes are about to be used.

    Raises:
        ContentNotFetchedError: If *path* is one of these shapes without
            its content. Loud, because the alternative is silent:
            hashing a stand-in yields a well-formed digest of the wrong
            bytes.
        OSError: If *path* cannot be read.
    """
    if locked(path):
        tool = None if path.exists() else "git-annex"
    else:
        tool = standin(path)
    if tool == "git-annex":
        raise ContentNotFetchedError(
            f"{path}: the content is not in this clone — git-annex holds a "
            "reference to it, not the data."
        )
    if tool == "Git LFS":
        raise ContentNotFetchedError(
            f"{path}: the content is not in this clone — Git LFS holds a "
            "reference to it, not the data. Fetch it with `git lfs pull`."
        )


def locked(path: str | os.PathLike[str]) -> bool:
    """Say whether *path* is a link into git-annex's object store.

    The shape of a locked file, with its content or without. A link
    git-annex makes is relative; ASTRA reads no other as its.

    Args:
        path: A path, which need not exist.

    Returns:
        Whether it is such a link.
    """
    try:
        target = os.readlink(path)
    except OSError:
        return False
    return not os.path.isabs(target) and _ANNEX_OBJECTS in f"/{target}"


def standin(path: Path) -> str | None:
    """Name the tool whose stand-in the file at *path* is, if it is one.

    ASTRA's checker's reading of a pointer file, to the letter: Git LFS's
    is its version line, then an ``oid`` that is a SHA-256 and a
    ``size``, each line ended; git-annex's is one line, a path into its
    object store. A runner that read them otherwise would refuse an input
    ASTRA calls content, or record as a result bytes ASTRA then reads as a
    stand-in for other bytes, and plans again on every check.

    Args:
        path: A path, which need not exist. A symlink is no pointer file.

    Returns:
        ``Git LFS`` or ``git-annex``, or None for content.

    Raises:
        OSError: If *path* cannot be read.
    """
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _POINTER_MAX:
        return None
    data = path.read_bytes()
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        lines = []
    if lines and lines[0] == _LFS_VERSION and lines[-1] == "":
        fields = {key: value for key, _, value in (line.partition(" ") for line in lines[1:-1])}
        if _LFS_OID.fullmatch(fields.get("oid", "")) and _LFS_SIZE.fullmatch(
            fields.get("size", "")
        ):
            return "Git LFS"
    line = data.removesuffix(b"\n")
    if line.startswith(_ANNEX_OBJECTS.encode()) and b"\n" not in line:
        return "git-annex"
    return None


def annex_key(path: Path) -> str | None:
    """Read the key from the working entry, including an edited or staged stand-in."""
    if locked(path):
        return os.path.basename(os.readlink(path))
    if standin(path) == "git-annex":
        return path.read_text().rstrip("\n").rsplit("/", 1)[-1]
    return None


def digest_file(path: Path) -> Digest:
    """Hash a file the way a record names content.

    What a record says of bytes is the runner's to find out, so the
    hashing is here and not ASTRA's: an unframed sha256, which an
    outsider reproduces with ``sha256sum``, and the size of the very
    bytes hashed. Never mtime: a content hash is what lets a
    byte-identical rebuild stop a cascade.

    Args:
        path: A file holding the content itself; ask
            :func:`require_fetched` first where it could be a stand-in.

    Returns:
        The hash, as ``sha256:<hex>``, and the size in bytes.

    Raises:
        OSError: If the file cannot be read.
    """
    with path.open("rb") as stream:
        hashed = hashlib.file_digest(stream, "sha256").hexdigest()
        return f"sha256:{hashed}", os.fstat(stream.fileno()).st_size


def key_fields(key: str) -> tuple[str, int | None, str]:
    """Read a git-annex key: its backend's hash, as :mod:`hashlib` names it,
    the size it gives for the bytes where it gives one, and the hash."""
    backend, _, name = key.partition("--")
    algorithm, *fields = backend.split("-")
    size = next((int(f[1:]) for f in fields if f[:1] == "s" and f[1:].isdigit()), None)
    # An `E` backend keeps the file's extension after the hash.
    return algorithm.removesuffix("E").lower(), size, name.partition(".")[0]


def key_sha256(key: str) -> str | None:
    """The SHA-256 a git-annex key names its bytes by, as a record gives
    it, or None for a key of another backend."""
    algorithm, _, value = key_fields(key)
    if algorithm == "sha256" and re.fullmatch(r"[0-9a-f]{64}", value):
        return f"sha256:{value}"
    return None


def verify_key(key: str, digest: Digest) -> None:
    """Refuse a digest that is not of the bytes a SHA-256 key names.

    Raises:
        ProjectError: If the key gives no SHA-256, or the digest differs
            from it in hash or in the size the key gives.
    """
    expected, (_, size, _) = key_sha256(key), key_fields(key)
    if expected is None:
        raise ProjectError(f"{key} does not give a SHA-256 digest")
    if digest[0] != expected or size is not None and digest[1] != size:
        raise ProjectError(f"content does not match {key}")


def digest_key(path: Path, key: str) -> Digest:
    """Hash a file once, refusing it unless it holds the bytes a key names.

    A key of another backend, such as DataLad's MD5E, is checked in the
    same pass that takes the SHA-256 a record names the bytes by.

    Raises:
        ProjectError: If the file is not what the key names, or the key's
            hash is one :mod:`hashlib` does not know.
        OSError: If the file cannot be read.
    """
    algorithm, size, value = key_fields(key)
    if size is not None and path.stat().st_size != size:
        raise ProjectError(f"{path} has a different size")
    if algorithm == "sha256":
        digest = digest_file(path)
        verify_key(key, digest)
        return digest
    try:
        original = hashlib.new(algorithm)
    except ValueError as error:
        raise ProjectError(f"{key} does not give a verifiable content digest") from error
    recorded = hashlib.sha256()
    read = 0
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            original.update(block)
            recorded.update(block)
            read += len(block)
    if original.hexdigest() != value:
        raise ProjectError(f"content does not match {key}")
    return f"sha256:{recorded.hexdigest()}", read


def stamp(path: Path) -> tuple[int, int, int]:
    """What changes when a file is written or replaced: its inode, its
    size and its modification time."""
    found = path.stat()
    return found.st_ino, found.st_size, found.st_mtime_ns
