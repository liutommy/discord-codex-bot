"""The agent CLIs the images pin: which versions, and what the newest ones are.

    python3 scripts/cli_versions.py           # prints the CLIs that have a newer release
    python3 scripts/cli_versions.py --write   # also writes versions and checksums into the files

One line per outdated CLI: `<name> <pinned> <newest>`. Standard library only, so that a host
without the project's environment can run it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODEX_LATEST = "https://registry.npmjs.org/@openai/codex/latest"
GROK_STABLE = "https://x.ai/cli/stable"
GROK_BINARY = "https://x.ai/cli/grok-{version}-linux-{build}"
AGY_MANIFEST = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
    "/manifests/linux_{arch}.json"
)
# The download as the Dockerfile spells it; a manifest that names another file is refused.
AGY_URL = "https://storage.googleapis.com/antigravity-public/antigravity-cli/{release}/{file}"
AGY_FILES = {
    "amd64": "linux-x64/cli_linux_x64.tar.gz",
    "arm64": "linux-arm/cli_linux_arm64.tar.gz",
}
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+(?:-[0-9]+)?")
# Every place a value is written, by Dockerfile argument: (file, pattern with the value as group 2).
FILES = {
    "CODEX_VERSION": (
        ("Dockerfile", r"(?m)^(ARG CODEX_VERSION=)(\S+)$"),
        ("compose.yaml", r"(\$\{CODEX_VERSION:-)([^}]+)(?=\})"),
        (".env.example", r"(?m)^(CODEX_VERSION=)(\S+)$"),
    ),
    "GROK_VERSION": (("xsearch/Dockerfile", r"(?m)^(ARG GROK_VERSION=)(\S+)$"),),
    "GROK_SHA256_AMD64": (("xsearch/Dockerfile", r"(?m)^(ARG GROK_SHA256_AMD64=)(\S+)$"),),
    "GROK_SHA256_ARM64": (("xsearch/Dockerfile", r"(?m)^(ARG GROK_SHA256_ARM64=)(\S+)$"),),
    "AGY_RELEASE": (("Dockerfile", r"(?m)^(ARG AGY_RELEASE=)(\S+)$"),),
    "AGY_SHA512_AMD64": (("Dockerfile", r"(?m)^(ARG AGY_SHA512_AMD64=)(\S+)$"),),
    "AGY_SHA512_ARM64": (("Dockerfile", r"(?m)^(ARG AGY_SHA512_ARM64=)(\S+)$"),),
}


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def sha256_of(url: str) -> str:
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as response:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def version(text: str) -> str:
    """A release name as the servers give it; anything else must not reach a Dockerfile."""
    if not VERSION.fullmatch(text := text.strip()):
        raise ValueError(f"not a version: {text[:80]!r}")
    return text


def order(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.split(r"[.-]", text))


def codex() -> dict[str, str]:
    return {"CODEX_VERSION": version(json.loads(fetch(CODEX_LATEST))["version"])}


def grok() -> dict[str, str]:
    return {"GROK_VERSION": version(fetch(GROK_STABLE).decode())}


def agy() -> dict[str, str]:
    values = {}
    for arch, file in AGY_FILES.items():
        manifest = json.loads(fetch(AGY_MANIFEST.format(arch=arch)))
        url = re.escape(AGY_URL).replace(r"\{release\}", "([0-9.]+-[0-9]+)")
        release = re.fullmatch(url.replace(r"\{file\}", re.escape(file)), manifest["url"])
        if release is None or not re.fullmatch(r"[0-9a-f]{128}", manifest["sha512"]):
            raise ValueError(f"unexpected Antigravity manifest for {arch}")
        if values.setdefault("AGY_RELEASE", version(release[1])) != release[1]:
            raise ValueError("the Antigravity manifests name different releases")
        values[f"AGY_SHA512_{arch.upper()}"] = manifest["sha512"]
    return values


def grok_checksums(release: str) -> dict[str, str]:
    """xAI publishes none, so these are of the files as downloaded now."""
    return {
        f"GROK_SHA256_{arch}": sha256_of(GROK_BINARY.format(version=release, build=build))
        for arch, build in (("AMD64", "x86_64"), ("ARM64", "aarch64"))
    }


CLIS = {
    "codex": ("CODEX_VERSION", codex),
    "grok": ("GROK_VERSION", grok),
    "agy": ("AGY_RELEASE", agy),
}


def pinned(root: Path, name: str) -> str:
    """The value of a pin; all its places must agree."""
    found = set()
    for file, pattern in FILES[name]:
        matches = re.findall(pattern, (root / file).read_text())
        if len(matches) != 1:
            raise ValueError(f"{name}: {len(matches)} places in {file}, expected 1")
        found.add(matches[0][1])
    if len(found) != 1:
        raise ValueError(f"{name}: the files disagree: {sorted(found)}")
    return found.pop()


def write(root: Path, values: dict[str, str]) -> None:
    for name, value in values.items():
        for file, pattern in FILES[name]:
            path = root / file
            text, count = re.subn(pattern, rf"\g<1>{value}", path.read_text())
            if count != 1:
                raise ValueError(f"{name}: {count} places in {file}, expected 1")
            path.write_text(text)


def outdated(root: Path) -> dict[str, tuple[str, str, dict[str, str]]]:
    """name -> (pinned, newest, values to write). An older "newest" is a release taken back."""
    found = {}
    for name, (key, newest) in CLIS.items():
        values, now = newest(), pinned(root, key)
        if order(values[key]) > order(now):
            found[name] = (now, values[key], values)
    return found


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="update the files")
    args = parser.parse_args(argv)
    for name, (now, newest, values) in outdated(root).items():
        if args.write:
            if name == "grok":
                values |= grok_checksums(newest)
            write(root, values)
        print(name, now, newest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
