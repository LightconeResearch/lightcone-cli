"""The containerized backend: the mount table is the mechanism.

One backend for podman, podman-hpc and docker, data-parameterized — they
differ in spellings (how the invoking uid is kept, whether pulling must
be forbidden), not in shape. The policy's path sets map one-to-one onto
mounts: ``read`` becomes ``:ro``, ``write`` becomes ``:rw``, and the
image itself is the OS baseline and the exec set — everything present in
it was declared, which is why the containerized policy carries no
baseline and no exec tier to translate.

A mount table can also show a file at another place than its own, which
no host mechanism can: the backend's ``over``, how a probe is shown the
bytes of a file the project holds only a stand-in for. It is the
backend's and no part of the policy, which says what a command may
touch under every mechanism.

Unlike the host mechanisms, this wrap owns the whole command line
(``contains_prefix``): the ``uv run`` hop executes *inside* the world
being entered, and the env overlay is applied through the runtime's own
``--env`` rather than a host-resolved ``env`` binary — whose path (NixOS
keeps it under ``/run/current-system/sw``) need not exist in the image.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lightcone.engine.project import ProjectError
from lightcone.engine.sandbox.boundary import SANDBOX_ENV
from lightcone.engine.sandbox.model import Attestation, Capability, Policy

#: The runtimes this backend can speak for — the one statement of the
#: set, so the type does not get hand-copied out of step at its uses.
OCIRuntime = Literal["podman", "docker", "podman-hpc"]


def supports_gpus(runtime: str) -> bool:
    """Whether the runtime can preserve the native allocation's GPU assignment."""
    return runtime == "podman-hpc"


def require_gpu_runtime(runtime: str) -> None:
    """Refuse runtimes that need device translation outside the native allocation."""
    if not supports_gpus(runtime):
        raise ProjectError(
            "GPU containers require podman-hpc; Docker/Podman GPUs are not supported"
        )


@dataclass(frozen=True)
class OCIBackend:
    """A container runtime, expressed as an argv rewrite."""

    #: ``podman``, ``podman-hpc`` or ``docker`` — also what the
    #: attestation names.
    runtime: OCIRuntime
    #: The id the runtime's local store gives the image (bare hex).
    #: Execution pins on the id, never a tag, so a retagged image in the
    #: local store can never substitute.
    image_id: str
    #: The folder the command runs in: the project root for a probe, a
    #: recipe's own analysis's folder.
    workdir: Path
    #: The runtime's own spellings, resolved by the caller so the wrap
    #: stays a pure function of its fields: how mount writes stay owned by
    #: the invoking user (``--userns=keep-id`` / ``--user uid:gid``) and,
    #: in the podman family, under which mask (``--umask``) and that
    #: nothing is pulled (``--pull=never``).
    user_flags: tuple[str, ...] = ()
    #: Files shown read-only at another place than their own, each as
    #: ``(file, place)``. A place has to hold a file already, which the
    #: mount covers: a runtime makes a missing one, in the tree the place
    #: is in, and follows a link there to do it (measured, podman with
    #: runc: the container does not start when that tree is read-only).
    #: No place may be a mount of the policy's as well: a runtime refuses
    #: two mounts of one destination (measured).
    over: tuple[tuple[Path, Path], ...] = ()
    contains_prefix: bool = True

    @property
    def capability(self) -> Capability:
        """What this backend enforces with, named by the runtime."""
        return Capability(kind=self.runtime)

    def wrap(self, policy: Policy, argv: Sequence[str]) -> list[str]:
        """Rewrite *argv* into a container invocation of itself.

        Pure: no temporary files, no file descriptors, no global state.
        Read roots mount ``:ro`` before write roots mount ``:rw``, so a
        writable directory nested in a read-only tree lands in the order
        the runtimes resolve natively, and ``over`` after both, since a
        place may lie in either. ``/tmp`` is a fresh tmpfs (the
        policy's ``tmp_home`` is a bind inside it), ``/dev/shm`` gets a
        real size because the 64 MB default is a scientific-workload
        footgun, and the environment is an allowlist — the policy's
        overlay as ``--env``, never the ambient environment.

        Args:
            policy: What the command may touch, as mounts.
            argv: The command, run prefix included.

        Returns:
            The rewritten command.
        """
        # Resolved source, declared destination: the host bind must name
        # the real file, while the recipe addresses the path the analysis
        # declared — a symlinked `/data` input mounted at its target
        # would leave the container with no `/data` at all. Residue,
        # recorded: a declared input living under `/tmp` is shadowed by
        # the tmpfs on runtimes that mount over it — the same class of
        # host-layout collision `_write_roots` documents for direct mode.
        mounts = [f"--volume={path.resolve()}:{path}:ro" for path in policy.read]
        mounts += [f"--volume={path.resolve()}:{path}:rw" for path in policy.write]
        mounts += [f"--volume={file}:{place}:ro" for file, place in self.over]
        gpu_mask = policy.env.get("CUDA_VISIBLE_DEVICES", "")
        environment = dict(policy.env)
        if not gpu_mask:
            # CUDA images may default to all devices under an NVIDIA runtime.
            environment["NVIDIA_VISIBLE_DEVICES"] = "void"
        overlay = [f"--env={k}={v}" for k, v in sorted(environment.items())]
        gpu_flags = []
        if gpu_mask:
            require_gpu_runtime(self.runtime)
            gpu_flags = ["--gpu"]
        return [
            self.runtime, "run", "--rm",
            "--entrypoint", "",
            # The rootfs is read-only so a write outside the declared set
            # is a loud denial rather than bytes vanishing with the
            # container — without this, `mkdir /output` *succeeds* into
            # the ephemeral layer and the run attests `fs: declared`
            # over silently lost output.
            "--read-only",
            # SELinux hosts (Fedora/RHEL, podman's home turf) would
            # otherwise refuse every bind read from container_t. Label
            # separation is disabled rather than relabeling (`:z`), which
            # would rewrite the user's own file contexts on disk.
            "--security-opt", "label=disable",
            *self.user_flags,
            *gpu_flags,
            *mounts,
            "--tmpfs", "/tmp:rw,exec",
            "--shm-size", "1g",
            "--workdir", str(self.workdir),
            *overlay,
            f"--env={SANDBOX_ENV}={self.runtime}",
            self.image_id,
            *argv,
        ]  # fmt: skip

    def attest(self, policy: Policy) -> Attestation:
        """Report what the wrapped command will actually have enforced.

        Every value is a flag in :meth:`wrap`'s output: the mounts plus
        the read-only rootfs bound the filesystem to the declared set,
        and no flag touches the network — ``allowed``, the same answer
        every mechanism gives, because lc does not control the network
        anywhere and the attestation says only what was enforced.

        Args:
            policy: The policy being wrapped.

        Returns:
            The record written with every output.
        """
        return Attestation(
            mechanism=self.runtime,
            fs="declared",
        )
