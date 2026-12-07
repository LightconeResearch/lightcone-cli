"""Putting a project online: its commits on GitHub, its bytes in a store.

``lc publish`` converges one statement: the repository on GitHub holds the
current branch, the output store holds its annexed results, and git-annex reports
a read remote for each required external input. Readers verify the content on use.

GitHub holds git, not the bytes git-annex keeps, so those have a home of
their own, the *store*: the repository's own Git LFS storage, or a
git-annex repository in a directory on the group's cluster. It is declared
once, at the first publication, in git-annex's branch, as a special remote
git-annex enables by itself, so every clone learns it with nothing to
configure, and DataLad reads it as it reads any dataset's. That
declaration is what makes it the project's store, under whatever name: one
declared by hand, or by another tool, is published to like one lc declared.
Nothing about a publication is kept in a file or a setting of lc's own.

Two things are never decided here. Who may read the project: a repository
is created private or public as asked, with no default, and made public
only when asked to. And whether a store someone else declared is where
this clone's bytes should go: git-annex sends nothing to a store a clone
has not confirmed, and lc confirms one only where the user names it
(``--confirm-data``).

One publication sends, in this order, the bytes, git-annex's log of where
they are, then the commits, so a commit never reaches a clone before the
bytes it names can be fetched: where some bytes could not be sent,
neither the log nor the commits go, and publishing again picks up from
what the store already took. It sends what the commit names, the current
versions, with the results the analysis reads at commits it declares in
this repository. It sends no tag and no other branch, deletes nothing
anywhere, and merges nothing: where GitHub's branch has commits this
clone lacks, it refuses. GitHub shows that branch first, never
git-annex's log, in a repository lc creates.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from lightcone.engine import (
    container,
    content,
    dataset,
    github,
    plan,
    project,
    sources,
    staging,
)
from lightcone.engine.project import ProjectError

if TYPE_CHECKING:
    from astra import api

#: The first git-annex that sends nothing to a store a clone has not
#: confirmed. With an older one, a clone would publish to wherever the
#: repository's history says.
_ANNEX = (10, 20261026)

#: What GitHub's Git LFS takes in one file on its largest plan. A smaller
#: plan's limit is GitHub's to say, in its own words.
_LFS_LIMIT = 5 * 1024**3

_WHO = """\
    --private                      only people you invite; public later with
                                   `lc publish --public`
    --public                       anyone, permanently; needs a license in pyproject.toml"""

_WHERE = """\
    --data github-lfs              this repository's Git LFS storage: no other account.
                                   2 GB per file, 10 GiB free then billed to the owner,
                                   and nothing in it can be deleted
    --data /DIRECTORY              a new directory on your cluster, which collaborators
                                   reach by filesystem (or ssh://HOST/DIRECTORY, by ssh);
                                   never readable by the public"""


@dataclass
class InputCheck:
    """The results that need a pin and the advertised routes checked for it."""

    key: str
    results: list[str]
    #: Each reachable remote and the addresses git-annex has recorded for it.
    reachable: dict[str, tuple[str, ...]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


@dataclass
class PublishReport:
    """What a publication sent, or — in check mode — what one would."""

    #: The repository on GitHub the project is published to, as
    #: ``github.com/<owner>/<name>``; empty for a project that is not online.
    target: str = ""
    #: Who can read it, ``private`` or ``public``; empty where GitHub did
    #: not say.
    visibility: str = ""
    #: Whether this call created the repository.
    created: bool = False
    #: Whether this call made it public, and the license it found to.
    made_public: bool = False
    license: str = ""
    #: Where the project's bytes go; empty while it declares no store.
    store: str = ""
    #: Whether this call declared the store, or confirmed it for this clone.
    declared: bool = False
    confirmed: bool = False
    #: Each file whose bytes this call sent to the store → what it is: a
    #: ``result`` or container ``image``. A file at a commit the
    #: analysis declares is named ``<commit>:<path>``.
    sent: dict[str, str] = field(default_factory=dict)
    #: Check mode: each file whose bytes are in this clone and not in the
    #: store.
    unsent: dict[str, str] = field(default_factory=dict)
    inputs: dict[str, InputCheck] = field(default_factory=dict)
    #: Each file the release reads at another repository's commit, as
    #: ``<commit>:<path>``, and the routes checked for it.
    elsewhere: dict[str, InputCheck] = field(default_factory=dict)
    #: Each file that blocked the release → why.
    failed: dict[str, str] = field(default_factory=dict)
    #: Files the commit names whose bytes are neither in this clone nor in
    #: the store: every other clone sees those results as missing.
    nowhere: list[str] = field(default_factory=list)
    #: The branch published, and the commit it is at.
    branch: str = ""
    commit: str = ""
    #: How many commits this call sent.
    commits: int = 0
    #: The branch this call made the one GitHub shows first, in place of
    #: git-annex's log; empty where it changed nothing.
    shown_first: str = ""
    #: Check mode: how many commits GitHub lacks.
    unpushed: int = 0
    #: Changes that are not committed, which no publication sends.
    uncommitted: int = 0
    #: lc's own prose: what the lock scan found, results still to make.
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether everything this call set out to send was sent."""
        return not self.failed

    @property
    def published(self) -> bool:
        """Whether GitHub and the store hold all of the commit."""
        return bool(self.target) and not (
            self.unsent or self.unpushed or self.failed or self.nowhere
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the report as JSON-ready data.

        Returns:
            Every field, with ``ok`` and ``published`` first.
        """
        return {"ok": self.ok, "published": self.published, **asdict(self)}


def publish(
    root: Path,
    url: str = "",
    *,
    visibility: str = "",
    data: str = "",
    confirm: str = "",
    check: bool = False,
) -> PublishReport:
    """Put the project online, or send what GitHub and its store still lack.

    Whatever lc can tell beforehand is refused before anything is created
    or sent.

    Args:
        root: The project root.
        url: The repository on GitHub to publish to, needed only while
            the project has none.
        visibility: ``private`` or ``public``: who can read a repository
            this call creates; ``public`` also makes a private one public.
        data: Where the project's data lives, needed only while it declares
            no store: ``github-lfs``, a directory, or ``ssh://host/directory``.
        confirm: The store's place, repeated by the user to confirm, for
            this clone, a store another clone declared.
        check: Report what is not published, and send nothing.

    Returns:
        What was sent, or in check mode what would be.

    Raises:
        ProjectError: Whatever stands in the way, with what resolves it.
    """
    project.require_git()
    project.require_git_annex()
    require_annex()
    if not dataset.is_annexed(root):
        raise ProjectError("git-annex is not set up in this clone — `lc init` sets it up.")
    report = PublishReport()
    origin = dataset.remote_url(root, "origin")
    target = _target(origin, url)
    if target is None and not check:
        raise ProjectError(
            "this project is not online yet. Name the repository on GitHub to publish it "
            f"to, and who can read it:\n  lc publish github.com/OWNER/{root.name} --private\n"
            f"  lc publish github.com/OWNER/{root.name} --public"
        )
    branch = (dataset._ask(["symbolic-ref", "--short", "-q", "HEAD"], cwd=root) or "").strip()
    commit = dataset._ask(["rev-parse", "--verify", "HEAD"], cwd=root)
    if target is None and (not branch or commit is None):
        # Checked, a project not online has nothing to preview yet: the
        # hint says what comes first.
        return report
    if not branch:
        raise ProjectError(
            "HEAD is not on a branch, and lc publishes a branch: `git switch` to one."
        )
    if commit is None:
        raise ProjectError(
            "this project has no commit to publish. `lc init` leaves project files "
            "uncommitted: review them with `git status`, then `git add` the files you "
            "want to publish and `git commit`. Run `lc publish` again afterwards."
        )
    report.branch, report.commit = branch, commit.strip()
    report.target = target.slug if target else ""
    report.uncommitted = len(dataset.status(root))
    if target is not None:
        # Not online, there is no remote a store declaration could have come from.
        dataset.enable_store(root)
    files, kinds = _files(root, report)
    checked_routes: dict[tuple[str, sources.Route], str] = {}
    _check_inputs(root, report, checked_routes)
    if target is None or report.failed:
        report.unsent, report.nowhere = _lacking(root, _store(root), files, kinds)
        return report
    token = github.token(root)

    # --- What stands, before anything is done ------------------------------
    heads, first, said = _heads(root, origin or target.url)
    creating = heads is None
    if creating:
        if check:
            raise ProjectError(f"{target.slug} could not be reached:\n{said}")
        _require_creatable(target, token, said)
    else:
        report.visibility = _visibility(target, token, asked=bool(visibility))
        if visibility == "private" and report.visibility == "public":
            raise ProjectError(
                f"{target.slug} is public, and lc offers no way back: copies made while it "
                "was public remain."
            )
    declared = _store(root)
    wanted = _wanted(data, target) if data else None
    homeless = bool(files) and declared is None and wanted is None
    if creating and (not visibility or homeless):
        asked = [
            *(["who can read it"] if not visibility else []),
            *(["where its data lives"] if homeless else []),
        ]
        raise ProjectError(
            f"{target.slug} does not exist. lc creates it once you choose "
            f"{' and '.join(asked)}:\n"
            + "\n".join([*([_WHO] if not visibility else []), *([_WHERE] if homeless else [])])
        )
    going_public = visibility == "public" and (creating or report.visibility == "private")
    if going_public:
        report.license = _license(root)
        if token is None:
            raise ProjectError(
                f"making {target.slug} public takes a GitHub token: GH_TOKEN or GITHUB_TOKEN "
                "in the environment, or `gh auth login`."
            )
    if declared is None:
        if confirm:
            raise ProjectError(
                "`--confirm-data` confirms a store the project already declares, and it "
                "declares none yet: `--data` declares one."
            )
        if homeless and not check:
            raise ProjectError(
                f"this project's data has no home yet. Choose where it lives:\n{_WHERE}"
            )
    else:
        _require_same_store(declared, wanted, confirm, target, check=check)
    theirs = _require_history(root, target, heads or {}, branch, report.commit, first=not origin)
    unsent, report.nowhere = _lacking(root, declared, files, kinds)
    home = declared or wanted
    if home is not None and home.kind == "github-lfs":
        _require_lfs_takes(unsent, files)
    if check:
        report.unsent, report.unpushed = unsent, _commits(root, theirs, report.commit)
        report.store = (_described(declared, target) if declared else
                        wanted.location if wanted else "")
        return report

    # --- Doing it ---------------------------------------------------------
    if declared is None and wanted is not None:
        # Before the repository, so that a directory which cannot hold a
        # store is refused with nothing created online.
        _make_store(root, wanted)
    if creating:
        assert token is not None  # `_require_creatable` refuses without one
        github.create(target, token, private=visibility == "private")
        report.created, report.visibility = True, visibility
    if not origin:
        dataset._git(["remote", "add", "origin", target.url], cwd=root)
    dataset.settle(root)
    if declared is None and wanted is not None:
        _declare(root, wanted, target)
        declared, report.declared = _store(root), True
        dataset.settle(root)
    if declared is not None:
        for remote, (address, sure) in declared.remotes.items():
            if not sure:
                dataset.confirm(root, remote, _settings(declared, address))
                report.confirmed = True
        report.store = _described(declared, target)
    elif wanted or files:
        raise ProjectError("git-annex did not enable the output store; nothing was sent")
    # GitHub's copy of git-annex's log says what others already sent, unless
    # it is the very one this clone last fetched or pushed. Each connection
    # to GitHub costs seconds over ssh (measured).
    fetched = dataset._ask(["rev-parse", "-q", "--verify", "origin/git-annex"], cwd=root) or ""
    if heads and heads.get("git-annex", "") != fetched.strip():
        dataset._git([*dataset.reaching(root), "fetch", "-q", "origin"], cwd=root)
        unsent, report.nowhere = _lacking(root, declared, files, kinds)

    for path in report.nowhere:
        report.failed[path] = "the output is absent from both this clone and its store"
    dataset.confirm_readers(root)
    refused = dataset.send(
        root,
        declared.remote(ssh=target.ssh),
        list(dict.fromkeys(files[name] for name in unsent)),
    ) if declared and unsent else {}
    for name, kind in unsent.items():
        if (why := refused.get(files[name])) is None:
            report.sent[name] = kind
        else:
            report.failed[name] = why
    if report.failed:
        # Neither the log nor the commits: a commit whose bytes are not in
        # the store would reach clones as results to make again.
        return report
    _push(root, report, target, heads or {}, checked_routes)
    if report.failed:
        return report
    report.commits = _commits(root, theirs, report.commit)
    if going_public and not creating:
        assert token is not None
        github.make_public(target, token)
        report.made_public, report.visibility = True, "public"
    # GitHub shows first a branch of its choosing among those the first push
    # to a repository brings, and chose git-annex's log over the analysis
    # (measured).
    if creating or first == "git-annex":
        if token is None:
            report.warnings.append(
                f"GitHub shows git-annex's log first on {target.slug}, not the analysis: make "
                f"`{branch}` its default branch in the repository's settings, or publish again "
                "with a GitHub token."
            )
        else:
            try:
                github.show_first(target, token, branch)
                report.shown_first = branch
            except ProjectError as refused:
                report.warnings.append(str(refused))
    return report


# =============================================================================
# The repository on GitHub
# =============================================================================


def _target(origin: str, url: str) -> github.Repository | None:
    """The repository the project is published to: ``origin``'s, or the one
    *url* names while the project has no ``origin``.

    Raises:
        ProjectError: If *url* names no repository on GitHub, ``origin``
            is not one, or the two differ.
    """
    named = None
    if url:
        named = github.parse(url)
        if named is None:
            raise ProjectError(
                f"`{url}` is not a repository on GitHub, the one forge lc publishes to. "
                "Name it as github.com/OWNER/NAME."
            )
    if not origin:
        return named
    current = github.parse(origin)
    if current is None:
        raise ProjectError(
            f"`origin` is {github.without_credentials(origin)}, which is not a repository "
            "on GitHub, so there is "
            "nowhere to publish to. Keep it under another name, then name the repository:\n"
            "  git remote rename origin <name>\n  lc publish github.com/OWNER/NAME"
        )
    if named is not None and not named.same(current):
        raise ProjectError(
            f"this project is published to {current.slug}, and a project has one "
            "repository: `lc publish`, with no URL, publishes there."
        )
    return current


def _heads(root: Path, address: str) -> tuple[dict[str, str] | None, str, str]:
    """The remote branches, its default branch, and git's error if unreachable.

    Git credentials suffice even for a private repository: no API token
    is needed to learn which branch a clone would check out.
    """
    asked = project._run(
        ["git", *dataset.reaching(root), "ls-remote", "--symref", address,
         "HEAD", "refs/heads/*"], cwd=root
    )
    if asked.returncode != 0:
        return None, "", (asked.stderr or "").strip()
    heads, first = {}, ""
    for line in (asked.stdout or "").splitlines():
        commit, _, ref = line.partition("\t")
        if ref == "HEAD" and commit.startswith("ref: refs/heads/"):
            first = commit.removeprefix("ref: refs/heads/")
        elif ref.startswith("refs/heads/"):
            heads[ref.removeprefix("refs/heads/")] = commit
    return heads, first, ""


def _require_creatable(target: github.Repository, token: str | None, said: str) -> None:
    """Refuse a repository git cannot reach that lc cannot create either."""
    if token is None:
        raise ProjectError(
            f"git cannot reach {target.slug}: it does not exist yet, or git has no "
            f"credentials for it.\n{said}\n"
            "lc creates it given a GitHub token: GH_TOKEN or GITHUB_TOKEN in the "
            "environment, or `gh auth login`. Without one, create it yourself, empty, at "
            f"{github.NEW} and publish again; git then pushes with an ssh key or a "
            "credential helper."
        )
    if github.visibility(target, token) is not None:
        raise ProjectError(
            f"{target.slug} exists, and git cannot reach it:\n{said}\n"
            "Give git credentials for it: `gh auth login`, an ssh key, or GH_TOKEN in the "
            "environment."
        )


def _visibility(target: github.Repository, token: str | None, *, asked: bool) -> str:
    """Who can read a repository git reaches: ``private``, ``public``, or
    empty where GitHub's API does not answer and nothing depends on it.

    A repository git reaches that GitHub shows to nobody without the right
    token is private.
    """
    try:
        return github.visibility(target, token) or "private"
    except ProjectError:
        if asked:
            raise
        return ""


def _license(root: Path) -> str:
    """The license the commit being published declares.

    Raises:
        ProjectError: If it declares none.
    """
    committed = dataset._ask(["show", "HEAD:./pyproject.toml"], cwd=root) or ""
    try:
        declared = tomllib.loads(committed).get("project", {}).get("license")
    except tomllib.TOMLDecodeError:
        declared = None
    if not isinstance(declared, str) or not declared.strip():
        raise ProjectError(
            "A public project needs a license, or nobody may legally reuse it. Add an SPDX "
            "identifier under [project] in pyproject.toml (license = \"CC-BY-4.0\", for "
            "example), commit, and publish again."
        )
    return declared.strip()


def _require_history(
    root: Path,
    target: github.Repository,
    heads: dict[str, str],
    branch: str,
    commit: str,
    *,
    first: bool,
) -> str:
    """Refuse to publish where GitHub holds commits this clone lacks.

    lc merges nothing: commits others published are pulled first, and a
    repository published to for the first time is empty, or already holds
    this project's history.

    Returns:
        The commit GitHub's *branch* is at, or empty where it has none.

    Raises:
        ProjectError: If that commit is not one *commit* descends from,
            or a first publication finds other branches and not this one.
    """
    theirs = heads.get(branch, "")
    if theirs and not dataset._git_ok(["merge-base", "--is-ancestor", theirs, commit], cwd=root):
        if first:
            raise ProjectError(
                f"{target.slug} is not empty, and its `{branch}` is not this project's "
                "history: publish to an empty repository."
            )
        raise ProjectError(
            f"`{branch}` on {target.slug} has commits this clone lacks: `git pull`, then "
            "`lc publish`."
        )
    if first and heads and not theirs:
        raise ProjectError(
            f"{target.slug} is not empty, and holds no `{branch}`: publish to an empty "
            "repository."
        )
    return theirs


def _commits(root: Path, theirs: str, commit: str) -> int:
    """How many commits of the branch GitHub lacks."""
    span = f"{theirs}..{commit}" if theirs else commit
    return int(dataset._git(["rev-list", "--count", span], cwd=root).strip())


def _push(
    root: Path, report: PublishReport, target: github.Repository, heads: dict[str, str],
    checked_routes: dict[tuple[str, sources.Route], str],
) -> None:
    """Send git-annex's log, then the branch, to GitHub.

    The log first has to hold what this clone noted and what GitHub's copy
    says (``dataset.record_copies``). Both refs go or neither does; where
    GitHub's *heads* are both already, and the branch is set up to pull
    from it, nothing goes. Where GitHub refuses, someone published in
    between: their log is taken in and the push tried once more, unless
    the branch itself moved, which is theirs to pull.

    Raises:
        ProjectError: If the branch moved, or GitHub refuses again, in
            git's own words.
    """
    branch, commit = report.branch, report.commit
    tracked = (dataset._ask(["config", "--get", f"branch.{branch}.remote"], cwd=root) or "").strip()
    for attempt in range(2):
        dataset.record_copies(root)
        annex = dataset._git(["rev-parse", "refs/heads/git-annex"], cwd=root).strip()
        # A concurrent publication may have changed an archive's address. Verify
        # the log we actually send and pin both refspecs to the checked commits.
        _check_inputs(root, report, checked_routes)
        if report.failed:
            return
        current = dataset._git(["rev-parse", "HEAD", "git-annex"], cwd=root).splitlines()
        if current != [commit, annex]:
            raise ProjectError(
                "the project moved while its inputs were being checked; publish again"
            )
        if tracked and heads.get(branch) == commit and heads.get("git-annex") == annex:
            return
        pushed = project._run(
            ["git", *dataset.reaching(root), "push", "-q", "--atomic", "origin",
             f"{commit}:refs/heads/{branch}", f"{annex}:refs/heads/git-annex"],
            cwd=root,
        )
        if pushed.returncode == 0:
            break
        if attempt:
            raise ProjectError(
                f"git could not push to {target.slug}:\n{(pushed.stderr or '').strip()}\n"
                "Publishing takes write access to it, with credentials git can use: `gh "
                "auth login`, an ssh key, or GH_TOKEN in the environment. What was sent to "
                "the store stays there."
            )
        dataset._git([*dataset.reaching(root), "fetch", "-q", "origin"], cwd=root)
        moved = dataset._ask(
            ["rev-parse", "-q", "--verify", f"refs/remotes/origin/{branch}"], cwd=root
        )
        if moved and not dataset._git_ok(
            ["merge-base", "--is-ancestor", moved.strip(), commit], cwd=root
        ):
            raise ProjectError(
                f"`{branch}` on {target.slug} has commits this clone lacks: `git pull`, then "
                "`lc publish`. The bytes are in the store already."
            )
    # So that `git pull`, with nothing more, takes in what others publish.
    if not tracked:
        dataset._git(["branch", "-q", f"--set-upstream-to=origin/{branch}", branch], cwd=root)


# =============================================================================
# The store
# =============================================================================


def _store(root: Path) -> dataset.Store | None:
    """The store the project declares, under whatever name, as this clone
    has it; None where it declares none.

    Raises:
        ProjectError: If it declares several, since a project's bytes go
            to one place, or one of a kind lc publishes nothing to: a
            second store beside it would be two.
    """
    declared = dataset.stores(root)
    if len(declared) > 1:
        raise ProjectError(
            "this project declares more than one data store, and lc publishes to one:\n"
            + "\n".join(
                f"    {', '.join(store.remotes)}: "
                + (github.without_credentials(store.location) or "no git remote")
                for store in declared
            )
            + "\nAll but one have to be retired, with git-annex, by whoever declared them."
        )
    if declared and declared[0].kind is None:
        raise ProjectError(
            f"this project's data store is `{', '.join(declared[0].remotes)}`, of a kind lc "
            "does not publish to. lc publishes to a repository's Git LFS or to a directory, "
            "and declares no second store beside the one a project has."
        )
    return declared[0] if declared else None


@dataclass(frozen=True)
class _Wanted:
    """A store ``--data`` names, before it is declared."""

    kind: str
    #: Where it is, as git-annex is told: the directory, or its ssh URL;
    #: the repository's https address for Git LFS.
    location: str


def _wanted(data: str, target: github.Repository) -> _Wanted:
    """Read what ``--data`` names.

    Raises:
        ProjectError: If it names nothing lc declares a store in.
    """
    if data == "github-lfs":
        return _Wanted("github-lfs", target.https)
    place = data.rstrip("/") or "/"
    if re.search(r"\s", place):
        raise ProjectError(f"`--data {data}`: a store's place cannot hold a space.")
    if place.startswith("ssh://"):
        parts = urlsplit(place)
        if parts.hostname and parts.path.strip("/"):
            return _Wanted("directory", place)
    elif place.startswith("/") and place != "/":
        return _Wanted("directory", place)
    raise ProjectError(
        f"`--data {data}` names no place lc keeps a project's data in. The choices:\n{_WHERE}"
    )


def _require_same_store(
    declared: dataset.Store,
    wanted: _Wanted | None,
    confirm: str,
    target: github.Repository,
    *,
    check: bool,
) -> None:
    """Refuse a publication that would send bytes anywhere but to the store
    the project declares, confirmed in this clone.

    Raises:
        ProjectError: If ``--data`` names another store, the store is the
            Git LFS of another repository, or this clone has not confirmed
            it and ``--confirm-data`` does not name it.
    """
    described = _described(declared, target)
    if declared.kind == "github-lfs":
        addresses = [github.parse(address) for address, _ in declared.remotes.values()]
        if any(each is None or not each.same(target) for each in addresses):
            raise ProjectError(
                f"this project's data store is the Git LFS of {declared.location}, which is "
                f"not {target.slug}, the repository it is published to. lc publishes a "
                "project and its data to one repository."
            )
        place = target.https
        named = github.parse(confirm) if confirm else None
        confirmed = named is not None and named.same(target)
    else:
        place = declared.location
        confirmed = confirm.rstrip("/") == place
    if wanted is not None and (wanted.kind, wanted.location) != (declared.kind, place):
        raise ProjectError(
            f"this project's data lives in {described}, and lc does not move it: publish "
            "without `--data`."
        )
    if confirm and not confirmed:
        raise ProjectError(
            f"`--confirm-data {confirm}` is not where this project's data goes, which is:\n"
            f"    {described}\nNothing was confirmed."
        )
    if check or confirmed or all(sure for _, sure in declared.remotes.values()):
        return
    raise ProjectError(
        "This clone has not confirmed where the project's data goes:\n"
        f"    {described}\n"
        "Publishing writes your results there. If that is where they belong, confirm it "
        f"once for this clone:\n    lc publish --confirm-data {place}"
    )


def _described(store: dataset.Store, target: github.Repository) -> str:
    """The store, as people read it."""
    return f"GitHub LFS of {target.slug}" if store.kind == "github-lfs" else store.location


def _settings(store: dataset.Store, address: str) -> dict[str, str]:
    """What lc declares for a store at *address*, setting for setting: what
    git-annex has to show for lc to confirm it."""
    if store.kind == "github-lfs":
        return {"type": "git-lfs", "url": address, "autoenable": "true", "encryption": "none"}
    return {"type": "git", "location": address, "autoenable": "true"}


#: Makes the store a directory holds: a bare git-annex repository, shared
#: with the directory's group. Run where the directory is, with it and the
#: committer's name and address as its three arguments. An existing
#: directory is taken only empty, or as such a repository already.
_MAKE_STORE = """\
set -e
if [ -n "$(ls -A -- "$1" 2>/dev/null)" ]; then
  if [ "$(git -C "$1" rev-parse --is-bare-repository 2>/dev/null)" = true ] \\
      && git -C "$1" config --get annex.uuid >/dev/null 2>&1; then
    exit 0
  fi
  echo "$1 is not empty, and is not a store lc made: name a new directory" >&2
  exit 3
fi
git init -q --bare --shared=group -- "$1"
git -C "$1" -c user.name="$2" -c user.email="$3" annex init -q
"""


def _make_store(root: Path, wanted: _Wanted) -> None:
    """Make the store a directory holds, where it is not there yet.

    A bare git-annex repository, the one kind of store in a directory
    whose address a clone can enable by itself (measured), made where the
    directory is: here, or over ssh. Git LFS has nothing to make: GitHub
    keeps it with the repository.

    Raises:
        ProjectError: If the directory cannot hold a store, in the words
            of whatever refused.
    """
    if wanted.kind != "directory":
        return
    ident = re.match(r"(.*) <(.*)>", dataset._git(["var", "GIT_COMMITTER_IDENT"], cwd=root))
    name, address = (ident[1], ident[2]) if ident else ("", "")
    far = urlsplit(wanted.location) if wanted.location.startswith("ssh://") else None
    make = ["sh", "-c", _MAKE_STORE, "sh", far.path if far else wanted.location, name, address]
    if far:
        make = [
            *shlex.split(dataset.ssh(root)),
            *(["-p", str(far.port)] if far.port else []),
            f"{far.username}@{far.hostname}" if far.username else str(far.hostname),
            shlex.join(make),
        ]
    made = project._run(make, cwd=root)
    if made.returncode != 0:
        raise ProjectError(
            f"no store could be made in {wanted.location}:\n{(made.stderr or '').strip()}"
        )


def _declare(root: Path, wanted: _Wanted, target: github.Repository) -> None:
    """Declare the project's store, once and for every clone.

    A special remote git-annex enables by itself, recorded in its branch.
    Git LFS is declared at the repository's https address and again at its
    ssh address, as one store, so each clone reaches it with the
    credentials it has. A directory is declared as the git-annex
    repository :func:`_make_store` made in it.

    Raises:
        ProjectError: If git-annex refuses the declaration, in its own
            words.
    """
    declare = [*dataset.reaching(root), "annex", "initremote"]
    if wanted.kind == "github-lfs":
        dataset._git(
            [*declare, dataset.STORE, "type=git-lfs", f"url={target.https}", "encryption=none",
             "autoenable=true"],
            cwd=root,
        )  # fmt: skip
        dataset._git(
            [*declare, dataset.STORE_SSH, f"--sameas={dataset.STORE}", "type=git-lfs",
             f"url={target.over_ssh}", "autoenable=true"],
            cwd=root,
        )  # fmt: skip
    else:
        dataset._git(
            [*declare, dataset.STORE, "type=git", f"location={wanted.location}",
             "autoenable=true"],
            cwd=root,
        )  # fmt: skip


# =============================================================================
# What a publication sends
# =============================================================================


def _files(root: Path, report: PublishReport) -> tuple[dict[str, str], dict[str, str]]:
    """Check transitive rebuild inputs and select only generated content for the store."""
    # Resolve the release, even when the researcher has staged a different pin or spec.
    with staging.take(root, report.commit) as snapshot:
        try:
            analysis, checked = plan.checked(snapshot.root)
        except ProjectError as error:
            report.failed["astra.yaml"] = f"cannot verify rebuild inputs: {error}"
            return {}, {}
        images = container.archives(snapshot.root)
    historical: dict[str, str] = {}
    products: dict[str, api.Status] = {}
    required: dict[str, set[str]] = {}
    original: dict[str, dict[str, set[str]]] = {}
    elsewhere: dict[tuple[str, str], dict[str, set[str]]] = {}

    def walk(
        model: api.ResolvedAnalysis, status: api.StatusReport, roots: dict[str, set[str]],
        revision: str = "",
    ) -> None:
        inputs = dict(plan.named_inputs(model).values())
        results = {r.id: r for r in model.results}
        for rid, outputs in roots.items():
            pending = [rid]
            seen: set[str] = set()
            while pending:
                item = results[pending.pop()]
                if item.id in seen:
                    continue
                seen.add(item.id)
                if item.commit and item.commit.repository:
                    # Another repository's: its bytes, and what they were made
                    # from, are for that repository's publication to send.
                    elsewhere.setdefault((item.commit.repository, item.commit.id), {}).setdefault(
                        item.places[0].file_path, set()).update(outputs)
                    continue
                path = item.places[0].file_path
                found = status.statuses[item.id]
                if not revision or item.commit:
                    product = plan.SourceFile(path, item.commit).qualified
                    products[product] = found
                    if item.commit:
                        historical[product] = item.commit.id
                    if found.record and found.record.generated_by.inputs:
                        made = found.record.generated_by.commit
                        original.setdefault(made, {}).setdefault(path, set()).update(outputs)
                for source in item.inputs:
                    if source.input is None:
                        assert source.result is not None
                        pending.append(source.result)
                        continue
                    file = inputs[source.input]
                    if file.commit and file.commit.repository:
                        elsewhere.setdefault((file.commit.repository, file.commit.id),
                                             {}).setdefault(file.path, set()).update(outputs)
                        continue
                    at = file.commit.id if file.commit else revision
                    name = f"{at}:{file.path}" if at else file.path
                    if at:
                        historical[name] = at
                    required.setdefault(name, set()).update(outputs)
                    held = status.inputs.get(source.input)
                    if held and held.kept_by != "git-annex" and held.state == "absent":
                        report.failed[name] = (
                            f"{', '.join(sorted(outputs))} needs content kept by {held.kept_by}. "
                            "Register an annex read route for this input."
                        )

    outputs = {r.id: r.places[0].file_path for r in analysis.results if not r.commit}
    walk(analysis, checked, {rid: {path} for rid, path in outputs.items()})
    release_inputs = set(required)
    # Even an unchanged input can have moved from an archive into Git. The
    # recorded revision tells us where to look for what the saved result read.
    visited: dict[tuple[str, str], set[str]] = {}
    carried: dict[str, bool] = {}

    def carries(commit: str) -> bool:
        if commit not in carried:
            carried[commit] = dataset._git_ok(
                ["merge-base", "--is-ancestor", commit, report.commit], cwd=root
            )
        return carried[commit]

    # A run's commit differs from the next one's by the results it made and
    # their records: an analysis read there reads as the release's, with no
    # checkout of its own. Any other change is read in a checkout, once.
    made = {each for r in analysis.results if not r.commit
            for place in r.places for each in (place.file_path, place.record_path)}
    read_at: dict[str, tuple[api.ResolvedAnalysis, api.StatusReport] | None] = {}
    rewritten: dict[str, set[str]] = {}
    while original:
        commit, requests = original.popitem()
        paths = {}
        for path, consumers in requests.items():
            seen = visited.setdefault((commit, path), set())
            if new := consumers - seen:
                paths[path] = new
                seen.update(new)
        if not paths:
            continue
        if not carries(commit):
            rewritten.setdefault(commit, set()).update(paths)
            continue
        if commit not in read_at:
            changed = dataset._git(["diff", "--name-only", "-z", "--no-renames", commit,
                                    report.commit], cwd=root)
            if set(filter(None, changed.split("\0"))) <= made:
                read_at[commit] = analysis, checked
            else:
                with staging.take(root, commit) as snapshot:
                    try:
                        read_at[commit] = plan.checked(snapshot.root)
                    except ProjectError as error:
                        report.failed[commit] = f"cannot verify the producing analysis: {error}"
                        read_at[commit] = None
        if (pair := read_at[commit]) is None:
            continue
        earlier, earlier_status = pair
        by_path = {r.places[0].file_path: r.id for r in earlier.results if not r.commit}
        for path in paths.keys() - by_path.keys():
            report.failed[path] = "the producing revision has no such result. Run `lc materialize`."
        walk(earlier, earlier_status, {by_path[p]: outputs for p, outputs in paths.items()
                                       if p in by_path}, commit)
    # ASTRA's checker compares a result with the commit its record names; a
    # clone without that commit finds it stale and rebuilds it. Published,
    # every reader would make again what this clone calls ok.
    ids = {path: rid for rid, path in outputs.items()}
    for commit, made_there in sorted(rewritten.items()):
        named = sorted(ids.get(path, path) for path in made_there)
        report.failed[commit] = (
            f"the records of {', '.join(named)} name {commit[:12]}, the commit they were made "
            "at, and the branch no longer holds it: its history was rewritten, by a rebase or "
            "a squash-merge. Every clone would find them stale. "
            f"`lc materialize --refresh {' '.join(named)}` makes them again at a commit of "
            "the branch."
        )
    for commit in sorted(set(historical.values()) - rewritten.keys()):
        if not carries(commit):
            report.failed[commit] = (
                f"the analysis reads files at {commit[:12]}, which the branch does not hold: "
                "declare a commit of the branch's history"
            )
    if unmade := sum(checked.statuses[r.id].state in ("stale", "missing")
                     for r in analysis.results if not r.commit):
        report.warnings.append(f"{unmade} result(s) are stale or missing; `lc materialize` "
                               "makes them")
    current = dataset.annexed(root, report.commit)
    keys = current | dataset.keys(root, list(historical))
    # Show the current and producing revisions together when they name the same pin.
    for name in (required.keys() - release_inputs) & keys.keys():
        path = name.partition(":")[2]
        if path in required and keys.get(path) == keys[name]:
            required[path].update(required.pop(name))
    kinds = {}
    # A key that gives no sized SHA-256 is checked against the bytes, found
    # in one question and hashed once while the object stays the same file.
    unsized = sorted({keys[path] for path in products.keys() & keys.keys()
                      if not (content.key_sha256(keys[path])
                              and content.key_fields(keys[path])[1] is not None)})
    held = dataset.locations(root, unsized)
    cache = sources.verification_dir(root) if held else Path()
    # The store receives a result only where its bytes are its record's. One
    # that is not is published as the commit has it, without them: clones
    # find it as the checker does, and a run makes it again.
    for path in sorted(products.keys() & keys.keys()):
        record = products[path].record
        key = keys[path]
        why = ""
        if record is None:
            why = "it has no valid ASTRA record. `lc materialize` makes it again"
        elif content.key_sha256(key) and content.key_fields(key)[1] is not None:
            try:
                content.verify_key(key, (record.content_hash, record.size))
            except ProjectError:
                why = ("its bytes are not the ones its record names, as when it was edited by "
                       "hand. `lc materialize` makes it again")
        elif (obj := held.get(key)) is None:
            why = ("its key gives no SHA-256 to check against its record, and this clone "
                   "lacks its bytes. `lc fetch` brings them")
        else:
            try:
                found = sources.LocalFile(key, obj, (obj,), True, cache).read(obj)[1]
            except ProjectError as error:
                why = f"its bytes could not be checked against its record: {error}"
            else:
                if found != (record.content_hash, record.size):
                    why = ("its bytes are not the ones its record names. `lc materialize` makes "
                           "it again")
        if why:
            report.warnings.append(f"{path} is published without sending its bytes: {why}.")
            continue
        kinds[path] = "result"
    kinds.update((path, "image") for path in images if path in current)
    blobs = {path: path if path in historical else f"{report.commit}:{path}"
             for path in required if path not in keys}
    if blobs:
        objects = dataset._git(["cat-file", "--batch-check=%(objecttype)"], cwd=root,
                               stdin="".join(f"{ref}\n" for ref in blobs.values()))
        for path, kind in zip(blobs, objects.splitlines(), strict=True):
            if kind != "blob":
                report.failed[path] = f"{', '.join(required[path])} needs a file absent from Git"
    order = {output: at for at, output in enumerate(outputs.values())}
    report.inputs = {
        path: InputCheck(keys[path], sorted(needed & order.keys(), key=order.__getitem__))
        for path, needed in required.items() if path in keys
    }
    for (url, commit), needs in sorted(elsewhere.items()):
        reached = dataset.reach(root, url, commit, sorted(needs))
        for path, (key, reachable, errors) in reached.items():
            name = f"{commit}:{path}"
            check = InputCheck(key, sorted(needs[path] & order.keys(), key=order.__getitem__),
                               reachable, errors)
            report.elsewhere[name] = check
            if not reachable:
                failures = ", ".join(f"{address}: {why}" for address, why in errors.items())
                report.failed[name] = (f"{', '.join(check.results)} needs {path} at "
                                       f"{commit[:12]} of {url}: {failures}")
    return {path: keys[path] for path in kinds}, kinds


def _check_inputs(
    root: Path, report: PublishReport, checked_routes: dict[tuple[str, sources.Route], str],
) -> None:
    """Ask git-annex about each read remote, including ones a concurrent push brings."""
    external = sources.pins(root, (item.key for item in report.inputs.values()))
    # One question per remote; only a key it does not answer for is asked
    # again on its own, for the reason.
    pending: dict[str, dict[str, sources.Route]] = {}
    for key, pin in external.items():
        for route in pin.routes:
            if route.effective and (key, route) not in checked_routes:
                pending.setdefault(route.remote, {})[key] = route
    for remote, by_key in pending.items():
        for key in dataset.held_by(root, remote, list(by_key)):
            checked_routes[key, by_key[key]] = ""
    for path, check in report.inputs.items():
        pin = external[check.key]
        check.reachable.clear()
        check.errors.clear()
        for route in pin.routes:
            query = pin.key, route
            if query not in checked_routes:
                checked_routes[query] = route.check(root, pin.key)
            if failure := checked_routes[query]:
                check.errors[" or ".join(route.addresses)] = failure
            else:
                check.reachable[route.remote] = route.addresses
        failures = ", ".join(f"{address}: {why}" for address, why in check.errors.items())
        if not check.reachable:
            report.failed[path] = (
                f"{', '.join(check.results)} needs {pin.key}: "
                f"{failures or 'no advertised read route'}. "
                "Register a reachable SSH archive or a versioned HTTPS URL."
            )
        elif failures:
            warning = f"{path} ({pin.key}): {failures}"
            if warning not in report.warnings:
                report.warnings.append(warning)


def _lacking(
    root: Path, store: dataset.Store | None, files: dict[str, str], kinds: dict[str, str]
) -> tuple[dict[str, str], list[str]]:
    """Sort the files the store lacks by whether this clone can send them.

    By git-annex's log, read without the network: what it says the store
    holds is not sent again.

    Returns:
        Each file whose bytes are here and not in the store → what it is,
        and the files whose bytes are in neither.
    """
    held = dataset.copies(root, dict.fromkeys(files.values()))
    there = store.uuid if store is not None else ""
    unsent, nowhere = {}, []
    for name, key in files.items():
        here, others = held.get(key, (False, frozenset()))
        if there in others:
            continue
        if here:
            unsent[name] = kinds[name]
        else:
            nowhere.append(name)
    return unsent, nowhere


def _require_lfs_takes(unsent: dict[str, str], files: dict[str, str]) -> None:
    """Refuse a publication to Git LFS that holds a file it takes on no plan.

    Raises:
        ProjectError: Naming each file above :data:`_LFS_LIMIT`.
    """
    over = {name: _size(files[name]) for name in unsent if _size(files[name]) > _LFS_LIMIT}
    if over:
        raise ProjectError(
            "GitHub's Git LFS takes no file above 5 GB, on any plan, and this commit "
            "names:\n  "
            + "\n  ".join(f"{name} ({size / 1024**3:.1f} GB)" for name, size in over.items())
            + "\nNothing was sent."
        )


def _size(key: str) -> int:
    """The size git-annex's key gives for its bytes, or 0 where it gives none."""
    return content.key_fields(key)[1] or 0


def require_annex() -> None:
    """Refuse a git-annex that would send to a store nobody confirmed.

    Raises:
        ProjectError: If the git-annex on ``PATH`` is older than the first
            that keeps that gate.
    """
    raw = project._run(["git", "annex", "version", "--raw"], cwd=Path.cwd()).stdout or ""
    found = re.match(r"(\d+)\.(\d+)", raw.strip())
    if found is None or (int(found[1]), int(found[2])) < _ANNEX:
        raise ProjectError(
            f"lc publishes with git-annex {_ANNEX[0]}.{_ANNEX[1]} or later, the first that "
            f"sends nothing to a store a clone has not confirmed, and found {raw.strip() or 'none'}"
            ". It installs with lc itself: `uv tool install --force lightcone-cli` repairs "
            "the install."
        )
