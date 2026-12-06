"""Read addresses for annex keys, and the files those keys can be read from here.

git-annex owns addresses, holders and transfers. A key imported from a mounted archive
also carries its original relative filename in annex metadata: neither the project's
filename nor a later checkout determines where an old pin lives on the mount.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from http.client import HTTPMessage, HTTPResponse
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, cast
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from lightcone.engine import content, dataset, project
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
    request = Request(url, method=method)
    return cast(HTTPResponse, build_opener(_HTTPSRedirect()).open(request, timeout=30))


def sha256(key: str) -> tuple[str, int | None]:
    """Read the SHA-256 and optional byte count from a SHA256 or SHA256E key."""
    match = _SHA256.fullmatch(key)
    if not match:
        raise ProjectError(f"{key} does not give a SHA-256 digest")
    return "sha256:" + match[2], int(match[1]) if match[1] is not None else None


def verify(key: str, digest: content.Digest) -> None:
    """Require the digest of the bytes about to be consumed to match their pin."""
    expected, size = sha256(key)
    if digest[0] != expected or size is not None and digest[1] != size:
        raise ProjectError(f"content does not match {key}; use `lc fetch` to obtain the pin")


def read_pin(path: Path, key: str) -> tuple[tuple[int, int, int], content.Digest]:
    """Verify the key against the readable file and return the SHA-256 ASTRA records."""
    version = content.stamp(path)
    if not path.is_file():
        raise ProjectError(f"{path} is not a regular file")
    backend, _, value = key.partition("--")
    algorithm, _, size = backend.partition("-s")
    algorithm = algorithm.removesuffix("E").lower()
    if size and (not size.isdigit() or version[1] != int(size)):
        raise ProjectError(f"{path} has a different size than {key}")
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
        raise ProjectError(f"{path} changed while verifying {key}")
    return version, digest


@dataclass(frozen=True)
class Route:
    """An address that travels with the repository, and the remote that reads it."""

    remote: str
    address: str
    # git-annex keeps a previously enabled remote at its old address until verified.
    effective: bool = True
    relative: str = ""
    mtime_ns: int | None = None

    def check(self, root: Path, key: str) -> str:
        """Check presence at the advertised address without downloading content."""
        if not self.effective:
            return f"this clone has not verified the advertised address for {self.remote}"
        if self.remote == "web":
            try:
                with open_url(self.address, method="HEAD") as reply:
                    length = reply.headers.get("Content-Length")
                    key_size = re.search(r"-s(\d+)-", key)
                    if key_size and length is not None and int(length) != int(key_size[1]):
                        return f"expected {key_size[1]} bytes, server reports {length}"
            except (OSError, ValueError) as error:
                return f"availability unknown: {error}"
            return ""
        if self.relative:
            # checkpresentkey on an rsync import accepts even a replacement of a
            # different size. Ask rsync to compare the imported version's metadata.
            # The local file is sparse; a dry run exchanges only the file list.
            if self.mtime_ns is None:
                return "unknown imported version"
            _, size = sha256(key)
            assert size is not None
            try:
                with NamedTemporaryFile() as version:
                    version.truncate(size)
                    os.utime(version.name, ns=(self.mtime_ns, self.mtime_ns))
                    compared = project._run(
                        ["rsync", "--dry-run", "--itemize-changes", "--times", "--modify-window=-1",
                         "--protect-args", "-e", dataset.ssh(root), "--",
                         f"{self.address.rstrip('/')}/{self.relative}", version.name],
                        cwd=root,
                    )
            except OSError as error:
                return f"availability unknown: {error}"
            if compared.returncode:
                return f"availability unknown: {compared.stderr.strip()}"
            return "the imported file version has changed" if compared.stdout.strip() else ""
        checked = dataset._run(
            [*dataset.reaching(root), "annex", "checkpresentkey", key, self.remote],
            cwd=root,
        )
        if checked.returncode == 0:
            return ""
        reason = checked.stderr.strip()
        if checked.returncode == 1 and not reason:
            return "the source does not hold this version"
        return f"availability unknown: {reason or 'the source could not be checked'}"


@dataclass(frozen=True)
class Pin:
    """Sources recorded for one exact key, including local-only registrations."""

    key: str
    origins: tuple[str, ...]
    mounts: tuple[Path, ...]
    routes: tuple[Route, ...]

    def read(self, path: Path) -> tuple[tuple[int, int, int], content.Digest]:
        """Verify the run's link on this worker, including mounts absent on the driver."""
        target = path.resolve()
        failure = ""
        for candidate in dict.fromkeys((target, *self.mounts)):
            try:
                checked = read_pin(candidate, self.key)
            except (OSError, ProjectError) as error:
                failure = str(error)
                continue
            if candidate != target:
                # The tree is private to the run. Concurrent readers can replace
                # this link only with a file verified against the very same key.
                link = path.with_name(f".lc-{uuid4().hex}")
                link.symlink_to(candidate)
                try:
                    link.replace(path)
                finally:
                    link.unlink(missing_ok=True)
            return checked
        raise ProjectError(f"cannot supply {self.key}; use `lc fetch`: {failure}")

    @property
    def registered(self) -> bool:
        """Whether the key has an external origin."""
        return bool(self.origins or any(r.remote == "web" for r in self.routes))


def pins(root: Path, keys: Iterable[str]) -> dict[str, Pin]:
    """Read source metadata, mount hints and advertised routes. All queries are local."""
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}
    declared = dataset._declared(root, automatic=False)
    here = dataset._configured(root)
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
        imports: dict[str, list[tuple[str, int]]] = {}
        for value in item["fields"].get("lc-source", []):
            try:
                remote, relative, hint, mtime = json.loads(value)
                if (
                    not isinstance(relative, str)
                    or Path(relative).is_absolute()
                    or ".." in Path(relative).parts
                ):
                    raise ValueError("invalid source path")
                settings = declared.get(remote, {})
                origins.append(f"{remote}:{relative}")
                if settings.get("type") == "directory" and settings.get("importtree") == "yes":
                    uuid = settings["uuid"]
                    imports.setdefault(uuid, []).append((relative, int(mtime)))
                    ssh = next(
                        (
                            alias.get("rsyncurl", "")
                            for alias in declared.values()
                            if alias["uuid"] == uuid and alias.get("type") == "rsync"
                        ),
                        "",
                    )
                    for mount in (
                        here.get(remote, {}).get("annex-directory"),
                        hint or ssh.partition(":")[2],
                    ):
                        if mount and Path(mount).is_absolute():
                            mounts.append(Path(mount) / relative)
            except (TypeError, ValueError) as error:
                raise ProjectError(f"unreadable source metadata for {key}: {error}") from error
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
                        Route(remote, address, active == address, rel, mtime)
                        for rel, mtime in imports.get(uuid, ())
                    )
                else:
                    routes.append(Route(remote, address, active == address))
        routes.extend(
            Route("web", url)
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
    for each in analysis.analyses:
        for item in each.inputs:
            path = plan.SourceFile(item.path, each.commit).qualified
            name = ".".join(filter(None, (each.key, item.ref.rpartition(".")[2])))
            ids.setdefault(path, []).append(name)
            if each.commit:
                historical.add(path)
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
                    _, expected = sha256(key)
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
