"""Read addresses for annex keys, and the files those keys can be read from here.

git-annex owns addresses, holders and transfers. A key imported from a mounted archive
also carries its original relative filename in annex metadata: neither the project's
filename nor a later checkout determines where an old pin lives on the mount.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from http.client import HTTPMessage, HTTPResponse
from pathlib import Path
from typing import IO, cast
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from lightcone.engine import _archive, content, dataset, project
from lightcone.engine.project import ProjectError

_SHA256 = re.compile(r"SHA256E?(?:-s(\d+))?--([a-f0-9]{64})(?:\..*)?")


class _HTTPSRedirect(HTTPRedirectHandler):
    """Keep metadata requests as HEAD across a download service's redirects."""

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        if not newurl.startswith("https://"):
            raise HTTPError(newurl, code, "download redirected outside HTTPS", headers, fp)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.method = req.get_method()
        return redirected


def open_url(url: str, *, method: str) -> HTTPResponse:
    """Open one versioned HTTPS download or query its headers."""
    request = Request(url, method=method, headers={"Want-Repr-Digest": "sha-256=10"})
    return cast(HTTPResponse, build_opener(_HTTPSRedirect()).open(request, timeout=30))


def sha256(key: str) -> tuple[str, int | None]:
    """Read the SHA-256 and optional byte count from a SHA256 or SHA256E key."""
    match = _SHA256.fullmatch(key)
    if not match:
        raise ProjectError(f"{key} does not give a SHA-256 digest")
    return "sha256:" + match[2], int(match[1]) if match[1] is not None else None


def byte_size(key: str) -> int | None:
    """Return the size encoded in an annex key of any backend, when given."""
    match = re.search(r"-s(\d+)(?:-|$)", key.partition("--")[0])
    return int(match[1]) if match else None


def verify(key: str, digest: content.Digest) -> None:
    """Require the digest of the bytes about to be consumed to match their pin."""
    expected, size = sha256(key)
    if digest[0] != expected or size is not None and digest[1] != size:
        raise ProjectError(f"content does not match {key}")


def read_pin(path: Path, key: str) -> tuple[tuple[int, int, int], content.Digest]:
    """Verify the key against the readable file and return the SHA-256 ASTRA records."""
    try:
        version = content.stamp(path)
        if not path.is_file():
            raise ProjectError(f"{path} is not a regular file")
        backend, _, value = key.partition("--")
        algorithm, _, size = backend.partition("-s")
        algorithm = algorithm.removesuffix("E").lower()
        if size and (not size.isdigit() or version[1] != int(size)):
            raise ProjectError(f"{path} has a different size")
        if algorithm == "sha256":
            digest = content.digest_file(path)
            verify(key, digest)
        else:
            # A producer may use another hash backend, such as DataLad's MD5E.
            # Check its exact key and compute the record's SHA-256 in the same pass.
            try:
                original = hashlib.new(algorithm)
            except ValueError as error:
                raise ProjectError(f"{key} does not give a verifiable content digest") from error
            recorded = hashlib.sha256()
            with path.open("rb") as stream:
                while block := stream.read(1024 * 1024):
                    original.update(block)
                    recorded.update(block)
            if original.hexdigest() != value.partition(".")[0]:
                raise ProjectError(f"content does not match {key}")
            digest = ("sha256:" + recorded.hexdigest(), version[1])
        if content.stamp(path) != version:
            raise ProjectError(f"{path} changed during verification")
    except (OSError, ProjectError) as error:
        raise ProjectError(f"cannot supply {key} ({error}). Run `lc fetch`.") from error
    return version, digest


Version = tuple[int, int, int, int, int]


def _version(value: object) -> Version:
    if not isinstance(value, list) or len(value) != 5 or any(type(i) is not int for i in value):
        raise ValueError("invalid SSH file version")
    return tuple(value)


def verification_dir(root: Path) -> Path:
    """Keep local verification receipts outside the working tree and Git history."""
    common = dataset._git(["rev-parse", "--git-common-dir"], cwd=root).strip()
    return root / common / "lc-verified-inputs"


def receipt(directory: Path, key: str, stamp: Version) -> Path:
    """Name an immutable receipt for the exact key and filesystem object verified here."""
    return directory / hashlib.sha256(json.dumps((key, stamp)).encode()).hexdigest()


def remember(marker: Path) -> None:
    """Remember a completed check if the clone can write its local cache."""
    try:
        marker.parent.mkdir(exist_ok=True)
        marker.touch(exist_ok=True)
    except OSError:
        pass  # A read-only cache just costs another verification.


def ssh_version(
    root: Path, address: str, relative: str, known: tuple[Version, ...] | None = None,
) -> tuple[Version, str | None]:
    """Inspect an SSH file. Only a registration supplies known, checked versions."""
    host, _, folder = address.partition(":")
    args = ["python3", "-", str(Path(folder) / relative)]
    if known is not None:
        args.append(json.dumps(known))
    queried = project._run(dataset.via_ssh(root, urlsplit(f"ssh://{host}"), args), cwd=root,
                           stdin=Path(_archive.__file__).read_text(encoding="utf-8"))
    if queried.returncode:
        raise ProjectError(queried.stderr.strip() or "the SSH file could not be inspected")
    fields = json.loads(queried.stdout)
    if not isinstance(fields, list) or len(fields) != 2:
        raise ValueError("invalid SSH file response")
    stamp, digest = _version(fields[0]), fields[1]
    if known is not None and stamp not in known and (
        not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    ):
        raise ValueError("the SSH source did not return a SHA-256 for this version")
    return stamp, digest


@dataclass(frozen=True)
class Route:
    """An address that travels with the repository, and the remote that reads it."""

    remote: str
    address: str
    # git-annex keeps a previously enabled remote at its old address until verified.
    effective: bool = True
    relative: str = ""
    versions: tuple[Version, ...] = ()
    etags: tuple[tuple[str, str], ...] = ()

    def check(self, root: Path, key: str) -> str:
        """Check presence at the advertised address without downloading content."""
        if not self.effective:
            return f"this clone has not verified the advertised address for {self.remote}"
        if self.remote == "web":
            try:
                with open_url(self.address, method="HEAD") as reply:
                    length = reply.headers.get("Content-Length")
                    size = byte_size(key)
                    if size is not None and length is not None and int(length) != size:
                        return f"expected {size} bytes, server reports {length}"
                    # A HEAD response has no message content. RFC 9530's
                    # Repr-Digest covers the file a GET would return.
                    digest = re.search(
                        r"(?:^|,)\s*sha-256=:([A-Za-z0-9+/=]+):\s*(?:,|$)",
                        reply.headers.get("Repr-Digest", ""),
                    )
                    if digest:
                        actual = "sha256:" + base64.b64decode(digest[1], validate=True).hex()
                        return "" if actual == sha256(key)[0] else "advertised SHA-256 differs"
                    if self.etags and (reply.geturl(), reply.headers.get("ETag")) in self.etags:
                        return ""
                    return "reachable, but the server gives no verified version for this pin"
            except (OSError, ValueError, ProjectError) as error:
                return f"availability unknown: {error}"
        checked = dataset._run(
            [*dataset.reaching(root), "annex", "checkpresentkey", key, self.remote],
            cwd=root,
        )
        if checked.returncode:
            reason = checked.stderr.strip()
            if checked.returncode == 1 and not reason and not self.relative:
                return "the source does not hold this version"
            return f"availability unknown: {reason or 'the source could not be checked'}"
        if self.relative:
            if not self.versions:
                return "reachable, but the file version is unverified. Repeat `lc register --ssh`."
            try:
                stamp, _ = ssh_version(root, self.address, self.relative)
            except (OSError, ValueError, ProjectError) as error:
                return f"availability unknown: {error}"
            if stamp in self.versions:
                return ""
            return "the imported file version has changed"
        return ""


@dataclass(frozen=True)
class Pin:
    """Sources recorded for one exact key, including local-only registrations."""

    key: str
    origins: tuple[str, ...]
    mounts: tuple[Path, ...]
    routes: tuple[Route, ...]

    def local_file(self, annex_object: Path | None, cache: Path | None = None) -> Path | None:
        """Choose the shared file to stage. Its reader verifies it before use."""
        if not self.mounts:
            return annex_object
        candidates = [
            path for path in (annex_object, *self.mounts)
            if path is not None and os.path.isfile(path) and os.access(path, os.R_OK)
        ]
        # With one copy there is no choice to make or reason to hash it twice.
        for path in candidates[:-1]:
            try:
                stamp = _archive.version(path.stat())
                if cache is None or not receipt(cache, self.key, stamp).is_file():
                    read_pin(path, self.key)
            except (OSError, ProjectError):
                continue
            return path
        return candidates[-1] if candidates else None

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


def pins(root: Path, keys: Iterable[str]) -> dict[str, Pin]:
    """Read source metadata, local directories and advertised routes without contacting them."""
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}
    declared = dataset._declared(root, automatic=False)
    here = dataset._configured(root)
    directories = {name: cfg["uuid"] for name, cfg in declared.items()
                   if cfg.get("type") == "directory" and cfg.get("importtree") == "yes"}
    native: dict[str, dict[str, list[str]]] = {}
    ssh_dirs = {
        alias["uuid"]: alias["rsyncurl"].partition(":")[2]
        for alias in declared.values()
        if alias.get("type") == "rsync"
        and alias.get("importtree") == "yes"
        and alias.get("rsyncurl")
    }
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
        ssh_versions: dict[tuple[str, str], list[Version]] = {}
        etags: dict[str, list[tuple[str, str]]] = {}
        try:
            for value in item["fields"].get("lc-ssh-version", []):
                address, relative, replica = json.loads(value)
                ssh_versions.setdefault((address, relative), []).append(_version(replica))
            for value in item["fields"].get("lc-url-version", []):
                url, final, tag = json.loads(value)
                etags.setdefault(url, []).append((final, tag))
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
            directory = here.get(remote, {}).get("annex-directory")
            if not directory and (shared := ssh_dirs.get(uuid)) and os.path.isdir(shared):
                directory = shared
            if directory and Path(directory).is_absolute():
                mounts.extend(Path(directory) / p for p in sorted(imports.get(remote, ())))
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
                if settings.get("type") == "rsync" and settings.get("importtree") == "yes":
                    routes.extend(
                        Route(remote, address, active == address, rel,
                              tuple(ssh_versions.get((address, rel), ())))
                        for name in imports if directories[name] == uuid
                        for rel in sorted(imports[name])
                    )
                else:
                    routes.append(Route(remote, address, active == address))
        routes.extend(
            Route("web", url, etags=tuple(etags.get(url, ())))
            for copy in found
            for url in copy.get("urls", [])
            if url.startswith("https://")
        )
        result[key] = Pin(key, tuple(origins), tuple(dict.fromkeys(mounts)), tuple(routes))
    return result


def local_objects(places: Iterable[Path], keys: Iterable[str], notes: list[str]) -> dict[str, Path]:
    """Locate exact keys in the clone and in accessible annex repositories beside it."""
    wanted = set(keys)
    found: dict[str, Path] = {}
    if wanted:
        for place in places:
            if wanted <= found.keys():
                break
            try:
                found.update(dataset.locations(place, sorted(wanted - found.keys())))
            except ProjectError as error:
                notes.append(f"could not look for data in {place}: {error}")
    return found


def file_status(root: Path, paths: tuple[str, ...]) -> list[dict[str, object]]:
    """Describe the indexed files, source addresses and local readability without hashing."""
    from lightcone.engine import plan

    analysis = plan.resolved(root)
    ids: dict[str, list[str]] = {}
    historical: set[str] = set()
    for name, (_, file) in plan.named_inputs(analysis).items():
        ids.setdefault(file.qualified, []).append(name)
        if file.commit:
            historical.add(file.qualified)
    for result in analysis.results:
        path = plan.SourceFile(result.places[0].file_path, result.commit).qualified
        ids.setdefault(path, []).append(result.id)
        if result.commit:
            historical.add(path)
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
    names = list(
        dict.fromkeys(
            paths or (*ids, *(name for name, key in annex.items() if pins_by_key[key].registered))
        )
    )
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
    objects = local_objects(
        [root, *dataset.beside(root)], (annex[name] for name in names if name in annex), notes
    )
    facts: list[dict[str, object]] = []
    for name in names:
        if name not in ids and name not in indexed:
            raise ProjectError(f"no declared or staged file at {name}")
        key = annex.get(name, "")
        pin = pins_by_key.get(key)
        routes = [r.address for r in pin.routes] if pin else []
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
                    expected = byte_size(key)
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
    return facts
