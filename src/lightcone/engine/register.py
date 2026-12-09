"""Stage an external file's annex pin and register the read routes for that key.

A mounted archive is a directory import, optionally accessible via an rsync alias.
HTTPS uses the native web remote. A producer checkout contributes only its committed
key and the advertised address of its annex. A folder pins each of its files as a
registration of that file alone would, but reads one no mount or `data/<name>` claims
from the folder itself, and imports each archive once for all of them.
The files of a folder in a checkout are those its commit holds there.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from glob import escape
from pathlib import Path, PurePosixPath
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


def _attribute(root: Path, names: list[str]) -> list[str]:
    """The literal rule each path needs, including on projects with a size threshold."""
    given: dict[str, list[str]] = {name: [] for name in names}
    for options in ([], ["--cached"]):
        attrs = dataset._git(
            ["check-attr", *options, "-z", "--stdin", "filter", "annex.largefiles"],
            cwd=root,
            stdin="".join(f"{name}\0" for name in names),
        ).split("\0")
        for name, _, value in zip(attrs[::3], attrs[1::3], attrs[2::3]):
            given[name].append(value)
    rules = []
    for name in names:
        # Write beside the pin so a nested attributes file cannot take precedence.
        pattern = re.sub(r"([*?\[\\])", r"\\\1", "/" + Path(name).name)
        rules.append("" if given[name] == ["annex", "anything"] * 2 else
                     json.dumps(pattern, ensure_ascii=False)
                     + " filter=annex annex.largefiles=anything\n")
    return rules


def _append_rule(root: Path, attr: Path, line: str) -> None:
    """Append just the rules to both copies, preserving staged and unstaged edits."""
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


def _record(root: Path, origins: list[tuple[str, str, str]]) -> None:
    """Add each key's remote and its path there to the sources of that key."""
    added: dict[str, list[str]] = {}
    for key, remote, relative in origins:
        added.setdefault(key, []).append(
            json.dumps((remote, relative), ensure_ascii=False, separators=(",", ":"))
        )
    command = ["annex", "metadata", "--batch", "--json"]
    asked = dataset._git(command, cwd=root,
                         stdin="".join(json.dumps({"key": key}) + "\n" for key in added))
    known = {item["key"]: item["fields"].get("lc-source", [])
             for item in map(json.loads, filter(None, asked.splitlines()))}
    # Given in a batch, a field takes the values given: the known ones are given again.
    changed = {key: [*known[key], *(v for v in dict.fromkeys(values) if v not in known[key])]
               for key, values in added.items() if not set(values) <= set(known[key])}
    if changed:
        dataset._git(command, cwd=root, stdin="".join(
            json.dumps({"key": key, "fields": {"lc-source": values}}) + "\n"
            for key, values in changed.items()
        ))


def _archive_for(
    source: Path, dest: Path, ssh: str, here: dict[str, dict[str, str]],
    archived: list[sources.Archive], registered: Path | None = None,
) -> tuple[Path, str, str]:
    """Choose the directory remote that owns this source, including one inherited by a clone."""
    # data/survey/ identifies the archive when the source has that ancestor, the folder
    # registered or one above it. For a stand-alone file the directory containing it is
    # the archive, and for a file of a registered folder the folder: its own would make
    # an archive of each subfolder.
    existing_mounts = {
        Path(path): name for name, cfg in here.items() if (path := cfg.get("annex-directory"))
    }
    advertised_dirs = {archive.address: archive.name for archive in archived if archive.address}
    for archive in archived:
        shared = archive.shared
        if shared and shared in source.parents and archive.name not in existing_mounts.values():
            existing_mounts.setdefault(shared, archive.name)
    folder = next((p for p in source.parents if p in existing_mounts),
                  registered or source.parent)
    if folder not in existing_mounts and len(dest.parts) >= 3 and dest.parts[0] == "data":
        matches = [p for p in source.parents if p.name == dest.parts[1]
                   and (registered is None or registered.is_relative_to(p))]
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


@contextmanager
def _naming(source: Path, named: bool) -> Iterator[None]:
    """Name the file a check refuses, where it is one of many registered at once."""
    try:
        yield
    except ProjectError as error:
        if not named:
            raise
        raise ProjectError(f"{source}: {error}") from error


def _import(
    root: Path, remote: str, files: list[tuple[str, str, sources.Version]], cache: Path,
    within: str | None = None,
) -> None:
    """Import an archive's files without their content, unless it names each by its pin.

    Args:
        root: The project root.
        remote: The archive.
        files: Each file's path in the archive, the key it pins now, if any, and its
            filesystem version.
        cache: The clone's verification receipts.
        within: The folder of the archive whose every file these are, empty for the
            whole archive, which one pattern then selects; None to select each file.
    """
    # An import walks the whole archive folder (measured: 0.9 s for 40,000
    # files). A repeat of a registration whose file this clone verified,
    # and which the import tree already names by its pin, needs none.
    refs = [f"refs/remotes/{remote}/imports:{relative}" for relative, _, _ in files]
    verified = [ref for ref, (_, old, stamp) in zip(refs, files, strict=True)
                if old and sources.receipt(cache, old, stamp).is_file()]
    known = (
        dataset.keys(root, verified)
        if verified and dataset._git_ok(
            ["rev-parse", "--verify", "-q", f"refs/remotes/{remote}/imports"], cwd=root)
        else {}
    )
    # The pin's own backend where it is a hash, so the archive gives the same key.
    # Each backend's files are imported on their own, as one by one they would be.
    backends: dict[str, list[tuple[str, str, str]]] = {}
    for ref, (relative, old, _) in zip(refs, files, strict=True):
        backend = (old.split("-", 1)[0]
                   if old and content.key_fields(old)[0] in hashlib.algorithms_available
                   else "SHA256E")
        backends.setdefault(backend, []).append((ref, relative, old))
    for backend, group in backends.items():
        # Directory imports use the preferred-content expression to select files.
        # git-annex reuses unchanged imports and keeps each file's native version ID.
        # Its `*` matches a `/` too, and its import takes no link, no special file
        # and nothing in a `.git` (measured), none of which a folder registers.
        if within is not None and len(backends) == 1:
            patterns = ["include=" + escape(f"{within}/" if within else "")
                        .replace(" ", "[[:space:]]") + "*"]
        else:
            patterns = ["include=" + escape(relative).replace(" ", "[[:space:]]")
                        for _, relative, _ in group]
        wanted = dataset._git(["annex", "wanted", remote], cwd=root).strip()
        if added := [p for p in dict.fromkeys(patterns) if p not in wanted.split(" or ")]:
            dataset._git(["annex", "wanted", remote, " or ".join(filter(None, (wanted, *added)))],
                         cwd=root)
        if any(known.get(ref, "") != old or not old for ref, _, old in group):
            dataset._git(
                ["-c", "annex.largefiles=anything", "-c", "annex.dotfiles=true",
                 "annex", "import", "imports", "--from", remote, "--no-content",
                 f"--backend={backend}"],
                cwd=root,
            )


def _mounted(
    root: Path, files: list[tuple[Path, Path, str]], ssh: str, registered: Path | None = None,
    whole: bool = False,
) -> list[tuple[str, str]]:
    """Register mounted files from their archives, importing each archive once.

    Args:
        root: The project root.
        files: Each file's resolved source, its destination and the key it pins now, if any.
        ssh: Optional advertised SSH host and archive root.
        registered: The folder registered, whose files these are, if one was.
        whole: Whether these are all of its files.

    Returns:
        Each file's key and the read route registered for it.
    """
    here = dataset._configured(root)
    declared = dataset._declared(root, automatic=False)
    archived = sources.archives(dataset.readers(root))
    cache = sources.verification_dir(root)
    # Each file goes to the archive a registration of it alone would choose after
    # those before it, which would have mounted and advertised theirs; a file of a
    # folder that no mount or `data/<name>` claims goes to the folder's.
    chosen = {name: dict(settings) for name, settings in here.items()}
    archives: dict[str, tuple[Path, str]] = {}
    mounts = []
    for source, dest, old in files:
        if not source.is_file():
            raise ProjectError(f"no mounted regular file at {source}")
        folder, remote, address = _archive_for(source, dest, ssh, chosen, archived, registered)
        if archives.setdefault(remote, (folder, address))[0] != folder:
            raise ProjectError(f"archive {remote} is already mounted at {archives[remote][0]}")
        chosen.setdefault(remote, {}).setdefault("annex-directory", str(folder))
        if address:
            archived.append(sources.Archive(remote, "", folder, address))
        stamp = sources.file_version(source)
        measured = ""
        if old and not sources.receipt(cache, old, stamp).is_file():
            # A conflict must leave even the archive's import tree and its shared SSH route
            # alone. A pin of another hash, DataLad's MD5E say, is checked in the same pass.
            with _naming(source, len(files) > 1):
                measured = content.digest_key(source, old)[0]
        mounts.append((remote, source.relative_to(folder).as_posix(), stamp, measured))
    for remote, (folder, address) in archives.items():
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
    for remote, (folder, _) in archives.items():
        if not here.get(remote, {}).get("annex-uuid"):
            setup = (
                ["enableremote", remote]
                if remote in declared
                else ["initremote", remote, "type=directory", "encryption=none", "importtree=yes"]
            )
            dataset._git(["annex", *setup, f"directory={folder}"], cwd=root)
        if remote in declared:
            (archive,) = (reader for reader in dataset.readers(root) if reader.name == remote)
            expected = archive.settings()
            assert expected is not None  # checked as an archive in a folder above
            dataset.confirm(root, remote, expected)
        # A folder that is all in one archive is selected by one pattern, however many
        # files it holds: an import matches every file of the archive against each.
        within = None
        if registered is not None and whole and len(archives) == 1:
            within = ("" if registered == folder or not registered.is_relative_to(folder)
                      else registered.relative_to(folder).as_posix())
        _import(root, remote, [(relative, old, stamp) for (_, _, old), (owner, relative, stamp, _)
                               in zip(files, mounts, strict=True) if owner == remote],
                cache, within)
    refs = [f"refs/remotes/{remote}/imports:{relative}" for remote, relative, _, _ in mounts]
    imported = dataset.keys(root, refs)
    alternates: list[tuple[sources.Route, ...]] = []
    for (source, dest, old), (remote, relative, stamp, _), ref in zip(files, mounts, refs,
                                                                      strict=True):
        key = imported.get(ref, "")
        if not key:
            raise ProjectError(f"git-annex could not import {relative} from {remote}")
        carried: tuple[sources.Route, ...] = ()
        if old and key != old:
            digest, size = content.key_sha256(key), content.key_fields(key)[1]
            assert digest is not None and size is not None  # a native import's key
            with _naming(source, len(files) > 1):
                content.verify_key(old, (digest, size))
            previous = sources.pins(root, [old])[old]
            if (previous.origins or not previous.routes
                    or any(r.remote != "web" for r in previous.routes)):
                raise ProjectError(f"{dest} already pins {old} and the archive imported {key}")
            # Native imports use sized keys. Carry every URL of a previously unsized
            # web pin to its byte-identical native key, keeping old revisions retrievable.
            carried = previous.routes
        elif not old and remote in declared and not sources.receipt(cache, key, stamp).is_file():
            # An existing import can reuse its key by filename and mtime.
            with _naming(source, len(files) > 1):
                content.verify_key(key, content.digest_file(source))
        if sources.file_version(source) != stamp:
            raise ProjectError(f"{source} changed during registration; try again")
        alternates.append(carried)
    for remote, (_, address) in archives.items():
        alias = remote + "-ssh"
        advertised = declared.get(alias, {})
        if address and (advertised.get("rsyncurl") != address
                        or here.get(alias, {}).get("annex-rsyncurl") != address):
            setup = (
                ["enableremote", alias]
                if advertised
                else ["initremote", alias, f"--sameas={remote}", "type=rsync",
                      "importtree=yes", "autoenable=true"]
            )
            dataset._git([*dataset.reaching(root), "annex", *setup, f"rsyncurl={address}"],
                         cwd=root)
    _record(root, [(imported[ref], remote, relative)
                   for ref, (remote, relative, _, _) in zip(refs, mounts, strict=True)])
    routes = []
    for ref, carried, (remote, _, stamp, measured) in zip(refs, alternates, mounts, strict=True):
        key = imported[ref]
        for route in carried:
            for url in route.addresses:
                dataset._git(["annex", "registerurl", "--remote=web", key, url], cwd=root)
        if checked := content.key_sha256(key) or measured:
            sources.remember(sources.receipt(cache, key, stamp), checked)
        address = archives[remote][1]
        routes.append((key, f"archive {remote}"
                       + (f" at {address} (shared read address)" if address else "")))
    return routes


def _producer(root: Path, checkout: Path, files: list[tuple[str, str]], ssh: str) -> list[str]:
    """Declare the producer as a read remote for its committed keys.

    Args:
        root: The project root.
        checkout: The producer's checkout.
        files: Each file's path in the checkout and the key its commit gives it.
        ssh: Optional advertised SSH host and annex root.

    Returns:
        The address of the producer's annex each file is read from.
    """
    declared = dataset._declared(root)
    keys = [key for _, key in files]
    if ssh:
        host, path = _ssh(ssh, checkout)
        addresses = [f"ssh://{host}{path}"] * len(files)
    else:
        # A plain metadata-only clone can name its SSH origin before git-annex
        # has assigned local UUIDs.
        found = dataset.whereis(checkout, keys) if dataset.is_annexed(checkout) else None
        declared_there = dataset._declared(checkout)
        configured = dataset._configured(checkout)
        addresses = []
        for file, key in files:
            holders = None if found is None else {copy["uuid"] for copy in found.get(key, [])}
            endpoints = {
                address
                for name, cfg in configured.items()
                if (address := cfg.get("url", ""))
                and dataset.ssh_location(address)
                and (
                    holders is None
                    or (cfg.get("annex-uuid") or declared_there.get(name, {}).get("uuid"))
                    in holders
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
            addresses.append(endpoints.pop())
    for address in dict.fromkeys(addresses):
        if any(cfg.get("location") == address for cfg in declared.values()):
            continue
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
    declared = dataset._declared(root)
    remotes = {address: next(name for name, cfg in declared.items()
                             if cfg.get("location") == address) for address in addresses}
    present = dataset.whereis(root, keys)
    absent = {
        (key, uuid)
        for key, address in zip(keys, addresses, strict=True)
        if (uuid := declared[remotes[address]]["uuid"])
        not in {copy["uuid"] for copy in present.get(key, [])}
    }
    if absent:
        dataset._git(["annex", "setpresentkey", "--batch"], cwd=root,
                     stdin="".join(f"{key} {uuid} 1\n" for key, uuid in sorted(absent)))
    _record(root, [(key, remotes[address], file)
                   for (file, key), address in zip(files, addresses, strict=True)])
    return addresses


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


def _local(
    root: Path, files: list[str], names: list[str], olds: list[str], ssh: str,
    links: set[str], folder: Path | None, walked: bool,
) -> list[tuple[str, str]]:
    """Register each local file's read route: its producer's annex where a checkout
    commits it, otherwise its archive.

    Args:
        root: The project root.
        files: Each file as given.
        names: Each one's destination.
        olds: The key each destination pins now, if any.
        ssh: Optional advertised SSH host and archive or annex root.
        links: The files a checkout commits as links, which have to be annexed.
        folder: The folder registered, whose files these all are, if one was.
        walked: Whether that folder's files are what is on disk there.

    Returns:
        Each file's key and the read route registered for it.
    """
    found = []
    checkouts: dict[Path, Path | None] = {}
    for file in files:
        local = (root / file).absolute()
        local = local.parent.resolve() / local.name
        if local.is_relative_to(root):
            raise ProjectError(f"{local} is inside the project; register an external source")
        if local.parent not in checkouts:
            repository = (
                dataset._ask(["rev-parse", "--show-toplevel"], cwd=local.parent)
                if local.parent.is_dir()
                else None
            )
            checkouts[local.parent] = Path(repository.strip()) if repository else None
        found.append(local)
    pinned: dict[Path, tuple[Path, str]] = {}
    for checkout in dict.fromkeys(filter(None, checkouts.values())):
        committed = [local for local in found
                     if checkouts[local.parent] == checkout and local.is_relative_to(checkout)]
        commit = dataset._ask(["rev-parse", "--verify", "HEAD"], cwd=checkout)
        if committed and commit:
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
            looked = project._run(
                ["git", "annex", "lookupkey", "--ref", "--batch", "-z"],
                cwd=root,
                env=env,
                stdin="".join(f"{commit.strip()}:{local.relative_to(checkout).as_posix()}\0"
                              for local in committed),
            )
            if looked.returncode == 0:
                pinned.update((local, (checkout, key)) for local, key
                              in zip(committed, looked.stdout.splitlines(), strict=True) if key)
    for file, local in zip(files, found, strict=True):
        if file in links and local not in pinned:
            raise ProjectError(f"{local} is a link git keeps, not an annexed file")
    routes: dict[int, tuple[str, str]] = {}
    produced: dict[Path, list[int]] = {}
    mounted: dict[int, tuple[Path, Path, str]] = {}
    for index, (local, name, old) in enumerate(zip(found, names, olds, strict=True)):
        if local in pinned:
            checkout, key = pinned[local]
            if old and key != old:
                raise ProjectError(f"{name} pins {old}; the producer pins {key}")
            produced.setdefault(checkout, []).append(index)
        else:
            mounted[index] = (local.resolve(), Path(name), old)
    if produced and mounted and ":" in ssh:
        # One path cannot be both the producer's annex and the folder's archive.
        raise ProjectError(
            f"the files of {folder} are read both from the producer's annex and from "
            "the folder itself: give --ssh HOST alone, and each read address is "
            "taken from its own path"
        )
    if mounted:
        # One pattern selects a folder's files where all of them are read there,
        # and they are all of what is on disk there.
        whole = walked and len(mounted) == len(files)
        routes.update(zip(mounted, _mounted(root, list(mounted.values()), ssh, folder, whole),
                          strict=True))
    # After the archive: a producer's declaration takes a name no remote has, where
    # an archive's refuses one a producer of the same folder took.
    for checkout, indexes in produced.items():
        keys = [pinned[found[index]][1] for index in indexes]
        addresses = _producer(root, checkout, [
            (found[index].relative_to(checkout).as_posix(), key)
            for index, key in zip(indexes, keys, strict=True)
        ], ssh)
        routes.update(zip(indexes, zip(keys, addresses, strict=True), strict=True))
    return [routes[index] for index in range(len(files))]


def _files(folder: Path) -> list[str]:
    """Each file of a folder no checkout holds, recursively, by its path in it.

    A `.git` is a repository's own, never a file of the folder, as git-annex imports
    one. A link or a special file is refused: which file it stands for is not the
    folder's to say.
    """

    def unreadable(error: OSError) -> None:
        raise error

    found = []
    try:
        for top, folders, names in os.walk(folder, onerror=unreadable):
            folders[:] = [name for name in folders if name != ".git"]
            for name in [*folders, *names]:
                file = Path(top, name)
                mode = os.lstat(file).st_mode
                if name == ".git" or stat.S_ISDIR(mode):
                    continue
                if stat.S_ISLNK(mode):
                    raise ProjectError(f"{file} is a link, not a file")
                if not stat.S_ISREG(mode):
                    raise ProjectError(f"{file} is not a regular file")
                found.append(file.relative_to(folder).as_posix())
    except OSError as error:
        raise ProjectError(f"cannot read {error.filename}: {error.strerror}") from error
    return sorted(found)


def _committed(folder: Path) -> tuple[list[str], set[str]]:
    """The files a checkout's commit holds in a folder of it, by their paths in the
    folder, and those of them it holds as links.

    A producer contributes only what it committed, and an annexed file it locked, as
    DataLad does by default, is committed as a link.
    """
    files, links = [], set()
    listed = dataset._ask(["ls-tree", "-r", "-z", "HEAD"], cwd=folder) or ""
    for entry in filter(None, listed.split("\0")):
        head, _, file = entry.partition("\t")
        mode = head.split()[0]
        if mode == "160000":
            raise ProjectError(
                f"{folder / file} is a subdataset or submodule; register it on its own"
            )
        files.append(file)
        if mode == "120000":
            links.add(file)
    return sorted(files), links


def _vacant(root: Path, names: list[str], scope: str) -> list[tuple[str, str, Path]]:
    """Refuse every destination that is occupied, edited or ignored, or whose rule cannot
    be added, before any is staged.

    Args:
        root: The project root.
        names: The destinations.
        scope: The destination named, a folder that holds them all for a folder.

    Returns:
        For each, the key it pins now, if any, the attributes rule it needs, if any, and
        the attributes file that rule goes in.
    """
    wanted = set(names)
    edited: set[str] = set()
    tracked: set[str] = set()
    # What git lists at a destination, or under it as a folder, is at that destination.
    for code, path in dataset.status(root, [scope], untracked_files=True):
        if code != "A ":
            edited.update({path, *map(str, PurePosixPath(path).parents)} & wanted)
    indexed = set(filter(None, dataset._git(
        ["--literal-pathspecs", "ls-files", "-z", "--", scope], cwd=root).split("\0")))
    for path in indexed:
        tracked.update({path, *map(str, PurePosixPath(path).parents)} & wanted)
    olds = dataset.keys(root, [f":{name}" for name in names if name in indexed])
    for name in names:
        if name in edited or not olds.get(f":{name}") and (
            os.path.lexists(root / name) or name in tracked
        ):
            raise ProjectError(f"{name} is occupied or has local edits")
    # NUL-separated and on stdin: a folder holds more paths than a command line.
    # `check-ignore` takes `-z` no other way.
    ignored = project._run(
        ["git", "check-ignore", "-v", "-z", "--no-index", "--stdin"],
        cwd=root,
        stdin="".join(f"{name}\0" for name in names),
    ).stdout.split("\0")
    if len(ignored) >= 4:
        rules, number, pattern, name = ignored[:4]
        raise ProjectError(f"{name} is ignored by {rules}:{number}:{pattern}")
    lines = _attribute(root, names)
    attrs = [root / Path(name).parent / ".gitattributes" for name in names]
    for file in dict.fromkeys(file for file, line in zip(attrs, lines, strict=True) if line):
        if file.is_symlink() or dataset._git(
            ["--literal-pathspecs", "ls-files", "--unmerged", "--", str(file)], cwd=root,
        ):
            raise ProjectError(f"cannot add a rule to the linked or unmerged {file}")
    return [(olds.get(f":{name}", ""), line, file)
            for name, line, file in zip(names, lines, attrs, strict=True)]


def register(
    root: Path,
    source: str,
    path: str,
    *,
    ssh: str = "",
    sha256: str = "",
) -> str:
    """Stage an external pin, or one for each file of a folder, and report the reads.

    Each file of a folder is pinned at its path under the destination, as it would
    be registered on its own, but read from the folder where no mount or `data/<name>`
    names its archive. Every destination is checked before any is staged.

    Args:
        root: The project root.
        source: Mounted filename or folder, file or folder in a producer checkout, or
            direct HTTPS URL.
        path: The destination relative to the project root, a folder for a folder.
        ssh: Optional advertised SSH host and archive root.
        sha256: Optional trusted digest of the bytes at a versioned HTTPS URL.

    Returns:
        A line for each pin staged: its path, its key and the archive or URL used for reads.
    """
    remote_url = urlsplit(source) if "://" in source else None
    given = (root / source).absolute()
    given = given.parent.resolve() / given.name
    folder = given.resolve() if not remote_url and given.is_dir() else None
    pairs = [(source, path)]
    links: set[str] = set()
    walked = False
    if folder:
        # A folder of a checkout is what its commit holds there; any other is what
        # is on disk.
        if dataset._ask(["rev-parse", "--show-toplevel"], cwd=folder) is not None:
            files, linked = _committed(folder)
            links = {str(given / file) for file in linked}
        else:
            files, walked = _files(folder), True
        if not files:
            raise ProjectError(
                f"no {'' if walked else 'committed '}file to register in {given}"
            )
        pairs = [(str(given / file), (Path(path) / file).as_posix()) for file in files]
    for at, name in pairs:
        dest = Path(name)
        if (
            dest.is_absolute()
            or not dest.parts
            or ".." in dest.parts
            or any(p.lower() in {".git", ".gitattributes", ".lightcone"} for p in dest.parts)
            or (root / dest.parent).resolve() != root.resolve() / dest.parent
            or any(p.exists() and not p.is_dir() for p in (root / dest).parents)
            or any(ord(c) < 32 for c in name + at)
        ):
            raise ProjectError(f"{name!r} must name a file inside the project")
    if not dataset.is_annexed(root):
        raise ProjectError("git-annex is not set up in this clone; run `lc init`")
    if remote_url and (
        remote_url.scheme != "https" or not remote_url.hostname or remote_url.username is not None
    ):
        raise ProjectError("register a direct HTTPS file URL without embedded credentials")
    if sha256 and not remote_url:
        raise ProjectError("--sha256 requires an HTTPS source")
    if ssh and remote_url:
        raise ProjectError("--ssh requires a local source")
    names = [Path(name).as_posix() for _, name in pairs]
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
        checked = _vacant(root, names, Path(path).as_posix())
        routes = (
            [(_url(root, source, names[0], checked[0][0], sha256), source)] if remote_url
            else _local(root, [at for at, _ in pairs], names, [old for old, _, _ in checked],
                        ssh, links, folder, walked)
        )
        rules: dict[Path, str] = {}
        for _, line, attrs in checked:
            if line:
                rules[attrs] = rules.get(attrs, "") + line
        for attrs, line in rules.items():
            _append_rule(root, attrs, line)
        made = [(key, name) for name, (old, _, _), (key, _) in zip(names, checked, routes,
                                                                    strict=True)
                if not old and not (remote_url and not sha256)]
        if made:
            answers = dataset._run(
                ["annex", "fromkey", "--force", "--batch", "-z", "--json",
                 "--json-error-messages"],
                cwd=root,
                stdin="".join(f"{key} {name}\0" for key, name in made),
            )
            for answer in map(json.loads, filter(None, answers.stdout.splitlines())):
                if not answer["success"]:
                    raise ProjectError(f"could not stage {answer['file']}: "
                                       + " ".join(answer["error-messages"]))
            if answers.returncode:
                raise ProjectError(f"`git annex fromkey` failed:\n{answers.stderr.strip()}")
        for name, (old, _, _), (key, _) in zip(names, checked, routes, strict=True):
            if old and old != key:
                dataset._git(["annex", "rekey", "--force", "--", name, key], cwd=root)
        return "\n".join(f"{name}  {key}  {route}"
                         for name, (key, route) in zip(names, routes, strict=True))
    except (OSError, ValueError) as error:
        raise ProjectError(str(error)) from error
    finally:
        lock.rmdir()
