"""`lc upgrade`: a project made before ASTRA 0.1, converted and its results kept.

Real git, git-annex and uv throughout, since what is under test is what
lands in git, and whether ASTRA's own checker then finds the adopted
results unchanged.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from lightcone.engine import dataset, identity, project, upgrade
from lightcone.engine.project import ProjectError

#: An analysis as lc 0.5 wrote one: lists keyed by `id`, a decision default,
#: an excluded option with its reason apart, and the universe in a file.
_OLD_SPEC = """
# An analysis made before ASTRA 0.1.
version: "0.0.14"
name: Before ASTRA 0.1

inputs:
  - id: catalog
    type: data
    source: data/catalog.txt

decisions:
  method:
    default: alpha
    options:
      alpha: {label: Alpha}
      beta:
        label: Beta
        excluded: true
        excluded_reason: It double-counts.

outputs:
  - id: fit
    type: metric
    format: txt
    inputs: [catalog]
    decisions: [method]
    recipe:
      command: cat {inputs.catalog} > {output} && echo {decisions.method} >> {output}
  - id: count
    type: report
    format: txt
    inputs: [catalog]
    recipe:
      command: wc -l < {inputs.catalog} > {output}

findings:
  fits:
    claim: It fits.
    created_at: "2026-10-25T23:04:00Z"
    notes: As expected.
    evidence:
      - id: ev_fit
        artifact: fit
"""

_UNIVERSE = "id: baseline\ndecisions:\n  method: alpha\n"

#: The line lc 0.5 kept its manifests in git with.
_MANIFEST_LINE = "results/**/.*.manifest.json annex.largefiles=nothing\n"

#: What each old recipe made, and the command the old engine ran for it.
_MADE = {
    "fit": (
        "1\n2\nalpha\n",
        "cat data/catalog.txt > results/baseline/fit.txt && echo alpha >> results/baseline/fit.txt",
        {"method": "alpha"},
    ),
    "count": ("2\n", "wc -l < data/catalog.txt > results/baseline/count.txt", {}),
}

_CURRENT_SPEC = """
spec_version: "0.1.0"
outputs:
  fit:
    type: metric
    format: txt
    recipe:
      command: echo 1 > {output}
"""


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def old(analysis: Callable[..., Path]) -> Path:
    """A committed lc 0.5 project with both results made, each with its manifest."""
    root = analysis(
        _OLD_SPEC,
        {
            "data/catalog.txt": "1\n2\n",
            "universes/baseline.yaml": _UNIVERSE,
            "src/helper.py": "VALUE = 1\n",
        },
    )
    with (root / ".gitattributes").open("a") as attributes:
        attributes.write(_MANIFEST_LINE)
    dataset.save(root, [root / ".gitattributes"], "keep manifests in git")
    made_at = dataset._git(["rev-parse", "HEAD"], cwd=root).strip()
    for output, (text, recipe, decisions) in _MADE.items():
        folder = root / "results" / "baseline"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{output}.txt").write_text(text)
        (folder / f".{output}.manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "output_id": output,
                    "universe_id": "baseline",
                    "recipe": recipe,
                    "env_version": identity.env_version(root),
                    "data_version": _sha(text),
                    "decisions": decisions,
                    "input_versions": {"catalog": _sha("1\n2\n")},
                    "git_sha": made_at,
                    "lc_version": "0.5.0",
                    "started_at": "2026-10-25T23:03:38.838+00:00",
                    "finished_at": "2026-10-25T23:03:41.241+00:00",
                }
            )
        )
    dataset.save(root, [root / "results"], "results")
    return root


def _commit_conversion(root: Path) -> None:
    # Tracked files only, as an agent commits by path: `.venv` and the like stay out.
    dataset._git(["add", "-u"], cwd=root)
    dataset._git(["commit", "-q", "-m", "Upgrade to ASTRA 0.1"], cwd=root)


def test_upgrade_keeps_results_ok(old: Path) -> None:
    from astra import api

    begun = upgrade.begin(old)

    assert not begun.current
    assert begun.diagnostics == []
    assert (old / upgrade.MARKER).exists()
    assert not (old / "universes").exists()
    spec = yaml.safe_load((old / "astra.yaml").read_text())
    assert spec["spec_version"] == "0.1.0"
    assert spec["label"] == "Before ASTRA 0.1"
    assert spec["inputs"] == {"catalog": {"path": "data/catalog.txt"}}
    assert spec["decisions"]["method"]["options"]["beta"]["excluded"] == "It double-counts."
    assert spec["universes"] == {"baseline": {"decisions": {"method": "alpha"}}}
    assert spec["findings"]["fits"] == {
        "claim": "It fits.",
        "description": "As expected.",
        "evidence": [{"artifact": "fit"}],
    }
    assert (old / "astra.yaml").read_text().startswith("# An analysis made before ASTRA 0.1.\n")
    assert _MANIFEST_LINE not in (old / ".gitattributes").read_text()
    assert api.validate(old).valid

    _commit_conversion(old)
    upgraded = dataset._git(["rev-parse", "HEAD"], cwd=old).strip()
    report = upgrade.finalize(old)

    assert set(report.adopted) == {"fit#baseline", "count"}
    assert not (report.refused or report.rebuild or report.unmade)
    assert not (old / upgrade.MARKER).exists()
    assert dataset._git(["status", "--porcelain", "--untracked-files=no"], cwd=old) == ""
    # An output built once now has one place; it was made per universe.
    assert (old / "results" / "count.txt").read_text() == "2\n"
    assert not list((old / "results").rglob(".*.manifest.json"))
    statuses = api.status(old).statuses
    assert {key: s.state for key, s in statuses.items()} == {
        "fit#baseline": "unchanged",
        "count": "unchanged",
    }
    record = statuses["fit#baseline"].record
    assert record is not None
    assert record.generated_by.commit == upgraded
    assert record.generated_by.runner.version == "0.5.0"
    assert record.generated_by.started == "2026-10-25T23:03:38.838Z"
    message = dataset._git(["log", "-1", "--format=%B"], cwd=old)
    assert "Adopted: fit#baseline from " in message


def test_finalize_refuses_what_is_not_the_run_until_named(old: Path) -> None:
    from astra import api

    upgrade.begin(old)
    (old / "src" / "helper.py").write_text("VALUE = 2\n")
    _commit_conversion(old)
    head = dataset._git(["rev-parse", "HEAD"], cwd=old).strip()

    refused = upgrade.finalize(old)

    assert not refused.ok
    assert set(refused.refused) == {"fit#baseline", "count"}
    assert any("src/helper.py" in why for why in refused.refused["fit#baseline"])
    assert dataset._git(["rev-parse", "HEAD"], cwd=old).strip() == head
    assert not (old / ".astra").exists()
    assert (old / upgrade.MARKER).exists()

    with pytest.raises(ProjectError, match="names no result"):
        upgrade.finalize(old, rebuild=["nothing#here"])

    done = upgrade.finalize(old, rebuild=["fit#baseline"], rebuild_all=True)

    assert done.ok
    assert set(done.rebuild) == {"fit#baseline", "count"}
    assert not (old / "results" / "baseline" / "fit.txt").exists()
    states = {key: s.state for key, s in api.status(old).statuses.items()}
    assert states == {"fit#baseline": "missing", "count": "missing"}


def test_finalize_needs_the_conversion_committed(old: Path) -> None:
    upgrade.begin(old)

    with pytest.raises(ProjectError, match="uncommitted"):
        upgrade.finalize(old)
    with pytest.raises(ProjectError, match="already in progress"):
        upgrade.begin(old)


def test_begin_lists_what_it_cannot_convert(analysis: Callable[..., Path]) -> None:
    spec = _OLD_SPEC.replace("source: data/catalog.txt", "source: https://example.org/c.txt")
    root = analysis(spec, {"universes/baseline.yaml": _UNIVERSE})

    report = upgrade.begin(root)

    assert any(item.where == "inputs.catalog.source" for item in report.remaining)
    assert report.diagnostics
    # Left exactly as written, for the agent to convert.
    spec = yaml.safe_load((root / "astra.yaml").read_text())
    assert spec["inputs"]["catalog"]["source"] == "https://example.org/c.txt"


def test_an_analysis_of_astra_0_1_is_left_alone(analysis: Callable[..., Path]) -> None:
    root = analysis(_CURRENT_SPEC)
    before = (root / "astra.yaml").read_text()

    assert upgrade.begin(root).current
    assert upgrade.finalize(root).current
    assert (root / "astra.yaml").read_text() == before
    assert not (root / upgrade.MARKER).exists()


def test_init_refuses_an_analysis_before_astra_0_1(old: Path) -> None:
    report = project.converge(old)

    assert report.blocked == ["astra.yaml"]
    assert any("lc upgrade begin" in warning for warning in report.warnings)


def test_a_script_renamed_to_prose_is_still_code_that_changed(old: Path) -> None:
    upgrade.begin(old)
    dataset._git(["mv", "src/helper.py", "NOTES.md"], cwd=old)
    _commit_conversion(old)

    report = upgrade.finalize(old)

    assert any("src/helper.py" in why for why in report.refused["fit#baseline"])


def test_a_begin_that_fails_part_way_stays_marked(
    old: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(root: Path) -> None:
        raise ProjectError("uv lock failed")

    monkeypatch.setattr(project, "converge", fail)
    with pytest.raises(ProjectError, match="uv lock failed"):
        upgrade.begin(old)

    assert (old / upgrade.MARKER).exists()
    with pytest.raises(ProjectError, match="already in progress"):
        upgrade.begin(old)
