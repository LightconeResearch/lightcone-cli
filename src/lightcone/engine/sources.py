"""Read addresses for annex keys, and the files those keys can be read from here.

git-annex owns addresses, holders and transfers. A key imported from a mounted archive
also carries its original relative filename in annex metadata: neither the project's
filename nor a later checkout determines where an old pin lives on the mount.

``local_files`` looks up candidates through git-annex in one batch per local repository.
``LocalFile.resolve`` checks those candidates on the shared filesystem. A recipe reads
its selected file through the same verifier to obtain the digest for its ASTRA record.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from lightcone.engine import content, dataset, plan
from lightcone.engine.project import ProjectError


def read_pin(path: Path, key: str) -> content.Digest:
    """Verify the key against the readable file and return the SHA-256 ASTRA records."""
    try:
        version = content.stamp(path)
        if not path.is_file():
            raise ProjectError(f"{path} is not a regular file")
        digest = content.digest_key(path, key)
        if content.stamp(path) != version:
            raise ProjectError(f"{path} changed during verification")
    except (OSError, ProjectError) as error:
        raise ProjectError(f"cannot supply {key} ({error}). Run `lc fetch`.") from error
    return digest


Version = tuple[int, int, int, int, int]


def file_version(path: Path) -> Version:
    """Identify a local file whose digest this clone has already checked."""
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def verification_dir(root: Path) -> Path:
    """Keep local verification receipts outside the working tree and Git history."""
    common = dataset._git(["rev-parse", "--git-common-dir"], cwd=root).strip()
    return root / common / "lc-verified-inputs"


def receipt(directory: Path, key: str, stamp: Version) -> Path:
    """Name an immutable receipt for the exact key and filesystem object verified here."""
    return directory / hashlib.sha256(json.dumps((key, stamp)).encode()).hexdigest()


def remember(marker: Path, digest: str) -> None:
    """Remember a completed check if the clone can write its local cache."""
    try:
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(digest, encoding="ascii")
    except OSError:
        pass  # A read-only cache just costs another verification.


@dataclass(frozen=True)
class Route:
    """The addresses of one read remote. Git-annex checks presence per remote."""

    remote: str
    addresses: tuple[str, ...]
    # git-annex keeps a previously enabled remote at its old address until verified.
    effective: bool = True

    def check(self, root: Path, key: str) -> str:
        """Ask git-annex whether this remote can supply the key."""
        if not self.effective:
            return f"this clone has not verified the advertised address for {self.remote}"
        return dataset.present(root, key, self.remote)[1]


@dataclass(frozen=True)
class Pin:
    """Sources recorded for one exact key, including local-only registrations."""

    key: str
    origins: tuple[str, ...]
    mounts: tuple[Path, ...]
    routes: tuple[Route, ...]

    @property
    def registered(self) -> bool:
        """Whether the key has an external origin."""
        return bool(self.origins or any(r.remote == "web" for r in self.routes))


def _import_names(root: Path, uuid: str) -> dict[str, list[str]]:
    """Look up original filenames in the trees git-annex imported from this archive."""
    names: dict[str, list[str]] = {}
    log = dataset._ask(["show", "git-annex:export.log"], cwd=root) or ""
    trees = {
        fields[2] for line in log.splitlines() if len(fields := line.split()) >= 3
        and fields[1].partition(":")[2] == uuid and re.fullmatch(r"[a-f0-9]{40,64}", fields[2])
    }
    for tree in trees:
        if dataset._git_ok(["cat-file", "-e", f"{tree}^{{tree}}"], cwd=root):
            for path, key in dataset.annexed(root, tree).items():
                names.setdefault(key, []).append(path)
    return names


@dataclass(frozen=True)
class Archive:
    """A folder git-annex imports registered files from, as this clone reaches it."""

    name: str
    uuid: str
    #: Where this clone has it mounted, or None.
    mounted: Path | None
    #: Its shared SSH read address, from another address of it, or empty.
    address: str

    @property
    def shared(self) -> Path | None:
        """The folder its shared address names, which hosts that share a
        filesystem with the archive's host see at the same path."""
        return Path(self.address.partition(":")[2]) if self.address else None

    @property
    def folder(self) -> Path | None:
        """Where its files can be read on this machine, if anywhere."""
        if self.mounted is None and self.shared is not None and self.shared.is_dir():
            return self.shared
        return self.mounted if self.mounted is None or self.mounted.is_absolute() else None


def archives(readers: Iterable[dataset.Reader]) -> list[Archive]:
    """The archives among the project's read sources, each with its shared address."""
    readers = list(readers)
    aliases = {r.uuid: r.address for r in readers
               if r.imported and r.type == "rsync" and r.address}
    return [
        Archive(r.name, r.uuid, Path(r.active) if r.active else None, aliases.get(r.uuid, ""))
        for r in readers if r.imported and r.type == "directory"
    ]


def pins(root: Path, keys: Iterable[str]) -> dict[str, Pin]:
    """Read source metadata, local directories and advertised routes without contacting them."""
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}
    declared = dataset._declared(root, automatic=False)
    here = dataset._configured(root)
    archived = archives(dataset.readers(root))
    directories = {archive.name: archive.uuid for archive in archived}
    mounted = {archive.name: folder for archive in archived if (folder := archive.folder)}
    native: dict[str, dict[str, list[str]]] = {}
    holders = dataset.whereis(root, wanted)
    metadata = dataset._git(
        ["annex", "metadata", "--batch", "--json"],
        cwd=root,
        stdin="".join(json.dumps({"key": key}) + "\n" for key in wanted),
    )
    result = {}
    for line in filter(None, metadata.splitlines()):
        item = json.loads(line)
        key = item["key"]
        found = holders.get(key, [])
        ids = {copy["uuid"] for copy in found}
        origins: list[str] = []
        mounts: list[Path] = []
        routes: list[Route] = []
        imports: dict[str, set[str]] = {}
        try:
            for value in item["fields"].get("lc-source", []):
                remote, relative = json.loads(value)
                if Path(relative).is_absolute() or ".." in Path(relative).parts:
                    raise ValueError("invalid source path")
                origins.append(f"{remote}:{relative}")
                if remote in directories:
                    imports.setdefault(remote, set()).add(relative)
        except (TypeError, ValueError) as error:
            raise ProjectError(f"unreadable source metadata for {key}: {error}") from error
        for remote, uuid in directories.items():
            if uuid in ids and remote not in imports:
                # A native --no-content import records its paths in the annex export tree.
                # Even if this clone lacks the tree, leave the transfer to an explicit fetch.
                if uuid not in native:
                    native[uuid] = _import_names(root, uuid)
                names = native[uuid].get(key, [])
                origins.extend([f"{remote}:{p}" for p in names] or [remote])
                imports[remote] = set(names)
            if remote in mounted:
                mounts.extend(mounted[remote] / p for p in sorted(imports.get(remote, ())))
        for remote, settings in declared.items():
            uuid = settings["uuid"]
            if uuid not in ids or settings.get("autoenable") != "true":
                continue
            address = settings.get("rsyncurl") or settings.get("location") or settings.get("url")
            if address and (
                address.startswith("https://") or dataset.ssh_location(address)
            ):
                local = here.get(remote, {})
                active = local.get("annex-rsyncurl") or local.get("url")
                routes.append(Route(remote, (address,), active == address))
        # git-annex checks the web remote as a whole. Any of its URLs can supply the key.
        urls = tuple(dict.fromkeys(url for copy in found for url in copy.get("urls", [])
                                  if url.startswith("https://")))
        if urls:
            routes.append(Route("web", urls))
        result[key] = Pin(key, tuple(origins), tuple(dict.fromkeys(mounts)), tuple(routes))
    return result


@dataclass(frozen=True)
class LocalFile:
    """The local candidates for an annex key. Resolving them only reads the filesystem."""

    key: str
    here: Path | None
    candidates: tuple[Path, ...]
    external: bool
    cache: Path

    def read(self, path: Path) -> tuple[tuple[int, int, int], content.Digest]:
        """Verify the exact file a reader will open and return its stamp and SHA-256."""
        version = file_version(path)
        marker = receipt(self.cache, self.key, version)
        try:
            cached = marker.read_text(encoding="ascii")
        except (OSError, UnicodeError):
            cached = ""
        stamp = version[1], version[2], version[3]
        if re.fullmatch(r"sha256:[0-9a-f]{64}", cached):
            # Only a complete digest can be reused, including when readers share the cache.
            if (sha := content.key_sha256(self.key)) is None or cached == sha:
                return stamp, (cached, version[2])
        digest = read_pin(path, self.key)
        if file_version(path) != version:
            raise ProjectError(f"{path} changed while verifying {self.key}")
        remember(marker, digest[0])
        return stamp, digest

    def resolve(self, *, verify_object: bool = False) -> Path:
        """Return a readable local path for the key, trying each candidate in order.

        A receipt avoids hashing the same file again while its filesystem identity
        is unchanged. An explicit fetch also checks SHA-256 objects held by ordinary
        annex repositories. To check the bytes at one filename, narrow the candidates.
        """
        problem = f"no readable local copy of {self.key}. Run `lc fetch`."
        for path in self.candidates:
            try:
                path = Path(os.path.realpath(path, strict=True))
                if not path.is_file() or not os.access(path, os.R_OK):
                    continue
                if self.external or verify_object and content.key_sha256(self.key):
                    self.read(path)
                return path
            except FileNotFoundError:
                continue
            except (OSError, ProjectError) as error:
                problem = str(error)
        raise ProjectError(problem)


def _annex_objects(
    places: Sequence[Path], keys: Iterable[str], warnings: list[str],
) -> list[dict[str, Path]]:
    """Ask each local annex once, keeping the others usable if one cannot be read."""
    wanted = sorted(set(keys))
    stores = []
    for place in places:
        try:
            stores.append(dataset.locations(place, wanted))
        except ProjectError as error:
            warnings.append(f"could not look for data in {place}: {error}")
            stores.append({})
    return stores


def local_files(
    root: Path, keys: Iterable[str], warnings: list[str], *, beside: Sequence[Path] | None = None,
) -> dict[str, LocalFile]:
    """Locate the clone's annex objects, neighbouring copies and original mounted files.

    Args:
        root: Repository whose annex records the keys.
        keys: Exact keys from the working tree, index or a historical commit.
        warnings: Receives errors from inaccessible local repositories.
        beside: Local repositories already discovered by the caller, when available.
    """
    records = pins(root, keys)
    if not records:
        return {}
    places = [root, *(dataset.beside(root) if beside is None else beside)]
    stores = _annex_objects(places, records, warnings)
    cache = verification_dir(root)
    local = {}
    for key, pin in records.items():
        objects = [store[key] for store in stores if key in store]
        candidates = tuple(dict.fromkeys([*objects, *pin.mounts]))
        local[key] = LocalFile(key, stores[0].get(key), candidates, pin.registered, cache)
    return local


def working_tree(
    root: Path, warnings: list[str],
) -> tuple[dict[str, Path | None], list[Path], dict[str, LocalFile]]:
    """Describe the annex files a view of the working tree needs.

    Args:
        root: The project root.
        warnings: Receives errors from inaccessible local repositories.

    Returns:
        Paths to substitute or omit, repository roots for sandbox grants, and
        read-only references to resolve when the command starts.
    """
    places = [root.resolve()]
    if not dataset.is_annexed(root):
        return {}, places, {}
    dataset.enable_store(root)
    places.extend(dataset.beside(root))
    files = dataset.annexed(root)
    absent = set()
    for name in files:
        path = root / name
        if key := content.annex_key(path):
            files[name] = key
            if not content.locked(path) or not path.is_file():
                absent.add(name)
        elif not path.exists():
            absent.add(name)
    local = local_files(root, files.values(), warnings, beside=places[1:])
    replacements: dict[str, Path | None] = {}
    readonly = {}
    for name, key in files.items():
        ref = local[key]
        if ref.external:
            # Leave space for a read-only link in the private view. For an actual
            # working file, check exactly the contents the researcher is probing.
            replacements[name] = None
            readonly[name] = ref if name in absent else replace(ref, candidates=(root / name,))
        elif name in absent:
            try:
                replacements[name] = ref.resolve()
            except ProjectError:
                replacements[name] = None
    return replacements, places, readonly


def file_status(root: Path, paths: tuple[str, ...]) -> list[dict[str, object]]:
    """Describe the indexed files, source addresses and local readability without hashing."""
    analysis = plan.resolved(root)
    ids: dict[str, list[str]] = {}
    historical: set[str] = set()
    named = plan.named_inputs(analysis)
    for name, (_, file) in named.items():
        if not (file.commit and file.commit.repository):
            ids.setdefault(file.qualified, []).append(name)
        if file.commit and not file.commit.repository:
            historical.add(file.qualified)
    made = {r.id: plan.SourceFile(r.places[0].file_path, r.commit) for r in analysis.results}
    for result in analysis.results:
        if result.commit and result.commit.repository:
            continue
        ids.setdefault(made[result.id].qualified, []).append(result.id)
        if result.commit:
            historical.add(made[result.id].qualified)
    # Of another repository, only what this analysis reads, from lc's checkout of it.
    inputs = {ref: (name, file) for name, (ref, file) in named.items()}
    theirs: dict[str, tuple[plan.SourceFile, list[str]]] = {}
    for result in analysis.results:
        for source in result.inputs if not result.commit else ():
            name, file = (source.result, made[source.result]) if source.result else inputs[
                str(source.input)]
            if file.commit and file.commit.repository:
                theirs.setdefault(file.qualified, (file, []))[1].append(name)
    if paths:
        historical.intersection_update(paths)
    annex: dict[str, str] = {}
    if dataset.is_annexed(root):
        if paths:
            indexed_keys = dataset.keys(root, [f":{p}" for p in paths if p not in historical])
            annex = {ref[1:]: key for ref, key in indexed_keys.items()}
        else:
            annex = dataset.annexed(root)
        annex.update(dataset.keys(root, sorted(historical)))
    pins_by_key = pins(root, annex.values())
    names = [name for name in dict.fromkeys(
        paths or (*ids, *(name for name, key in annex.items() if pins_by_key[key].registered))
    ) if name not in theirs]
    indexed = {}
    listed = dataset._git(["--literal-pathspecs", "ls-files", "-s", "-z", "--", *paths], cwd=root)
    for entry in filter(None, listed.split("\0")):
        head, _, name = entry.partition("\t")
        indexed[name] = head.split()[1]
    if historical:
        refs = sorted(historical)
        blobs = dataset._git(
            ["cat-file", "--batch-check=%(objectname)"],
            cwd=root,
            stdin="".join(ref + "\n" for ref in refs),
        )
        indexed.update(
            (ref, blob)
            for ref, blob in zip(refs, blobs.splitlines(), strict=True)
            if not blob.endswith(" missing")
        )
    notes: list[str] = []
    stores = _annex_objects(
        [root, *dataset.beside(root)], (annex[name] for name in names if name in annex), notes,
    )
    objects = {key for store in stores for key in store}
    facts: list[dict[str, object]] = []
    for name in names:
        if name not in ids and name not in indexed:
            raise ProjectError(f"no declared or staged file at {name}")
        key = annex.get(name, "")
        pin = pins_by_key.get(key)
        routes = [url for r in pin.routes for url in r.addresses] if pin else []
        mounts = pin.mounts if pin else ()
        if key in objects:
            state, verification = "available locally", "annex object"
        elif not key and name in historical and name in indexed:
            state, verification = "available in Git history", "git blob"
        elif not key and (root / name).is_file():
            state = "working tree"
            verification = "indexed git blob" if name in indexed else "unpinned"
        else:
            state, verification = ("fetch needed" if routes else "unavailable here"), "unverified"
            for mount in mounts:
                try:
                    info = mount.stat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    if not os.access(mount, os.R_OK):
                        state = "unknown"
                        continue
                    size = info.st_size
                    expected = content.key_fields(key)[1]
                    if expected is None or size == expected:
                        state, verification = "mounted file readable", "verification pending"
                        break
                except FileNotFoundError:
                    continue
                except OSError:
                    state = "unknown"
        facts.append(
            {
                "path": name,
                "ids": ids.get(name, []),
                "key": key or None,
                "git_blob": indexed.get(name) if not key else None,
                "sources": list(pin.origins) if pin and pin.origins else routes,
                "mounts": list(map(str, mounts)),
                "routes": routes,
                "route_verification": "untested" if routes else None,
                "availability": state,
                "verification": verification,
            }
        )
    for name, (file, readers) in sorted(theirs.items()):
        if paths and name not in paths:
            continue
        facts.append(_theirs(root, name, file, sorted(set(readers))))
    return facts


def _theirs(root: Path, name: str, file: plan.SourceFile, ids: list[str]) -> dict[str, object]:
    """Describe a file of another repository as lc's checkout of it holds it, offline."""
    assert file.commit and file.commit.repository
    clone = dataset.clone_at(root, file.commit.repository, file.commit.id)
    there = clone / file.path
    key = blob = ""
    annexed = False
    if (clone / ".git").is_dir():  # nothing fetched yet otherwise
        annexed = dataset.is_annexed(clone)
        key = (dataset.keys(clone, [name]).get(name, "") if annexed
               else content.annex_key(there) or "")
        blob = (dataset._ask(["rev-parse", "--verify", "-q", name], cwd=clone) or "").strip()
    routes: list[str] = []
    if there.is_file() and not content.standin(there):
        state, verification = "available locally", "annex object" if key else "git blob"
    elif key and annexed and (held := dataset.holders(clone, [file.path]).get(file.path)):
        # A store its copy of that repository's git-annex branch says holds it.
        remotes = dataset._configured(clone)
        routes = [remotes.get(remote, {}).get("url", remote) for remote in held]
        state, verification = "fetch needed", "unverified"
    else:
        state, verification = "unavailable here", "unverified"
    return {
        "path": name,
        "ids": ids,
        "key": key or None,
        "git_blob": blob if blob and not key else None,
        "sources": [file.commit.repository],
        "mounts": [],
        "routes": routes,
        "route_verification": "untested" if routes else None,
        "availability": state,
        "verification": verification,
    }
