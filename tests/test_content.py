"""Tests for `lightcone.engine.content` — what a file holds, and its hash.

A stand-in reads perfectly well, so every shape one takes is pinned here
as refused, and real content that merely looks like one as passed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from lightcone.engine import content

# ---- content that is not there ---------------------------------------------


def test_an_unfetched_annexed_file_is_refused(tmp_path: Path) -> None:
    """`filter=annex` leaves a pointer file where the content would be, so
    the path *exists* and is readable — using it would be a well-formed
    answer to the wrong question."""
    pointer = tmp_path / "catalog.fits"
    pointer.write_text("/annex/objects/SHA256E-s300000--4367c4a63392fa9b887bbcf046033d89.fits\n")

    with pytest.raises(content.ContentNotFetchedError, match="not in this clone"):
        content.require_fetched(pointer)


def test_an_unfetched_locked_file_is_refused_like_an_unfetched_pointer(tmp_path: Path) -> None:
    """The other shape an annexed file takes. A researcher may run `git
    annex lock`, or set `annex.thin`, whenever they like — so detection
    cannot depend on which one lc's own writes happen to produce."""
    locked = tmp_path / "catalog.fits"
    locked.symlink_to("../.git/annex/objects/2K/9P/SHA256E-s300000--4367c4a6.fits")

    assert locked.is_symlink() and not locked.exists()
    with pytest.raises(content.ContentNotFetchedError, match="not in this clone"):
        content.require_fetched(locked)


def test_a_fetched_file_passes_in_either_shape(tmp_path: Path) -> None:
    fetched = tmp_path / "object.fits"
    fetched.write_text("x,y\n1,2\n")
    locked = tmp_path / "catalog.fits"
    locked.symlink_to(fetched)

    content.require_fetched(fetched)
    content.require_fetched(locked)


def test_a_broken_symlink_that_is_not_annexed_is_not_called_unfetched(tmp_path: Path) -> None:
    """Not git-annex's doing, so not `git annex get`'s to fix — whatever
    opens the file reports it."""
    stray = tmp_path / "scratch.dat"
    stray.symlink_to(tmp_path / "gone-with-the-scratch-dir")

    content.require_fetched(stray)


def test_a_locked_file_is_a_relative_link_into_the_annex_fetched_or_not(tmp_path: Path) -> None:
    """Both ways: what git-annex makes, with its bytes there or not, and
    what it does not make, whatever it leads to."""
    target = ".git/annex/objects/2K/9P/SHA256E-s4--abcd.fits/SHA256E-s4--abcd.fits"
    fetched, unfetched = tmp_path / "fetched.fits", tmp_path / "unfetched.fits"
    (tmp_path / target).parent.mkdir(parents=True)
    (tmp_path / target).write_text("x,y\n")
    fetched.symlink_to(target)
    unfetched.symlink_to(".git/annex/objects/Xx/Yy/SHA256E-s9--ef01.fits/SHA256E-s9--ef01.fits")
    assert content.locked(fetched) and content.locked(unfetched)

    absolute, elsewhere, plain = (tmp_path / name for name in ("abs.fits", "else.fits", "plain"))
    absolute.symlink_to(tmp_path / target)
    elsewhere.symlink_to("fetched.fits")
    plain.write_text("/annex/objects/SHA256E-s4--abcd.fits\n")
    assert not any(content.locked(path) for path in (absolute, elsewhere, plain, tmp_path / "no"))


def test_a_git_lfs_pointer_is_refused_too(tmp_path: Path) -> None:
    """lc fetches nothing from LFS, and a recipe handed the pointer would
    read three lines of text for its data."""
    pointer = tmp_path / "catalog.fits"
    pointer.write_text(
        "version https://git-lfs.github.com/spec/v1\n"
        "oid sha256:4d7a214614ab2935c943f9e0ff69d22eadbb8f32b1258daaa5e2ca24d17e2393\n"
        "size 12345\n"
    )

    with pytest.raises(content.ContentNotFetchedError, match="git lfs pull"):
        content.require_fetched(pointer)


def test_text_that_only_opens_like_a_git_lfs_pointer_is_content(tmp_path: Path) -> None:
    """ASTRA reads a Git LFS pointer by all of it — the version line, then
    an `oid` that is a SHA-256 and a `size` — and so does lc: a file that
    only opens like one is what a recipe reads."""
    notes = tmp_path / "notes.txt"
    notes.write_text("version https://git-lfs.github.com/spec/v1\nis how a pointer opens\n")

    content.require_fetched(notes)
    assert content.standin(notes) is None


def test_a_path_into_the_annex_followed_by_more_lines_is_content(tmp_path: Path) -> None:
    """git-annex's pointer is one line, and ASTRA reads nothing longer as one."""
    listing = tmp_path / "objects.txt"
    listing.write_text("/annex/objects/SHA256E-s1--aa.txt\n/annex/objects/SHA256E-s2--bb.txt\n")

    content.require_fetched(listing)
    assert content.standin(listing) is None


def test_each_pointer_file_is_named_by_its_tool(tmp_path: Path) -> None:
    lfs = tmp_path / "lfs.bin"
    lfs.write_text(f"version https://git-lfs.github.com/spec/v1\noid sha256:{'a' * 64}\nsize 7\n")
    annexed = tmp_path / "annexed.bin"
    annexed.write_text("/annex/objects/MD5E-s7--d41d8cd98f00b204e9800998ecf8427e.bin\n")

    assert (content.standin(lfs), content.standin(annexed)) == ("Git LFS", "git-annex")


def test_a_file_that_merely_mentions_the_prefix_is_content(tmp_path: Path) -> None:
    """The test is the prefix at the very start, as git-annex's own is —
    a script that talks about annex paths is not a pointer."""
    script = tmp_path / "fit.py"
    script.write_text("# reads /annex/objects/ sometimes\nprint(1)\n")

    content.require_fetched(script)


def test_a_large_file_is_never_a_pointer(tmp_path: Path) -> None:
    """ASTRA's bound: no pointer is longer than 1024 bytes, so real content
    that happens to begin like one is still content."""
    big = tmp_path / "big.bin"
    big.write_bytes(b"/annex/objects/" + b"0" * 1024)

    content.require_fetched(big)


# ---- content, as a record names it -----------------------------------------


@pytest.mark.parametrize("data", [b"", b"x,y\n1,2\n", b"\x00" * (3 << 20)])
def test_a_file_is_hashed_the_way_a_record_names_content(tmp_path: Path, data: bytes) -> None:
    """What a record says of bytes is the runner's to find out: the
    SHA-256 under its algorithm's name, and the size, of the bytes
    themselves."""
    path = tmp_path / "result.bin"
    path.write_bytes(data)

    assert content.digest_file(path) == (f"sha256:{hashlib.sha256(data).hexdigest()}", len(data))


def test_hashing_a_file_that_is_not_there_raises(tmp_path: Path) -> None:
    """The caller words the failure: an input that cannot be read and a
    result that was never written are different sentences."""
    with pytest.raises(OSError):
        content.digest_file(tmp_path / "gone.csv")


# ---- what a git-annex key names ---------------------------------------------


def test_a_key_gives_its_hash_size_and_sha256_only_where_it_has_them() -> None:
    sha = hashlib.sha256(b"data").hexdigest()
    md5 = hashlib.md5(b"data").hexdigest()
    assert content.key_fields(f"SHA256E-s4--{sha}.fits.gz") == ("sha256", 4, sha)
    assert content.key_fields(f"SHA256--{sha}") == ("sha256", None, sha)
    assert content.key_fields(f"MD5E-s4--{md5}.csv") == ("md5", 4, md5)
    assert content.key_sha256(f"SHA256E-s4--{sha}.txt") == f"sha256:{sha}"
    assert content.key_sha256(f"MD5E-s4--{md5}.csv") is None
    assert content.key_sha256("WORM-s4-m1700000000--raw.txt") is None


def test_a_key_check_refuses_other_bytes_and_another_size() -> None:
    sha = hashlib.sha256(b"data").hexdigest()
    content.verify_key(f"SHA256E-s4--{sha}", (f"sha256:{sha}", 4))
    content.verify_key(f"SHA256--{sha}", (f"sha256:{sha}", 4))
    with pytest.raises(content.ProjectError, match="does not match"):
        content.verify_key(f"SHA256E-s5--{sha}", (f"sha256:{sha}", 4))
    with pytest.raises(content.ProjectError, match="does not match"):
        content.verify_key(f"SHA256E-s4--{'0' * 64}", (f"sha256:{sha}", 4))
    with pytest.raises(content.ProjectError, match="does not give a SHA-256"):
        content.verify_key(f"MD5E-s4--{hashlib.md5(b'data').hexdigest()}", (f"sha256:{sha}", 4))


@pytest.mark.parametrize("algorithm", ["sha256", "md5"])
def test_a_file_is_hashed_once_against_its_key_and_named_by_its_sha256(
    tmp_path: Path, algorithm: str,
) -> None:
    """A producer's key may be of another backend, DataLad's MD5E say: the
    record still names the bytes by SHA-256."""
    path = tmp_path / "raw.csv"
    path.write_bytes(b"data")
    backend = algorithm.upper() + "E"
    key = f"{backend}-s4--{hashlib.new(algorithm, b'data').hexdigest()}.csv"
    assert content.digest_key(path, key) == content.digest_file(path)
    path.write_bytes(b"dato")
    with pytest.raises(content.ProjectError, match="does not match"):
        content.digest_key(path, key)
    path.write_bytes(b"data!")
    with pytest.raises(content.ProjectError, match="different size"):
        content.digest_key(path, key)
