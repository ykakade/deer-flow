"""Extension SBOMs: closure resolution, the syft boundary, and stored documents."""

from __future__ import annotations

import contextlib
import functools
import http.server
import json
import os
import shutil
import subprocess
import threading
import venv
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from support.fake_syft import FakeSyft

from deerflow.extensions import sbom
from deerflow.extensions.manager import ExtensionManager
from deerflow.extensions.sbom import SBOM_FILENAMES, SYFT_VERSION, SbomStore, installed_closure
from deerflow.tui.cli import main as deerflow_main

_skip_without_shebang = pytest.mark.skipif(os.name == "nt", reason="the fake syft executable relies on a POSIX shebang")


def _packages(path: Path) -> dict[str, str]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if "components" in document:
        purls = [component["purl"] for component in document["components"] if "purl" in component]
    else:
        purls = [ref["referenceLocator"] for package in document["packages"] for ref in package.get("externalRefs", ()) if ref["referenceType"] == "purl"]
    return dict(purl.removeprefix("pkg:pypi/").split("@", 1) for purl in purls)


class _Environment:
    """A real virtual environment whose installed metadata the test writes."""

    def __init__(self, directory: Path) -> None:
        venv.create(directory, with_pip=False)
        self.python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        probe = subprocess.run([str(self.python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], check=True, capture_output=True, text=True)
        self.site_packages = Path(probe.stdout.strip())

    def add(self, name: str, version: str = "1.0", *, requires: tuple[str, ...] = (), extras: tuple[str, ...] = (), direct_url: str | None = None) -> Path:
        directory = self.site_packages / f"{name.replace('-', '_')}-{version}.dist-info"
        directory.mkdir()
        lines = ["Metadata-Version: 2.4", f"Name: {name}", f"Version: {version}", *(f"Requires-Dist: {item}" for item in requires), *(f"Provides-Extra: {item}" for item in extras)]
        (directory / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (directory / "RECORD").write_text(f"{directory.name}/METADATA,,\n", encoding="utf-8")
        if direct_url is not None:
            (directory / "direct_url.json").write_text(json.dumps({"url": direct_url}), encoding="utf-8")
        return directory


@pytest.fixture
def environment(tmp_path: Path) -> _Environment:
    return _Environment(tmp_path / "environment")


@pytest.fixture
def syft(tmp_path: Path, monkeypatch) -> FakeSyft:
    fake = FakeSyft(tmp_path / "syft-bin", SYFT_VERSION)
    monkeypatch.setenv(sbom.SYFT_PATH_ENV, str(fake.path))
    return fake


# --- Closure -----------------------------------------------------------------


def test_closure_follows_requirements_and_leaves_unrelated_packages_out(environment: _Environment) -> None:
    environment.add("demo-extension", requires=("Shared.Lib>=1", "leaf; python_version >= '3'"))
    environment.add("shared-lib", "2.1", requires=("leaf", "demo_extension"))
    environment.add("leaf")
    environment.add("core-only")

    closure = installed_closure(environment.python, "Demo_Extension")

    assert closure[0].name == "demo-extension"
    assert {(item.name, item.version) for item in closure} == {("demo-extension", "1.0"), ("shared-lib", "2.1"), ("leaf", "1.0")}


def test_closure_includes_an_optional_dependency_only_when_its_extra_is_requested(environment: _Environment) -> None:
    environment.add("demo-extension", requires=("client[fast]", "tracing; extra == 'trace'"), extras=("trace",))
    environment.add("client", requires=("speedups; extra == 'fast'", "docs-tool; extra == 'docs'"), extras=("fast", "docs"))
    environment.add("speedups")
    environment.add("tracing")

    assert {item.name for item in installed_closure(environment.python, "demo-extension")} == {"demo-extension", "client", "speedups"}
    assert "tracing" in {item.name for item in installed_closure(environment.python, "demo-extension", extras=("trace",))}


def test_closure_ignores_requirements_for_other_platforms(environment: _Environment) -> None:
    environment.add("demo-extension", requires=("absent; sys_platform == 'never'",))

    assert [item.name for item in installed_closure(environment.python, "demo-extension")] == ["demo-extension"]


def test_closure_rejects_an_environment_it_cannot_describe_completely(environment: _Environment) -> None:
    environment.add("demo-extension", requires=("absent",))

    with pytest.raises(ValueError, match="requires absent, which is not installed"):
        installed_closure(environment.python, "demo-extension")
    assert [item.name for item in installed_closure(environment.python, "demo-extension", excluded=("Absent",))] == ["demo-extension"]
    with pytest.raises(ValueError, match="'other-extension' is not installed"):
        installed_closure(environment.python, "other-extension")


# --- syft --------------------------------------------------------------------


@_skip_without_shebang
def test_generate_catalogs_only_the_closure_in_both_formats(environment: _Environment, syft: FakeSyft, tmp_path: Path) -> None:
    environment.add("demo-extension", "1.0+local.1", requires=("leaf",))
    environment.add("leaf")
    environment.add("core-only")
    store = SbomStore(tmp_path / "sboms", environment.python)

    written = store.generate("Demo.Extension", formats=tuple(SBOM_FILENAMES))

    assert [item.path for item in written] == [tmp_path / "sboms" / "demo-extension" / filename for filename in SBOM_FILENAMES.values()]
    assert {item.package_count for item in written} == {2}
    for item in written:
        assert set(_packages(item.path)) == {"demo-extension", "leaf"}
    for scan in syft.scans():
        assert scan["option"]["--source-name"] == "demo-extension"
        assert scan["option"]["--source-version"] == "1.0+local.1"


@_skip_without_shebang
def test_syft_never_sees_host_paths_or_operator_settings(environment: _Environment, syft: FakeSyft, tmp_path: Path, monkeypatch) -> None:
    local = environment.add("demo-extension", requires=("from-git",), direct_url="file:///home/operator/private/checkout")
    (local / "uv_cache.json").write_text('{"path": "/home/operator"}', encoding="utf-8")
    environment.add("from-git", direct_url="https://example.com/org/repo.git")
    monkeypatch.setenv("SYFT_ENRICH", "all")
    monkeypatch.setenv("HOME", str(tmp_path / "operator-home"))

    SbomStore(tmp_path / "sboms", environment.python).generate("demo-extension", formats=("cyclonedx-json",))

    (scan,) = syft.scans()
    assert set(scan["files"]) == {
        "demo_extension-1.0.dist-info/METADATA",
        "demo_extension-1.0.dist-info/RECORD",
        "from_git-1.0.dist-info/METADATA",
        "from_git-1.0.dist-info/RECORD",
        "from_git-1.0.dist-info/direct_url.json",
    }
    assert {name for name in scan["environment"] if name.startswith("SYFT_")} == {"SYFT_CHECK_FOR_APP_UPDATE"}
    assert scan["environment"]["SYFT_CHECK_FOR_APP_UPDATE"] == "false"
    assert scan["environment"]["HOME"] == scan["environment"]["XDG_CONFIG_HOME"] == scan["cwd"]
    assert scan["cwd"] != str(tmp_path / "operator-home")
    assert (local / "direct_url.json").is_file(), "staging must not change the installed environment"


@_skip_without_shebang
@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ({"version": "0.0.1"}, "is 0.0.1"),
        ({"fail": ["demo-extension"]}, "syft failed: simulated syft failure"),
        ({"stdout": "not json"}, "invalid spdx-json document"),
        ({"stdout": "{}"}, "invalid spdx-json document"),
        ({"omit": ["leaf"]}, "omitted installed packages from the SBOM: leaf 1.0"),
    ],
)
def test_a_failed_generation_keeps_the_previous_document(environment: _Environment, syft: FakeSyft, tmp_path: Path, fault: dict, message: str) -> None:
    environment.add("demo-extension", requires=("leaf",))
    environment.add("leaf")
    store = SbomStore(tmp_path / "sboms", environment.python)
    (previous,) = store.generate("demo-extension", formats=("spdx-json",))
    content = previous.path.read_bytes()

    syft.control(**fault)
    with pytest.raises(RuntimeError, match=message):
        store.generate("demo-extension", formats=("spdx-json",))

    assert previous.path.read_bytes() == content
    assert [entry.name for entry in previous.path.parent.iterdir()] == [previous.path.name]


def test_a_missing_syft_is_reported_with_the_required_version(environment: _Environment, tmp_path: Path, monkeypatch) -> None:
    environment.add("demo-extension")
    monkeypatch.setenv(sbom.SYFT_PATH_ENV, str(tmp_path / "absent"))

    with pytest.raises(RuntimeError, match=f"syft {SYFT_VERSION} is required"):
        SbomStore(tmp_path / "sboms", environment.python).generate("demo-extension", formats=("cyclonedx-json",))


def _real_syft() -> str | None:
    executable = shutil.which("syft")
    if executable is None:
        return None
    completed = subprocess.run([executable, "version", "-o", "json"], check=False, capture_output=True, text=True)
    return executable if completed.returncode == 0 and json.loads(completed.stdout)["version"] == SYFT_VERSION else None


@pytest.mark.skipif(_real_syft() is None, reason=f"syft {SYFT_VERSION} is not installed on this host")
def test_the_pinned_syft_accepts_the_invocation_and_documents_the_closure(environment: _Environment, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(sbom.SYFT_PATH_ENV, _real_syft() or "")
    environment.add("Demo_Extension", "1.0+local.1", requires=("leaf",), direct_url="file:///home/operator/private/checkout")
    environment.add("leaf", "2.0.dev0")

    cyclonedx, spdx = SbomStore(tmp_path / "sboms", environment.python).generate("demo-extension", formats=("cyclonedx-json", "spdx-json"))

    document = json.loads(cyclonedx.path.read_text(encoding="utf-8"))
    assert document["bomFormat"] == "CycloneDX"
    assert document["metadata"]["component"]["name"] == "Demo_Extension"
    assert [(tool["name"], tool["version"]) for tool in document["metadata"]["tools"]["components"]] == [("syft", SYFT_VERSION)]
    assert any("leaf" in target for edge in document["dependencies"] for target in edge.get("dependsOn", ()))
    document = json.loads(spdx.path.read_text(encoding="utf-8"))
    assert f"Tool: syft-{SYFT_VERSION}" in document["creationInfo"]["creators"]
    for item in (cyclonedx, spdx):
        content = item.path.read_text(encoding="utf-8")
        assert "operator" not in content
        assert str(tmp_path) not in content


# --- Manager and CLI ---------------------------------------------------------


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, _format: str, *args: object) -> None:
        return


class _PackageIndex:
    """A loopback simple index, so uv really resolves without a public network."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def publish(self, name: str, version: str, *, requires: tuple[str, ...] = (), extras: tuple[str, ...] = (), extension: bool = False) -> None:
        module = name.replace("-", "_")
        project = self.directory / name
        project.mkdir(parents=True, exist_ok=True)
        info = f"{module}-{version}.dist-info"
        metadata = ["Metadata-Version: 2.4", f"Name: {name}", f"Version: {version}", *(f"Requires-Dist: {item}" for item in requires), *(f"Provides-Extra: {item}" for item in extras)]
        files = {
            f"{module}/__init__.py": "def install(registry, config):\n    return None\n",
            f"{info}/METADATA": "\n".join(metadata) + "\n",
            f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        if extension:
            files[f"{info}/entry_points.txt"] = f"[deerflow.extensions]\n{module} = {module}:install\n"
        files[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in (*files, f"{info}/RECORD"))
        with zipfile.ZipFile(project / f"{module}-{version}-py3-none-any.whl", "w") as archive:
            for path, content in files.items():
                archive.writestr(path, content)
        links = "".join(f'<a href="{wheel.name}">{wheel.name}</a>' for wheel in sorted(project.glob("*.whl")))
        (project / "index.html").write_text(f"<!doctype html><html><body>{links}</body></html>", encoding="utf-8")


@contextlib.contextmanager
def _served(directory: Path) -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def index(tmp_path: Path, monkeypatch) -> Iterator[_PackageIndex]:
    directory = tmp_path / "index"
    directory.mkdir()
    with _served(directory) as url:
        monkeypatch.setenv("UV_DEFAULT_INDEX", url)
        monkeypatch.delenv("UV_INDEX", raising=False)
        monkeypatch.delenv("UV_EXTRA_INDEX_URL", raising=False)
        monkeypatch.setenv("UV_NO_CACHE", "1")
        yield _PackageIndex(directory)


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "deer-flow"
    backend = root / "backend"
    backend.mkdir(parents=True)
    (backend / "pyproject.toml").write_text(
        '[project]\nname = "sbom-test-host"\nversion = "0.0.0"\nrequires-python = ">=3.12"\ndependencies = []\n\n[dependency-groups]\nextensions = []\n\n[tool.uv]\ndefault-groups = ["extensions"]\n',
        encoding="utf-8",
    )
    (root / "config.yaml").write_text("config_version: 1\n", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(root))
    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.delenv("DEER_FLOW_HOME", raising=False)
    return root


def _stored(checkout: Path) -> dict[str, dict[str, str]]:
    root = checkout / "backend" / ".deer-flow" / "extension-sboms"
    return {path.relative_to(root).as_posix(): _packages(path) for path in sorted(root.rglob("*.json"))}


@_skip_without_shebang
def test_stored_sboms_follow_every_change_to_the_shared_environment(checkout: Path, index: _PackageIndex, syft: FakeSyft) -> None:
    index.publish("shared-lib", "1.0")
    index.publish("tracing", "1.0")
    index.publish("first-extension", "1.0", requires=("shared-lib", "tracing; extra == 'trace'"), extras=("trace",), extension=True)
    manager = ExtensionManager(checkout)

    installed = manager.install("first-extension[trace]==1.0", yes=True)
    manager.generate_sbom("first_extension", sbom_format="spdx-json")

    first = {"first-extension": "1.0", "shared-lib": "1.0", "tracing": "1.0"}
    assert installed.sbom_errors == ()
    assert _stored(checkout) == {"first-extension/sbom.cyclonedx.json": first, "first-extension/sbom.spdx.json": first}

    # The second extension moves the dependency they share.
    index.publish("shared-lib", "2.0")
    index.publish("second-extension", "1.0", requires=("shared-lib>=2",), extension=True)
    manager.install("second-extension==1.0", yes=True)

    first["shared-lib"] = "2.0"
    second = {"second-extension/sbom.cyclonedx.json": {"second-extension": "1.0", "shared-lib": "2.0"}}
    assert _stored(checkout) == {"first-extension/sbom.cyclonedx.json": first, "first-extension/sbom.spdx.json": first, **second}

    manager.remove("first_extension")
    assert _stored(checkout) == second


@_skip_without_shebang
def test_a_dependency_the_project_excludes_does_not_block_the_sbom(checkout: Path, index: _PackageIndex, syft: FakeSyft) -> None:
    with (checkout / "backend" / "pyproject.toml").open("a", encoding="utf-8") as project:
        project.write('exclude-dependencies = ["vulnerable-lib"]\n')
    index.publish("vulnerable-lib", "1.0")
    index.publish("demo-extension", "1.0", requires=("vulnerable-lib",), extension=True)

    installed = ExtensionManager(checkout).install("demo-extension==1.0", yes=True)

    assert installed.sbom_errors == ()
    assert _stored(checkout) == {"demo-extension/sbom.cyclonedx.json": {"demo-extension": "1.0"}}


@_skip_without_shebang
def test_a_syft_failure_keeps_the_upgrade_and_drops_the_outdated_document(checkout: Path, index: _PackageIndex, syft: FakeSyft, capsys) -> None:
    index.publish("demo-extension", "1.0", extension=True)
    index.publish("demo-extension", "2.0", extension=True)
    assert deerflow_main(["extensions", "install", "demo-extension==1.0", "--yes"]) == 0
    stored = checkout / "backend" / ".deer-flow" / "extension-sboms" / "demo-extension" / "sbom.cyclonedx.json"
    assert f"Wrote {stored} (1 packages)." in capsys.readouterr().out

    syft.control(fail=["demo-extension"])
    assert deerflow_main(["extensions", "upgrade", "demo-extension==2.0", "--yes"]) == 0

    captured = capsys.readouterr()
    assert "Upgraded demo_extension" in captured.out
    assert "simulated syft failure" in captured.err
    assert len(syft.scans()) == 2
    assert _stored(checkout) == {}
    (plugin,) = yaml.safe_load((checkout / "config.yaml").read_text(encoding="utf-8"))["plugins"]
    assert plugin["enabled"] is True
    assert "demo-extension==2.0" in (checkout / "backend" / "pyproject.toml").read_text(encoding="utf-8")


@_skip_without_shebang
def test_cli_writes_the_requested_format_below_the_runtime_home(checkout: Path, syft: FakeSyft, tmp_path: Path, monkeypatch, capsys) -> None:
    environment = _Environment(checkout / "backend" / ".venv")
    environment.add("demo-extension")
    plugins = [{"name": "demo", "package": "demo-extension", "use": "demo:install", "enabled": False}, {"use": "handwritten:install"}]
    (checkout / "config.yaml").write_text(yaml.safe_dump({"plugins": plugins}), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DEER_FLOW_EXTENSION_NAME", "demo")

    assert deerflow_main(["extensions", "sbom", "--name-env", "ignored", "--format", "spdx-json"]) == 0
    path = tmp_path / "home" / "extension-sboms" / "demo-extension" / "sbom.spdx.json"
    assert capsys.readouterr().out == f"Wrote {path} (1 packages).\n"
    assert _packages(path) == {"demo-extension": "1.0"}

    assert deerflow_main(["extensions", "sbom", "handwritten:install"]) == 1
    assert "has no managed package metadata" in capsys.readouterr().err
