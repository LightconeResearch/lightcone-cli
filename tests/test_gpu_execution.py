"""GPU commands inherit the allocation mask without probing or assigning devices."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from lightcone.engine import container, dataset, identity, image, plan, worker
from lightcone.engine import run as engine_run
from lightcone.engine.project import ProjectError
from lightcone.engine.sandbox import policy as policy_module

_SPEC = """
spec_version: "0.1.0"
outputs:
  visibility:
    type: metric
    format: txt
    recipe:
      command: printf '%s' "$CUDA_VISIBLE_DEVICES" > {output}
"""


@pytest.fixture
def project(analysis: Callable[..., Path]) -> tuple[Path, plan.Task, worker.RunContext]:
    root = analysis(_SPEC)
    task = plan.build(root).tasks["visibility"]
    context = worker.RunContext(
        environment=identity.environment(root),
        commit=dataset.head(root),
        runtime=container.runtime_for_run(root, build=False),
        external={},
        checkpoints=root / worker.CHECKPOINTS,
    )
    return root, task, context


@pytest.mark.parametrize("requested", [0, 1, 2])
def test_recipe_inherits_the_whole_mask_without_changing_the_worker_environment(
    project: tuple[Path, plan.Task, worker.RunContext],
    monkeypatch: pytest.MonkeyPatch, requested: int,
) -> None:
    root, task, context = project
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,0")
    monkeypatch.setattr(policy_module, "_gpu_device_paths", lambda: ())
    result = worker.execute(root, replace(task, resources={"gpus": requested}), {}, context)
    assert result.status == "made", result.reason
    assert task.path.read_text() == ("2,0" if requested else "")
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "2,0"


@pytest.mark.parametrize("mask", [None, ""])
def test_missing_worker_gpu_mask_preserves_existing_result_and_record(
    project: tuple[Path, plan.Task, worker.RunContext], monkeypatch: pytest.MonkeyPatch,
    mask: str | None,
) -> None:
    root, task, context = project
    task.path.parent.mkdir(parents=True, exist_ok=True)
    task.path.write_text("previous output")
    task.record_path.parent.mkdir(parents=True, exist_ok=True)
    task.record_path.write_text("previous record")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    if mask is not None:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", mask)
    with pytest.raises(ProjectError, match="nonempty CUDA_VISIBLE_DEVICES"):
        worker.execute(root, replace(task, resources={"gpus": 1}), {}, context)
    assert task.path.read_text() == "previous output"
    assert task.record_path.read_text() == "previous record"


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_unsupported_gpu_container_preserves_existing_result_and_record(
    project: tuple[Path, plan.Task, worker.RunContext], monkeypatch: pytest.MonkeyPatch,
    runtime: str,
) -> None:
    root, task, context = project
    task.path.parent.mkdir(parents=True, exist_ok=True)
    task.path.write_text("previous output")
    task.record_path.parent.mkdir(parents=True, exist_ok=True)
    task.record_path.write_text("previous record")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,0")
    context = replace(context, runtime=replace(
        context.runtime, mode="containerized", runtime=runtime,
    ))
    with pytest.raises(ProjectError, match="GPU containers require podman-hpc"):
        worker.execute(root, replace(task, resources={"gpus": 1}), {}, context)
    assert task.path.read_text() == "previous output"
    assert task.record_path.read_text() == "previous record"


@pytest.mark.parametrize("use_gpus", [False, True])
def test_probe_inherits_the_native_allocation_mask_or_hides_gpus(
    project: tuple[Path, plan.Task, worker.RunContext], monkeypatch: pytest.MonkeyPatch,
    use_gpus: bool,
) -> None:
    _, _, context = project
    monkeypatch.setattr(policy_module, "_gpu_device_paths", lambda: ())
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,0")
    received: list[bytes] = []
    outcome = engine_run._probe(
        context.runtime, [], (), ("sh", "-c", "printf '%s' \"$CUDA_VISIBLE_DEVICES\""),
        use_gpus, {},
        output=lambda stream, data: received.append(data) if stream == "stdout" else None,
    )
    assert outcome.returncode == 0
    assert b"".join(received).decode() == ("2,0" if use_gpus else "")
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "2,0"


def test_probe_missing_gpu_mask_refuses_before_running_the_command(
    project: tuple[Path, plan.Task, worker.RunContext], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, context = project
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    execute = Mock()
    monkeypatch.setattr(engine_run.sandbox, "run", execute)
    with pytest.raises(ProjectError, match="nonempty CUDA_VISIBLE_DEVICES"):
        engine_run._probe(context.runtime, [], (), ("true",), True, {},
                          output=lambda *_: None)
    execute.assert_not_called()


@pytest.mark.parametrize("runtime_name", ["docker", "podman", "podman-hpc"])
def test_container_probe_on_gpu_cluster_exposes_only_supported_gpus_and_reports_cpu_mode(
    project: tuple[Path, plan.Task, worker.RunContext], monkeypatch: pytest.MonkeyPatch,
    runtime_name: str,
) -> None:
    from distributed import Client, LocalCluster

    from lightcone.engine import compute, sandbox

    root, _, context = project
    config = root / "pyproject.toml"
    config.write_text(config.read_text() + '\n[tool.lightcone.image]\napt-install = ["bc"]\n')
    dataset.save(root, [config], "declare the mocked container")
    runtime = replace(context.runtime, mode="containerized", runtime=runtime_name,
                      image_id="test", image_tag=image.tag(root))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,0")
    monkeypatch.setattr(container, "runtime_for_run", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(container, "converge", lambda _: [])
    commands = []
    reservations = []

    def execute(backend: Any, policy: Any, argv: Any, **kwargs: Any) -> sandbox.Outcome:
        commands.append(backend.wrap(policy, argv))
        return sandbox.Outcome(0, backend.attest(policy))

    submit = Client.submit

    def record(client: Any, *args: Any, **kwargs: Any) -> Any:
        reservations.append(kwargs["resources"])
        return submit(client, *args, **kwargs)

    @contextmanager
    def connect(cluster_id: str) -> Iterator[Client]:
        with LocalCluster(
            n_workers=1, threads_per_worker=1, processes=False, dashboard_address=None,
            resources={"CPU": 2, "MEMORY": 1024**3, "GPU": 2},
        ) as cluster, Client(cluster) as client:
            yield client

    monkeypatch.setattr(sandbox, "run", execute)
    monkeypatch.setattr(compute, "connect", connect)
    monkeypatch.setattr(Client, "submit", record)
    outcome = engine_run.probe(root, ["true"], cluster_id="gpu-cluster")
    assert outcome.returncode == 0
    assert reservations == [{"CPU": 2, "MEMORY": 1024**3, "GPU": 2}]
    assert len(commands) == 1
    if runtime_name == "podman-hpc":
        assert "--gpu" in commands[0]
        assert "--env=CUDA_VISIBLE_DEVICES=2,0" in commands[0]
        assert not any("without GPUs" in note for note in outcome.notes)
    else:
        assert "--env=CUDA_VISIBLE_DEVICES=" in commands[0]
        assert "--env=NVIDIA_VISIBLE_DEVICES=void" in commands[0]
        assert "--gpu" not in commands[0]
        assert any("this probe runs without GPUs" in note for note in outcome.notes)


def test_gpu_rerun_missing_mask_explains_how_to_select_local_devices(
    project: tuple[Path, plan.Task, worker.RunContext], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _, _ = project
    (root / "astra.yaml").write_text(_SPEC.replace(
        "command:", "resources: {gpus: 1}\n      command:",
    ))
    # Committed: a rerun's record names HEAD, so it refuses any other edit.
    dataset.save(root, [root / "astra.yaml"], "ask for a GPU")
    monkeypatch.chdir(root)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    assert worker.main(["visibility"]) == 2
    error = capsys.readouterr().err
    assert "CUDA_VISIBLE_DEVICES=0 datalad rerun" in error
    assert "Slurm sets it" in error
