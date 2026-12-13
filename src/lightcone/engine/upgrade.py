"""``lc upgrade``: bring a project made before ASTRA 0.1 to ASTRA 0.1, keeping its results.

This module is the one place lc reads what lc 0.5 and older wrote: an
``astra.yaml`` with ``version: "0.0.x"``, ``universes/*.yaml`` and the run
manifests ``results/<universe>/.<output>.manifest.json``. Everything else in
lc reads ASTRA 0.1 alone. Nothing outside this module depends on it beyond
:func:`refusal`, asked by convergence, and the ``lc upgrade`` commands, so it
goes away whole once no such project is left.

An upgrade is two calls with an agent between them:

- :func:`begin` converts what converts mechanically (field renames, lists to
  maps, ``universes/`` into the spec, evidence locations, the report's pins),
  leaves everything else exactly as written, lists it, and writes a marker,
  ``.lightcone/upgrade.json``, naming the commit it started from. It commits
  nothing.
- The agent works through the list, validates, and commits the analysis.
- :func:`finalize` adopts each result the old engine made, by writing
  ASTRA's record of it at the commit the agent made, and commits those
  records. A record names the commit a run started from; an adopted result's
  names the upgrade's commit, which is true of it only where running its
  recipe there is the run that made it. So a result is adopted only where its
  manifest shows exactly that: the same command, the same options, the same
  bytes read, the same bytes made, and no code changed since. Where one of
  those fails, the result is not adopted: it gets no record, its file is
  removed, and the next ``lc materialize`` makes it. That is never done
  silently: ``finalize`` refuses, naming each and why, until the agent fixes
  the cause or names the results it accepts to rebuild.

The original run of each adopted result stays in history: the manifest in
the commit the upgrade started from, and a trailer per result in the
adoption commit.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from lightcone.engine import content, project, templates
from lightcone.engine.project import ProjectError

#: Where an upgrade in progress is noted, in a folder git ignores: an upgrade
#: is one clone's work, between two calls.
MARKER = ".lightcone/upgrade.json"

_SPEC = "astra.yaml"
_MANIFEST = re.compile(r"^results/(?P<universe>[^/]+)/\.(?P<output>[^/]+)\.manifest\.json$")

#: Files whose change since a result was made leaves it adoptable: the spec
#: and what the old engine wrote, which the upgrade itself rewrites; prose and
#: the report; and the environment, which a record names and lc compares on
#: its own, as `behind`. Every other file of the tree may be code a recipe
#: runs.
_NOT_CODE = re.compile(
    r"^(astra\.yaml|universes/.*|results/.*|\.astra/.*|\.datalad/.*|\.gitattributes|"
    r"\.gitignore|ro-crate-metadata\.json|myst\.yml|uv\.lock|pyproject\.toml|"
    r"\.python-version|.*\.md)$"
)


# =============================================================================
# Which version a spec is written for
# =============================================================================


def _old_version(root: Path) -> str | None:
    """The ``version`` of an ``astra.yaml`` written before ASTRA 0.1, else None."""
    path = root / _SPEC
    if not path.is_file():
        return None
    try:
        spec = yaml.safe_load(path.read_text())
    except (OSError, UnicodeError, yaml.YAMLError):
        # Best effort: this also only adds a hint to another error.
        return None
    if isinstance(spec, dict) and "version" in spec and "spec_version" not in spec:
        return str(spec["version"])
    return None


def refusal(root: Path) -> str | None:
    """Why lc can do nothing with this project but upgrade it, or None.

    Args:
        root: The project root.

    Returns:
        A message naming `lc upgrade begin`, where ``astra.yaml`` predates
        ASTRA 0.1; None otherwise.
    """
    version = _old_version(root)
    if version is None:
        return None
    if (root / MARKER).exists():
        return (
            f"astra.yaml is still written for ASTRA {version}: an upgrade is in progress. "
            "Finish converting it, commit, then run `lc upgrade finalize`"
        )
    return (
        f"astra.yaml is written for ASTRA {version}, and lc reads ASTRA 0.1: "
        "run `lc upgrade begin` to convert the project and keep its results"
    )


# =============================================================================
# Reports
# =============================================================================


@dataclass
class Remaining:
    """One thing ``begin`` left for the agent: where, and what to do."""

    where: str
    what: str


@dataclass
class BeginReport:
    """What ``lc upgrade begin`` did, and what it left."""

    current: bool = False  # the spec was already ASTRA 0.1: nothing was done
    base: str = ""
    done: list[str] = field(default_factory=list)
    remaining: list[Remaining] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        """The report as JSON."""
        return {
            "current": self.current,
            "base": self.base,
            "done": self.done,
            "remaining": [{"where": r.where, "what": r.what} for r in self.remaining],
            "diagnostics": self.diagnostics,
        }


@dataclass
class FinalizeReport:
    """What ``lc upgrade finalize`` found, and did."""

    current: bool = False  # no upgrade was in progress, and the spec is ASTRA 0.1
    adopted: dict[str, str] = field(default_factory=dict)  # result id -> manifest
    rebuild: dict[str, list[str]] = field(default_factory=dict)  # accepted, with why
    refused: dict[str, list[str]] = field(default_factory=dict)  # not accepted, with why
    unmade: list[str] = field(default_factory=list)  # no result was made before
    commit: str | None = None

    @property
    def ok(self) -> bool:
        """Whether the upgrade is done."""
        return self.current or self.commit is not None

    def to_json(self) -> dict[str, Any]:
        """The report as JSON."""
        return {
            "ok": self.ok,
            "current": self.current,
            "adopted": self.adopted,
            "rebuild": self.rebuild,
            "refused": self.refused,
            "unmade": self.unmade,
            "commit": self.commit,
        }


# =============================================================================
# git
# =============================================================================


def _git(root: Path, *argv: str) -> str:
    # Literal pathspecs: a tracked name with `*` or `?` in it must never match
    # another file, least of all one a removal would then take with it.
    proc = project._run(["git", "--literal-pathspecs", *argv], cwd=root)
    if proc.returncode != 0:
        raise ProjectError(f"`git {' '.join(argv)}` failed:\n{proc.stderr.strip()}")
    return str(proc.stdout or "")


def _require_clean(root: Path, then: str) -> None:
    changed = [
        line for line in _git(root, "status", "--porcelain").splitlines()
        if not line.startswith("??")
    ]
    if changed:
        listed = "\n".join(f"  {line}" for line in changed[:20])
        raise ProjectError(f"the working tree has uncommitted changes; {then}:\n{listed}")


# =============================================================================
# lc upgrade begin
# =============================================================================


def begin(root: Path) -> BeginReport:
    """Convert a pre-0.1 project's mechanical part, and list the rest.

    Does nothing where ``astra.yaml`` is already ASTRA 0.1. Commits nothing.

    Args:
        root: The project root.

    Returns:
        What was converted, what remains for the agent, and what ASTRA's
        validator says of the converted analysis.

    Raises:
        ProjectError: If an upgrade is already in progress, the tree has
            uncommitted changes, or git fails.
    """
    root = root.resolve()
    marker = root / MARKER
    version = _old_version(root)
    if marker.exists():
        raise ProjectError(
            "an upgrade is already in progress: commit the converted analysis and run "
            "`lc upgrade finalize`, or `lc upgrade abort`"
        )
    if version is None:
        return BeginReport(current=True)
    _require_clean(root, "commit or stash them before upgrading")
    # Every file begin rewrites is the project's own: one that is a link may
    # point outside it, where git could not undo the write.
    tracked = filter(None, _git(root, "ls-files", "-z").split("\0"))
    written = [_SPEC, ".gitattributes", "myst.yml", *(n for n in tracked if n.endswith(".md"))]
    links = [name for name in written if (root / name).is_symlink()]
    if links:
        raise ProjectError(
            "these files are symbolic links, which `lc upgrade begin` will not write "
            "through: " + ", ".join(links) + ". Replace each with the file it points to, "
            "commit, and run it again"
        )
    base = _git(root, "rev-parse", "HEAD").strip()
    report = BeginReport(base=base)
    # Before the first change: a begin that fails part-way (uv, git) still
    # leaves the upgrade marked, to be finished or aborted, never a converted
    # spec with nothing saying which commit holds the results' manifests.
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {"base": base, "from": version, "started": datetime.now(UTC).isoformat()}, indent=2
        )
        + "\n"
    )

    text = (root / _SPEC).read_text()
    old = yaml.safe_load(text)
    universes = _old_universes(root)
    converter = _Converter(report.remaining)
    new = converter.spec(old, universes)
    # The comments that open the file, its one part YAML would not carry over.
    lines = text.splitlines()
    leading = next(
        (i for i, line in enumerate(lines) if line.strip() and not line.startswith("#")),
        len(lines),
    )
    header = "".join(line + "\n" for line in lines[:leading] if line.startswith("#"))
    (root / _SPEC).write_text(header + ("\n" if header else "") + _dump(new))
    report.done.append(f"converted astra.yaml from ASTRA {version} to {_SPEC_VERSION}")
    if universes:
        _git(root, "rm", "-r", "-q", "--", "universes")
        report.done.append(
            f"moved {len(universes)} universe(s) from universes/ into astra.yaml "
            f"({', '.join(universes)}), the first written being the report's"
        )
    if (root / "ro-crate-metadata.json").exists():
        _git(root, "rm", "-q", "--", "ro-crate-metadata.json")
        report.done.append("removed ro-crate-metadata.json: the RO-Crate view is gone")

    report.done.extend(_gitattributes(root))
    report.done.extend(_myst(root))
    report.done.extend(_reports(root, converter.evidence, converter.output_types, report.remaining))
    if old.get("authors"):
        report.remaining.append(
            Remaining(
                "myst.yml",
                "add the authors the old spec listed under `project.authors`: "
                + json.dumps(old["authors"], ensure_ascii=False),
            )
        )

    converged = project.converge(root)
    report.done.extend(f"lc init: {item}" for item in (*converged.created, *converged.repaired))
    if converged.blocked:
        report.remaining.extend(Remaining("lc init", why) for why in converged.warnings)

    from astra import api

    validation = api.validate(root)
    report.diagnostics = [
        f"{d.location.file}:{d.location.line or ''} {d.level} {d.code} {d.message}"
        for d in validation.diagnostics
    ]
    report.remaining.append(
        Remaining(
            "papers",
            "verify the evidence: `uvx astra-tools validate --verify-evidence`. ASTRA 0.1 "
            "checks each quote on the page its location gives; cache the edition the pages "
            "were taken from",
        )
    )
    return report


def abort(root: Path) -> str:
    """Forget an upgrade in progress. Files are left as they are: git restores them.

    Args:
        root: The project root.

    Returns:
        The commit the upgrade began from.

    Raises:
        ProjectError: If no upgrade is in progress.
    """
    marker = root / MARKER
    if not marker.exists():
        raise ProjectError("no upgrade is in progress")
    base = str(json.loads(marker.read_text())["base"])
    marker.unlink()
    return base


_SPEC_VERSION = "0.1.0"


def _old_universes(root: Path) -> dict[str, dict[str, Any]]:
    """Each ``universes/<id>.yaml``, by id, in the order of their file names."""
    folder = root / "universes"
    if not folder.is_dir():
        return {}
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(folder.glob("*.yaml")):
        data = yaml.safe_load(path.read_text()) or {}
        id_ = str(data.pop("id", path.stem))
        if id_ in found:
            raise ProjectError(f"two files in universes/ declare the universe `{id_}`")
        found[id_] = data
    return found


class _Converter:
    """The mechanical part of converting a spec. What it cannot convert, it
    leaves as written and lists, so the validator points at it too."""

    def __init__(self, remaining: list[Remaining]) -> None:
        self.remaining = remaining
        self.evidence: dict[str, dict[str, int]] = {}  # insight ref -> evidence id -> index
        self.output_types: dict[str, str] = {}

    def leave(self, where: str, what: str) -> None:
        self.remaining.append(Remaining(where, what))

    def spec(self, old: dict[str, Any], universes: dict[str, dict[str, Any]]) -> dict[str, Any]:
        new: dict[str, Any] = {"spec_version": _SPEC_VERSION}
        for key, value in old.items():
            if key == "version":
                continue
            if key == "name":
                new["label"] = value
            elif key in ("id", "container", "path", "authors"):
                continue
            elif key == "narrative":
                new[key] = value
                self.leave(
                    "narrative",
                    "move this prose into the report (index.md) and delete the field",
                )
            elif key == "inputs":
                new[key] = {k: self.input(k, v) for k, v in _keyed(value, key).items()}
            elif key == "outputs":
                new[key] = {k: self.output(k, v) for k, v in _keyed(value, key).items()}
            elif key == "decisions":
                new[key] = {k: self.decision(k, v) for k, v in value.items()}
            elif key in ("prior_insights", "findings"):
                new[key] = {k: self.insight(f"{key}.{k}", v) for k, v in value.items()}
            elif key == "universes":
                universes = {**_keyed(value, key), **universes}
            elif key == "analyses":
                new[key] = value
                self.leave(
                    "analyses",
                    "declare each sub-analysis as a folder with its own astra.yaml "
                    "(`analyses: {<id>: {path: <folder>}}`) and read it by address",
                )
            else:
                new[key] = value
        if not universes:
            universes = self.baseline(old.get("decisions") or {})
        if universes:
            new["universes"] = {k: self.universe(k, v) for k, v in universes.items()}
        return new

    def input(self, id_: str, old: dict[str, Any]) -> dict[str, Any]:
        new: dict[str, Any] = {}
        for key, value in old.items():
            if key == "id" or (key == "type" and value == "data"):
                continue
            if key == "source" and _inside(value):
                new["path"] = value
            elif key in ("source", "type", "from", "ref", "ref_version", "use_outputs"):
                new[key] = value
                self.leave(
                    f"inputs.{id_}.{key}",
                    "an input is now a file in the project: `lc register <url-or-path> "
                    "data/<name>` and `path: data/<name>`, or an output built once whose "
                    "recipe gets it, under the same id",
                )
            else:
                new[key] = value
        return new

    def output(self, id_: str, old: dict[str, Any]) -> dict[str, Any]:
        new: dict[str, Any] = {}
        for key, value in old.items():
            if key == "id":
                continue
            if key == "recipe" and isinstance(value, dict):
                new[key] = {k: v for k, v in value.items() if k != "container"}
            elif key in ("from", "when"):
                new[key] = value
                self.leave(
                    f"outputs.{id_}.{key}",
                    "removed in ASTRA 0.1: read another analysis's output by address, and "
                    "model what exists only for some options with a switch",
                )
            else:
                new[key] = value
        for required in ("type", "format"):
            if required not in new:
                self.leave(f"outputs.{id_}", f"give it a `{required}`")
        if not (isinstance(new.get("recipe"), dict) and new["recipe"].get("command")):
            self.leave(f"outputs.{id_}", "give it a `recipe.command`, or remove the output")
        self.output_types[id_] = str(new.get("type", ""))
        return new

    def decision(self, id_: str, old: dict[str, Any]) -> dict[str, Any]:
        new: dict[str, Any] = {}
        for key, value in old.items():
            if key == "default":
                continue
            if key == "options":
                new[key] = {k: self.option(f"{id_}.{k}", v) for k, v in value.items()}
            elif key in ("from", "when"):
                new[key] = value
                self.leave(
                    f"decisions.{id_}.{key}",
                    "removed in ASTRA 0.1: name a parent's decision by address, and model "
                    "what depends on an option with a switch",
                )
            else:
                new[key] = value
        return new

    def option(self, where: str, old: dict[str, Any]) -> dict[str, Any]:
        new: dict[str, Any] = {}
        excluded, reason = old.get("excluded"), old.get("excluded_reason")
        for key, value in old.items():
            if key in ("excluded", "excluded_reason", "requires", "incompatible_with"):
                continue
            new[key] = value
        if excluded is True and reason:
            new["excluded"] = reason
        elif excluded is True:
            new["excluded"] = True
            self.leave(f"decisions.{where}.excluded", "give the reason it is excluded instead")
        if "requires" in old or "incompatible_with" in old:
            self.leave(
                f"decisions.{where}",
                "dropped `requires`/`incompatible_with`: ASTRA 0.1 has only the universes "
                "written, so check that none combines options these ruled out",
            )
        return new

    def insight(self, ref: str, old: dict[str, Any]) -> dict[str, Any]:
        new: dict[str, Any] = {}
        for key, value in old.items():
            if key in ("id", "created_at", "derived"):
                continue
            if key == "notes":
                if "description" in old:
                    new[key] = value
                    self.leave(f"{ref}.notes", "merge it into `description`")
                else:
                    new["description"] = value
            elif key == "evidence":
                ids = {}
                items = []
                for index, item in enumerate(value or []):
                    if isinstance(item, dict) and "id" in item:
                        ids[str(item["id"])] = index
                    items.append(self.evidence_item(item))
                self.evidence[ref] = ids
                new[key] = items
            else:
                new[key] = value
        return new

    def evidence_item(self, old: Any) -> Any:
        if not isinstance(old, dict):
            return old
        new: dict[str, Any] = {}
        for key, value in old.items():
            if key in ("id", "snapshot", "source_commit"):
                continue
            if key == "location" and isinstance(value, dict) and set(value) == {"page"}:
                new[key] = {"value": f"page={value['page']}"}
            else:
                new[key] = value
        return new

    def baseline(self, decisions: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        if not decisions:
            return {}
        defaults = {k: v.get("default") for k, v in decisions.items()}
        if None in defaults.values():
            self.leave(
                "universes",
                "write the universes: there was no universes/ folder, and not every "
                "decision had a default to make a baseline of",
            )
            return {}
        return {
            "baseline": {
                "description": "Each decision's default, as the spec before ASTRA 0.1 gave it.",
                "decisions": defaults,
            }
        }

    def universe(self, id_: str, old: dict[str, Any]) -> dict[str, Any]:
        new = {k: v for k, v in old.items() if k != "id"}
        if "analyses" in new:
            self.leave(
                f"universes.{id_}.analyses",
                "set a sub-analysis's decisions as flat keys by address: `stage.method: x`",
            )
        return new


def _keyed(value: Any, where: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    keyed: dict[str, Any] = {}
    for item in value or []:
        if not isinstance(item, dict) or "id" not in item:
            raise ProjectError(f"`{where}` lists an element with no `id`: {item!r}")
        if str(item["id"]) in keyed:
            raise ProjectError(f"`{where}` lists `{item['id']}` twice")
        keyed[str(item["id"])] = {k: v for k, v in item.items() if k != "id"}
    return keyed


def _inside(source: Any) -> bool:
    """Whether an old input's ``source`` is a relative path that stays in the project."""
    if not isinstance(source, str) or "://" in source or source.startswith(("/", "~")):
        return False
    return ".." not in PurePosixPath(source).parts


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    if "\n" in value.rstrip("\n"):
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")
    if len(value) > 72:
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=">")
    return dumper.represent_scalar("tag:yaml.org,2002:str", value)


_Dumper.add_representer(str, _str)


def _dump(spec: dict[str, Any]) -> str:
    """The spec as YAML: keys in the order written, a blank line between sections."""
    parts = []
    for key, value in spec.items():
        text = yaml.dump(
            {key: value}, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=78
        )
        parts.append(text.replace('spec_version: 0.1.0', f'spec_version: "{_SPEC_VERSION}"'))
    return "\n".join(parts)


def _gitattributes(root: Path) -> list[str]:
    path = root / ".gitattributes"
    if not path.exists():
        return []
    lines = path.read_text().splitlines(keepends=True)
    kept = [line for line in lines if ".manifest.json" not in line]
    if kept == lines:
        return []
    path.write_text("".join(kept))
    return ["dropped the run-manifest line from .gitattributes"]


def _myst(root: Path) -> list[str]:
    """Pin MySTRA and the ASTRA theme to the releases `lc init` scaffolds."""
    path = root / "myst.yml"
    if not path.exists():
        return []
    pins = templates.read("myst.yml.tmpl")
    plugin = re.search(r"https://\S+/mystra\.mjs", pins)
    theme = re.search(r"template: (\S+)", pins)
    text = path.read_text()
    new = text
    if plugin:
        new = re.sub(r"https://\S+/mystra\.mjs", plugin.group(0), new)
    if theme:
        new = re.sub(r"(?m)^(\s*template:\s*)\S*astra\S*$", r"\g<1>" + theme.group(1), new)
    if new == text:
        return []
    path.write_text(new)
    return ["pinned MySTRA and the ASTRA theme in myst.yml to the releases that read ASTRA 0.1"]


_ROLE = re.compile(r"\{astra(?P<role>:[a-z:]+)?(?P<options>[^}]*)\}`(?P<target>[^`]*)`")


def _reports(
    root: Path,
    evidence: Mapping[str, Mapping[str, int]],
    output_types: Mapping[str, str],
    remaining: list[Remaining],
) -> list[str]:
    """Rewrite MySTRA references that changed meaning: evidence by index, no ``pm=``."""
    done = []
    tracked = _git(root, "ls-files", "-z").split("\0")
    for name in (n for n in tracked if n.endswith(".md")):
        path = root / name
        if not path.is_file():
            continue
        text = path.read_text()

        def fix(match: re.Match[str], name: str = name) -> str:
            role, options, target = match["role"] or "", match["options"], match["target"]
            parts = target.split(".")
            if len(parts) == 3 and ".".join(parts[:2]) in evidence:
                index = evidence[".".join(parts[:2])].get(parts[2])
                if index is not None:
                    target = f"{parts[0]}.{parts[1]}.{index}"
            if "pm=true" in options:
                if parts[0] == "outputs" and output_types.get(parts[-1]) == "metric":
                    options = re.sub(r"\s*pm=true", "", options)
                else:
                    remaining.append(
                        Remaining(name, f"`{match[0]}`: name the uncertainty column with err=")
                    )
            if role == ":ref":
                remaining.append(
                    Remaining(name, f"`{match[0]}`: give the block a :label:, use MyST's {{ref}}")
                )
            return f"{{astra{role}{options}}}`{target}`"

        new = _ROLE.sub(fix, text)
        if new != text:
            path.write_text(new)
            done.append(f"rewrote MySTRA references in {name} for ASTRA 0.1")
    return done


# =============================================================================
# lc upgrade finalize
# =============================================================================


@dataclass
class _Adoption:
    result: Any  # astra.api.Result
    manifest: str
    old_path: str
    digest: content.Digest
    inputs: list[tuple[str, content.Digest]]
    environment: str
    runner_version: str
    started: str | None
    finished: str | None
    original: str


def finalize(
    root: Path, *, rebuild: Iterable[str] = (), rebuild_all: bool = False
) -> FinalizeReport:
    """Adopt the results the old engine made, at the commit the agent made.

    Does nothing where no upgrade is in progress and ``astra.yaml`` is ASTRA
    0.1. Writes and commits nothing unless every result made before the
    upgrade can be adopted or is named to be rebuilt.

    Args:
        root: The project root.
        rebuild: Results, by id, to leave unadopted where they cannot be adopted.
        rebuild_all: Leave every result that cannot be adopted unadopted.

    Returns:
        What was adopted, what will be rebuilt and what was refused, with the
        adoption commit where one was made.

    Raises:
        ProjectError: If no upgrade is in progress on a pre-0.1 spec, the tree
            has uncommitted changes, nothing was committed since ``begin``, the
            analysis does not validate, or git fails.
    """
    root = root.resolve()
    marker = root / MARKER
    if not marker.exists():
        if (why := refusal(root)) is not None:
            raise ProjectError(why)
        return FinalizeReport(current=True)
    if (version := _old_version(root)) is not None:
        raise ProjectError(
            f"astra.yaml is still written for ASTRA {version}: convert it, commit, and run "
            "`lc upgrade finalize` again"
        )
    _require_clean(
        root,
        "commit the converted analysis first. If `lc upgrade finalize` was interrupted, "
        "`git restore --source=HEAD --staged --worktree -- results`, `git rm -rq --cached "
        ".astra/records` and deleting .astra/records undo what it had done",
    )
    recorded = sorted(
        str(p.relative_to(root)) for p in (root / ".astra" / "records").rglob("*.json")
    )
    if recorded:
        raise ProjectError(
            "records already exist, so results were recorded since the upgrade began: "
            + ", ".join(recorded[:5])
            + (" …" if len(recorded) > 5 else "")
            + ". If the last commit is `Adopt the results made before ASTRA 0.1`, finalize "
            "already finished: run `lc upgrade abort` to forget the upgrade. Otherwise "
            "something was materialized before finalizing; finalize adopts nothing over "
            "it. Stop and ask the user"
        )
    base = str(json.loads(marker.read_text())["base"])
    head = _git(root, "rev-parse", "HEAD").strip()
    if head == base:
        raise ProjectError(
            "nothing was committed since `lc upgrade begin`: commit the converted analysis "
            "first, since each record names the commit it holds"
        )

    from astra import api

    validation = api.validate(root)
    if not validation.valid:
        errors = [
            f"  {d.location.file}:{d.location.line or ''} {d.code} {d.message}"
            for d in validation.diagnostics
            if d.level == "error"
        ]
        raise ProjectError("the analysis does not validate:\n" + "\n".join(errors))
    resolved = api.resolve(root)
    if resolved.head != head:
        raise ProjectError("HEAD moved while the analysis was read: run it again")

    manifests, legacy = _manifests(root, base)
    report = FinalizeReport()
    adopted: dict[str, _Adoption] = {}
    wanted = set(rebuild)
    analysis = resolved.analyses[0]
    outputs = {output.ref: output for output in analysis.outputs}
    paths = {item.ref: item.path for item in analysis.inputs}
    selections = {universe.ref: universe.selection for universe in analysis.universes}
    changed: dict[str, list[str] | None] = {}  # code changed since each commit

    for result in resolved.results:
        if result.commit is not None:
            continue
        found = _adopt(
            root, head, result, outputs, paths, selections, manifests, adopted, changed
        )
        if found is None:
            report.unmade.append(result.id)
        elif isinstance(found, list):
            if rebuild_all or result.id in wanted:
                report.rebuild[result.id] = found
            else:
                report.refused[result.id] = found
        else:
            adopted[result.id] = found
            report.adopted[result.id] = found.manifest
    unknown = wanted - set(report.rebuild) - set(report.refused)
    if unknown:
        raise ProjectError(
            "--rebuild names no result that could not be adopted: " + ", ".join(sorted(unknown))
        )
    if report.refused:
        report.adopted = {}
        return report

    # Checked again where it changes things: nothing may have moved since the
    # decision was made, or the decision is not about these files.
    _require_clean(root, "something changed the tree while finalize ran: run it again")
    if _git(root, "rev-parse", "HEAD").strip() != head:
        raise ProjectError("HEAD moved while finalize ran: run it again")
    report.commit = _commit(root, head, adopted, legacy)
    marker.unlink()
    return report


def _manifests(root: Path, base: str) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Every run manifest at the commit the upgrade began from, by its path; and
    every file the old engine left there: the manifests and the results they
    name, which are all that finalize may remove."""
    listed = list(
        filter(None, _git(root, "ls-tree", "-r", "-z", "--name-only", base, "--", "results")
               .split("\0"))
    )
    found = {}
    for path in listed:
        if _MANIFEST.match(path):
            found[path] = json.loads(_git(root, "show", f"{base}:{path}"))
    legacy = set(found)
    for path in found:
        folder, output = str(PurePosixPath(path).parent), found[path].get("output_id")
        legacy.update(
            name for name in listed
            if str(PurePosixPath(name).parent) == folder
            and PurePosixPath(name).name.startswith(f"{output}.")
        )
    return found, legacy


def _adopt(
    root: Path,
    head: str,
    result: Any,
    outputs: Mapping[str, Any],
    paths: Mapping[str, str],
    selections: Mapping[str, Mapping[str, str]],
    manifests: Mapping[str, dict[str, Any]],
    adopted: Mapping[str, _Adoption],
    changed: dict[str, list[str] | None],
) -> _Adoption | list[str] | None:
    """`result` adopted from its manifest; why it cannot be, as a list; None
    where the old engine never made it."""
    output = outputs.get(result.output)
    if output is None or not result.output.startswith("outputs."):
        return ["it belongs to a declared analysis: only the top analysis's are adopted"]
    output_id = result.output.removeprefix("outputs.")
    universe = None if result.universe is None else result.universe.removeprefix("universes.")
    candidates = {
        path: manifest
        for path, manifest in manifests.items()
        if manifest.get("output_id") == output_id
        and (universe is None or manifest.get("universe_id") == universe)
    }
    if not candidates:
        return None
    if len({m.get("data_version") for m in candidates.values()}) > 1:
        return ["it is built once now, and the universes made it with different bytes"]
    manifest_path, manifest = sorted(candidates.items())[0]
    place = result.places[0]
    old_path = str(PurePosixPath(manifest_path).parent / f"{output_id}.{output.format}")
    why: list[str] = []

    command = (result.command or "").replace(place.file_path, old_path)
    if manifest.get("recipe") != command:
        why.append(
            f"its command is now `{result.command}`, "
            f"where it was made by `{manifest.get('recipe')}`"
        )
    selection = selections.get(result.universe or "", {})
    options = {d.removeprefix("decisions."): selection.get(d) for d in output.decisions}
    if (manifest.get("decisions") or {}) != options:
        why.append(f"it selects {options}, where it was made with {manifest.get('decisions')}")

    recorded = dict(manifest.get("input_versions") or {})
    inputs: list[tuple[str, content.Digest]] = []
    verified: set[str] = set()  # this result's input files whose bytes are the manifest's
    for source in result.inputs:
        was = recorded.pop(source.entry, None)
        digest: content.Digest | None = None
        if source.input is not None:
            path = root / paths[source.input]
            if not path.is_file() or content.standin(path) is not None:
                why.append(f"`{source.entry}`, {paths[source.input]}, is not in this clone")
                continue
            digest = content.digest_file(path)
        elif source.result in adopted:
            digest = adopted[source.result].digest
        else:
            why.append(f"`{source.entry}` reads {source.result}, which is not adopted")
            continue
        inputs.append((source.entry, digest))
        if was != digest[0]:
            why.append(f"`{source.entry}` is not what it read when it was made")
        elif source.input is not None:
            verified.add(paths[source.input])
    if recorded:
        why.append(f"it read {sorted(recorded)} when it was made, which it reads no more")

    file = root / old_path
    if file.is_symlink() and place.file_path != old_path:
        why.append(
            f"{old_path} is a locked git-annex file, and moving it to {place.file_path} "
            "would break its link"
        )
    if not file.is_file() or content.standin(file) is not None:
        why.append(f"its bytes, {old_path}, are not in this clone")
        digest_made: content.Digest = ("", 0)
    else:
        digest_made = content.digest_file(file)
        if digest_made[0] != manifest.get("data_version"):
            why.append(f"{old_path} is not the file its run made")

    made_at = str(manifest.get("git_sha") or "")
    if made_at not in changed:
        if not made_at or project._run(
            ["git", "cat-file", "-e", f"{made_at}^{{commit}}"], cwd=root
        ).returncode:
            changed[made_at] = None
        else:
            # No rename detection: a script renamed to a README is a script
            # deleted, which the recipe may still run.
            names = _git(
                root, "diff", "--name-only", "--no-renames", "-z", made_at, head
            ).split("\0")
            changed[made_at] = [n for n in names if n and not _NOT_CODE.match(n)]
    since = changed[made_at]
    # A declared input is exempt only where this result read it and its bytes
    # are the manifest's: another output's input may be code this one runs.
    code = [] if since is None else [name for name in since if name not in verified]
    if since is None:
        why.append(f"the commit it was made at, `{made_at}`, is not in this clone")
    if code:
        why.append(
            f"code changed since it was made at {made_at[:12]}: {', '.join(code[:10])}"
            + (" …" if len(code) > 10 else "")
        )
    if why:
        return why
    return _Adoption(
        result=result,
        manifest=manifest_path,
        old_path=old_path,
        digest=digest_made,
        inputs=inputs,
        environment=f"urn:lightcone:env:{manifest['env_version']}",
        runner_version=str(manifest.get("lc_version") or ""),
        started=_instant(manifest.get("started_at")),
        finished=_instant(manifest.get("finished_at")),
        original=made_at,
    )


def _instant(value: Any) -> str | None:
    """A manifest's time as a record writes one: UTC, to the millisecond."""
    if not value:
        return None
    moment = datetime.fromisoformat(str(value)).astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _commit(
    root: Path, head: str, adopted: Mapping[str, _Adoption], legacy: set[str]
) -> str:
    """Put each adopted result at its place with its record, clear what the old
    engine left, and commit it all as one commit; or, where any of it fails,
    put the tree back as it was (it was clean) and say why."""
    written: list[Path] = []
    try:
        return _publish(root, head, adopted, legacy, written)
    except (ProjectError, OSError, ValueError) as e:
        _git(root, "restore", "--source=HEAD", "--staged", "--worktree", "--", "results")
        _git(root, "reset", "-q", "HEAD", "--", ".astra")
        for path in written:
            path.unlink(missing_ok=True)
        raise ProjectError(f"finalize failed, and changed nothing: {e}") from e


def _publish(
    root: Path,
    head: str,
    adopted: Mapping[str, _Adoption],
    legacy: set[str],
    written: list[Path],
) -> str:
    from astra import api

    places = {a.result.places[0].file_path for a in adopted.values()}
    for adoption in adopted.values():
        new = adoption.result.places[0].file_path
        if new != adoption.old_path:  # an output built once, made per universe before
            (root / new).parent.mkdir(parents=True, exist_ok=True)
            _git(root, "mv", "--", adoption.old_path, new)
    # Only what the old engine left: anything else under results/ is not
    # finalize's to remove.
    tracked = filter(None, _git(root, "ls-files", "-z", "--", "results").split("\0"))
    stale = [path for path in tracked if path in legacy and path not in places]
    if stale:
        _git(root, "rm", "-q", "--", *stale)
    records = []
    for adoption in adopted.values():
        written.append(root / adoption.result.places[0].record_path)
        api.write_records(
            root,
            adoption.result,
            adoption.digest[0],
            adoption.digest[1],
            api.Generation(
                commit=head,
                environment=api.Environment(adoption.environment),
                runner=api.Runner("lightcone-cli", adoption.runner_version),
                inputs=tuple(
                    api.RecordedInput(entry, digest[0], digest[1])
                    for entry, digest in adoption.inputs
                ),
                started=adoption.started,
                finished=adoption.finished,
            ),
            at_top=True,
        )
        records.append(adoption.result.places[0].record_path)
    if records:
        _git(root, "add", "--", *records)
    trailers = "\n".join(
        f"Adopted: {a.result.id} from {a.original[:12]} "
        f"(lc {a.runner_version or 'unknown'}, {a.manifest})"
        for a in adopted.values()
    )
    message = (
        "Adopt the results made before ASTRA 0.1\n\n"
        f"Each record names {head[:12]}, the upgraded analysis. Its result was adopted "
        "because its run manifest gives the same command and options, the same bytes "
        "read and made, and no code changed since; no recipe was run again.\n"
        + (f"\n{trailers}\n" if trailers else "")
    )
    _git(root, "commit", "-q", "--allow-empty", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()
