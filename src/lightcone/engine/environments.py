"""Complete uv environments, shared by runs of the existing environment identity.

Build at a unique final path: virtualenv scripts embed that path. Only after
uv finishes do we atomically publish a symlink under the identity. Readers
resolve it once, check with uv, and never sync a published directory. Two
builders may finish independently; neither sees the other's partial build.

Editable projects get a private environment in the tree they run in, a
run's pinned checkout or a probe's view, so imports never reach another
run's code.

An environment no run uses is removed when the next run takes one: made
again from uv's cache, it is cheap. Use is never guessed from a PID or a
time. A run has a folder under ``.lightcone/runs/`` for as long as
anything of it may use its environment, kept when a remote task may
outlive it, and names its environment there (:data:`USED`) before it looks
for one. The sweep first takes away the published name of each
environment no folder names, so that no run finds it any more, then reads
the folders again: a run that named its environment in between found it
before, and it stays, or finds no name, and builds its own.
"""

from __future__ import annotations

import os
import shutil
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from lightcone.engine import container, identity

#: Where a run's folder names the environment the run uses, from its top.
USED = ".lightcone/environment"


def prepare(
    project: Path, runtime: container.Runtime, environment: str, holder: Path,
) -> tuple[container.Runtime, list[str]]:
    """Prepare the run's environment without mutating one another run uses.

    Args:
        project: The researcher's project, which owns the cache.
        runtime: The runtime rooted in the run's checkout.
        environment: The existing environment IRI recorded with results.
        holder: The run's own folder under ``.lightcone/runs/``, there for
            as long as anything of the run may use the environment.

    Returns:
        The runtime with its complete environment, and what to tell the
        researcher of it: uv's warnings, named as uv's, and lc's own.
    """
    used = holder / USED
    used.parent.mkdir(parents=True, exist_ok=True)
    used.write_text(environment)
    envs = project / ".lightcone/envs"
    if envs.is_dir():
        _sweep(envs, holder)
    declared = identity._pyproject(runtime.root)
    package = declared.get("tool", {}).get("uv", {}).get("package", "build-system" in declared)
    if package:
        return runtime, [f"uv: {warning}" for warning in container.converge(runtime)]
    envs.mkdir(parents=True, exist_ok=True)
    name = environment.rsplit(":", 1)[-1]
    published = envs / name
    warnings: list[str] = []
    if published.is_symlink() and (found := published.resolve()).is_dir():
        prepared = replace(runtime, env_dir=found)
        if container.current(prepared):
            return prepared, warnings
        warnings.append(f"the environment {name[:12]} changed; built a new environment")
    made = envs / f"{name}.{uuid4().hex}"
    prepared = replace(runtime, env_dir=made)
    try:
        warnings.extend(f"uv: {warning}" for warning in container.converge(prepared))
    except BaseException:
        shutil.rmtree(made, ignore_errors=True)
        raise
    beside = envs / f".{name}.{uuid4().hex}"
    beside.symlink_to(made.name)
    os.replace(beside, published)
    return prepared, warnings


def _sweep(envs: Path, holder: Path) -> None:
    """Remove every environment no run uses, as the module docstring says.

    Args:
        envs: Where environments are built and published.
        holder: The sweeping run's folder, which names its environment.
    """
    entries = list(envs.iterdir())
    named = _named(holder.parent)
    for entry in entries:
        if entry.is_symlink() and _identity(entry) not in named:
            entry.unlink(missing_ok=True)
    # The sweeping run takes the one its name leads to, or builds its own.
    others = _named(holder.parent, besides=holder)
    published: set[Path] = set()
    for link in envs.iterdir():
        if link.is_symlink():
            with suppress(OSError):
                published.add(envs / os.readlink(link))
    for entry in entries:
        if not (entry.is_symlink() or entry in published or _identity(entry) in others):
            shutil.rmtree(entry, ignore_errors=True)


def _named(runs: Path, besides: Path | None = None) -> set[str]:
    """The environment each run's folder names, bar *besides*'s."""
    named: set[str] = set()
    for folder in runs.iterdir():
        if folder != besides:
            with suppress(OSError):
                named.add((folder / USED).read_text().rsplit(":", 1)[-1])
    return named


def _identity(entry: Path) -> str:
    """The environment an entry is of: a name, a build, or a name being published."""
    return entry.name.lstrip(".").split(".")[0]
