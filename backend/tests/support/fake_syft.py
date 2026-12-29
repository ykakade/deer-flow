"""A stand-in for the syft executable at the process boundary.

It catalogs the staged ``*.dist-info`` directories like syft's installed-package
cataloger, records each invocation, and takes faults from ``control.json`` next
to it, so tests drive DeerFlow's real subprocess path without the binary.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from email.parser import HeaderParser
from pathlib import Path
from typing import Any
from urllib.parse import quote


class FakeSyft:
    def __init__(self, directory: Path, version: str) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.path = directory / "syft"
        self.path.write_text(f"#!{sys.executable}\n{Path(__file__).read_text(encoding='utf-8')}", encoding="utf-8")
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)
        self.control(version=version)

    def control(self, **settings: Any) -> None:
        path = self.directory / "control.json"
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        path.write_text(json.dumps({**current, **settings}), encoding="utf-8")

    def scans(self) -> list[dict[str, Any]]:
        path = self.directory / "scans.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def main() -> int:
    directory = Path(__file__).resolve().parent
    control = json.loads((directory / "control.json").read_text(encoding="utf-8"))
    arguments = sys.argv[1:]
    if arguments[0] == "version":
        print(json.dumps({"application": "syft", "version": control["version"]}))
        return 0

    option = {name: arguments[arguments.index(name) + 1] for name in ("--source-name", "--source-version", "--output", "--override-default-catalogers")}
    staged = Path(arguments[1].removeprefix("dir:"))
    with (directory / "scans.jsonl").open("a", encoding="utf-8") as log:
        record = {
            "option": option,
            "cwd": os.getcwd(),
            "environment": dict(os.environ),
            "files": {path.relative_to(staged).as_posix(): path.read_text(encoding="utf-8") for path in sorted(staged.rglob("*")) if path.is_file()},
        }
        log.write(json.dumps(record) + "\n")
    if option["--source-name"] in control.get("fail", ()):
        print("cataloging\nsimulated syft failure", file=sys.stderr)
        return 1
    if "stdout" in control:
        print(control["stdout"])
        return 0

    purls = []
    for metadata in sorted(staged.glob("*.dist-info/METADATA")):
        headers = HeaderParser().parsestr(metadata.read_text(encoding="utf-8"))
        if headers["Name"] not in control.get("omit", ()):
            purls.append(f"pkg:pypi/{headers['Name'].lower()}@{quote(headers['Version'])}")
    if option["--output"] == "cyclonedx-json":
        document: dict[str, Any] = {"bomFormat": "CycloneDX", "components": [{"type": "library", "purl": purl} for purl in purls] + [{"type": "file", "name": "/RECORD"}]}
    else:
        document = {"spdxVersion": "SPDX-2.3", "packages": [{"externalRefs": [{"referenceType": "purl", "referenceLocator": purl}]} for purl in purls] + [{"name": "root"}]}
    print(json.dumps(document))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
