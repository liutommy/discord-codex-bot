"""The CLI version check: what counts as newer, and that all places of a pin move together."""

import json
import re
import shutil
from pathlib import Path

import pytest

from scripts import cli_versions

ROOT = Path(__file__).resolve().parents[1]
BUILD = "1234567890123456"


@pytest.fixture
def repo(tmp_path):
    for places in cli_versions.FILES.values():
        for file, _ in places:
            (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / file, tmp_path / file)
    return tmp_path


@pytest.fixture
def servers(monkeypatch):
    """The release servers, answering with the pinned versions until a test changes one."""
    pins = {key: cli_versions.pinned(ROOT, key) for key in cli_versions.FILES}

    def fetch(url: str) -> bytes:
        if url == cli_versions.CODEX_LATEST:
            return json.dumps({"version": pins["CODEX_VERSION"]}).encode()
        if url == cli_versions.GROK_STABLE:
            return pins["GROK_VERSION"].encode() + b"\n"
        arch = re.search(r"linux_(\w+)\.json", url)[1]
        release = pins.get(f"release_{arch}", pins["AGY_RELEASE"])
        file = pins.get("file", cli_versions.AGY_FILES[arch])
        link = cli_versions.AGY_URL.format(release=release, file=file)
        return json.dumps(
            {"version": "x", "url": link, "sha512": pins[f"AGY_SHA512_{arch.upper()}"]}
        ).encode()

    monkeypatch.setattr(cli_versions, "fetch", fetch)
    monkeypatch.setattr(cli_versions, "sha256_of", lambda url: ("a" if "x86" in url else "b") * 64)
    return pins


def test_nothing_to_do_when_the_pins_are_the_newest(repo, servers, capsys) -> None:
    before = (repo / "Dockerfile").read_text()
    assert cli_versions.main(["--write"], repo) == 0
    assert capsys.readouterr().out == "" and (repo / "Dockerfile").read_text() == before


def test_a_new_release_moves_every_place_and_its_checksums(repo, servers, capsys) -> None:
    servers |= {
        "CODEX_VERSION": "9.0.0",
        "GROK_VERSION": "9.0.1",
        "AGY_RELEASE": f"9.0.2-{BUILD}",
        "AGY_SHA512_AMD64": "c" * 128,
        "AGY_SHA512_ARM64": "d" * 128,
    }
    cli_versions.main(["--write"], repo)
    printed = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in printed] == ["codex", "grok", "agy"]
    for key, value in servers.items():
        if not key.startswith("GROK_SHA256"):
            assert cli_versions.pinned(repo, key) == value
    assert cli_versions.pinned(repo, "GROK_SHA256_AMD64") == "a" * 64
    assert cli_versions.pinned(repo, "GROK_SHA256_ARM64") == "b" * 64


def test_without_write_the_files_stay(repo, servers, capsys) -> None:
    old, servers["GROK_VERSION"] = servers["GROK_VERSION"], "9.0.1"
    cli_versions.main([], repo)
    assert capsys.readouterr().out == f"grok {old} 9.0.1\n"
    assert cli_versions.pinned(repo, "GROK_VERSION") == old


def test_a_release_taken_back_is_not_an_update(repo, servers, capsys) -> None:
    servers["CODEX_VERSION"] = "0.9.0"
    cli_versions.main(["--write"], repo)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("answer", ["1.0; rm -rf /", "<html>", "", "1.0\nRUN evil"])
def test_an_answer_that_is_no_version_never_reaches_a_file(repo, servers, answer) -> None:
    servers["GROK_VERSION"] = answer
    before = (repo / "xsearch/Dockerfile").read_text()
    with pytest.raises(ValueError):
        cli_versions.main(["--write"], repo)
    assert (repo / "xsearch/Dockerfile").read_text() == before


def test_manifests_that_disagree_are_refused(repo, servers) -> None:
    servers["release_arm64"] = f"9.0.3-{BUILD}"
    with pytest.raises(ValueError, match="different releases"):
        cli_versions.main([], repo)


def test_the_dockerfile_downloads_the_file_the_manifest_names(repo, servers) -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    url = cli_versions.AGY_URL.format(release="${AGY_RELEASE}", file="${file}")
    assert f'"{url}" -o /tmp/agy.tar.gz' in dockerfile
    assert 'echo "${sum}  /tmp/agy.tar.gz" | sha512sum -c -' in dockerfile
    for arch, file in cli_versions.AGY_FILES.items():
        assert f'{arch}) file={file} sum="${{AGY_SHA512_{arch.upper()}}}"' in dockerfile
    servers["file"] = "linux-new/agy.tar.gz"
    with pytest.raises(ValueError, match="unexpected Antigravity manifest"):
        cli_versions.main([], repo)


@pytest.mark.parametrize("checksum", ["x\nRUN evil", "", "a" * 127, "A" * 128])
def test_a_checksum_that_is_none_never_reaches_a_file(repo, servers, checksum) -> None:
    servers |= {"AGY_RELEASE": f"9.0.2-{BUILD}", "AGY_SHA512_ARM64": checksum}
    before = (repo / "Dockerfile").read_text()
    with pytest.raises(ValueError, match="unexpected Antigravity manifest"):
        cli_versions.main(["--write"], repo)
    assert (repo / "Dockerfile").read_text() == before


def test_the_same_version_built_again_is_an_update(repo, servers, capsys) -> None:
    old = servers["AGY_RELEASE"]
    servers["AGY_RELEASE"] = again = f"{old.partition('-')[0]}-1"
    cli_versions.main([], repo)
    assert capsys.readouterr().out == f"agy {old} {again}\n"


def test_a_failed_download_changes_no_file(repo, servers, monkeypatch) -> None:
    def gone(url: str) -> str:
        raise OSError("connection reset")

    monkeypatch.setattr(cli_versions, "sha256_of", gone)
    servers |= {"CODEX_VERSION": "9.0.0", "GROK_VERSION": "9.0.1"}
    before = (repo / "Dockerfile").read_text()
    with pytest.raises(OSError):
        cli_versions.main(["--write"], repo)
    assert (repo / "Dockerfile").read_text() == before
