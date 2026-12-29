"""The code a recipe runs, found rather than declared.

An output is a function of its inputs, its decisions and the code that
computed it. The spec declares the first two; the third is in the
repository, and asking a researcher to list it by hand makes the inputs a
reader sees mostly scripts, and the list drift from what the recipe
really runs. So lc finds it, per task, starting from the rendered recipe
and following every code file it reaches through what the file says (its
Python string constants other than docstrings, its YAML/JSON/TOML values,
a shell helper's lines without comments), never through what it remarks:

- a project path (``workflow/scripts/fit.py``, ``"$ROOT/bin/env.sh"``,
  ``../../config/model.json``), read against the project root, the naming
  file's directory and each import root;
- a bare file name with an extension (``"house.mplstyle"``,
  ``SCRIPTS / "run.py"``), looked up beside the naming file and then in
  each import root; in a config, a sibling config named by its stem
  (``extends: base``);
- a module: every import statement, and a string that is a whole dotted
  name (``"pkg.mod.Class"``), resolved the way Python would against the
  file's own directory and the project's ``[tool.lightcone] python-path``,
  with every package ``__init__`` on the way and the non-Python files a
  package directory holds (package data: the YAML or JSON a library reads
  from beside itself);
- in the command itself, every path as its working directory, the folder of
  the output's analysis, gives it; the module ``python -m`` runs; a word
  naming a file beside the script it runs (a dispatcher's argument), and the
  environment files of a uv project it runs in (``--project``) with those of its path dependencies.

An ASTRA record names only the inputs its output declares, so the code a
recipe ran is kept beside the record, in its code ledger
(:func:`ledger_path`): each file the recipe reached and the sha256 it had.
A result whose ledger names a file that has changed since, or is gone, is
stale, the reason naming the file (:func:`changed`). An import runs its
package's ``__init__``, so a package that imports its modules eagerly brings
them all. What it cannot see is a name assembled at run time from pieces.
Third-party packages are the environment's (``env_version``), and files
under an analysis's ``data/``, a ``results/`` folder, ASTRA's ``.astra/``, lc's
``.lightcone/`` and the ledgers are inputs, outputs and records, never code.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import tomllib
from functools import cache
from pathlib import Path

import yaml

#: The prefix a found file's input name carries.
PREFIX = "code:"

#: Top-level directories whose files are never code.
_NOT_CODE = frozenset({"data", ".git", ".lightcone"})
#: Directories, at any depth, whose files are never code.
_NOT_CODE_ANYWHERE = frozenset(
    {"results", ".astra", ".lightcone", ".lightcone-code", "__pycache__"}
)

#: Prose and pictures: never code, however a file names them.
_NOT_CODE_SUFFIXES = frozenset({".md", ".rst", ".ipynb", ".html", ".pdf", ".png", ".svg", ".log"})

#: Files whose text is followed for further names.
_TEXT = frozenset({".py", ".sh", ".bash", ".json", ".yaml", ".yml", ".toml", ""})

#: A path with at least one ``/``, possibly behind a shell variable or
#: ``$(pwd)`` standing for some directory.
_PATH = re.compile(r"(?:\$\(pwd\)/|\$\{?[A-Za-z_]\w*\}?/)?((?:/|\.\.?/)?[\w.+-]+(?:/[\w.+-]+)+)")
#: A file name with an extension and no directory.
_BARE = re.compile(r"(?<![\w./$-])([\w-]+(?:\.[\w-]+)*\.[A-Za-z][\w]*)(?![\w/])")
#: A dotted name, possibly a module path (``a.b.c``).
_DOTTED = re.compile(r"(?<![\w./])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)")


def forget() -> None:
    """Drop what earlier calls read: a new plan reads the files afresh."""
    for f in (_reached_from, _resolve, _package_data):
        f.cache_clear()


def python_path(root: Path) -> tuple[Path, ...]:
    """The import roots ``[tool.lightcone] python-path`` names, absolute."""
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return ()
    table = tomllib.loads(pyproject.read_text()).get("tool", {}).get("lightcone", {})
    return tuple(root / p for p in table.get("python-path", []))


#: The module a command runs (``python -m pkg.mod``).
_RUN_MODULE = re.compile(r"(?<!\S)-m[ =]+([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)")


def recipe_code(
    root: Path, recipe: str, roots: tuple[Path, ...], workdir: Path | None = None
) -> list[Path]:
    """Every project file the rendered *recipe* runs, sorted.

    Args:
        root: The project root.
        recipe: The rendered command.
        roots: The import roots, from :func:`python_path`.
        workdir: The folder the command runs in; the project root by default.

    Returns:
        Project paths, normalized but not resolved, so a symlinked
        directory keeps the name the project gives it.
    """
    found: set[Path] = set()
    here = workdir or root
    named = _paths_in(root, recipe, (here, root))
    for name in _RUN_MODULE.findall(recipe):
        parts = tuple(name.split("."))
        for module in (parts, (*parts, "__main__")):
            for path in _resolve(module, (here, *roots)):
                named |= {path, *_package_data(path.parent)}
    # A word of the command naming a file beside the script it runs: a
    # dispatcher's argument (`python figures/plot.py spectra ...`, `--model
    # production` reading production.yaml).
    words = set(re.findall(r"(?<![\w./$-])[A-Za-z_]\w*(?![\w/])", recipe))
    for script in [p for p in named if p.suffix == ".py"]:
        named |= {f for f in script.parent.iterdir() if f.stem in words and f.is_file()}
    # A uv project the command runs in: its environment files. The command may
    # change to the root before it names the project.
    for token in re.findall(r'--project[= ]+"?([^\s";]+)', recipe):
        for project in (here / token, root / token):
            if (project / "pyproject.toml").is_file():
                named |= {project / f for f in ("pyproject.toml", "uv.lock", ".python-version")}
    pending = [p for p in named if p.is_file() and _is_code(root, p)]
    while pending:
        path = pending.pop()
        if path in found:
            continue
        found.add(path)
        pending.extend(_reached_from(root, path, roots))
    return sorted(found)


@cache
def _reached_from(root: Path, path: Path, roots: tuple[Path, ...]) -> frozenset[Path]:
    """The project files one code file brings in."""
    if path.suffix not in _TEXT:
        return frozenset()
    try:
        text = path.read_text()
    except (UnicodeDecodeError, OSError):
        return frozenset()
    here = path.parent
    values = _values(path, text)
    if path.name == "pyproject.toml":
        # a path dependency is another project whose definition shapes this one's environment
        values += [os.path.normpath(here / v / "pyproject.toml") for v in values
                   if (here / v / "pyproject.toml").is_file()]
    words = "\n".join(values)
    reached = _paths_in(root, words, (root, here, *roots, *(r.parent for r in roots)))
    reached |= _bare_names(root, words, (here, *roots))
    if path.suffix in {".json", ".yaml", ".yml"}:
        # a config naming a sibling config by its stem (`extends: base`)
        reached |= {f for v in values if re.fullmatch(r"[\w-]+", v)
                    for f in (here / f"{v}{path.suffix}",) if f.is_file()}
    search = (here, *roots)
    modules = {m for v in values if _DOTTED.fullmatch(v.strip())
               for m in _module_prefixes(v.strip().split("."), search)}
    if path.suffix == ".py":
        modules |= _imports(path, text, search)
    for module in modules:
        reached.add(module)
        reached |= _package_data(module.parent)
    return frozenset(p for p in reached if _is_code(root, p))


def _values(path: Path, text: str) -> list[str]:
    """What a file says, as opposed to what it remarks: never comments or docstrings.

    Python gives its string constants other than docstrings; YAML, JSON and
    TOML their string values; anything else (a shell helper) its lines with
    comments removed.
    """
    if path.suffix == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return [text]
        docs = set()
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            scoped = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            if isinstance(node, scoped) and body:
                first = body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    docs.add(id(first.value))
        return [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]
    if path.suffix in {".json", ".yaml", ".yml", ".toml"}:
        try:
            doc = tomllib.loads(text) if path.suffix == ".toml" else yaml.safe_load(text)
        except Exception:
            return [_uncommented(text)]
        out: list[str] = []
        stack = [doc]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, str):
                out.append(item)
        return out
    return [_uncommented(text)]


def _uncommented(text: str) -> str:
    return "\n".join(re.sub(r"(^|\s)#.*$", "", line) for line in text.split("\n"))


def _paths_in(root: Path, text: str, bases: tuple[Path, ...]) -> set[Path]:
    """The project files *text* names by a path, read against *bases*."""
    hits: set[Path] = set()
    for token in _PATH.findall(text):
        for base in (Path("/"),) if token.startswith("/") else bases:
            path = Path(os.path.normpath(base / token))
            if _is_code(root, path) and path.is_file():
                hits.add(path)
                break
    return hits


#: A file name behind a variable standing for its directory (``"$HERE/run.sh"``,
#: ``f"{HERE}/b.sh"``, ``str(HERE) + "/c.py"``).
_BEHIND = re.compile(
    r"(?:\$\{?\w+\}?|\{\w+\}|^|[\s\"'])/([\w-]+(?:\.[\w-]+)*\.[A-Za-z]\w*)\b", re.M
)


def _bare_names(root: Path, text: str, bases: tuple[Path, ...]) -> set[Path]:
    """The project files *text* names by a bare file name."""
    hits: set[Path] = set()
    for name in set(_BARE.findall(text)) | set(_BEHIND.findall(text)):
        for base in bases:
            if (base / name).is_file():
                hits.add(base / name)
                break
    return hits


def _imports(path: Path, text: str, search: tuple[Path, ...]) -> set[Path]:
    """The project modules *path*'s import statements reach."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    modules: set[Path] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules |= _resolve(tuple(alias.name.split(".")), search)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = path.parent
                for _ in range(node.level - 1):
                    base = base.parent
                where: tuple[Path, ...] = (base,)
            else:
                where = search
            parts = tuple(node.module.split(".")) if node.module else ()
            modules |= _resolve(parts, where)
            for alias in node.names:
                modules |= _resolve((*parts, alias.name), where)
    return modules


def _module_prefixes(parts: list[str], search: tuple[Path, ...]) -> set[Path]:
    """The longest module a dotted name (``pkg.mod.Class.attr``) starts with."""
    for n in range(len(parts), 0, -1):
        if found := _resolve(tuple(parts[:n]), search):
            return set(found)
    return set()


@cache
def _resolve(parts: tuple[str, ...], search: tuple[Path, ...]) -> frozenset[Path]:
    """Find a dotted module under the first search root that holds it.

    Returns the module file with every package ``__init__.py`` on its way,
    or nothing if no root holds it (a third-party or missing module, or a
    dotted name that is no module at all).
    """
    if not parts:
        return frozenset()
    for base in search:
        chain: set[Path] = set()
        here = base
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            if (here / part / "__init__.py").is_file():
                here = here / part
                chain.add(here / "__init__.py")
                if last:
                    return frozenset(chain)
            elif last and (here / f"{part}.py").is_file():
                chain.add(here / f"{part}.py")
                return frozenset(chain)
            elif not last and (here / part).is_dir():
                here = here / part  # a namespace package
            else:
                break
    return frozenset()


@cache
def _package_data(directory: Path) -> frozenset[Path]:
    """The non-Python files beside the modules of a package directory.

    Descends into subdirectories that are not packages themselves (a
    ``blinds/`` of JSON beside the module that reads it); a directory
    that is not a package (a folder of scripts) contributes nothing.
    """
    if not (directory / "__init__.py").exists():
        return frozenset()
    return frozenset(_data_files(directory))


def _data_files(directory: Path) -> set[Path]:
    files: set[Path] = set()
    for entry in directory.iterdir():
        if entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        if entry.is_file() and entry.suffix not in {".py", ".pyc"}:
            files.add(entry)
        elif entry.is_dir() and not (entry / "__init__.py").exists():
            files |= _data_files(entry)
    return files


def _is_code(root: Path, path: Path) -> bool:
    """Whether *path* is a project file lc treats as code.

    The ``data/`` beside an ``astra.yaml``, the project's or a sub-analysis's, holds inputs;
    a folder named ``data`` anywhere else may be a package of the project's code.
    """
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    return (
        bool(rel.parts)
        and rel.parts[0] not in _NOT_CODE
        and not _NOT_CODE_ANYWHERE.intersection(rel.parts)
        and path.suffix not in _NOT_CODE_SUFFIXES
        and not any(
            part == "data" and root.joinpath(*rel.parts[:i], "astra.yaml").is_file()
            for i, part in enumerate(rel.parts[:-1])
        )
    )


# =============================================================================
# The code ledger: what a result's recipe ran, beside its record
# =============================================================================

def ledger_path(record: str) -> str:
    """Where the code ledger of the result whose record is at *record* goes.

    ``<analysis>/.astra/records/<...>.json`` → ``<analysis>/.lightcone-code/<...>.json``:
    beside ASTRA's records, outside lc's own ``.lightcone/`` (a clone's runs, never committed).

    Args:
        record: The record's place, from the project root.

    Returns:
        The ledger's place, from the project root.
    """
    head, sep, tail = record.rpartition(".astra/records/")
    assert sep, record
    return f"{head}.lightcone-code/{tail}"


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return "sha256:" + h.hexdigest()


def write_ledger(root: Path, recipe: str, ledger: Path, workdir: Path | None = None) -> None:
    """Record the code the rendered *recipe* ran in *root*, at *ledger*.

    Args:
        root: The project root the recipe ran in.
        recipe: The rendered command.
        ledger: The ledger's file.
        workdir: The folder it ran in; the project root by default.
    """
    files = recipe_code(root, recipe, python_path(root), workdir)
    entries = {path.relative_to(root).as_posix(): _digest(path) for path in files}
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"code": entries}, indent=1, sort_keys=True) + "\n")


@cache
def _current(path: Path, stamp: tuple[int, int]) -> str:
    return _digest(path)


def changed(root: Path, ledger: Path) -> tuple[str, ...]:
    """The files of a result's code ledger that are not as it ran them: changed or gone.

    A result with no ledger has no code to compare. A file the ledger names that
    is not code, such as an input under an analysis's ``data/``, is not compared.

    Args:
        root: The project root.
        ledger: The ledger's file.

    Returns:
        Project paths, sorted.
    """
    if not ledger.is_file():
        return ()
    out = []
    for name, want in sorted(json.loads(ledger.read_text())["code"].items()):
        path = root / name
        if not _is_code(root, path):
            continue
        try:
            st = path.stat()
        except OSError:
            out.append(name)
            continue
        if _current(path, (st.st_mtime_ns, st.st_size)) != want:
            out.append(name)
    return tuple(out)
