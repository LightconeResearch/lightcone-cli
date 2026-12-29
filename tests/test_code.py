"""Tests for `lightcone.engine.code` — the code a recipe runs, found and tracked in a ledger.

What is pinned: every way a recipe reaches project code in practice —
the script it names, a helper the script imports from beside itself or
from an import root, a package's data file, a shell helper sourced by a
variable path, a file named in a config by a relative path, a module a
dispatcher takes as an argument, a uv project the command runs in — is
found; what is not code (outputs, declared data, records, ledgers, prose)
is not; and the code ledger detects edits or removals of reached files.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from lightcone.engine import code


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


def _found(root: Path, recipe: str) -> set[str]:
    code.forget()
    return {
        p.relative_to(root).as_posix()
        for p in code.recipe_code(root, recipe, code.python_path(root))
    }


def test_a_script_and_what_it_imports(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", '[tool.lightcone]\npython-path = ["lib/src"]\n')
    _write(
        tmp_path, "scripts/fit.py", "import numpy\nfrom helper import f\nfrom pkg.sub import g\n"
    )
    _write(tmp_path, "scripts/helper.py", "import json\n")
    _write(tmp_path, "lib/src/pkg/__init__.py")
    _write(tmp_path, "lib/src/pkg/sub.py", "from .base import h\n")
    _write(tmp_path, "lib/src/pkg/base.py")
    _write(tmp_path, "lib/src/pkg/table.yaml", "a: 1\n")
    _write(tmp_path, "lib/src/pkg/blinds/key.json", "{}")
    _write(tmp_path, "lib/src/pkg/unused.py")
    _write(tmp_path, "lib/src/pkg/README.md", "see lib/src/pkg/unused.py")

    assert _found(tmp_path, "python scripts/fit.py --out {output}") == {
        "scripts/fit.py",
        "scripts/helper.py",
        "lib/src/pkg/__init__.py",
        "lib/src/pkg/sub.py",
        "lib/src/pkg/base.py",
        "lib/src/pkg/table.yaml",
        "lib/src/pkg/blinds/key.json",
    }


def test_shell_helpers_configs_and_bare_names(tmp_path: Path) -> None:
    _write(
        tmp_path, "bin/env", '# sourced by every recipe; see bin/old-env\n. "$ROOT/bin/more-env"\n'
    )
    _write(tmp_path, "bin/old-env", "")
    _write(tmp_path, "bin/more-env", "X=1\n")
    _write(tmp_path, "run/main.py", 'STYLE = Path(__file__).with_name("house.mplstyle")\n')
    _write(tmp_path, "run/house.mplstyle", "")
    _write(tmp_path, "run/model.json", '{"extends": "../shared/base.json"}')
    _write(tmp_path, "shared/base.json", "{}")
    _write(tmp_path, "results/u/x.json", "{}")
    _write(tmp_path, "analyses/sub/results/u/y.json", "{}")
    _write(tmp_path, "analyses/sub/.astra/records/u/y.json.json", "{}")
    _write(tmp_path, "analyses/sub/.lightcone-code/u/y.json.json", "{}")
    _write(tmp_path, "data/catalog.yaml", "")

    found = _found(
        tmp_path,
        '. "$(pwd)/bin/env" || exit 1; python run/main.py --config run/model.json '
        "--in results/u/x.json --sub analyses/sub/results/u/y.json "
        "--rec analyses/sub/.astra/records/u/y.json.json "
        "--led analyses/sub/.lightcone-code/u/y.json.json "
        "--catalog data/catalog.yaml",
    )
    assert found == {
        "bin/env",
        "bin/more-env",
        "run/main.py",
        "run/house.mplstyle",
        "run/model.json",
        "shared/base.json",
    }


def test_dotted_names_dispatch_and_uv_projects(tmp_path: Path) -> None:
    _write(tmp_path, "figures/plot.py", "import importlib\n")
    _write(tmp_path, "figures/spectra.py", "")
    _write(tmp_path, "figures/chains.py", "")
    _write(
        tmp_path,
        "lib/pkg/__init__.py",
        '"""Like :class:`pkg.unused.Model`."""\nMODEL = "pkg.theory.Model"  # not pkg.unused\n',
    )
    _write(tmp_path, "lib/pkg/theory.py", "")
    _write(tmp_path, "lib/pkg/unused.py", "")
    _write(tmp_path, "pyproject.toml", '[tool.lightcone]\npython-path = ["lib"]\n')
    _write(tmp_path, "gate/pyproject.toml", "")
    _write(tmp_path, "gate/uv.lock", "")
    _write(tmp_path, "gate/run.py", "import pkg\n")
    _write(tmp_path, "gate/production.yaml", "")
    _write(tmp_path, "gate/mock.yaml", "")

    assert _found(tmp_path, "python figures/plot.py spectra.bands --out x") == {
        "figures/plot.py",
        "figures/spectra.py",
    }
    assert _found(tmp_path, "uv run --project gate python gate/run.py --model production") == {
        "gate/pyproject.toml",
        "gate/uv.lock",
        "gate/run.py",
        "gate/production.yaml",
        "lib/pkg/__init__.py",
        "lib/pkg/theory.py",
    }


def test_a_file_named_behind_a_directory_variable(tmp_path: Path) -> None:
    _write(tmp_path, "bin/main.sh", 'HERE=$(dirname "$0"); . "$HERE/helper.sh"\n')
    _write(tmp_path, "bin/helper.sh", "")
    _write(tmp_path, "run/a.py", 'HERE = 1\nX = f"{HERE}/b.sh"\nY = str(HERE) + "/c.py"\n')
    _write(tmp_path, "run/b.sh", "")
    _write(tmp_path, "run/c.py", "")
    assert _found(tmp_path, "bash bin/main.sh") == {"bin/main.sh", "bin/helper.sh"}
    assert _found(tmp_path, "python run/a.py") == {"run/a.py", "run/b.sh", "run/c.py"}


def test_a_module_run_with_dash_m_from_a_sub_analysis(tmp_path: Path) -> None:
    _write(tmp_path, "src/pkg/__init__.py")
    _write(tmp_path, "src/pkg/fit.py", "from . import base\n")
    _write(tmp_path, "src/pkg/base.py")
    _write(tmp_path, "src/pkg/tool/__init__.py")
    _write(tmp_path, "src/pkg/tool/__main__.py")
    _write(tmp_path, "src/pkg/unused.py")
    _write(tmp_path, "papers/one/config/model.yaml", "a: 1\n")
    _write(tmp_path, "papers/one/nz/run.py")
    code.forget()

    found = code.recipe_code(
        tmp_path,
        "python -m pkg.fit config/model.yaml && python -m pkg.tool && python nz/run.py -mean",
        (tmp_path / "src",),
        tmp_path / "papers/one",
    )

    assert {p.relative_to(tmp_path).as_posix() for p in found} == {
        "src/pkg/__init__.py",
        "src/pkg/fit.py",
        "src/pkg/base.py",
        "src/pkg/tool/__init__.py",
        "src/pkg/tool/__main__.py",
        "papers/one/config/model.yaml",
        "papers/one/nz/run.py",
    }


def test_a_uv_project_named_from_the_root_by_a_sub_analysis(tmp_path: Path) -> None:
    _write(tmp_path, "envs/fit/pyproject.toml", "[project]\nname = 'fit'\nversion = '0'\n")
    _write(tmp_path, "envs/fit/uv.lock", "version = 1\n")
    _write(tmp_path, "scripts/fit.py")
    (tmp_path / "analyses/one").mkdir(parents=True)
    code.forget()

    found = code.recipe_code(
        tmp_path,
        "cd ../.. && uv run --project envs/fit python scripts/fit.py",
        (),
        tmp_path / "analyses/one",
    )

    assert {p.relative_to(tmp_path).as_posix() for p in found} == {
        "envs/fit/pyproject.toml",
        "envs/fit/uv.lock",
        "scripts/fit.py",
    }


def test_ledger_path_and_change_detection(tmp_path: Path) -> None:
    assert code.ledger_path(".astra/records/u/out.json.json") == ".lightcone-code/u/out.json.json"
    assert (
        code.ledger_path("analyses/validation/shear_bmode/.astra/records/tr1_v2/summary.json.json")
        == "analyses/validation/shear_bmode/.lightcone-code/tr1_v2/summary.json.json"
    )

    _write(tmp_path, "src/run.py", "from helper import x\n")
    _write(tmp_path, "src/helper.py", "x = 1\n")
    ledger = tmp_path / ".lightcone-code/u/out.json.json"
    code.forget()
    code.write_ledger(tmp_path, "python src/run.py", ledger)

    data = json.loads(ledger.read_text())["code"]
    assert set(data) == {"src/run.py", "src/helper.py"}
    assert code.changed(tmp_path, ledger) == ()

    _write(tmp_path, "src/helper.py", "x = 22\n")
    assert code.changed(tmp_path, ledger) == ("src/helper.py",)

    (tmp_path / "src/helper.py").unlink()
    assert code.changed(tmp_path, ledger) == ("src/helper.py",)

    assert code.changed(tmp_path, tmp_path / ".lightcone-code/missing.json") == ()


def test_a_path_outside_the_project_is_never_looked_at(tmp_path: Path) -> None:
    """A script may name a folder this user cannot enter: it is not code of the project."""
    locked = tmp_path / "locked"
    locked.mkdir()
    root = tmp_path / "project"
    root.mkdir()
    (root / "run.py").write_text(f'DATA = "{locked}/inputs/map.fits"\n')
    locked.chmod(0)
    try:
        assert code.recipe_code(root, "python ./run.py", ()) == [root / "run.py"]
    finally:
        locked.chmod(0o755)


def test_the_data_of_a_sub_analysis_is_not_code(tmp_path: Path) -> None:
    """An archive under a sub-analysis's data/ is an input, even where this clone lacks it."""
    _write(tmp_path, "pyproject.toml", '[tool.lightcone]\npython-path = ["."]\n')
    _write(tmp_path, "papers/a/astra.yaml", "outputs: {}\n")
    archive = _write(tmp_path, "papers/a/data/release/maps.tar.gz", "bytes")
    _write(tmp_path, "pkg/__init__.py")
    _write(tmp_path, "pkg/data/__init__.py")
    _write(tmp_path, "pkg/fit.py", "from .data import x\n")
    recipe = "python -m pkg.fit --maps papers/a/data/release/maps.tar.gz"
    assert _found(tmp_path, recipe) == {"pkg/__init__.py", "pkg/fit.py", "pkg/data/__init__.py"}

    ledger = tmp_path / "papers/a/.lightcone-code/maps.json"
    _write(tmp_path, "papers/a/.lightcone-code/maps.json",
           json.dumps({"code": {"papers/a/data/release/maps.tar.gz": "sha256:0"}}))
    archive.unlink()
    assert code.changed(tmp_path, ledger) == ()
