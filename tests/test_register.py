"""External pins across registration, execution, transfer and release, using real git-annex."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import threading
from collections.abc import Callable, Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from conftest import CLUSTER_ID, GitHub, clone_of, remote_origin

from lightcone.cli.commands import main
from lightcone.engine import (
    container,
    content,
    dataset,
    environments,
    materialize,
    project,
    publish,
    run,
    sources,
    staging,
    worker,
)
from lightcone.engine.fetch import fetch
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
def night(exposure: Path) -> Path:
    """The exposure's folder, with nested and hidden files beside what a repository
    keeps of its own, which is no file of it."""
    folder = exposure.parent
    (folder / "sub/deep").mkdir(parents=True)
    (folder / "sub/flat.fits").write_bytes(b"flat\n")
    (folder / "sub/deep/dark [1].fits").write_bytes(b"dark\n")
    (folder / ".notes").write_bytes(b"seeing 0.8\n")
    (folder / ".git").mkdir()
    (folder / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (folder / "sub/.git").write_text("gitdir: elsewhere\n")
    return folder


_NIGHT = [".notes", "raw.fits", "sub/deep/dark [1].fits", "sub/flat.fits"]


@pytest.fixture
def producer(tmp_path: Path) -> Path:
    """A producer's checkout as DataLad leaves one: its annexed files locked, so
    committed as links, beside a file git keeps itself."""
    folder = tmp_path / "producer"
    (folder / "cal").mkdir(parents=True)
    dataset.init_git(folder)
    for k, v in (("user.name", "Producer"), ("user.email", "producer@example.org")):
        dataset._git(["config", k, v], cwd=folder)
    dataset.init_annex(folder)
    (folder / "flat.fits").write_bytes(b"flat")
    (folder / "cal/dark.fits").write_bytes(b"dark")
    dataset._git(["annex", "add", "flat.fits", "cal"], cwd=folder)
    (folder / "cal/notes.txt").write_text("darks taken at -100 C\n")
    dataset._git(["-c", "annex.gitaddtoannex=false", "add", "cal/notes.txt"], cwd=folder)
    dataset._git(["commit", "-qm", "calibration"], cwd=folder)
    return folder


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


@pytest.fixture
def web_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, list[str]]]:
    """Serve the test exposure over HTTPS to real git-annex clients."""
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    config = tmp_path / "openssl.conf"
    config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\n[ext]\n"
                      "subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:TRUE\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-config", str(config), "-subj", "/CN=127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], capture_output=True, check=True)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("GIT_SSL_CAINFO", str(cert))
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    requests: list[str] = []

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            requests.append(self.command)

    folder = tmp_path / "web"
    folder.mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=folder)) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}/raw.fits", requests
        finally:
            server.shutdown()
            thread.join()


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


def test_one_registration_at_a_time_by_a_lock_directory_flock_would_not_give(
    analysis: Callable[..., Path], exposure: Path,
) -> None:
    """NERSC home filesystems do not support flock, so the lock is a directory."""
    root = analysis(_SPEC)
    held = root / ".git" / "lc-registering"
    held.mkdir()
    with pytest.raises(ProjectError, match="another registration holds"):
        register(root, str(exposure), _PATH)
    assert held.is_dir() and not dataset.annexed(root).get(_PATH)
    held.rmdir()
    register(root, str(exposure), _PATH)
    assert not held.exists() and dataset.annexed(root)[_PATH]


def test_a_conflict_preserves_the_pin_shared_routes_and_other_edits(
    analysis: Callable[..., Path],
    exposure: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")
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


def test_an_offline_mount_can_gain_a_web_address_without_reading_it(
    analysis: Callable[..., Path], exposure: Path, web_archive: tuple[str, list[str]],
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    key = dataset.annexed(root)[_PATH]
    url, requests = web_archive
    digest = hashlib.sha256(exposure.read_bytes()).hexdigest()
    exposure.unlink()
    register(root, url, _PATH, sha256=digest)
    register(root, url, _PATH)
    register(root, url + "?alternate", _PATH)
    assert not requests
    assert not dataset.locations(root, [key])
    (web,) = sources.pins(root, [key])[key].routes
    assert web.remote == "web" and set(web.addresses) == {url, url + "?alternate"}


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
    assert fetch(root, ["raw"]).in_place == ["raw"]
    report = materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID)
    assert report.made == ["spectrum"], report
    assert (root / _OUTPUT).read_text() == "exposure\nprocessed\n"
    message = dataset._git(["log", "-1", "--format=%B"], cwd=root)
    assert '"inputs": []' in message  # DataLad lets the worker supply this pin.
    with staging.take(root, dataset.head(root)) as stage:
        warnings, in_place = staging.give(stage, original, [_PATH])
        historical = stage.root / ".lightcone/commits" / original / _PATH
        assert not warnings and historical.samefile(exposure) and in_place[_PATH].key == key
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


def test_fetch_probe_and_recipe_choose_a_matching_copy_from_two_archives(
    analysis: Callable[..., Path], exposure: Path, tmp_path: Path, cluster_id: str,
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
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
    prepare = environments.prepare

    def change_after_lookup(
        project: Path, runtime: container.Runtime, environment: str, holder: Path,
    ) -> tuple[container.Runtime, list[str]]:
        before = first.stat()
        first.write_bytes(b"forgery!\n")
        os.utime(first, ns=(before.st_atime_ns, before.st_mtime_ns))
        return prepare(project, runtime, environment, holder)

    with monkeypatch.context() as dispatch:
        dispatch.setattr(environments, "prepare", change_after_lookup)
        outcome = run.probe(root, ["cat", _PATH], cluster_id=cluster_id)
    assert outcome.returncode == 0 and "exposure" in capfd.readouterr().out
    assert fetch(root, ["raw"]).in_place == ["raw"]
    assert not dataset.locations(root, [key])
    first.unlink()
    first.symlink_to(first.name)
    with staging.take(root, dataset.head(root)) as stage:
        assert staging.fill(stage, [_PATH])[0] == []
        assert (stage.root / _PATH).samefile(second)


def test_probe_verifies_the_mount_on_its_worker_and_leaves_the_reference(
    analysis: Callable[..., Path],
    exposure: Path,
    cluster_id: str,
    capfd: pytest.CaptureFixture[str],
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    with patch.object(sources, "read_pin", side_effect=AssertionError("rehashed a verified file")):
        assert run.probe(root, ["cat", _PATH], cluster_id=cluster_id).returncode == 0
    assert "exposure" in capfd.readouterr().out
    exposure.write_bytes(b"forgery!\n")
    refused = run.probe(root, ["cat", _PATH], cluster_id=cluster_id)
    assert refused.returncode != 0 and "does not match" in str(refused.notes)
    assert run.probe(root, ["true"], cluster_id=cluster_id).returncode == 0
    exposure.unlink()
    assert run.probe(root, ["true"], cluster_id=cluster_id).returncode == 0
    assert not dataset.locations(root, list(dataset.annexed(root).values()))


def test_release_checks_archive_presence_and_a_reader_rejects_replaced_bytes(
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
    dataset._git(["annex", "drop", "--force", "--", _PATH], cwd=clone)
    original_time = exposure.stat().st_mtime_ns
    exposure.write_bytes(b"forgery!\n")
    os.utime(exposure, ns=(original_time, original_time))
    (root / "notes").write_text("release 2")
    dataset.save(root, ["notes"], "another release")
    for check in (True, False):
        assert publish.publish(root, check=check).ok
    attempted = dataset._run(["-c", "annex.verify=true", "annex", "get", "--from=survey-ssh",
                              "--", _PATH], cwd=clone)
    assert attempted.returncode != 0
    assert not dataset.locations(clone, [key])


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
    tmp_path: Path,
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
    assert fetch(root, ["previous.raw"]).in_place == ["previous.raw"]
    (historical,) = sources.file_status(root, (name,))
    assert historical["key"] == key and historical["mounts"] == [str(exposure)]
    # Staged and unstaged declarations must never change which revision a release checks.
    (root / "astra.yaml").write_text('spec_version: "0.1.0"\n')
    check = publish.publish(root, check=True)
    assert check.inputs[name].key == key
    assert "results/summary.txt" in check.failed[name]
    assert check.unsent[f"{revision}:{_OUTPUT}"] == "result"
    # A fresh clone can fetch the historical pin even with different bytes at the same path.
    dataset._git(["annex", "get", "--from=survey", "--key", key], cwd=root)
    clone = clone_of(root, tmp_path)
    remote_origin(root, clone)
    current = clone / _PATH
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_text("new exposure\n")
    dataset.save(clone, [current], "different working-tree pin")
    brought = fetch(clone, ["previous.raw"])
    assert brought.fetched == ["previous.raw"], brought
    assert dataset.locations(clone, [key])[key].read_bytes() == exposure.read_bytes()
    assert current.read_text() == "new exposure\n"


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
    inline: None,
    github: GitHub,
    monkeypatch: pytest.MonkeyPatch,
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
    dataset._git(["annex", "drop", "--force", "--key", key], cwd=producer)
    with patch.object(project, "_run", wraps=project._run) as commands:
        register(root, str(clone / "flat.fits"), _PATH)
    assert all(call.args[0][0] == "git" for call in commands.call_args_list)
    assert all("checkpresentkey" not in call.args[0] for call in commands.call_args_list)
    assert dataset.is_annexed(clone) is initialized
    assert not dataset.locations(root, [key]) and not dataset.stores(root)
    (endpoint,) = sources.pins(root, [key])[key].routes
    assert endpoint.addresses == (f"ssh://archive.test{producer}",)
    assert endpoint.check(root, key)
    flat = tmp_path / "flat"
    flat.write_bytes(b"flat")
    dataset._git(["annex", "setkey", key, str(flat)], cwd=producer)
    assert not endpoint.check(root, key)
    # The temporary producer checkout is gone. Fetch uses the durable endpoint for this key.
    clone.rename(tmp_path / "retired-checkout")
    assert fetch(root, ["raw"]).fetched == ["raw"]
    assert (root / _PATH).read_bytes() == b"flat"
    _, digest = sources.local_files(root, [key], [])[key].read(root / _PATH)
    assert digest == content.digest_file(root / _PATH)
    private = "data/consumer-only.txt"
    (root / private).write_text("consumer data")
    dataset._git(["annex", "add", "--", private], cwd=root)
    other = dataset.keys(root, [f":{private}"])[f":{private}"]
    dataset._run(["annex", "copy", "--to", endpoint.remote, "--", private], cwd=root)
    assert not dataset.locations(producer, [other])
    if backend == "MD5E":
        dataset.save(root, [root], "pin the private producer input")
        assert materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID).ok
        store = tmp_path / "output-store"
        assert publish.publish(root, "github.com/alice/consumer",
                               visibility="private", data=str(store)).ok
        reader = tmp_path / "reader"
        url = "https://github.com/alice/consumer"
        dataset._git(["clone", "-q", url, str(reader)], cwd=tmp_path)
        dataset.init_annex(reader)
        monkeypatch.setenv("GIT_SSH_COMMAND", "false")
        result = fetch(reader, ["spectrum"])
        assert result.left == {"spectrum": "stale"}
        dataset._git(["annex", "get", "--", _OUTPUT], cwd=reader)
        assert (reader / _OUTPUT).read_bytes() == (root / _OUTPUT).read_bytes()
        assert not dataset.locations(reader, [key])


def test_a_changed_mount_requires_an_explicit_fetch_from_a_working_alternate(
    analysis: Callable[..., Path],
    exposure: Path,
    archive_ssh: None,
    tmp_path: Path,
    inline: None,
    monkeypatch: pytest.MonkeyPatch,
    web_archive: tuple[str, list[str]],
) -> None:
    root = analysis(_SPEC)
    url, _ = web_archive
    dataset._git(["config", "annex.security.allowed-ip-addresses", "127.0.0.1"], cwd=root)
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
    register(root, url, _PATH, sha256=hashlib.sha256(exposure.read_bytes()).hexdigest())
    exposure.write_bytes(b"forgery!\n")
    blocked = materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID)
    assert blocked.failed == ["spectrum"] and key in str(blocked.warnings)
    assert "lc fetch" in str(blocked.warnings)
    assert not dataset.locations(root, [key])
    with patch.object(dataset, "_run", wraps=dataset._run) as commands:
        release = publish.publish(root, check=True)
    assert release.ok and release.inputs[_PATH].reachable == {"survey-ssh": (address,)}
    assert url in str(release.warnings)
    # Each remote is asked once; only the one that does not answer for the
    # key is asked again on its own, for the reason.
    queries = [call.args[0][call.args[0].index("checkpresentkey") + 1:]
               for call in commands.call_args_list if "checkpresentkey" in call.args[0]]
    assert sorted(queries) == sorted([["--batch", "survey-ssh"], ["--batch", "web"],
                                      [key, "web"]])
    assert fetch(root, ["raw"]).fetched == ["raw"]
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
    with patch.object(project, "_run", wraps=project._run) as commands:
        register(root, _URL, name, sha256=digest)
    assert all("addurl" not in call.args[0] for call in commands.call_args_list)
    key = dataset.annexed(root)[name]
    assert key == f"SHA256--{digest}"
    assert not dataset.locations(root, [key])
    assert "user edit" in attr.read_text()
    assert "user edit" not in dataset._git(["show", ":.gitattributes"], cwd=root)
    for path, want in ((name, "anything"), ("renamed 1.fits", "nothing")):
        got = dataset._git(["check-attr", "--cached", "annex.largefiles", "--", path], cwd=root)
        assert got.strip().endswith(want)


@pytest.mark.parametrize("made", [False, True])
def test_an_external_file_at_an_output_path_never_enters_the_store(
    made: bool, analysis: Callable[..., Path], exposure: Path, inline: None,
    tmp_path: Path, github: GitHub,
) -> None:
    root = analysis(_SPEC.replace(_PATH, "catalog.txt"), {"catalog.txt": "catalog\n"})
    if made:
        assert materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID).ok
        dataset._git(["rm", "--", _OUTPUT], cwd=root)
        dataset._git(["commit", "-qm", "remove the result but keep its record"], cwd=root)
    register(root, str(exposure), _OUTPUT)
    dataset.save(root, [root], "cached external file at the result path")
    assert not dataset.get(root, [_OUTPUT])
    store = tmp_path / "store"
    # Not its record's bytes, so published as the commit has it, unsent.
    report = publish.publish(root, "github.com/alice/private", visibility="private",
                             data=str(store))
    assert report.ok, report.failed
    assert _OUTPUT not in report.sent
    assert any(w.startswith(_OUTPUT) and "record" in w for w in report.warnings)
    key = dataset.annexed(root)[_OUTPUT]
    (output_store,) = dataset.stores(root)
    assert output_store.uuid not in dataset.copies(root, [key])[key][1]
    again = publish.publish(root, check=True)
    assert _OUTPUT not in again.unsent and not again.failed


def test_a_stale_saved_result_still_needs_its_original_private_input(
    analysis: Callable[..., Path], exposure: Path, inline: None, github: GitHub, tmp_path: Path,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    dataset.save(root, [root], "private exposure")
    made = dataset.head(root)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    (root / "astra.yaml").write_text(_SPEC.replace(_PATH, "catalog.txt"))
    (root / "catalog.txt").write_text("different input\n")
    dataset.save(root, [root], "switch to Git-backed input")
    store = tmp_path / "store"
    report = publish.publish(root, "github.com/alice/stale", visibility="private", data=str(store))
    assert _OUTPUT in report.failed[f"{made}:{_PATH}"]
    assert not store.exists() and not github.at("alice/stale").exists()
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    assert publish.publish(root, "github.com/alice/stale", visibility="private", data=str(store)).ok


def test_a_native_directory_import_is_read_on_the_mount_without_copying(
    analysis: Callable[..., Path], exposure: Path, inline: None,
) -> None:
    raw = "data/survey/night/raw.fits"
    root = analysis(_SPEC.replace(_PATH, raw))
    dataset._git(["annex", "initremote", "survey", "type=directory", "encryption=none",
                  "importtree=yes", f"directory={exposure.parents[1]}"], cwd=root)
    dataset._git(["annex", "import", "main:data/survey", "--from=survey", "--no-content",
                  "--backend=SHA256E"], cwd=root)
    dataset._git(["merge", "--allow-unrelated-histories", "--no-edit", "survey/main"], cwd=root)
    key = dataset.annexed(root)[raw]
    assert sources.file_status(root, (raw,))[0]["mounts"] == [str(exposure)]
    assert materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID).ok
    assert not dataset.locations(root, [key])
    exposure.unlink()
    report = materialize.materialize(root, ["spectrum"], refresh=True, cluster_id=CLUSTER_ID)
    assert report.failed == ["spectrum"] and key in str(report.warnings)


def test_a_current_result_keeps_its_original_archive_dependency_if_the_input_moves_to_git(
    analysis: Callable[..., Path], exposure: Path, inline: None,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    dataset.save(root, [root], "pin the archive copy")
    made = dataset.head(root)
    assert materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID).ok
    raw = root / _PATH
    raw.unlink()
    raw.write_bytes(exposure.read_bytes())
    dataset.save(root, [raw], "put the identical input in Git", all_in_git=True)
    assert _PATH not in dataset.annexed(root, "HEAD")
    assert materialize.status(root).results[0].state == "ok"
    check = publish.publish(root, check=True)
    assert _OUTPUT in check.failed[f"{made}:{_PATH}"]


def test_an_ssh_fetch_can_be_retried_after_access_is_restored(
    analysis: Callable[..., Path], exposure: Path, archive_ssh: None,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH, ssh="archive.test")
    dataset.save(root, [root], "shared read route")
    key = dataset.annexed(root)[_PATH]
    clone = clone_of(root, tmp_path)
    # This clone has no local mount. The fake SSH server alone can open the archive.
    dataset._git(["config", "remote.survey.annex-directory", str(tmp_path / "offline")], cwd=clone)
    ssh = Path(os.environ["GIT_SSH_COMMAND"])
    with monkeypatch.context() as denied:
        denied.setenv("GIT_SSH_COMMAND", "false")
        denied.setenv("PATH", str(ssh.parent / "denied") + os.pathsep + os.environ["PATH"])
        deny = ssh.parent / "denied/ssh"
        deny.parent.mkdir()
        deny.write_text("#!/bin/sh\nexit 255\n")
        deny.chmod(0o755)
        refused = fetch(clone, ["raw"])
        assert "raw" in refused.failed
        assert not dataset.locations(clone, [key])
    assert fetch(clone, ["raw"]).fetched == ["raw"]
    assert (clone / _PATH).read_bytes() == exposure.read_bytes()


def test_ssh_registration_only_advertises_the_directory(
    analysis: Callable[..., Path], exposure: Path, archive_ssh: None,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = analysis(_SPEC)
    log = tmp_path / "ssh-attempts"
    server = tmp_path / "srv/survey"
    address = f"archive.test:{server}"
    sentinel = tmp_path / "offline/ssh"
    sentinel.parent.mkdir()
    sentinel.write_text('#!/bin/sh\necho called >> "$LC_SSH_TRACE"\nexit 255\n')
    sentinel.chmod(0o755)
    with monkeypatch.context() as offline:
        offline.setenv("LC_SSH_TRACE", str(log))
        offline.setenv("GIT_SSH_COMMAND", str(sentinel))
        offline.setenv("PATH", str(sentinel.parent) + os.pathsep + os.environ["PATH"])
        register(root, str(exposure), _PATH, ssh=address)
        assert not log.exists()
    dataset.save(root, [root], "advertise the offline archive")
    shutil.copytree(exposure.parents[1], server)
    check = publish.publish(root, check=True)
    assert check.inputs[_PATH].reachable == {"survey-ssh": (address,)}


@pytest.mark.parametrize("trusted", [True, False])
def test_a_url_first_pin_gains_a_native_archive_and_keeps_its_url(
    trusted: bool, analysis: Callable[..., Path], exposure: Path, archive_ssh: None,
    tmp_path: Path, web_archive: tuple[str, list[str]],
) -> None:
    root = analysis(_SPEC)
    url, requests = web_archive
    dataset._git(["config", "annex.security.allowed-ip-addresses", "127.0.0.1"], cwd=root)
    (tmp_path / "web/raw.fits").write_bytes(exposure.read_bytes())
    digest = hashlib.sha256(exposure.read_bytes()).hexdigest()
    register(root, url, _PATH, sha256=digest if trusted else "")
    assert ("GET" in requests) is (not trusted)
    original = dataset.annexed(root)[_PATH]
    if not trusted:
        another = "references/one [v1].fits"
        register(root, url, another)
        assert dataset.annexed(root)[another] == original
        assert (root / another).read_bytes() == exposure.read_bytes()
    register(root, str(exposure), _PATH, ssh="archive.test")
    key = dataset.annexed(root)[_PATH]
    if not trusted:
        assert key == original
    assert content.key_sha256(key) == content.key_sha256(original)
    routes = sources.pins(root, [key])[key].routes
    assert {route.remote for route in routes} == {"web", "survey-ssh"}
    dataset.save(root, [root], "two independent read routes")
    clone = clone_of(root, tmp_path)
    dataset._git(["annex", "get", "--from=survey-ssh", "--", _PATH], cwd=clone)
    assert (clone / _PATH).read_bytes() == exposure.read_bytes()


def test_native_web_presence_is_enough_for_release_and_get_checks_the_bytes(
    analysis: Callable[..., Path], exposure: Path, web_archive: tuple[str, list[str]],
    tmp_path: Path,
) -> None:
    root = analysis(_SPEC)
    url, requests = web_archive
    dataset._git(["config", "annex.security.allowed-ip-addresses", "127.0.0.1"], cwd=root)
    register(root, str(exposure), _PATH)
    register(root, url, _PATH)
    register(root, url + "/absent", _PATH)
    assert not requests
    dataset.save(root, [root], "web addresses for the pinned exposure")
    key = dataset.annexed(root)[_PATH]
    assert _PATH in publish.publish(root, check=True).failed
    (tmp_path / "web/raw.fits").write_bytes(b"forgery!\n")
    report = publish.publish(root, check=True)
    assert report.ok and set(report.inputs[_PATH].reachable["web"]) == {url, url + "/absent"}
    assert "GET" not in requests
    attempt = dataset._run(["-c", "annex.verify=true", "annex", "get", "--from=web",
                            "--", _PATH], cwd=root)
    assert attempt.returncode != 0 and not dataset.locations(root, [key])
    (tmp_path / "web/raw.fits").write_bytes(exposure.read_bytes())
    dataset._git(["annex", "get", "--from=web", "--", _PATH], cwd=root)
    assert (root / _PATH).read_bytes() == exposure.read_bytes()


def test_release_checks_distinct_file_urls_in_one_web_batch(
    analysis: Callable[..., Path], web_archive: tuple[str, list[str]], tmp_path: Path,
) -> None:
    root = analysis("""
        spec_version: "0.1.0"
        inputs:
          raw: {path: data/raw.fits}
          flat: {path: data/flat.fits}
        outputs:
          spectrum:
            type: data
            format: txt
            inputs: [raw, flat]
            recipe:
              command: cat {inputs.raw} {inputs.flat} > {output}
    """)
    raw_url, _ = web_archive
    flat_url = raw_url.rsplit("/", 1)[0] + "/flat.fits"
    dataset._git(["config", "annex.security.allowed-ip-addresses", "127.0.0.1"], cwd=root)
    register(root, raw_url, "data/raw.fits", sha256=hashlib.sha256(b"raw").hexdigest())
    register(root, flat_url, "data/flat.fits", sha256=hashlib.sha256(b"flat").hexdigest())
    dataset.save(root, [root], "pin both web inputs")
    (tmp_path / "web/raw.fits").write_bytes(b"raw")

    with patch.object(dataset, "held_by", wraps=dataset.held_by) as batch:
        report = publish.publish(root, check=True)

    batch.assert_called_once()
    _, remote, keys = batch.call_args.args
    assert remote == "web" and set(keys) == {item.key for item in report.inputs.values()}
    assert report.inputs["data/raw.fits"].reachable == {"web": (raw_url,)}
    assert set(report.failed) == {"data/flat.fits"}
    assert flat_url in report.inputs["data/flat.fits"].errors


def test_a_fresh_clone_can_extend_an_archive_and_distinguish_two_raw_directories(
    analysis: Callable[..., Path], exposure: Path, archive_ssh: None, tmp_path: Path,
) -> None:
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH, ssh="archive.test")
    first = tmp_path / "archive-first/raw/one.fits"
    first.parent.mkdir(parents=True)
    first.write_text("independent first")
    register(root, str(first), "data/first/one.fits", ssh="archive.test")
    dataset.save(root, [root], "advertise the survey and first raw archive")
    clone = clone_of(root, tmp_path)
    second = exposure.with_name("second.fits")
    second.write_bytes(b"second")
    register(clone, str(second), "data/survey/second.fits")
    directory = dataset._git(["config", "--get", "remote.survey.annex-directory"], cwd=clone)
    assert directory.strip() == str(exposure.parents[1])
    other = tmp_path / "archive-second/raw/one.fits"
    other.parent.mkdir(parents=True)
    other.write_text("independent second")
    register(clone, str(other), "data/second/one.fits")
    for name, file in (("first", first), ("second", other)):
        assert sources.file_status(clone, (f"data/{name}/one.fits",))[0]["mounts"] == [str(file)]


def test_a_verified_repeat_registration_does_not_walk_the_archive_again(
    analysis: Callable[..., Path], exposure: Path,
) -> None:
    """An import lists the whole archive folder; the file was verified, and
    the import tree names it by its pin already."""
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    with patch.object(dataset, "_run", wraps=dataset._run) as commands:
        register(root, str(exposure), _PATH)
    assert not [call for call in commands.call_args_list if "import" in call.args[0]]
    # Changed, it is refused before anything is imported.
    exposure.unlink()
    exposure.write_bytes(b"exposurf\n")
    with patch.object(dataset, "_run", wraps=dataset._run) as commands:
        with pytest.raises(ProjectError):
            register(root, str(exposure), _PATH)
    assert [call for call in commands.call_args_list if "import" in call.args[0]] == []


def test_a_release_reads_the_commit_a_run_started_from_without_a_checkout_of_it(
    analysis: Callable[..., Path], exposure: Path, inline: None,
) -> None:
    """That commit differs from the release by the results and records the
    run made, so it reads as the release does."""
    root = analysis(_SPEC)
    register(root, str(exposure), _PATH)
    dataset.save(root, [root], "pin exposure")
    assert materialize.materialize(root, ["spectrum"], cluster_id=CLUSTER_ID).ok
    with patch.object(staging, "take", wraps=staging.take) as taken:
        release = publish.publish(root, check=True)
    assert taken.call_count == 1 and _PATH in release.inputs


def test_a_pin_of_another_hash_is_registered_against_its_archive_and_kept(
    analysis: Callable[..., Path], exposure: Path,
) -> None:
    """DataLad's default key is MD5E: the archive is imported with the same
    backend, so the pin stays the key it is, and a record still names the
    bytes by SHA-256."""
    root = analysis(_SPEC)
    data = exposure.read_bytes()
    pinned = f"MD5E-s{len(data)}--{hashlib.md5(data).hexdigest()}.fits"
    dataset._git(["annex", "fromkey", "--force", "--", pinned, _PATH], cwd=root)
    register(root, str(exposure), _PATH)
    assert dataset.annexed(root)[_PATH] == pinned
    _, digest = sources.local_files(root, [pinned], [])[pinned].read(exposure)
    assert digest == content.digest_file(exposure)
    exposure.unlink()
    exposure.write_bytes(b"forgery!\n")
    with pytest.raises(ProjectError, match="does not match"):
        register(root, str(exposure), _PATH)


def test_two_producers_in_folders_of_one_name_are_two_read_remotes(
    analysis: Callable[..., Path], archive_ssh: None, tmp_path: Path,
) -> None:
    root = analysis(_SPEC)
    producers = [tmp_path / side / "analysis" for side in ("a", "b")]
    for producer, payload in zip(producers, (b"flat a", b"flat b"), strict=True):
        producer.mkdir(parents=True)
        dataset.init_git(producer)
        for k, v in (("user.name", "Producer"), ("user.email", "producer@example.org")):
            dataset._git(["config", k, v], cwd=producer)
        dataset.init_annex(producer)
        (producer / "flat.fits").write_bytes(payload)
        dataset._git(["annex", "add", "flat.fits"], cwd=producer)
        dataset._git(["commit", "-qm", "flat"], cwd=producer)
    for side, producer in zip("ab", producers, strict=True):
        register(root, str(producer / "flat.fits"), f"data/{side}.fits",
                 ssh=f"archive.test:{producer}")
    readers = [r for r in dataset.readers(root) if not r.imported]
    assert sorted(r.address for r in readers) == sorted(
        f"ssh://archive.test{producer}" for producer in producers
    )
    assert len({r.name for r in readers}) == 2


@pytest.mark.parametrize("changed", [False, True])
def test_a_retried_probe_shows_only_the_files_it_still_verifies(
    analysis: Callable[..., Path], exposure: Path, cluster_id: str,
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, changed: bool,
) -> None:
    """Two pins share a mount path. On a retry either version can be readable
    at that path, but only its verified project name should expose it."""
    root = analysis(_SPEC)
    original = exposure.read_bytes()
    updated = b"revised observation\n"
    register(root, str(exposure), _PATH)
    exposure.write_bytes(updated)
    register(root, str(exposure), "data/revised.fits")
    exposure.write_bytes(original)
    once = run._probe

    def twice(*args, **kwargs):  # type: ignore[no-untyped-def]
        assert once(*args, **kwargs).returncode == 0
        if changed:
            exposure.write_bytes(updated)
        return once(*args, **kwargs)

    monkeypatch.setattr(run, "_probe", twice)
    outcome = run.probe(root, ["cat", _PATH], cluster_id=cluster_id)
    output = capfd.readouterr().out
    assert original.decode() in output and updated.decode() not in output
    if changed:
        assert outcome.returncode != 0
        assert any(note.startswith(f"{_PATH} is unavailable") for note in outcome.notes)
    else:
        assert outcome.returncode == 0


def test_a_folder_pins_each_file_as_registering_it_alone_would(
    analysis: Callable[..., Path], night: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = analysis(_SPEC)
    alone = clone_of(root, tmp_path)
    monkeypatch.chdir(root)
    result = CliRunner().invoke(main, ["register", str(night), "data/survey/night"])
    assert result.exit_code == 0, result.output
    names = [f"data/survey/night/{file}" for file in _NIGHT]
    assert [line.split("  ")[0] for line in result.output.splitlines()] == names
    for file, name in zip(_NIGHT, names, strict=True):
        register(alone, str(night / file), name)
    pinned = {name: key for name, key in dataset.annexed(root).items() if name in names}
    assert sorted(pinned) == names
    assert pinned == {name: key for name, key in dataset.annexed(alone).items() if name in names}
    assert dataset.status(root) == [("A ", name) for name in names]
    assert sorted(dataset.annexed(root, "survey/imports")) == [f"night/{file}" for file in _NIGHT]
    found = sources.pins(root, pinned.values())
    assert found == sources.pins(alone, pinned.values())
    assert [found[pinned[name]].mounts for name in names] == [(night / file,) for file in _NIGHT]


def test_a_folder_in_an_archive_is_imported_once_by_one_pattern(
    analysis: Callable[..., Path], night: Path,
) -> None:
    """An import matches every file of the archive against each pattern."""
    root = analysis(_SPEC)
    with patch.object(dataset, "_run", wraps=dataset._run) as commands:
        register(root, str(night / "sub"), "data/survey/night/sub")
    assert len([call for call in commands.call_args_list if "import" in call.args[0]]) == 1
    assert dataset._git(["annex", "wanted", "survey"], cwd=root).strip() == "include=night/sub/*"
    assert sorted(dataset.annexed(root, "survey/imports")) == [
        "night/sub/deep/dark [1].fits", "night/sub/flat.fits",
    ]
    register(root, str(night / "raw.fits"), _PATH)
    assert dataset._git(["annex", "wanted", "survey"], cwd=root).strip() == (
        "include=night/sub/* or include=night/raw.fits"
    )


@pytest.mark.parametrize("dest", ["inputs/runs", "data"])
def test_a_folder_of_subfolders_is_one_archive_imported_once(
    analysis: Callable[..., Path], tmp_path: Path, dest: str,
) -> None:
    """A file no mount or `data/<name>` claims is read from the folder registered, not
    from its own: an archive for each subfolder would be thousands of them. Registered
    into `data/` itself, each file's `data/<name>` is a subfolder, which claims nothing."""
    root = analysis(_SPEC)
    runs = tmp_path / "archive/runs"
    fits = [f"fit-{name}/chain.nc" for name in "abc"]
    for fit in fits:
        (runs / fit).parent.mkdir(parents=True)
        (runs / fit).write_text(f"{fit}\n")
    with patch.object(dataset, "_run", wraps=dataset._run) as commands:
        register(root, str(runs), dest)
    assert len([call for call in commands.call_args_list if "import" in call.args[0]]) == 1
    (archive,) = sources.archives(dataset.readers(root))
    assert archive.name == "runs" and archive.mounted == runs.resolve()
    assert dataset._git(["annex", "wanted", "runs"], cwd=root).strip() == "include=*"
    assert sorted(dataset.annexed(root, "runs/imports")) == fits
    assert sorted(dataset.annexed(root)) == [f"{dest}/{fit}" for fit in fits]


def test_a_folder_stages_nothing_where_one_destination_is_occupied(
    analysis: Callable[..., Path], night: Path,
) -> None:
    root = analysis(_SPEC)
    taken = root / "data/survey/night/sub/flat.fits"
    taken.parent.mkdir(parents=True)
    taken.write_text("my own flat")
    with pytest.raises(ProjectError, match="data/survey/night/sub/flat.fits is occupied"):
        register(root, str(night), "data/survey/night")
    assert dataset.status(root, untracked_files=True) == [("??", "data/survey/night/sub/flat.fits")]
    assert not dataset._declared(root, automatic=False)
    assert not (root / ".git/lc-registering").exists()


def test_a_folder_names_the_file_whose_bytes_its_pin_does_not_name(
    analysis: Callable[..., Path], night: Path,
) -> None:
    root = analysis(_SPEC)
    register(root, str(night), "data/survey/night")
    forged = night / "sub/flat.fits"
    forged.write_bytes(b"flaT\n")
    with pytest.raises(ProjectError, match=f"^{re.escape(str(forged))}: content does not match"):
        register(root, str(night), "data/survey/night")


def test_a_folder_of_a_checkout_pins_what_its_commit_holds_there(
    analysis: Callable[..., Path], producer: Path, archive_ssh: None,
) -> None:
    """A producer contributes only committed keys: a file it has not committed is
    none of the folder's. One git keeps itself is read from the folder."""
    root = analysis(_SPEC)
    (producer / "cal/tonight.fits").write_bytes(b"not committed")
    register(root, str(producer), "data/calibration", ssh="archive.test")
    committed = dataset.annexed(producer, "HEAD")
    pinned = {name: key for name, key in dataset.annexed(root).items()
              if name.startswith("data/")}
    notes = pinned.pop("data/calibration/cal/notes.txt")
    assert pinned == {f"data/calibration/{f}": committed[f] for f in ("cal/dark.fits", "flat.fits")}
    assert content.key_sha256(notes) == content.digest_file(producer / "cal/notes.txt")[0]
    assert list(dataset.annexed(root, "producer/imports")) == ["cal/notes.txt"]
    assert {(r.type, r.address) for r in dataset.readers(root)} == {
        ("git", f"ssh://archive.test{producer}"),
        ("directory", ""),
        ("rsync", f"archive.test:{producer}"),
    }


def test_one_ssh_path_is_refused_for_a_folder_read_from_a_producer_and_from_itself(
    analysis: Callable[..., Path], producer: Path,
) -> None:
    """The path would be the producer's annex and the folder's archive at once."""
    root = analysis(_SPEC)
    with pytest.raises(ProjectError, match="give --ssh HOST alone"):
        register(root, str(producer), "data/calibration", ssh=f"archive.test:{producer}")
    assert dataset.status(root) == []
    assert not dataset._declared(root, automatic=False)


@pytest.mark.parametrize("kind", ["subdataset", "link"])
def test_a_folder_of_a_checkout_refuses_what_its_commit_holds_but_no_file(
    kind: str, analysis: Callable[..., Path], producer: Path,
) -> None:
    root = analysis(_SPEC)
    if kind == "subdataset":
        dataset._git(["update-index", "--add", "--cacheinfo",
                      f"160000,{dataset.head(producer)},cal/raw"], cwd=producer)
        refusal = "cal/raw is a subdataset or submodule; register it on its own"
    else:
        (producer / "cal/alias.fits").symlink_to("dark.fits")
        dataset._git(["add", "cal/alias.fits"], cwd=producer)
        refusal = "cal/alias.fits is a link git keeps, not an annexed file"
    dataset._git(["commit", "-qm", kind], cwd=producer)
    with pytest.raises(ProjectError, match=re.escape(refusal)):
        register(root, str(producer), "data/calibration")
    assert dataset.status(root) == []
    assert not dataset._declared(root, automatic=False)


@pytest.mark.parametrize("stray", ["link", "pipe"])
def test_a_mounted_folder_refuses_a_link_or_a_special_file(
    stray: str, analysis: Callable[..., Path], night: Path,
) -> None:
    """Which file a link stands for is not the folder's to say."""
    root = analysis(_SPEC)
    odd = night / "sub/odd"
    if stray == "link":
        odd.symlink_to("flat.fits")
    else:
        os.mkfifo(odd)
    with pytest.raises(ProjectError, match=f"^{re.escape(str(odd))} is (a link|not a regular)"):
        register(root, str(night), "data/survey/night")
    assert dataset.status(root) == []
    assert not dataset._declared(root, automatic=False)


def test_an_empty_folder_is_refused(analysis: Callable[..., Path], tmp_path: Path) -> None:
    root = analysis(_SPEC)
    empty = tmp_path / "empty"
    (empty / ".git").mkdir(parents=True)
    (empty / ".git/HEAD").write_text("ref: refs/heads/main\n")
    with pytest.raises(ProjectError, match="no file to register"):
        register(root, str(empty), "data/empty")


def test_each_command_of_a_folder_registration_takes_every_file_at_once(
    analysis: Callable[..., Path], night: Path,
) -> None:
    """A command per file costs git-annex's start-up thousands of times over."""
    root = analysis(_SPEC)
    with patch.object(project, "_run", wraps=project._run) as commands:
        register(root, str(night), "data/survey/night")
    pinned = {name: key for name, key in dataset.annexed(root).items()
              if name.startswith("data/survey/night/")}
    assert len(pinned) == len(_NIGHT)
    named = {*pinned, *pinned.values(), *(str(night / file) for file in _NIGHT)}
    assert not [call.args[0] for call in commands.call_args_list if named & set(call.args[0])]


def test_each_command_of_a_checkout_folder_registration_takes_every_file_at_once(
    analysis: Callable[..., Path], producer: Path, archive_ssh: None,
) -> None:
    root = analysis(_SPEC)
    with patch.object(project, "_run", wraps=project._run) as commands:
        register(root, str(producer), "data/calibration", ssh="archive.test")
    pinned = {name: key for name, key in dataset.annexed(root).items()
              if name.startswith("data/calibration/")}
    assert len(pinned) == 3
    files = ["cal/dark.fits", "cal/notes.txt", "flat.fits"]
    named = {*pinned, *pinned.values(), *files, *(str(producer / file) for file in files)}
    assert not [call.args[0] for call in commands.call_args_list if named & set(call.args[0])]


def test_a_file_a_folder_cannot_stage_is_named_and_the_others_stay_staged(
    analysis: Callable[..., Path], night: Path,
) -> None:
    root = analysis(_SPEC)
    closed = root / "data/survey/night/sub"
    closed.mkdir(parents=True)
    closed.chmod(0o555)
    try:
        with pytest.raises(ProjectError, match=r"could not stage data/survey/night/sub/deep/"):
            register(root, str(night), "data/survey/night")
    finally:
        closed.chmod(0o755)
    assert dataset.status(root) == [("A ", "data/survey/night/.notes"),
                                    ("A ", "data/survey/night/raw.fits")]
