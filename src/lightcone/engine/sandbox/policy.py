"""Building the policy a sandboxed command runs under.

One policy, both mechanisms. This module decides *what* a command may
touch; :mod:`~lightcone.engine.sandbox.landlock` and
:mod:`~lightcone.engine.sandbox.seatbelt` only decide how to say it.

The shape it encodes is what a container gives the command, minus the
container: the project and the declared inputs and the OS baseline
readable, the in-tree write scope (a recipe's own output directory; a
probe's ``results/``) and a private scratch scope writable, and only
the project's own environment plus a versioned utility allowlist
runnable. What it catches is a command reaching *outside* that set — a
tool, a library, or a data file that is on this machine and would not be
in the image.

A read-only tree with one writable directory inside it is the shape all
three mechanisms express *natively*, which is why it is the shape:
Landlock unions rights over ancestors, so a nested grant only ever
widens; SBPL restates the write tier after the guard; and podman mounts
the project ``:ro`` with ``results`` ``:rw`` over it. The reverse — a
writable tree with a read-only hole in it — needs rights *subtraction*,
which Landlock cannot do at all.
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path

from lightcone.engine.project import ProjectError
from lightcone.engine.sandbox.model import Policy

#: The utility tier of the exec allowlist. A maintained policy
#: surface, versioned by ``EXEC_ALLOWLIST_VERSION`` — recipes routinely
#: shell out to these, and none of them is a scientific dependency in
#: disguise, so admitting them costs nothing the design cares about.
EXEC_ALLOWLIST: tuple[str, ...] = (
    "sh", "bash", "env",
    "grep", "egrep", "fgrep", "sed", "awk", "gawk", "mawk",
    "tar", "gzip", "gunzip", "zcat", "bzip2", "xz",
    "cat", "head", "tail", "ls", "cp", "mv", "rm", "mkdir", "rmdir", "ln",
    "chmod", "touch", "date", "sort", "uniq", "cut", "tr", "wc", "tee",
    "find", "xargs", "mktemp", "readlink", "realpath", "dirname", "basename",
    "echo", "printf", "sleep", "true", "false", "test",
)  # fmt: skip

#: Where the allowlist is resolved from — deliberately *not* the ambient
#: ``$PATH``. A user's PATH may front `/usr/bin` with a directory full of
#: undeclared tools, and resolving through it would quietly admit them.
#: NixOS keeps none of the allowlist under FHS paths, so its system
#: profile is listed too or nothing but `/bin/sh` ever resolves there.
_UTILITY_PATH = "/usr/local/bin:/usr/bin:/bin:/run/current-system/sw/bin"

#: The ``PATH`` tail inside a containerized exec. The image's own FHS —
#: never :data:`_UTILITY_PATH`, whose NixOS entry names a directory no
#: Debian-family image has.
_IMAGE_PATH = "/usr/local/bin:/usr/bin:/bin"


def utility(name: str) -> Path | None:
    """Resolve an allowlisted tool from the fixed search path.

    The only way anything works out where an allowlisted tool lives.
    Hardcoding a path is a second answer to the same question, and the two
    disagree the moment a host keeps its copy elsewhere — the exec set
    would grant one file and the caller would run the other.

    Args:
        name: A tool from :data:`EXEC_ALLOWLIST`.

    Returns:
        Its path, or ``None`` if it is not on this host.
    """
    found = shutil.which(name, path=_UTILITY_PATH)
    return Path(found) if found else None

#: Readable everywhere: the OS the interpreter and its libraries live in.
#: Read, never execute — being able to *read* /usr is what lets the
#: dynamic linker work; being able to *run* what is in it is the leak.
#:
#: System-level paths only, deliberately: this list must never widen to
#: reach user data, which is what the project and declared-input grants
#: are for. `/nix/store` and `/run/current-system/sw` are here because on
#: NixOS *everything* — interpreter, libraries, the utility allowlist —
#: resolves into them, so without them the sandbox is unusable there
#: rather than merely incomplete. (Both entries are taken from codex's
#: own `LINUX_PLATFORM_DEFAULT_READ_ROOTS`.)
#:
#: `/run` is granted whole, where codex names only `/run/current-system/sw`.
#: It reaches `/run/user/$UID` — sockets, dconf, portal state — and that
#: is fine here: the test is whether undeclared *inputs* arrive through a
#: path, and runtime sockets are not a channel a recipe accidentally
#: reads data from. `/etc/resolv.conf` is a symlink into `/run` wherever
#: systemd-resolved is in use, so the grant also keeps DNS working.
_OS_READ_BASELINE = (
    "/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/opt", "/run",
    "/nix/store", "/run/current-system/sw",
    "/dev/urandom", "/dev/random",
)  # fmt: skip

#: Writable everywhere: the scratch surfaces and device nodes a command
#: legitimately uses.
#:
#: The `/dev` entries mirror what bubblewrap's `--dev` primitive
#: materializes — `null, zero, full, random, urandom, tty`, plus a devpts
#: mount and `ptmx`. Landlock has no device-tree primitive, so where bwrap
#: gets them from one flag we enumerate them. `/dev/tty` is what lets
#: anything open the controlling terminal afresh (`lc run`'s own shell
#: included); `/dev/pts` and `/dev/ptmx` are what let a command allocate a
#: *new* pty, which pexpect, pytest's capture, and any subprocess wanting
#: a terminal all do.
#:
#: Granting the whole devpts directory is deliberate. The threat model is
#: accidental leakage, not a hostile recipe, and terminals are
#: not a channel undeclared *inputs* arrive through. It is also less
#: permissive than it reads: Landlock only ever removes access, never adds
#: it, so ordinary Unix permissions still apply — devpts gives each pty to
#: its allocating user at mode 0620.
#:
#: `/dev/zero` and `/dev/full` are here rather than in the read baseline
#: because writes to them are discard-by-construction — that is what the
#: devices *are* — so read-only buys nothing and costs the tools that use
#: `/dev/full` to exercise ENOSPC handling. Only the entropy sources stay
#: read-only, since writing to those seeds the host's pool.
#:
#: `/proc` and `/sys` are unrestricted for the same reason. Real tools do
#: write them — `/proc/self/oom_score_adj`, `coredump_filter`, MPI and
#: CUDA runtimes poking `/sys` — and none of that is a channel undeclared
#: *inputs* arrive through. Landlock only ever removes access, so the
#: kernel's own permissions are still the real gate here: almost all of
#: both trees is root-owned, and this simply stops lc adding a second,
#: more confusing denial on top of the one the OS already enforces.
_WRITE_BASELINE = (
    "/tmp", "/var/tmp", "/dev/shm", "/proc", "/sys",
    "/dev/null", "/dev/zero", "/dev/full", "/dev/tty", "/dev/pts", "/dev/ptmx",
)  # fmt: skip

#: The variable naming a site's shared data roots: absolute paths,
#: separated by ``os.pathsep``, that every sandboxed command may read.
#: Data a site holds outside any project — a survey release on a shared
#: filesystem, too large and too many files to annex — is reached at its
#: own path, read-only. Its identity is not the sandbox's to vouch for:
#: an analysis records it as a result (a manifest of every file's hash)
#: that what reads it declares as an input. Set where the compute is
#: launched, so every worker of an allocation inherits it.
READ_ROOTS_ENV = "LC_READ_ROOTS"


def site_read_roots() -> list[Path]:
    """The site's shared data roots, from :data:`READ_ROOTS_ENV`."""
    return [Path(p) for p in os.environ.get(READ_ROOTS_ENV, "").split(os.pathsep) if p]


#: The ELF program header type naming a binary's loader.
_PT_INTERP = 3

#: Prefixes shared with the rest of the host. An interpreter installed
#: into one of these does not bring its own tree with it, so only the
#: binary itself may be granted EXECUTE — granting the prefix would make
#: every tool on the machine runnable, since Landlock unions rights over
#: ancestors. Anything else — a uv-managed store, a framework version
#: directory, a Homebrew Cellar — *is* the interpreter's own tree.
_SHARED_PREFIXES = frozenset(
    {"/", "/usr", "/usr/local", "/opt", "/opt/homebrew", "/opt/local", "/System", "/Library"}
)

#: The redirected environment, as ``variable -> subdirectory of HOME``.
#: One mapping, so the directories that get created and the variables
#: that point at them cannot drift apart.
_HOME_LAYOUT = {
    "XDG_CONFIG_HOME": ".config",
    "XDG_CACHE_HOME": ".cache",
    "XDG_DATA_HOME": ".local/share",
    "MPLCONFIGDIR": ".mplconfig",
    "TMPDIR": ".tmp",
}

_DEVICE_ROOT = Path("/dev")


def _gpu_device_paths() -> tuple[Path, ...]:
    """Grant existing NVIDIA character devices, retaining native OS/cgroup limits."""
    candidates = [
        *(_DEVICE_ROOT / name for name in ("nvidiactl", "nvidia-uvm", "nvidia-uvm-tools")),
        *_DEVICE_ROOT.glob("nvidia[0-9]*"),
        *(_DEVICE_ROOT / "nvidia-caps").glob("*"),
    ]
    return tuple(sorted(path for path in candidates if path.is_char_device()))


#: The thread pools a recipe's declared CPUs size: OpenMP, the BLAS
#: builds, and numba, whose default is the node's core count rather than
#: the task's share of it.
THREAD_POOLS = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMBA_NUM_THREADS")


def exec_policy(
    project: Path,
    *,
    read_paths: Sequence[Path] = (),
    env_dir: Path | None = None,
    containerized: bool = False,
    write_dir: Path | None = None,
    use_gpus: bool = False,
    threads: int | None = None,
) -> Policy:
    """Build what a sandboxed command may touch.

    The tree is read-only apart from the write scope: the directory an
    output's file lands in, and nothing else. An output is one file now,
    and a mechanism can only grant *creating* it through the directory
    that will hold it — so outputs declared side by side are mutually
    writable again, which the narrower per-output directory used to
    prevent. Recorded rather than papered over: what answers whether a
    result's bytes are its own is the hash its record gives, which ASTRA's
    checker compares with the bytes at its place, never the sandbox. A
    probe has no analysis node, so ``lc run`` gets ``results/`` whole.

    The containerized shape is the same policy with the host stripped
    out: the *image* is the OS baseline and the exec set — everything
    present in it was declared — so the path sets carry only the project
    world, which is exactly what the OCI backend turns into mounts. One
    builder for both, so a probe still gets what a recipe gets per mode.

    Args:
        project: The project root, granted read.
        read_paths: Declared inputs outside the tree. The site's shared
            data roots (:func:`site_read_roots`) are granted beside them.
        env_dir: The project environment prefix; defaults to the host
            ``.venv``.
        containerized: Build the mount-shaped policy instead of the host
            one.
        write_dir: The one in-tree directory a recipe may write — the
            directory holding its output file, shared with the siblings
            declared beside it. Absent for a probe, which has no analysis
            node and gets the project's own ``results/`` whole.
        use_gpus: Inherit the allocation's CUDA mask; otherwise hide GPUs.
        threads: The recipe's declared CPUs, which every thread pool in
            :data:`THREAD_POOLS` is sized to. Absent for a probe, which has
            no declaration and keeps the worker's own values.

    Returns:
        The policy. The in-tree write scope is granted only if it exists —
        a policy describes, it does not prepare (the worker resets the
        output directory before building one). Creates the per-run HOME on
        disk; the caller owns removing it (see
        :func:`~lightcone.engine.sandbox.boundary.scope`).
    """
    gpu_mask = os.environ.get("CUDA_VISIBLE_DEVICES", "") if use_gpus else ""
    if use_gpus and not gpu_mask:
        raise ProjectError(
            "GPU execution requires a nonempty CUDA_VISIBLE_DEVICES mask. "
            "Slurm sets it for GPU jobs; for a local rerun, select your devices explicitly, "
            "for example: CUDA_VISIBLE_DEVICES=0 datalad rerun"
        )
    env_dir = env_dir if env_dir is not None else project / ".venv"
    # The containerized HOME lives under the project's own (gitignored)
    # `.lightcone/`, not the system temp dir: it is a mount source, and
    # on macOS the podman machine shares the project's tree while the
    # host's /var/folders temp roots arrive empty.
    if containerized:
        parent = project / ".lightcone"
        parent.mkdir(parents=True, exist_ok=True)
        tmp_home = Path(tempfile.mkdtemp(prefix="lc-home-", dir=parent)).resolve()
    else:
        tmp_home = Path(tempfile.mkdtemp(prefix="lc-home-")).resolve()
    for sub in _HOME_LAYOUT.values():
        (tmp_home / sub).mkdir(parents=True, exist_ok=True)

    in_tree_write = write_dir if write_dir is not None else project / "results"
    overlay = home_overlay(tmp_home, env_dir, containerized=containerized)
    # The reservation and the pools are one number: Dask holds the declared
    # CPUs for this task, and the recipe's libraries use them and no more.
    # Left to themselves they size from the Nanny's default of one thread,
    # wasting a wide reservation, or, for numba and whatever else reads the
    # hardware, from the whole node, oversubscribing every task beside it.
    if threads is not None:
        overlay.update({name: str(threads) for name in THREAD_POOLS})
    overlay["CUDA_VISIBLE_DEVICES"] = gpu_mask
    if use_gpus and "CUDA_DEVICE_ORDER" in os.environ:
        overlay["CUDA_DEVICE_ORDER"] = os.environ["CUDA_DEVICE_ORDER"]
    if containerized:
        # Declared spellings, not realpaths — the one shape that keeps
        # its paths unresolved. These become mount *destinations*, and a
        # recipe addresses the declared path: resolving here would mount
        # a symlinked `/data/catalog.h5` at its target and leave the
        # container with no `/data` at all. (The backend resolves the
        # *source* side itself.)
        return Policy(
            read=_declared([
                project, env_dir,
                *(path.resolve() if path.is_relative_to(project) else path for path in read_paths),
                *site_read_roots(),
            ]),
            write=_declared([tmp_home, in_tree_write]),
            execute=(),
            tmp_home=tmp_home,
            env=overlay,
        )

    python = _venv_python(env_dir)
    # EXECUTE on the interpreter *file*; READ on the install root beside
    # it, for the stdlib. See :func:`_venv_python` and :func:`_stdlib_root`.
    stdlib = _stdlib_root(python)
    devices = _gpu_device_paths() if use_gpus else ()
    write = _existing([
        tmp_home, in_tree_write, *_write_roots(project, env_dir, *read_paths), *devices,
    ])
    read = _existing(
        [
            project, env_dir, *read_paths, *site_read_roots(), *stdlib,
            *(Path(p) for p in _OS_READ_BASELINE),
        ]
    )

    return Policy(
        read=read,
        write=write,
        execute=_existing(_exec_set(env_dir, python)),
        tmp_home=tmp_home,
        env=overlay,
    )


def _write_roots(*protected: Path) -> list[Path]:
    """The write baseline, minus roots containing the project or its inputs.

    ``/tmp`` is writable by design — but a project that *lives* under it
    would then be writable too. The same holds for an input link or a shared
    environment whose target lives there. Dropping the offending root is
    safe because ``TMPDIR`` points at the private scope regardless, so
    ``tempfile`` keeps working either way.
    """
    resolved = [path.resolve() for path in protected]
    roots = tuple(Path(root).resolve() for root in _WRITE_BASELINE)
    return [root for root in roots if not any(path.is_relative_to(root) for path in resolved)]


def home_overlay(tmp_home: Path, env_dir: Path, *, containerized: bool = False) -> dict[str, str]:
    """Point ``HOME`` and friends at a fresh private directory.

    The real ``$HOME`` is neither readable nor writable inside the
    boundary, which breaks matplotlib, astropy and R on first import —
    and mounting it read-only would reopen the dotfile-steering channel
    the layer exists to close. A private HOME is the Bazel/nix move: they
    work, and they cannot be steered.

    ``PATH`` is set so what the command resolves is what the policy
    granted, and ``TMPDIR`` points inside the private HOME, so
    ``tempfile`` works even where the shared ``/tmp`` left the write set.
    ``PYTHONDONTWRITEBYTECODE`` keeps an import from trying to write its
    ``__pycache__`` into a tree it may not write, and leaves Python
    reading the bytecode the environment was compiled to when it was
    synced. Pointing the cache somewhere writable instead makes Python
    look only there: every run then compiles every module it imports,
    and the environment's own bytecode is never read (measured: three
    times the import time of a scientific stack). ``LC_MESSAGES=C`` keeps
    error messages in English, which is what :func:`denial.explain` reads
    (measured: bash in French prints ``Permission non accordée``).

    Args:
        tmp_home: The per-run directory to point at.
        env_dir: The project environment whose ``bin`` fronts ``PATH``.
        containerized: Use the image's own FHS as the ``PATH`` tail
            rather than the host allowlist search path, and pin uv to the
            in-image environment — the ``uv run`` hop executes inside the
            container, and this is how it finds ``.lightcone/venv``.

    Returns:
        The environment overlay the boundary applies inside the wrap.
    """
    overlay = {
        "HOME": str(tmp_home),
        # The search path *is* the exec set. Without this the command
        # resolves tools through the host's ambient PATH while the policy
        # granted whatever `_UTILITY_PATH` resolved — so on a machine
        # whose PATH fronts another copy (homebrew's bash on macOS, say)
        # the sandbox denies `bash` itself, and the message blames the
        # user's command for lc's own incoherence.
        "PATH": os.pathsep.join(
            [str(env_dir / "bin"), _IMAGE_PATH if containerized else _UTILITY_PATH]
        ),
        **{k: str(tmp_home / v) for k, v in _HOME_LAYOUT.items()},
        "PYTHONDONTWRITEBYTECODE": "1",
        "LC_MESSAGES": "C",
    }
    if containerized:
        overlay["UV_PROJECT_ENVIRONMENT"] = str(env_dir)
        # Dask's Nanny configures these on the worker. Containers do not
        # inherit them, so carry the effective values across the boundary
        # for a probe; a recipe's are its declared CPUs (`THREAD_POOLS`).
        for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
            if name in os.environ:
                overlay[name] = os.environ[name]
    return overlay


def _venv_python(env_dir: Path) -> Path | None:
    """The realpath of the venv's interpreter, if there is one.

    Resolved, because ``bin/python`` is a symlink and Landlock evaluates
    the target. What gets granted on it is :func:`_exec_set`'s decision,
    and its install root is separately a read root (:func:`exec_policy`)
    for the standard library beside it.
    """
    python = env_dir / "bin" / "python"
    return python.resolve() if python.exists() else None


def _stdlib_root(python: Path | None) -> list[Path]:
    """The install root to grant READ on, for the standard library.

    The stdlib sits beside the interpreter, outside the project and
    outside `/usr` for a managed build, so without this grant the child
    dies with ``Failed to import encodings module``.

    Refused when the root is ``$HOME`` or an ancestor of it, which is
    what an interpreter installed straight into ``~/bin`` produces. That
    grant would make the real home readable and silently undo the
    private-``$HOME`` design — the one thing the environment overlay
    exists to guarantee. Failing loudly on a layout nobody uses beats
    voiding the guarantee for the people who do. (Reading the base
    prefix out of ``pyvenv.cfg`` instead would not help: it reports the
    same directory.)
    """
    if python is None:
        return []
    root = python.parent.parent
    return [] if Path.home().resolve().is_relative_to(root) else [root]


def _exec_set(env_dir: Path, python: Path | None) -> list[Path]:
    """The two exec tiers, the environment and the utility allowlist, plus their loaders.

    Grants are per *file* for the utilities, never per directory:
    ``/usr/bin`` holds ``bash`` and ``latex`` alike, so a directory grant
    there would admit every undeclared tool on the host and leave the
    layer enforcing nothing.

    The interpreter is the one place that judgement is not enough, and
    the rule is narrower than either extreme. Its **own tree** is granted
    — a uv-managed store, a framework version directory, a Homebrew
    Cellar — because a framework build does not exec the binary on PATH
    at all: it re-execs itself into
    ``Resources/Python.app/Contents/MacOS/Python``, and a grant on the
    launcher alone leaves it unable to start. A **shared** prefix is not
    granted (:data:`_SHARED_PREFIXES`): a venv built against the system
    python roots at ``/usr``, and since Landlock unions rights over
    ancestors, that single grant would make every binary on the host
    runnable and silently outrank this whole allowlist.
    """
    paths: list[Path] = []
    bin_dir = env_dir / "bin"
    if bin_dir.is_dir():
        # Per *file*, never the directory, for the same reason `/usr/bin`
        # is: a directory grant is a grant on whatever the directory holds
        # *later*. The read-only tree means nothing a run does can put a
        # binary here, so this is belt-and-braces today — but it was a live
        # hole for as long as the tree was writable (`cp /usr/bin/git
        # .venv/bin/` ran a tool the allowlist denies by name), and
        # enumerating costs one scandir.
        paths.extend(
            entry.resolve() for entry in bin_dir.iterdir() if os.access(entry, os.X_OK)
        )
    if python is not None:
        paths.append(python)
        # macOS framework builds `posix_spawn` themselves into
        # `Resources/Python.app/Contents/MacOS/Python`, a *different*
        # file from the one on PATH — so granting the launcher alone
        # leaves the interpreter unable to start itself.
        install_root = python.parent.parent
        if str(install_root) not in _SHARED_PREFIXES:
            paths.append(install_root)
    for name in EXEC_ALLOWLIST:
        found = utility(name)
        if found is not None:
            paths.append(found)
    loaders = [_elf_interpreter(path) for path in paths]
    paths.extend(loader for loader in loaders if loader is not None)
    return paths


def _elf_interpreter(binary: Path) -> Path | None:
    """The realpath of the loader an ELF binary names, if it names one.

    Landlock checks EXECUTE on the loader's own open, so a granted binary
    whose loader is not granted fails ``EACCES`` before it starts — bash
    and python included. The loader is read from the binary rather than
    looked for at the FHS paths, because a binary may name one anywhere
    and the FHS path may hold a different file — a NixOS binary names a
    glibc inside its own store path, while ``/lib64`` holds a stub or
    nix-ld.

    Only little-endian ELF64 is read: on Linux lc installs only for x86_64
    and aarch64. A 32-bit tool on such a host gets no loader grant, so it
    fails with a denial rather than running unsandboxed.

    The path is read up to its first NUL, as the kernel reads it, and kept
    only when it is absolute and resolves to a file. A malformed entry
    must never grant a directory.

    Returns:
        ``None`` for anything else: a script, a static binary, a Mach-O,
        a directory, a malformed loader entry.
    """
    try:
        with binary.open("rb") as f:
            header = f.read(64)
            if header[:6] != b"\x7fELF\x02\x01":
                return None
            (table_offset,) = struct.unpack_from("<Q", header, 32)
            entry_size, count = struct.unpack_from("<HH", header, 54)
            f.seek(table_offset)
            table = f.read(entry_size * count)
            for index in range(count):
                kind, _, offset, _, _, size = struct.unpack_from(
                    "<IIQQQQ", table, index * entry_size
                )
                if kind == _PT_INTERP:
                    f.seek(offset)
                    name = f.read(size).split(b"\0", 1)[0]
                    if not name.startswith(b"/"):
                        return None
                    loader = Path(os.fsdecode(name)).resolve()
                    return loader if loader.is_file() else None
    except (OSError, struct.error):
        return None
    return None


def _declared(paths: Iterable[Path]) -> tuple[Path, ...]:
    """Drop what is not there, de-duplicate, keep the declared spelling."""
    found: dict[Path, None] = {}
    for path in paths:
        if Path(path).exists():
            found.setdefault(Path(path), None)
    return tuple(found)


def _existing(paths: Iterable[Path]) -> tuple[Path, ...]:
    """Resolve, drop what is not there, de-duplicate, keep order.

    A rule for a path that does not exist cannot be added, and a
    baseline entry missing on this OS is normal rather than an error.
    """
    resolved: dict[Path, None] = {}
    for path in paths:
        candidate = Path(path).resolve()
        if candidate.exists():
            resolved.setdefault(candidate, None)
    return tuple(resolved)
