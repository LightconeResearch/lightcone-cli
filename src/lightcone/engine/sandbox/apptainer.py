"""The daemonless backend: a SIF file, and the bind table as the mechanism.

The same shape as the OCI backend — the policy's path sets become binds,
and the image is the OS baseline and the exec set — spelled in apptainer's
flags and with no image store behind it: the world is a file, converted
once from the committed archive and addressed by path.

Three differences from a runtime with a store, each a flag here rather
than a shape above the seam:

- ``--containall`` is the isolation. It supplies the private ``/tmp`` and
  a minimal ``/dev``, hides every host path the binds do not name, and
  starts from an empty environment, which is what the OCI backend spells
  as ``--tmpfs`` over a ``--read-only`` rootfs with an ``--env``
  allowlist. A SIF is read-only by construction, so there is nothing to
  ask for there; and with no ``--nv``, no GPU device is in the minimal
  ``/dev``. What a site configures apptainer to mount into every
  container, ``--containall`` leaves: ``--no-mount`` takes it away, as
  ``child_env`` takes away the variables that would give apptainer
  options of their own (``APPTAINER_BIND``, ``APPTAINER_NV``, …).
- ``--home`` is how the private HOME arrives. apptainer refuses to set
  ``HOME`` through ``--env`` (it warns and keeps its own), so the
  policy's ``tmp_home`` is passed as the home directory itself and left
  out of the env overlay — the one policy value that is a flag here and
  an environment variable everywhere else.
- There is no uid mapping, no pull policy and no mask to pass: the
  process runs as the invoking user under the mask apptainer was started
  with, and a SIF path either exists or the run fails.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from lightcone.engine.sandbox.boundary import SANDBOX_ENV
from lightcone.engine.sandbox.model import Attestation, Capability, Policy
from lightcone.engine.sandbox.oci import require_gpu_runtime


@dataclass(frozen=True)
class ApptainerBackend:
    """apptainer, expressed as an argv rewrite."""

    #: The converted image, in the project's gitignored ``.lightcone/``
    #: and named by the archive's image id, so a SIF converted from
    #: another archive can never substitute.
    sif: Path
    #: The folder the command runs in: the project root for a probe, a
    #: recipe's own analysis's folder.
    workdir: Path
    #: Files shown read-only at another place than their own, each as
    #: ``(file, place)``, as ``OCIBackend.over`` takes them.
    over: tuple[tuple[Path, Path], ...] = ()
    contains_prefix: bool = True

    @property
    def capability(self) -> Capability:
        """What this backend enforces with."""
        return Capability(kind="apptainer")

    def wrap(self, policy: Policy, argv: Sequence[str]) -> list[str]:
        """Rewrite *argv* into an apptainer invocation of itself.

        Pure: no temporary files, no file descriptors, no global state.
        Read roots bind ``:ro`` before write roots bind ``:rw``, so a
        writable directory nested in a read-only tree lands in the order
        apptainer resolves natively, and ``over`` after both, since a
        place may lie in either; the environment is an allowlist
        — the policy's overlay as ``--env``, never the ambient
        environment.

        Args:
            policy: What the command may touch, as binds.
            argv: The command, run prefix included.

        Returns:
            The rewritten command.
        """
        # Resolved source, declared destination, for the same reason as
        # the OCI backend: the host bind names the real file, while the
        # recipe addresses the path the analysis declared.
        binds = [f"{path.resolve()}:{path}:ro" for path in policy.read]
        binds += [f"{path.resolve()}:{path}:rw" for path in policy.write]
        binds += [f"{file}:{place}:ro" for file, place in self.over]
        # No `--nv`: a CUDA mask is refused, as the OCI backend refuses it
        # for every runtime but podman-hpc.
        if policy.env.get("CUDA_VISIBLE_DEVICES"):
            require_gpu_runtime("apptainer")
        return [
            "apptainer", "exec",
            "--containall",
            # What a site's `apptainer.conf` mounts into every container:
            # each host filesystem (`mount hostfs`) and its `bind path`s.
            "--no-mount", "hostfs,bind-paths",
            "--home", str(policy.tmp_home),
            *(flag for bind in binds for flag in ("--bind", bind)),
            "--pwd", str(self.workdir),
            *(f"--env={k}={v}" for k, v in sorted(policy.env.items()) if k != "HOME"),
            f"--env={SANDBOX_ENV}=apptainer",
            str(self.sif),
            *argv,
        ]  # fmt: skip

    def attest(self, policy: Policy) -> Attestation:
        """Report what the wrapped command will actually have enforced.

        Every value is a flag in :meth:`wrap`'s output: ``--containall``
        and ``--no-mount`` plus the binds leave the filesystem the
        declared set over a SIF that cannot be written to, and no flag
        touches the network
        (``--net`` is the one that would) — ``allowed``, the same answer
        every mechanism gives.

        Args:
            policy: The policy being wrapped.

        Returns:
            The record written with every output.
        """
        return Attestation(mechanism="apptainer", fs="declared")
