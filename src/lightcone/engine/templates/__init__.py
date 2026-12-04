"""Default file templates for a scaffolded project.

The templates live as real files under ``templates/files/`` rather than as
string literals in the code that writes them: they *are* files, and
keeping them as files means they can be read, diffed, and highlighted as
whatever they will become. ``lc init`` is the only consumer — editing a
template here changes what new projects look like.

Placeholders use ``string.Template`` (``${name}``) rather than
``str.format``, because several templates legitimately contain braces
(TOML tables, MyST roles like ``{astra}``) that ``format`` would try to
interpret. Substitution is strict: a missing key raises rather than
silently emitting a placeholder.

A template gets a function here only when there is something to decide:
a value the caller supplies (:func:`pyproject`, :func:`datalad_config`,
:func:`index_md`) or a policy for merging into a file the user already
owns (:func:`gitignore_repair`, :func:`gitattributes_repair`). Everything
else is its own content, and callers read it by name through
:func:`read` — a wrapper that only renames the file would be a second
place for the name to be wrong.

This module knows nothing about convergence bookkeeping or the console.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from importlib import resources
from string import Template

#: Every template shipped, by file name. The loader checks membership so a
#: typo fails loudly at the call site instead of as a packaging mystery.
TEMPLATE_NAMES = frozenset(
    {
        "pyproject.toml.tmpl",
        "gitignore.tmpl",
        "gitattributes.tmpl",
        "datalad-config.tmpl",
        "data-README.md.tmpl",
        "results-README.md.tmpl",
        "myst.yml.tmpl",
        "index.md.tmpl",
    }
)


def read(name: str) -> str:
    """Read a template's raw text.

    Args:
        name: A file name from :data:`TEMPLATE_NAMES`.

    Returns:
        The template's text.

    Raises:
        KeyError: If *name* is not a shipped template.
    """
    if name not in TEMPLATE_NAMES:
        raise KeyError(f"unknown template: {name!r}")
    return (resources.files(__name__) / "files" / name).read_text(encoding="utf-8")


def _render(name: str, /, **values: str) -> str:
    return Template(read(name)).substitute(**values)


# =============================================================================
# The uv project
# =============================================================================


def pyproject(*, name: str) -> str:
    """Render the scaffolded ``pyproject.toml``.

    Args:
        name: The project name.

    Returns:
        A virtual uv project with no dependencies. The engine is not among
        them: lc runs from the host's tool install, and the project's lock
        carries only what the analysis itself imports.
    """
    return _render(
        "pyproject.toml.tmpl",
        name=name,
        requires_python=requires_python(),
    )


def python_version() -> str:
    """Render ``.python-version``.

    Deliberately not an engine constant: a new project pins the python the
    researcher actually has, rather than one lc would have to download to
    honour a number baked into a release.

    Returns:
        The exact patch of the interpreter ``lc`` is running on.
    """
    v = sys.version_info
    return f"{v.major}.{v.minor}.{v.micro}\n"


def requires_python() -> str:
    """Render the scaffolded ``requires-python``.

    The running interpreter's minor version, consistent with
    :func:`python_version`, which pins the exact patch of the same
    interpreter — the bound and the pin come from one place, so they
    cannot disagree.

    Returns:
        The specifier.
    """
    return f">={sys.version_info.major}.{sys.version_info.minor}"


# =============================================================================
# Line-managed files — converged entry-wise, not by marker
# =============================================================================
#
# ``.gitignore`` and ``.gitattributes`` are both "a list of lines the user
# owns, some of which are ours". Convergence works against *the set of
# managed lines* rather than against a marker comment, so a project ends up
# with the right entries however its file got there — and lines added in a
# later lc release reach projects that already have one, instead of being
# skipped because a marker was present.
#
# `entries`, `missing` and `header` take the template name. The two
# `*_repair` functions are the exception to reading templates by name:
# convergence hands them to `_Converger.file` as callbacks over the text
# alone, so the name has to be bound here rather than at the call site.


#: The one line-managed template whose lines have to be in a particular
#: order to mean the right thing; ``.gitignore``'s only do so among
#: themselves, which appending already preserves.
_GITATTRIBUTES = "gitattributes.tmpl"


def entries(name: str) -> tuple[str, ...]:
    """List the lines a template manages.

    Args:
        name: A line-managed template's file name.

    Returns:
        Its non-comment, non-blank lines, in template order.
    """
    return tuple(_lines(read(name)))


def _lines(text: str) -> list[str]:
    """The meaningful (non-comment, non-blank) lines of *text*."""
    return [
        stripped
        for line in text.splitlines()
        if (stripped := line.strip()) and not stripped.startswith("#")
    ]


def missing(name: str, text: str) -> list[str]:
    """Find the managed lines a file does not already carry.

    An ignore pattern is carried by the same line. An attribute line is
    carried where, for each attribute it sets, a line with its pattern
    sets that attribute too, whatever its value and whatever else that
    line sets: where a result's or an input's bytes go is the
    researcher's to decide, so a value they changed is theirs, and adding
    lightcone's line back below it would undo the change.

    Args:
        name: A line-managed template's file name.
        text: The file's current contents.

    Returns:
        The absent lines, in template order.
    """
    present = {key for line in _lines(text) for key in _keys(name, line)}
    return [e for e in entries(name) if not _keys(name, e) <= present]


def _keys(name: str, line: str) -> frozenset[tuple[str, str]]:
    """What *line* says, in template *name*: each attribute it sets, with its pattern."""
    if name != _GITATTRIBUTES:
        return frozenset({(line, "")})
    pattern = _split(line)[0]
    return frozenset((pattern, attribute) for attribute in _attributes(line))


def _repair(name: str, text: str) -> str | None:
    """*text* with every line of template *name* present, or ``None``.

    Only ever appends, and only what is missing — so idempotency is
    structural: a line already in the file is never added again, whoever
    put it there. The append preserves template order, which is what an
    ignore file's negation patterns depend on.

    Append-only also means a line a template *dropped* is never removed
    from a file an earlier lc wrote. That is the right default — the file
    is the user's — but it is why convergence checks separately that
    ``results/`` is not ignored: a ``results/*`` inherited from an older
    scaffold would make every materialized output silently uncommittable.
    """
    absent = missing(name, text)
    if not absent:
        return None

    block = "\n".join(absent) + "\n"
    # The header is cosmetic, so add it only when it isn't already there;
    # a later repair then appends bare lines under the first one.
    first = header(name)
    if first not in text:
        block = first + "\n" + block
    if not text.strip():
        return block
    return text.rstrip("\n") + "\n\n" + block


def header(name: str) -> str:
    """Read a template's own leading comment.

    Read back out of the template rather than duplicated as a constant, so
    rewording it there cannot leave a repair appending a second header.

    Args:
        name: A line-managed template's file name.

    Returns:
        Its first line.
    """
    return read(name).splitlines()[0]


def gitignore_repair(text: str) -> str | None:
    """Append the managed ignore patterns a file is missing.

    Args:
        text: The file's current contents.

    Returns:
        The repaired text, or ``None`` if nothing was missing.
    """
    return _repair("gitignore.tmpl", text)


#: The output types people read: kept in git, where anyone can see them
#: without fetching anything, up to :data:`_READ_LIMIT`. Every other
#: output is data, sent to the annex once it is worth it.
READ = frozenset({"figure", "metric", "table", "report"})
_READ_LIMIT = "2mb"
_DATA_LIMIT = "100kb"

#: The comment above the outputs' lines, appended with the first of them.
_OUTPUTS_HEADER = """\
# lightcone-cli — where each output's results go, by its type in astra.yaml.
# A figure, metric, table or report is for reading, and stays in git up to
# 2 MB; data goes to the annex over 100 KB. `lc init` adds a line for each
# new output and leaves one that is here as it is: change its limit to keep
# that output's results elsewhere."""


def results_pattern(place: str, universe: str | None) -> str:
    """The pattern for every result of an output, whatever its universe.

    An analysis's folder may hold any character. One a pattern would read
    as a wildcard, a comment or a negation is escaped; and a pattern
    holding a space or a quote is written quoted, C-style, as git reads
    it (*measured*).

    Args:
        place: Where ASTRA puts one of its results, from the project root:
            ``<analysis>/results/<universe>/<name>.<format>``, or
            ``<analysis>/results/<name>.<format>`` for an output built once.
        universe: That result's universe, or None for an output built once.

    Returns:
        ``<analysis>/results/**/<name>.<format>``, as ``.gitattributes``
        has to spell it.
    """
    folder, _, name = place.rpartition("/")
    if universe is not None:
        folder = folder.rpartition("/")[0]
    pattern = re.sub(r"([\\*?\[\]!#])", r"\\\1", folder) + f"/**/{name}"
    if not re.search(r'[\s"]', pattern):
        return pattern
    quoted = pattern.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + quoted.replace("\t", "\\t").replace("\n", "\\n") + '"'


def output_line(pattern: str, output_type: str) -> str:
    """The ``.gitattributes`` line that sends an output's results where its type says.

    Args:
        pattern: Every result of the output (:func:`results_pattern`).
        output_type: Its type in the analysis.

    Returns:
        The line.
    """
    limit = _READ_LIMIT if output_type in READ else _DATA_LIMIT
    return f"{pattern} annex.largefiles=largerthan={limit}"


def gitattributes(outputs: Sequence[str] = ()) -> str:
    """Render a new project's ``.gitattributes``.

    Args:
        outputs: A line for each output (:func:`output_line`).

    Returns:
        lightcone's lines, then the outputs'.
    """
    text = read(_GITATTRIBUTES)
    return gitattributes_repair(text, outputs) or text


def gitattributes_repair(text: str, outputs: Sequence[str] = ()) -> str | None:
    """Append the managed attribute lines a file is missing.

    More is at stake than in ``.gitignore``: a ``.gitattributes`` the user
    wrote first would leave every result's bytes routed into git, whatever
    their size. What appending cannot always achieve is the *order* they
    need to be in — see :func:`gitattributes_disorder`.

    An output's line goes after lightcone's, which it narrows, as an
    output declared later goes after those already there.

    Args:
        text: The file's current contents.
        outputs: A line for each output (:func:`output_line`), of which
            those whose pattern no line has are appended.

    Returns:
        The repaired text, or ``None`` if nothing was missing.
    """
    repaired = _repair(_GITATTRIBUTES, text)
    current = repaired if repaired is not None else text
    present = {key for line in _lines(current) for key in _keys(_GITATTRIBUTES, line)}
    absent = list(dict.fromkeys(e for e in outputs if not _keys(_GITATTRIBUTES, e) <= present))
    if not absent:
        return repaired
    block = "\n".join(absent) + "\n"
    if _OUTPUTS_HEADER.splitlines()[0] not in current:
        block = _OUTPUTS_HEADER + "\n" + block
    return current.rstrip("\n") + "\n\n" + block if current.strip() else block


def gitattributes_disorder(text: str, outputs: Sequence[str] = ()) -> str:
    """Name the managed line a repair would leave in the wrong place.

    ``.gitattributes`` is last-match-wins, so the two ``*`` defaults have
    to come *before* the lines that opt out of them. A repair only
    appends, so a file already carrying ``results/** annex.largefiles=...``
    gets ``* annex.largefiles=nothing`` added after it — and every result
    then lands in git, whatever its size, while convergence reports the
    file repaired and the project converged.

    Judged on the text a repair would produce, not the text as it stands:
    a file missing the defaults entirely is in order today and out of it
    the moment they are appended. A managed line is found by its pattern
    and attributes, as a repair finds it, whatever its values. And only
    lines setting the *same* attribute can override one another, so
    ``* filter=annex`` landing below ``results/** annex.largefiles=...``
    is not disorder — neither says anything about the other.

    An output's line narrows lightcone's ``*`` and ``**/results/**``
    lines, so it has to come after them, and only them: a line lightcone
    adds to its template later is appended below every output's, and
    narrows none of their results.

    Args:
        text: The file's current contents.
        outputs: A line for each output (:func:`output_line`).

    Returns:
        The first managed line that ends up below one it has to precede,
        as the file has it, or empty when the order is right.
    """
    template = entries(_GITATTRIBUTES)
    rank = {key: i for i, line in enumerate(template) for key in _keys(_GITATTRIBUTES, line)}
    narrowing = {key for line in outputs for key in _keys(_GITATTRIBUTES, line)}
    lowest: dict[str, int] = {}
    passed: list[tuple[str, str]] = []
    for line in _lines(gitattributes_repair(text, outputs) or text):
        for pattern, attribute in _keys(_GITATTRIBUTES, line):
            if (pattern, attribute) in narrowing:
                passed.append((pattern, attribute))
                continue
            if (place := rank.get((pattern, attribute))) is None:
                continue
            if place < lowest.get(attribute, -1) or any(
                each == attribute and _covers(pattern, narrower) for narrower, each in passed
            ):
                return line
            lowest[attribute] = place
    return ""


def _attributes(line: str) -> list[str]:
    """The attribute names one ``.gitattributes`` line sets.

    A line is a pattern followed by specs — ``attr``, ``-attr``, ``!attr``
    or ``attr=value``.
    """
    return [spec.split("=")[0].lstrip("-!") for spec in _split(line)[1]]


def _covers(pattern: str, narrower: str) -> bool:
    """Whether lightcone's *pattern* reaches every file an output's *narrower* one does.

    lightcone's own patterns are ``*``, a folder's ``<folder>/**`` and any
    such folder's ``**/<name>/**``; an output's is
    ``<analysis>/results/**/<name>.<format>``, quoted or not.
    """
    if pattern == "*":
        return True
    if not pattern.endswith("/**"):
        return False
    folder = pattern.removesuffix("/**")
    if folder.startswith("**/"):
        name = folder.removeprefix("**/")
        return narrower.lstrip('"').startswith(f"{name}/") or f"/{name}/" in narrower
    return narrower.lstrip('"').startswith(f"{folder}/")


def _split(line: str) -> tuple[str, list[str]]:
    """A ``.gitattributes`` line's pattern, as written, and its specs.

    A pattern written quoted, C-style, may hold spaces.
    """
    if quoted := re.match(r'"(?:[^"\\]|\\.)*"', line):
        return quoted[0], line[quoted.end():].split()
    pattern, *specs = line.split()
    return pattern, specs


# =============================================================================
# Files the caller supplies a value for
# =============================================================================


def datalad_config(*, dataset_id: str) -> str:
    """Render ``.datalad/config``, the file that makes a project a dataset.

    A dataset id is the one thing a git + git-annex repository lacks to
    *be* a DataLad dataset. Read back only through ``dataset.dataset_id``,
    for the run record's ``dsid``.

    Args:
        dataset_id: A UUID, generated once and never regenerated.

    Returns:
        A git-config file carrying ``datalad.dataset.id``.
    """
    return _render("datalad-config.tmpl", dataset_id=dataset_id)


def index_md(*, title: str) -> str:
    """Render ``index.md``, the template report.

    References ``astra.yaml`` elements by path, so numbers and figures
    stay single-sourced in the analysis.

    Args:
        title: The report title.

    Returns:
        A MyST document.
    """
    return _render("index.md.tmpl", title=title)
