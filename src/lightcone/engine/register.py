"""Stage an external file's annex pin and register the read routes for that key.

A mounted archive is a directory import, optionally accessible via an rsync alias.
HTTPS uses the native web remote. A producer checkout contributes only its committed
key and the address of a repository that actually holds it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from glob import escape
from pathlib import Path
from tempfile import TemporaryDirectory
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


def _record(
    root: Path,
    key: str,
    remote: str,
    relative: str,
    hint: str = "",
    mtime: int | None = None,
) -> None:
    origin = json.dumps([remote, relative, hint, mtime], ensure_ascii=False, separators=(",", ":"))
    command = ["annex", "metadata", "--key", key]
    if origin not in dataset._git([*command, "--get", "lc-source"], cwd=root).splitlines():
        dataset._git([*command, "-s", "lc-source+=" + origin], cwd=root)


def _mounted(
    root: Path,
    source: Path,
    dest: Path,
    old: str,
    ssh: str,
    hint: str,
) -> tuple[str, str]:
    if not source.is_file():
        raise ProjectError(f"no mounted regular file at {source}")
    # data/survey/ identifies the archive when the source has that ancestor. For a
    # stand-alone file the directory containing it is the archive.
    here = dataset._configured(root)
    existing_mounts = {
        Path(path): name for name, cfg in here.items() if (path := cfg.get("annex-directory"))
    }
    folder = next((p for p in source.parents if p in existing_mounts), source.parent)
    if folder not in existing_mounts and len(dest.parts) >= 3 and dest.parts[0] == "data":
        matches = [p for p in source.parents if p.name == dest.parts[1]]
        if len(matches) > 1:
            raise ProjectError(f"ambiguous archive {dest.parts[1]} in {source}")
        if matches:
            (folder,) = matches
    remote = existing_mounts.get(folder, _name(folder))
    relative = source.relative_to(folder).as_posix()
    address = ":".join(_ssh(ssh, folder)) if ssh else ""
    stamp = content.stamp(source)
    if old:
        # A conflict must leave even the archive's import tree and its shared SSH route alone.
        sources.verify(old, content.digest_file(source))
    declared = dataset._declared(root, automatic=False)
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
    # Directory imports use the preferred-content expression to select files.
    # git-annex reuses unchanged imports and keeps each file's native version ID.
    pattern = "include=" + escape(relative).replace(" ", "[[:space:]]")
    wanted = dataset._git(["annex", "wanted", remote], cwd=root).strip()
    if pattern not in wanted.split(" or "):
        dataset._git(["annex", "wanted", remote, " or ".join(filter(None, (wanted, pattern)))],
                     cwd=root)
    dataset._git(
        ["-c", "annex.largefiles=anything", "-c", "annex.dotfiles=true",
         "annex", "import", "imports", "--from", remote, "--no-content", "--backend=SHA256E"],
        cwd=root,
    )
    ref = f"refs/remotes/{remote}/imports:{relative}"
    key = dataset.keys(root, [ref]).get(ref, "")
    if not key:
        raise ProjectError(f"git-annex could not import {relative} from {remote}")
    if old and key != old:
        raise ProjectError(f"{dest} already pins {old}; {remote} imported {key}")
    if content.stamp(source) != stamp:
        raise ProjectError(f"{source} changed during registration; try again")
    if address and (advertised.get("rsyncurl") != address
                    or here.get(alias, {}).get("annex-rsyncurl") != address):
        setup = (
            ["enableremote", alias]
            if advertised
            else ["initremote", alias, f"--sameas={remote}", "type=rsync",
                  "importtree=yes", "autoenable=true"]
        )
        dataset._git([*dataset.reaching(root), "annex", *setup, f"rsyncurl={address}"], cwd=root)
    _record(root, key, remote, relative, hint, stamp[2])
    return key, f"archive {remote}" + (f" at {address} (shared read address)" if address else "")


def _producer(root: Path, checkout: Path, file: str, key: str, ssh: str) -> str:
    """Register the producer's durable repository only after it answers for this key."""
    declared = dataset._declared(root)
    if ssh:
        host, path = _ssh(ssh, checkout)
        address = f"ssh://{host}{path}"
    else:
        # A plain metadata-only clone can name its SSH origin before git-annex
        # has assigned local UUIDs. The endpoint must still answer for the key.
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
        url = address
        if not url.startswith("ssh://"):
            host, _, path = url.partition(":")
            url = f"ssh://{host}{path}"
        endpoint = urlsplit(url)
        probe = dataset.via_ssh(root, endpoint, ["git-annex-shell", "inannex", endpoint.path, key])
        answer = project._run(probe, cwd=root)
        if answer.returncode:
            raise ProjectError(
                f"{address} cannot supply {key}: {answer.stderr.strip() or 'the key is absent'}"
            )
        dataset._git(
            [*dataset.reaching(root), "annex", "initremote", remote, "type=git",
             f"location={address}", "autoenable=true"],
            cwd=root,
        )
        dataset._git(["config", f"remote.{remote}.annex-readonly", "true"], cwd=root)
        dataset._git(["annex", "group", remote, "source"], cwd=root)
    elif why := sources.Route(remote, address).check(root, key):
        raise ProjectError(f"{address} cannot supply {key}: {why}")
    uuid = dataset._declared(root)[remote]["uuid"]
    if uuid not in {copy["uuid"] for copy in dataset.whereis(root, [key]).get(key, [])}:
        dataset._git(["annex", "setpresentkey", key, uuid, "1"], cwd=root)
    _record(root, key, remote, file, "")
    return address


def _url(root: Path, url: str, dest: Path, old: str, trusted: str) -> str:
    if trusted and not re.fullmatch(r"[a-fA-F0-9]{64}", trusted):
        raise ProjectError("--sha256 takes the 64 hexadecimal digits of a SHA-256 digest")
    if old:
        expected, _ = sources.sha256(old)
        if trusted and expected != "sha256:" + trusted.lower():
            raise ProjectError(f"{dest} pins {old}; the supplied SHA-256 differs")
        if any(route.address == url for route in sources.pins(root, [old])[old].routes):
            return old
    if trusted:
        key = old
        if not key:
            # Sized SHA-256 keys let ASTRA check an unfetched input against its record.
            # A server need not expose the size, and a trusted digest still pins the bytes.
            size_field = ""
            try:
                with sources.open_url(url, method="HEAD") as reply:
                    if (length := reply.headers.get("Content-Length", "")).isdigit():
                        size_field = f"-s{int(length)}"
            except OSError:
                pass
            key = f"SHA256{size_field}--{trusted.lower()}"
    else:
        # Keep the one download for an explicit fetch or a subsequent run. A URL is
        # associated with the existing key only after its bytes prove the match.
        git_dir = dataset._git(["rev-parse", "--absolute-git-dir"], cwd=root).strip()
        with TemporaryDirectory(dir=git_dir) as temporary:
            downloaded = Path(temporary) / "download"
            hashed = hashlib.sha256()
            with sources.open_url(url, method="GET") as response, downloaded.open("wb") as temp:
                while block := response.read(1024 * 1024):
                    temp.write(block)
                    hashed.update(block)
                size = temp.tell()
            if old:
                sources.verify(old, ("sha256:" + hashed.hexdigest(), size))
            key = old or f"SHA256-s{size}--{hashed.hexdigest()}"
            dataset._git(["annex", "setkey", key, str(downloaded)], cwd=root)
    dataset._git(["annex", "registerurl", key, url], cwd=root)
    return key


def register(
    root: Path,
    source: str,
    path: str,
    *,
    ssh: str = "",
    sha256: str = "",
    mount: str = "",
) -> str:
    """Stage an external pin and report the archive or URL used for reads.

    Args:
        root: The project root.
        source: Mounted filename, file in a producer checkout, or direct HTTPS URL.
        path: The destination relative to the project root.
        ssh: Optional advertised SSH host and archive root.
        sha256: Optional trusted digest of the bytes at a versioned HTTPS URL.
        mount: Optional shared mount hint for a directory import.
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
    if sha256 and not remote_url or remote_url and (ssh or mount):
        raise ProjectError("--sha256 is for HTTPS sources; --ssh and --mount are for local paths")
    if mount and not Path(mount).is_absolute():
        raise ProjectError("--mount takes an absolute archive directory")
    name = dest.as_posix()
    git_dir = dataset._git(["rev-parse", "--git-common-dir"], cwd=root).strip()
    lock = (root / git_dir / "lc-register.lock").open("a")
    try:
        # The kernel releases this lock even when registration is interrupted.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProjectError("another registration is in progress") from None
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
            key, route = _url(root, source, dest, old, sha256), source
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
                key, route = _mounted(root, local.resolve(), dest, old, ssh, mount)
        if line:
            _append_rule(root, attrs, line)
        if not old:
            dataset._git(["annex", "fromkey", "--force", "--", key, name], cwd=root)
        return f"{name}  {key}  {route}"
    except (OSError, ValueError) as error:
        raise ProjectError(str(error)) from error
    finally:
        lock.close()
