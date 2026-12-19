"""Stage an external file's annex pin and register the read routes for that key.

A mounted archive is a directory import, optionally accessible via an rsync alias.
HTTPS uses the native web remote. A producer checkout contributes only its committed
key and the advertised address of its annex.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from glob import escape
from pathlib import Path
from urllib.parse import urlsplit

from lightcone.engine import content, dataset, project, sources
from lightcone.engine.project import ProjectError


def _name(folder: Path) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "-", folder.name).strip("-") or "archive"


def _ssh(value: str, folder: Path) -> tuple[str, str]:
    host, sep, path = value.partition(":")
    if not re.fullmatch(r"(?:[\w.-]+@)?[\w][\w.-]*", host) or (sep and not path.startswith("/")):
        raise ProjectError("--ssh takes HOST or HOST:/ABSOLUTE/PATH")
    return host, path if sep else str(folder)


def _attribute(root: Path, name: str) -> str:
    """The literal rule this path needs, including on projects with a size threshold."""
    for options in ([], ["--cached"]):
        attrs = dataset._git(
            ["check-attr", *options, "-z", "filter", "annex.largefiles", "--", name], cwd=root
        )
        if attrs.split("\0")[2::3] != ["annex", "anything"]:
            break
    else:
        return ""
    # Write beside the pin so a nested attributes file cannot take precedence.
    pattern = re.sub(r"([*?\[\\])", r"\\\1", "/" + Path(name).name)
    return json.dumps(pattern, ensure_ascii=False) + " filter=annex annex.largefiles=anything\n"


def _append_rule(root: Path, attr: Path, line: str) -> None:
    """Append just the rule to both copies, preserving staged and unstaged edits."""
    name = attr.relative_to(root).as_posix()
    indexed = dataset._ask(["show", f":{name}"], cwd=root) or ""
    contents = indexed + ("" if not indexed or indexed.endswith("\n") else "\n") + line
    blob = dataset._git(["hash-object", "-w", "--stdin"], cwd=root, stdin=contents).strip()
    mode = dataset._git(["--literal-pathspecs", "ls-files", "-s", "--", name], cwd=root)[:6]
    attr.parent.mkdir(parents=True, exist_ok=True)
    with attr.open("ab+") as stream:
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        stream.write(line.encode())
    dataset._git(["update-index", "--add", "--cacheinfo", mode or "100644", blob, name], cwd=root)


def _record(root: Path, key: str, remote: str, relative: str) -> None:
    origin = json.dumps((remote, relative), ensure_ascii=False, separators=(",", ":"))
    command = ["annex", "metadata", "--key", key]
    if origin not in dataset._git([*command, "--get", "lc-source"], cwd=root).splitlines():
        dataset._git([*command, "-s", f"lc-source+={origin}"], cwd=root)


def _archive_for(
    source: Path, dest: Path, ssh: str, here: dict[str, dict[str, str]],
    archived: list[sources.Archive],
) -> tuple[Path, str, str]:
    """Choose the directory remote that owns this source, including one inherited by a clone."""
    # data/survey/ identifies the archive when the source has that ancestor. For a
    # stand-alone file the directory containing it is the archive.
    existing_mounts = {
        Path(path): name for name, cfg in here.items() if (path := cfg.get("annex-directory"))
    }
    advertised_dirs = {archive.address: archive.name for archive in archived if archive.address}
    for archive in archived:
        shared = archive.shared
        if shared and shared in source.parents and archive.name not in existing_mounts.values():
            existing_mounts.setdefault(shared, archive.name)
    folder = next((p for p in source.parents if p in existing_mounts), source.parent)
    if folder not in existing_mounts and len(dest.parts) >= 3 and dest.parts[0] == "data":
        matches = [p for p in source.parents if p.name == dest.parts[1]]
        if len(matches) > 1:
            raise ProjectError(f"ambiguous archive {dest.parts[1]} in {source}")
        if matches:
            (folder,) = matches
    address = ":".join(_ssh(ssh, folder)) if ssh else ""
    known = existing_mounts.get(folder) or advertised_dirs.get(address)
    remote = known or _name(folder)
    if not known and (remote in existing_mounts.values() or remote in advertised_dirs.values()):
        # A basename is a readable default, but two distinct archives can share it.
        suffix = hashlib.sha256(os.fsencode(folder)).hexdigest()[:12]
        remote = f"{remote}-{suffix}"
    return folder, remote, address


def _mounted(root: Path, source: Path, dest: Path, old: str, ssh: str) -> tuple[str, str]:
    if not source.is_file():
        raise ProjectError(f"no mounted regular file at {source}")
    here = dataset._configured(root)
    declared = dataset._declared(root, automatic=False)
    folder, remote, address = _archive_for(
        source, dest, ssh, here, sources.archives(dataset.readers(root))
    )
    relative = source.relative_to(folder).as_posix()
    stamp = sources.file_version(source)
    cache = sources.verification_dir(root)
    measured = ""
    if old and not sources.receipt(cache, old, stamp).is_file():
        # A conflict must leave even the archive's import tree and its shared SSH route alone.
        # A pin of another hash, DataLad's MD5E say, is checked in the same pass.
        measured = content.digest_key(source, old)[0]
    if remote in declared:
        settings = declared[remote]
        if settings.get("type") != "directory" or settings.get("importtree") != "yes":
            raise ProjectError(f"the remote {remote} already names a different source")
        existing = here.get(remote, {}).get("annex-directory")
        if existing and Path(existing) != folder:
            raise ProjectError(f"archive {remote} is already mounted at {existing}")
    elif remote in here:
        raise ProjectError(f"the remote {remote} already exists")
    alias = remote + "-ssh"
    advertised = declared.get(alias, {})
    if (
        address
        and (alias in here or advertised)
        and (
            advertised.get("type") != "rsync"
            or advertised.get("sameas-uuid") != declared.get(remote, {}).get("uuid")
        )
    ):
        raise ProjectError(f"the remote {alias} already names another source")
    if not here.get(remote, {}).get("annex-uuid"):
        setup = (
            ["enableremote", remote]
            if remote in declared
            else ["initremote", remote, "type=directory", "encryption=none", "importtree=yes"]
        )
        dataset._git(["annex", *setup, f"directory={folder}"], cwd=root)
    if remote in declared:
        (archive,) = (reader for reader in dataset.readers(root) if reader.name == remote)
        if not archive.verified:
            expected = archive.settings()
            assert expected is not None  # checked as an archive in a folder above
            dataset.confirm(root, remote, expected)
    # Directory imports use the preferred-content expression to select files;
    # the project's .gitignore says nothing about an archive's paths.
    # git-annex reuses unchanged imports and keeps each file's native version ID.
    pattern = "include=" + escape(relative).replace(" ", "[[:space:]]")
    wanted = dataset._git(["annex", "wanted", remote], cwd=root).strip()
    if pattern not in wanted.split(" or "):
        dataset._git(["annex", "wanted", remote, " or ".join(filter(None, (wanted, pattern)))],
                     cwd=root)
    ref = f"refs/remotes/{remote}/imports:{relative}"
    # An import walks the whole archive folder (measured: 0.9 s for 40,000
    # files). A repeat of a registration whose file this clone verified,
    # and which the import tree already names by its pin, needs none.
    key = (
        dataset.keys(root, [ref]).get(ref, "")
        if old and sources.receipt(cache, old, stamp).is_file()
        and dataset._git_ok(["rev-parse", "--verify", "-q", f"refs/remotes/{remote}/imports"],
                            cwd=root)
        else ""
    )
    if key != old or not key:
        # The pin's own backend where it is a hash, so the archive gives the same key.
        backend = (old.split("-", 1)[0]
                   if old and content.key_fields(old)[0] in hashlib.algorithms_available
                   else "SHA256E")
        dataset._git(
            ["-c", "annex.largefiles=anything", "-c", "annex.dotfiles=true",
             "annex", "import", "imports", "--from", remote, "--no-content",
             "--no-check-gitignore", f"--backend={backend}"],
            cwd=root,
        )
        key = dataset.keys(root, [ref]).get(ref, "")
    if not key:
        raise ProjectError(f"git-annex could not import {relative} from {remote}")
    alternates: tuple[sources.Route, ...] = ()
    if old and key != old:
        digest, size = content.key_sha256(key), content.key_fields(key)[1]
        assert digest is not None and size is not None  # a native import's key
        content.verify_key(old, (digest, size))
        previous = sources.pins(root, [old])[old]
        if (previous.origins or not previous.routes
                or any(r.remote != "web" for r in previous.routes)):
            raise ProjectError(f"{dest} already pins {old} and the archive imported {key}")
        # Native imports use sized keys. Carry every URL of a previously unsized
        # web pin to its byte-identical native key, keeping old revisions retrievable.
        alternates = previous.routes
    elif not old and remote in declared and not sources.receipt(cache, key, stamp).is_file():
        # An existing import can reuse its key by filename and mtime.
        content.verify_key(key, content.digest_file(source))
    if sources.file_version(source) != stamp:
        raise ProjectError(f"{source} changed during registration; try again")
    if address and (advertised.get("rsyncurl") != address
                    or here.get(alias, {}).get("annex-rsyncurl") != address):
        # The directory import already populated the export tree. Its SSH
        # alias only needs to retrieve files by those archive-relative names.
        setup = (
            ["enableremote", alias]
            if advertised
            else ["initremote", alias, f"--sameas={remote}", "type=rsync",
                  "exporttree=yes", "autoenable=true"]
        )
        dataset._git([*dataset.reaching(root), "annex", *setup, f"rsyncurl={address}"], cwd=root)
    if address:
        # A clone can inherit the alias without this local setting.
        dataset._git(["config", f"remote.{alias}.annex-readonly", "true"], cwd=root)
    for route in alternates:
        for url in route.addresses:
            dataset._git(["annex", "registerurl", "--remote=web", key, url], cwd=root)
    _record(root, key, remote, relative)
    if checked := content.key_sha256(key) or measured:
        sources.remember(sources.receipt(cache, key, stamp), checked)
    return key, f"archive {remote}" + (f" at {address} (shared read address)" if address else "")


def _producer(root: Path, checkout: Path, file: str, key: str, ssh: str) -> str:
    """Declare the producer as a read remote for its committed key."""
    declared = dataset._declared(root)
    if ssh:
        host, path = _ssh(ssh, checkout)
        address = f"ssh://{host}{path}"
    else:
        # A plain metadata-only clone can name its SSH origin before git-annex
        # has assigned local UUIDs.
        holders = (
            {copy["uuid"] for copy in dataset.whereis(checkout, [key]).get(key, [])}
            if dataset.is_annexed(checkout)
            else None
        )
        declared_there = dataset._declared(checkout)
        endpoints = {
            address
            for name, cfg in dataset._configured(checkout).items()
            if (address := cfg.get("url", ""))
            and dataset.ssh_location(address)
            and (
                holders is None
                or (cfg.get("annex-uuid") or declared_there.get(name, {}).get("uuid")) in holders
            )
        }
        endpoints.update(
            cfg["location"]
            for cfg in declared_there.values()
            if (holders is None or cfg["uuid"] in holders)
            and cfg.get("location", "").startswith("ssh://")
        )
        if len(endpoints) != 1:
            raise ProjectError(
                f"{file} ({key}) needs one durable SSH holder; specify --ssh "
                "HOST:/PATH to the producer's annex"
            )
        address = endpoints.pop()
    remote = next((name for name, cfg in declared.items() if cfg.get("location") == address), "")
    if not remote:
        remote = _name(Path(urlsplit(address).path))
        taken = dataset._declared(root, automatic=False).keys() | dataset._configured(root).keys()
        if remote in taken:
            # A basename is a readable default, but two producers can share it.
            remote = f"{remote}-{hashlib.sha256(address.encode()).hexdigest()[:12]}"
        dataset._git(
            [*dataset.reaching(root), "annex", "initremote", remote, "type=git",
             f"location={address}", "autoenable=true"],
            cwd=root,
        )
        dataset._git(["config", f"remote.{remote}.annex-readonly", "true"], cwd=root)
        dataset._git(["annex", "group", remote, "source"], cwd=root)
    uuid = dataset._declared(root)[remote]["uuid"]
    if uuid not in {copy["uuid"] for copy in dataset.whereis(root, [key]).get(key, [])}:
        dataset._git(["annex", "setpresentkey", key, uuid, "1"], cwd=root)
    _record(root, key, remote, file)
    return address


def _url(root: Path, url: str, dest: str, old: str, trusted: str) -> str:
    """Register a web location for a known key, or let addurl download and key a new file."""
    if trusted and not re.fullmatch(r"[a-fA-F0-9]{64}", trusted):
        raise ProjectError("--sha256 takes the 64 hexadecimal digits of a SHA-256 digest")
    if old or trusted:
        if old and trusted and content.key_sha256(old) != "sha256:" + trusted.lower():
            raise ProjectError(f"{dest} pins {old}; the supplied SHA-256 differs")
        key = old or f"SHA256--{trusted.lower()}"
        dataset._git(["annex", "registerurl", "--remote=web", key, url], cwd=root)
        return key
    dataset._git(
        ["-c", "annex.largefiles=anything", "-c", "annex.dotfiles=true",
         "annex", "addurl", "--raw", "--backend=SHA256", f"--file={dest}", "--", url],
        cwd=root,
    )
    return dataset._git(["annex", "lookupkey", "--", dest], cwd=root).strip()


def register(
    root: Path,
    source: str,
    path: str,
    *,
    ssh: str = "",
    sha256: str = "",
) -> str:
    """Stage an external pin and report the archive or URL used for reads.

    Args:
        root: The project root.
        source: Mounted filename, file in a producer checkout, or direct HTTPS URL.
        path: The destination relative to the project root.
        ssh: Optional advertised SSH host and archive root.
        sha256: Optional trusted digest of the bytes at a versioned HTTPS URL.
    """
    dest = Path(path)
    if (
        dest.is_absolute()
        or not dest.parts
        or ".." in dest.parts
        or any(p.lower() in {".git", ".gitattributes", ".lightcone"} for p in dest.parts)
        or (root / dest.parent).resolve() != root.resolve() / dest.parent
        or any(p.exists() and not p.is_dir() for p in (root / dest).parents)
        or any(ord(c) < 32 for c in path + source)
    ):
        raise ProjectError(f"{path!r} must name a file inside the project")
    if not dataset.is_annexed(root):
        raise ProjectError("git-annex is not set up in this clone; run `lc init`")
    remote_url = urlsplit(source) if "://" in source else None
    if remote_url and (
        remote_url.scheme != "https" or not remote_url.hostname or remote_url.username is not None
    ):
        raise ProjectError("register a direct HTTPS file URL without embedded credentials")
    if sha256 and not remote_url:
        raise ProjectError("--sha256 requires an HTTPS source")
    if ssh and remote_url:
        raise ProjectError("--ssh requires a local source")
    name = dest.as_posix()
    git_dir = dataset._git(["rev-parse", "--git-common-dir"], cwd=root).strip()
    # A directory, not flock: NERSC home filesystems do not support flock.
    lock = root / git_dir / "lc-registering"
    try:
        lock.mkdir()
    except FileExistsError:
        raise ProjectError(
            f"another registration holds {lock}. If none is running, remove that empty "
            "lock directory."
        ) from None
    try:
        old = dataset.keys(root, [f":{name}"]).get(f":{name}", "")
        changes = dataset.status(root, [name], untracked_files=True)
        if (
            any(code not in ("A ",) for code, _ in changes)
            or not old
            and (
                os.path.lexists(root / dest)
                or dataset._git(["--literal-pathspecs", "ls-files", "--", name], cwd=root).strip()
            )
        ):
            raise ProjectError(f"{name} is occupied or has local edits")
        if rule := dataset.ignore_rule(root, name):
            raise ProjectError(f"{name} is ignored by {rule}")
        line = _attribute(root, name)
        attrs = root / dest.parent / ".gitattributes"
        if line and (
            attrs.is_symlink()
            or dataset._git(
                ["--literal-pathspecs", "ls-files", "--unmerged", "--", str(attrs)],
                cwd=root,
            )
        ):
            raise ProjectError(f"cannot add a rule to the linked or unmerged {attrs}")
        if remote_url:
            key, route = _url(root, source, name, old, sha256), source
        else:
            local = (root / source).absolute()
            local = local.parent.resolve() / local.name
            if local.is_relative_to(root):
                raise ProjectError(f"{local} is inside the project; register an external source")
            repository = (
                dataset._ask(["rev-parse", "--show-toplevel"], cwd=local.parent)
                if local.parent.is_dir()
                else None
            )
            checkout = Path(repository.strip()) if repository else None
            key = ""
            if checkout and local.is_relative_to(checkout):
                file = local.relative_to(checkout).as_posix()
                commit = dataset._ask(["rev-parse", "--verify", "HEAD"], cwd=checkout)
                if commit:
                    # Ask our initialized annex about the producer's commit. Running
                    # git-annex in a plain clone would initialize and modify that clone.
                    objects = dataset._git(
                        ["rev-parse", "--path-format=absolute", "--git-path", "objects"],
                        cwd=checkout,
                    ).strip()
                    env = project.child_env()
                    alternates = [json.dumps(objects, ensure_ascii=False)]
                    if previous := env.get("GIT_ALTERNATE_OBJECT_DIRECTORIES"):
                        alternates.append(previous)
                    env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.pathsep.join(alternates)
                    key = project._run(
                        ["git", "annex", "lookupkey", "--ref", f"{commit.strip()}:{file}"],
                        cwd=root,
                        env=env,
                    ).stdout.strip()
            if key and checkout:
                if old and key != old:
                    raise ProjectError(f"{name} pins {old}; the producer pins {key}")
                route = _producer(root, checkout, file, key, ssh)
            else:
                key, route = _mounted(root, local.resolve(), dest, old, ssh)
        if line:
            _append_rule(root, attrs, line)
        if not old and not (remote_url and not sha256):
            dataset._git(["annex", "fromkey", "--force", "--", key, name], cwd=root)
        elif old and old != key:
            dataset._git(["annex", "rekey", "--force", "--", name, key], cwd=root)
        return f"{name}  {key}  {route}"
    except (OSError, ValueError) as error:
        raise ProjectError(str(error)) from error
    finally:
        lock.rmdir()
