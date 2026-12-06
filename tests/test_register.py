"""External pins across registration, execution, transfer and release, using real git-annex."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from conftest import CLUSTER_ID, GitHub, clone_of

from lightcone.cli.commands import main
from lightcone.engine import (
    content,
    dataset,
    materialize,
    project,
    publish,
    run,
    sources,
    staging,
    worker,
)
from lightcone.engine.project import ProjectError
from lightcone.engine.register import register

_PATH = "data/survey/renamed.fits"
_OUTPUT = "results/spectrum.txt"
_URL = "https://archive.example/records/123/files/exposure.fits"
_SPEC = f"""
spec_version: "0.1.0"
inputs:
  raw: {{path: {_PATH}}}
outputs:
  spectrum:
    type: data
    format: txt
    inputs: [raw]
    recipe:
      command: cat {{inputs.raw}} > {{output}} && echo processed >> {{output}}
  report:
    type: report
    format: txt
    inputs: [spectrum]
    recipe:
      command: cat {{inputs.spectrum}} > {{output}}
"""


@pytest.fixture
def exposure(tmp_path: Path) -> Path:
    source = tmp_path / "survey/night/raw.fits"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"exposure\n")
    return source


@pytest.fixture
def archive_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the native rsync protocol with a local transport standing in for the SSH server."""
    if not shutil.which("rsync"):
        pytest.skip("rsync is needed to exercise the archive read route")
    folder = tmp_path / "transport"
    folder.mkdir()
    ssh = folder / "ssh"
    ssh.write_text(
        '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do\n'
        '  case "$1" in archive.test|-n|-T) shift;; -S|-o|-p) shift 2;; *) break;; esac\n'
        'done\nexec sh -c "$*"\n'
    )
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("GIT_SSH_COMMAND", str(ssh))


def test_mount_is_an_independent_staged_pin_and_status_never_hashes_it(
    analysis: Callable[..., Path],
    exposure: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = analysis(_SPEC)
    (exposure.parent / "unrelated.fits").write_text("leave in archive")
    monkeypatch.chdir(root)
    cli = CliRunner()
    assert cli.invoke(main, ["register", str(exposure), _PATH]).exit_code == 0
    key = dataset.annexed(root)[_PATH]
    assert not dataset.locations(root, [key])
    assert dataset.status(root) == [("A ", _PATH)]
    assert list(dataset.annexed(root, "survey/imports")) == ["night/raw.fits"]
    assert register(root, str(exposure), "references/one [v1].fits")
    staged = dataset.annexed(root)
    assert staged["references/one [v1].fits"] == key
    with patch.object(content, "digest_file", side_effect=AssertionError("status hashed a file")):
        result = cli.invoke(main, ["status", "--files", "--json"])
    assert result.exit_code == 0, result.output
    files = {f["path"]: f for f in json.loads(result.output)["files"]}
    assert files[_PATH]["ids"] == ["raw"] and files[_PATH]["key"] == key
    assert files[_PATH]["mounts"] == [str(exposure)]
    assert files[_PATH]["verification"] == "verification pending"
    assert files["references/one [v1].fits"]["ids"] == [] and _OUTPUT in files


def test_a_conflict_preserves_the_pin_shared_routes_and_other_edits(
    analysis: Callable[..., Path],
    exposure: Path,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH, ssh="first.example")
    key = dataset.annexed(root)[_PATH]
    (root / "notes").write_text("in progress")
    before = dataset._git(["rev-parse", "git-annex"], cwd=root)
    register(root, str(exposure), _PATH)
    assert dataset._git(["rev-parse", "git-annex"], cwd=root) == before
    exposure.write_bytes(b"forgery!\n")
    with pytest.raises(ProjectError, match="does not match"):
        register(root, str(exposure), _PATH, ssh="elsewhere.example")
    with pytest.raises(ProjectError, match="SHA-256 differs"):
        register(root, _URL, _PATH, sha256="0" * 64)
    with pytest.raises(ProjectError, match="occupied"):
        register(root, str(exposure), "notes")
    with pytest.raises(ProjectError, match="inside the project"):
        register(root, str(exposure), "../another-project/input")
    assert dataset.annexed(root)[_PATH] == key
    assert dataset._git(["rev-parse", "git-annex"], cwd=root) == before
    assert (root / "notes").read_text() == "in progress"
    (root / _PATH).unlink()
    (root / _PATH).write_text("an edit")
    with pytest.raises(ProjectError, match="local edits"):
        register(root, _URL, _PATH, sha256="0" * 64)


def test_an_offline_mount_can_gain_a_verified_versioned_url(
    analysis: Callable[..., Path],
    exposure: Path,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH, ssh="archive.test")
    key = dataset.annexed(root)[_PATH]
    digest = hashlib.sha256(exposure.read_bytes()).hexdigest()
    exposure.unlink()
    with patch("lightcone.engine.sources.open_url", side_effect=AssertionError("download")):
        register(root, _URL, _PATH, sha256=digest)
        register(root, _URL, _PATH)
    assert {route.remote for route in sources.pins(root, [key])[key].routes} == {
        "survey-ssh",
        "web",
    }
    alt = _URL + "?download=1"
    with patch("lightcone.engine.sources.open_url", return_value=io.BytesIO(b"forgery!\n")):
        with pytest.raises(ProjectError, match="does not match"):
            register(root, alt, _PATH)
    with patch("lightcone.engine.sources.open_url", return_value=io.BytesIO(b"exposure\n")) as get:
        register(root, alt, _PATH)
        get.assert_called_once()
    assert dataset.locations(root, [key])[key].read_bytes() == b"exposure\n"
    assert {r.address for r in sources.pins(root, [key])[key].routes} >= {_URL, alt}


def test_workers_and_reruns_verify_registered_bytes_without_fetching(
    analysis: Callable[..., Path],
    exposure: Path,
    inline: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    key = dataset.annexed(root)[_PATH]
    dataset.save(root, [root], "pin exposure")
    original = dataset.head(root)
    assert materialize.fetch(root, ["raw"]).in_place == ["raw"]
    report = materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID)
    assert report.made == ["spectrum"], report
    assert (root / _OUTPUT).read_text() == "exposure\nprocessed\n"
    message = dataset._git(["log", "-1", "--format=%B"], cwd=root)
    assert '"inputs": []' in message  # DataLad lets the worker supply this pin.
    with staging.take(root, dataset.head(root)) as stage:
        assert not staging.give(stage, original, [_PATH])
        historical = stage.root / ".lightcone/commits" / original / _PATH
        assert historical.samefile(exposure) and stage.pins[historical] == key
    # Change bytes between dispatch and execution. Driver-side hashing would miss this.
    execute = worker.execute

    def changed(*args, **kwargs):  # type: ignore[no-untyped-def]
        exposure.write_bytes(b"forgery!\n")
        return execute(*args, **kwargs)

    monkeypatch.setattr(worker, "execute", changed)
    refused = materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID, refresh=True)
    assert refused.failed == ["spectrum"] and key in str(refused.warnings)
    monkeypatch.chdir(root)
    assert worker.main(["spectrum"]) == 1
    assert (root / _OUTPUT).read_text() == "exposure\nprocessed\n"
    assert not dataset.locations(root, [key])


def test_staging_chooses_a_matching_copy_from_two_registered_archives(
    analysis: Callable[..., Path],
    exposure: Path,
    tmp_path: Path,
) -> None:
    root = analysis(_SPEC)
    copy = tmp_path / "backup" / exposure.name
    copy.parent.mkdir()
    shutil.copyfile(exposure, copy)
    register(root, str(exposure), _PATH)
    register(root, str(copy), _PATH)
    dataset.save(root, [root], "pin both copies")
    key = dataset.annexed(root)[_PATH]
    first, second = sources.pins(root, [key])[key].mounts
    first.write_bytes(b"forgery!\n")
    with staging.take(root, dataset.head(root)) as stage:
        assert not staging.fill(stage, [_PATH])
        assert (stage.root / _PATH).samefile(second)


def test_probe_verifies_the_mount_on_its_worker_and_leaves_the_reference(
    analysis: Callable[..., Path],
    exposure: Path,
    cluster_id: str,
    capfd: pytest.CaptureFixture[str],
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    assert run.probe(root, ["cat", _PATH], cluster_id=cluster_id).returncode == 0
    assert "exposure" in capfd.readouterr().out
    exposure.write_bytes(b"forgery!\n")
    with pytest.raises(ProjectError, match="does not match"):
        run.probe(root, ["cat", _PATH], cluster_id=cluster_id)
    assert not dataset.locations(root, list(dataset.annexed(root).values()))


def test_release_verifies_the_imported_version_and_sends_only_outputs(
    analysis: Callable[..., Path],
    exposure: Path,
    inline: None,
    archive_ssh: None,
    tmp_path: Path,
    github: GitHub,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    dataset.save(root, [root], "pin")
    key = dataset.annexed(root)[_PATH]
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    # Even a cached private original is never a solution to a missing read route.
    assert dataset.get(root, [_PATH]) == {}
    before = publish.publish(root, check=True)
    assert key in before.failed[_PATH] and _OUTPUT in before.failed[_PATH]
    store = tmp_path / "output-store"
    url = "github.com/alice/analysis"
    blocked = publish.publish(root, url, visibility="private", data=str(store))
    assert not blocked.ok and not store.exists() and not github.at("alice/analysis").exists()
    register(root, str(exposure), _PATH, ssh="archive.test")
    register(root, str(exposure), _PATH, ssh="archive.test:" + str(exposure.parents[1]))
    assert len(dataset.stores(root)) == 0
    released = publish.publish(root, url, visibility="private", data=str(store))
    assert released.ok and released.published, released.as_dict()
    assert released.sent == {_OUTPUT: "result"}
    assert "results/report.txt" not in dataset.annexed(root, "HEAD")
    assert not dataset.locations(store, [key])
    assert released.inputs[_PATH].results == [_OUTPUT, "results/report.txt"]

    clone = clone_of(root, tmp_path)
    assert sources.file_status(clone, (_PATH,))[0]["mounts"] == [str(exposure)]
    # Native git-annex uses the advertised alias and original name in a fresh clone.
    dataset._git(["annex", "get", "--from=survey-ssh", "--", _PATH], cwd=clone)
    assert (clone / _PATH).read_bytes() == exposure.read_bytes()
    refs = dataset._git(["show-ref"], cwd=github.at("alice/analysis"))
    original_time = exposure.stat().st_mtime_ns
    exposure.write_bytes(b"forgery!\n")
    os.utime(exposure, ns=(original_time, original_time + 1))
    (root / "notes").write_text("release 2")
    dataset.save(root, ["notes"], "another release")
    for check in (True, False):
        failed = publish.publish(root, check=check)
        assert not failed.ok and "version has changed" in failed.failed[_PATH]
    assert dataset._git(["show-ref"], cwd=github.at("alice/analysis")) == refs


def test_a_concurrent_change_to_the_advertised_route_keeps_the_release_back(
    analysis: Callable[..., Path],
    exposure: Path,
    inline: None,
    archive_ssh: None,
    tmp_path: Path,
    github: GitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = analysis(_SPEC)
    server = tmp_path / "mounted survey"
    shutil.copytree(exposure.parents[1], server)
    register(root, str(exposure), _PATH, ssh=f"archive.test:{server}")
    dataset.save(root, [root], "registered input")
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    target = "github.com/alice/analysis"
    assert publish.publish(root, target, visibility="private", data=str(tmp_path / "store")).ok
    released = dataset.head(root)
    peer = clone_of(root, tmp_path)
    dataset._git(["remote", "set-url", "origin", "https://github.com/alice/analysis"], cwd=peer)
    assert publish.publish(peer, confirm=str(tmp_path / "store")).ok
    assert dataset._git(["config", "remote.survey-ssh.annex-readonly"], cwd=peer).strip() == "true"
    (root / "notes").write_text("another release")
    dataset.save(root, ["notes"], "another release")
    bare = github.at("alice/analysis")
    original = project._run
    raced = False

    def change_route(argv, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal raced
        if "push" in argv and not raced:
            raced = True
            dataset._git(
                [
                    "annex",
                    "enableremote",
                    "survey-ssh",
                    f"rsyncurl=archive.test:{tmp_path}/retired",
                ],
                cwd=peer,
            )
            dataset.record_copies(peer)
            dataset._git(["push", "-q", str(bare), "git-annex"], cwd=peer)
        return original(argv, **kwargs)

    monkeypatch.setattr(project, "_run", change_route)
    report = publish.publish(root)
    assert raced and not report.ok and "retired" in report.failed[_PATH]
    assert dataset._git(["rev-parse", "main"], cwd=bare).strip() == released


def test_release_follows_historical_results_to_their_original_inputs(
    analysis: Callable[..., Path],
    exposure: Path,
    inline: None,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    dataset.save(root, [root], "first pin")
    assert materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID).ok
    revision = dataset.head(root)
    key = dataset.annexed(root, revision)[_PATH]
    (root / "astra.yaml").write_text(f"""
spec_version: "0.1.0"
analyses:
  previous: {{path: ., commit: "{revision}"}}
outputs:
  summary:
    type: report
    format: txt
    inputs: [previous.spectrum]
    recipe:
      command: cat {{inputs}} > {{output}}
""")
    dataset._git(["rm", "--", _PATH], cwd=root)
    dataset.save(root, [root], "use the historical spectrum")
    name = f"{revision}:{_PATH}"
    (historical,) = sources.file_status(root, (name,))
    assert historical["key"] == key and historical["mounts"] == [str(exposure)]
    # Staged and unstaged declarations must never change which revision a release checks.
    (root / "astra.yaml").write_text('spec_version: "0.1.0"\n')
    check = publish.publish(root, check=True)
    assert check.inputs[name].key == key
    assert "results/summary.txt" in check.failed[name]
    assert check.unsent[f"{revision}:{_OUTPUT}"] == "result"


def test_an_unrelated_pin_needs_neither_a_read_route_nor_an_output_store(
    analysis: Callable[..., Path],
    exposure: Path,
    github: GitHub,
) -> None:
    root = analysis('spec_version: "0.1.0"\n')
    register(root, str(exposure), _PATH)
    register(root, str(exposure), ".datalad/environments/lc-env-0123456789abcdef/image")
    dataset.save(root, [root], "standalone pin")
    report = publish.publish(root, "github.com/alice/standalone", visibility="private")
    assert report.ok and report.published and not report.sent and not report.store
    assert not dataset.stores(root)


@pytest.mark.parametrize("initialized", [True, False])
def test_a_metadata_only_producer_checkout_registers_its_durable_ssh_holder(
    initialized: bool,
    analysis: Callable[..., Path],
    real_tools: None,
    archive_ssh: None,
    tmp_path: Path,
) -> None:
    root = analysis(_SPEC)
    producer = tmp_path / "producer"
    producer.mkdir()
    dataset.init_git(producer)
    for k, v in (("user.name", "Producer"), ("user.email", "producer@example.org")):
        dataset._git(["config", k, v], cwd=producer)
    dataset.init_annex(producer)
    (producer / "flat.fits").write_bytes(b"flat")
    backend = "SHA256E" if initialized else "MD5E"
    dataset._git(["annex", "add", f"--backend={backend}", "flat.fits"], cwd=producer)
    dataset._git(["commit", "-qm", "flat at the selected revision"], cwd=producer)
    if initialized:
        clone = clone_of(producer, tmp_path)
    else:
        clone = tmp_path / "plain"
        dataset._git([*dataset.PLAIN, "clone", "-q", str(producer), str(clone)], cwd=tmp_path)
    dataset._git(["remote", "set-url", "origin", f"ssh://archive.test{producer}"], cwd=clone)
    key = dataset.keys(producer, ["HEAD:flat.fits"])["HEAD:flat.fits"]
    assert content.annex_key(clone / "flat.fits") == key and not (clone / "flat.fits").is_file()
    register(root, str(clone / "flat.fits"), _PATH)
    assert dataset.is_annexed(clone) is initialized
    assert not dataset.locations(root, [key]) and not dataset.stores(root)
    (endpoint,) = sources.pins(root, [key])[key].routes
    assert endpoint.address == f"ssh://archive.test{producer}"
    assert not endpoint.check(root, key)
    # The temporary producer checkout is gone. Fetch uses the durable endpoint for this key.
    clone.rename(tmp_path / "retired-checkout")
    assert materialize.fetch(root, ["raw"]).fetched == ["raw"]
    assert (root / _PATH).read_bytes() == b"flat"
    _, digest = sources.read_pin(root / _PATH, key)
    assert digest == content.digest_file(root / _PATH)
    private = "data/consumer-only.txt"
    (root / private).write_text("consumer data")
    dataset._git(["annex", "add", "--", private], cwd=root)
    other = dataset.keys(root, [f":{private}"])[f":{private}"]
    dataset._run(["annex", "copy", "--to", endpoint.remote, "--", private], cwd=root)
    assert not dataset.locations(producer, [other])


def test_a_changed_mount_requires_an_explicit_fetch_from_a_working_alternate(
    analysis: Callable[..., Path],
    exposure: Path,
    archive_ssh: None,
    tmp_path: Path,
    inline: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = analysis(_SPEC)
    server = tmp_path / "on-server"
    shutil.copytree(exposure.parents[1], server)
    address = f"archive.test:{server}"
    monkeypatch.chdir(root)
    result = CliRunner().invoke(main, ["register", str(exposure), _PATH, "--ssh", address])
    assert result.exit_code == 0, result.output
    facts = sources.file_status(root, (_PATH,))[0]
    assert facts["mounts"] == [str(exposure)] and facts["routes"] == [address]
    dataset.save(root, [root], "input")
    key = dataset.annexed(root)[_PATH]
    register(root, _URL, _PATH, sha256=hashlib.sha256(exposure.read_bytes()).hexdigest())
    exposure.write_bytes(b"forgery!\n")
    blocked = materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID)
    assert blocked.failed == ["spectrum"] and key in str(blocked.warnings)
    assert "lc fetch" in str(blocked.warnings)
    assert not dataset.locations(root, [key])
    with patch.object(sources, "open_url", side_effect=OSError("HTTPS denied")) as query:
        release = publish.publish(root, check=True)
    assert release.ok and release.inputs[_PATH].verified
    assert "HTTPS denied" in str(release.warnings)
    query.assert_called_once_with(_URL, method="HEAD")
    assert materialize.fetch(root, ["raw"]).fetched == ["raw"]
    assert dataset.locations(root, [key])[key].read_bytes() == b"exposure\n"
    assert materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID).ok


def test_a_trusted_url_stages_just_its_rule_and_does_not_download(
    analysis: Callable[..., Path],
) -> None:
    root = analysis(_SPEC)
    attr = root / ".gitattributes"
    attr.write_text(attr.read_text() + "# user edit\n")
    name = "renamed [1].fits"
    digest = hashlib.sha256(b"flat").hexdigest()
    with patch.object(sources, "open_url") as opened:
        opened.return_value.__enter__.return_value.headers = {"Content-Length": "4"}
        register(root, _URL, name, sha256=digest)
        opened.assert_called_once_with(_URL, method="HEAD")
    assert dataset.annexed(root)[name] == f"SHA256-s4--{digest}"
    assert not dataset.locations(root, [f"SHA256-s4--{digest}"])
    assert "user edit" in attr.read_text()
    assert "user edit" not in dataset._git(["show", ":.gitattributes"], cwd=root)
    for path, want in ((name, "anything"), ("renamed 1.fits", "nothing")):
        got = dataset._git(["check-attr", "--cached", "annex.largefiles", "--", path], cwd=root)
        assert got.strip().endswith(want)
