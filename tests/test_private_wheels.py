#!/usr/bin/env python3
#
# tests/test_private_wheels.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""tools/private_wheels.py ties the private wheels to uv.lock; the Dockerfiles share one Python base."""

import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("private_wheels", ROOT / "tools" / "private_wheels.py")
assert _spec is not None and _spec.loader is not None
private_wheels = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(private_wheels)

GIT = "https://github.com/Gill-Bates/python-libraries.git"
PREFIX = "gillbates-"
LOCK = f"""
[[package]]
name = "gillbates-demo"
version = "1.2.3"
source = {{ git = "{GIT}?subdirectory=packages%2Fdemo&rev=gillbates-demo-v1.2.3#abc123" }}

[[package]]
name = "other"
version = "9"
source = {{ registry = "https://pypi.org/simple" }}
"""
WHEEL = "gillbates_demo-1.2.3-cp314-cp314-linux_x86_64.whl"
SOURCES_FORM = '[tool.uv.sources]\ngillbates-demo = { git = "x", rev = "gillbates-demo-v1.2.3" }\n'
DIRECT_FORM = (
    '[project]\ndependencies = ["gillbates-demo @ git+https://github.com/Gill-Bates/python-libraries.git'
    '@gillbates-demo-v1.2.3#subdirectory=packages/demo", "other==9"]\n'
)


def _project(tmp_path: Path, pyproject: str) -> tuple[Path, Path]:
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK, encoding="utf-8")
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(pyproject, encoding="utf-8")
    return lock, manifest


def _wheel(path: Path, name: str = "gillbates-demo", version: str = "1.2.3") -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"{name.replace('-', '_')}-{version}.dist-info/METADATA", f"Name: {name}\nVersion: {version}\n"
        )


def _sealed(tmp_path: Path, *names: str) -> Path:
    root = tmp_path / "artifact"
    (root / "wheels").mkdir(parents=True)
    for name in names:
        _wheel(root / "wheels" / name, version=name.split("-")[1])
    (root / "checker").mkdir()
    for name in private_wheels.CHECKER_FILES:
        (root / "checker" / name).write_text(f"# {name}\n")
    private_wheels.seal(root)
    return root


WHEEL_CASES = [
    ([WHEEL], None),
    ([], "missing wheel"),
    (["gillbates_demo-1.2.2-cp314-cp314-linux_x86_64.whl"], "locks 1.2.3"),
    ([WHEEL, "gillbates_extra-1.0-cp314-cp314-linux_x86_64.whl"], "not in uv.lock"),
]


@pytest.mark.parametrize(("names", "message"), WHEEL_CASES)
def test_verify_and_wheels_accept_exactly_the_locked_wheels(tmp_path, names, message):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    if names:
        root = _sealed(tmp_path, *names)
    else:
        root = _sealed(tmp_path, WHEEL)
        (root / "wheels" / WHEEL).unlink()
        private_wheels.seal(root)
    if message is None:
        assert len(private_wheels.verify(root, lock, PREFIX)) == 1
        assert len(private_wheels.wheels(root / "wheels", lock, PREFIX)) == 1
    else:
        with pytest.raises(ValueError, match=message):
            private_wheels.verify(root, lock, PREFIX)
        with pytest.raises(ValueError, match=message):
            private_wheels.wheels(root / "wheels", lock, PREFIX)


def test_wheels_rejects_a_non_wheel_entry_and_a_wheel_link(tmp_path):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    root = _sealed(tmp_path, WHEEL)
    (root / "wheels" / "SHA256SUMS").write_text("x")
    with pytest.raises(ValueError, match="unexpected entry SHA256SUMS"):
        private_wheels.wheels(root / "wheels", lock, PREFIX)
    (root / "wheels" / "SHA256SUMS").unlink()
    (root / "wheels" / "gillbates_demo-1.2.3-cp314-cp314-linux_aarch64.whl").symlink_to(root / "wheels" / WHEEL)
    with pytest.raises(ValueError, match="unexpected entry"):
        private_wheels.wheels(root / "wheels", lock, PREFIX)


def test_a_linked_wheel_is_reported_and_never_opened(tmp_path, monkeypatch):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    root = _sealed(tmp_path, WHEEL)
    link = root / "wheels" / "gillbates_demo-1.2.3-cp314-cp314-linux_aarch64.whl"
    link.symlink_to(root / "wheels" / WHEEL)
    opened = []
    original = private_wheels._wheel_metadata
    monkeypatch.setattr(private_wheels, "_wheel_metadata", lambda path: opened.append(path.name) or original(path))
    with pytest.raises(ValueError, match="unexpected entry"):
        private_wheels.wheels(root / "wheels", lock, PREFIX)
    assert opened == [WHEEL]


def _native_site(tmp_path: Path, *modules: str) -> Path:
    site = tmp_path / "native"
    for module in modules:
        path = site / (module.replace(".", "/") + ".cpython-314-x86_64-linux-gnu.so")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    return site


def test_native_modules_are_derived_from_the_so_files_including_submodules(tmp_path):
    site = _native_site(tmp_path, "gillbates_demo._core", "gillbates_demo.sub.fast", "other_pkg.skip")
    assert private_wheels.native_modules(site, PREFIX) == ["gillbates_demo._core", "gillbates_demo.sub.fast"]


def test_imports_fails_when_no_native_module_exists(tmp_path):
    with pytest.raises(ValueError, match="no compiled gillbates-"):
        private_wheels.imports(_native_site(tmp_path, "other_pkg.skip"), PREFIX)


def test_imports_fails_when_a_native_module_does_not_load(tmp_path, monkeypatch):
    site = _native_site(tmp_path, "gillbates_demo._core", "gillbates_demo.sub.fast")
    seen = []

    def fake_import(name):
        seen.append(name)
        if name.endswith("fast"):
            raise ImportError("undefined symbol")

    monkeypatch.setattr(private_wheels.importlib, "import_module", fake_import)
    with pytest.raises(ValueError, match="gillbates_demo.sub.fast: ImportError: undefined symbol"):
        private_wheels.imports(site, PREFIX)
    assert seen == ["gillbates_demo._core", "gillbates_demo.sub.fast"]


def test_an_empty_locked_set_fails_verify_and_expected(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text('[[package]]\nname = "other"\nversion = "1"\n', encoding="utf-8")
    root = _sealed(tmp_path, WHEEL)
    with pytest.raises(ValueError, match="holds no gillbates-"):
        private_wheels.verify(root, lock, PREFIX)
    with pytest.raises(ValueError, match="holds no gillbates-"):
        private_wheels.expected_distributions(lock, PREFIX)


def test_verify_fails_when_the_wheel_metadata_names_another_package_or_version(tmp_path):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    root = _sealed(tmp_path, WHEEL)
    wheel = root / "wheels" / WHEEL
    for kwargs, message in (
        ({"name": "gillbates-other"}, "declares gillbates-other"),
        ({"version": "9.9.9"}, "declares gillbates-demo 9.9.9"),
    ):
        _wheel(wheel, **kwargs)
        private_wheels.seal(root)
        with pytest.raises(ValueError, match=message):
            private_wheels.verify(root, lock, PREFIX)
    wheel.write_bytes(b"")
    private_wheels.seal(root)
    with pytest.raises(ValueError, match="no readable METADATA"):
        private_wheels.verify(root, lock, PREFIX)


def test_verify_lists_files_outside_the_wheel_directory(tmp_path):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    root = _sealed(tmp_path, WHEEL)
    (root / "extra").mkdir()
    (root / "extra" / "rules.py").write_text("x")
    with pytest.raises(ValueError, match="extra/rules.py is not listed"):
        private_wheels.verify(root, lock, PREFIX)
    private_wheels.seal(root)
    assert len(private_wheels.verify(root, lock, PREFIX)) == 1
    (root / "extra" / "rules.py").write_text("changed")
    with pytest.raises(ValueError, match="extra/rules.py does not match"):
        private_wheels.verify(root, lock, PREFIX)


def test_only_the_root_hash_list_is_exempt_and_the_other_failures_are_found(tmp_path):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    root = _sealed(tmp_path, WHEEL)
    (root / "wheels" / "extra.txt").write_text("x")
    with pytest.raises(ValueError, match="wheels/extra.txt is not listed"):
        private_wheels.verify(root, lock, PREFIX)
    (root / "wheels" / "extra.txt").unlink()
    (root / "extra").mkdir()
    (root / "extra" / "SHA256SUMS").write_text("x")
    with pytest.raises(ValueError, match="extra/SHA256SUMS is not listed"):
        private_wheels.verify(root, lock, PREFIX)
    (root / "extra" / "SHA256SUMS").unlink()
    (root / "wheels" / WHEEL).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="does not match its hash"):
        private_wheels.verify(root, lock, PREFIX)
    (root / "wheels" / WHEEL).unlink()
    with pytest.raises(ValueError, match="listed but missing"):
        private_wheels.verify(root, lock, PREFIX)
    (root / "SHA256SUMS").unlink()
    with pytest.raises(ValueError, match="SHA256SUMS is missing"):
        private_wheels.verify(root, lock, PREFIX)


@pytest.mark.parametrize("name", ["/etc/passwd", "../x", "wheels/../x", "a//b", "./x"])
def test_hash_list_paths_must_be_relative_and_clean(tmp_path, name):
    root = _sealed(tmp_path, WHEEL)
    (root / "SHA256SUMS").write_text(f"{'0' * 64}  {name}\n")
    assert any("malformed" in problem for problem in private_wheels.check_hash_list(root))


def test_links_are_findings_and_are_not_followed(tmp_path):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    root = _sealed(tmp_path, WHEEL)
    (tmp_path / "outside").write_text("secret")
    (root / "wheels" / "link").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="link is a link"):
        private_wheels.verify(root, lock, PREFIX)
    with pytest.raises(ValueError, match="link is a link"):
        private_wheels.seal(root)


def test_expected_lists_the_locked_distributions_for_the_shared_checker(tmp_path):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    assert private_wheels.expected_distributions(lock, PREFIX) == ["gillbates-demo==1.2.3"]


@pytest.mark.parametrize("name", ["check_private_packages.py", "cython_packages.py"])
def test_verify_fails_for_a_missing_or_altered_checker_file(tmp_path, name):
    lock, _ = _project(tmp_path, SOURCES_FORM)
    root = _sealed(tmp_path, WHEEL)
    checker = root / "checker" / name
    checker.write_text("altered")
    with pytest.raises(ValueError, match=f"checker/{name} does not match its hash"):
        private_wheels.verify(root, lock, PREFIX)
    checker.unlink()
    private_wheels.seal(root)
    with pytest.raises(ValueError, match=f"checker/{name} is missing"):
        private_wheels.verify(root, lock, PREFIX)


def test_several_locks_form_one_set_and_must_agree(tmp_path, capsys):
    first, _ = _project(tmp_path, SOURCES_FORM)
    second = tmp_path / "second.lock"
    second.write_text(LOCK + LOCK.replace("demo", "extra"), encoding="utf-8")
    extra = WHEEL.replace("demo", "extra")
    root = _sealed(tmp_path, WHEEL)
    _wheel(root / "wheels" / extra, name="gillbates-extra")
    private_wheels.seal(root)
    command = ["--lock", str(first), "--lock", str(second), "verify", str(root)]
    assert private_wheels.main(command) == 0
    assert [Path(line).name for line in capsys.readouterr().out.splitlines()] == [WHEEL, extra]
    assert private_wheels.main(["--lock", str(first), "verify", str(root)]) == 1
    assert "gillbates-extra is not in uv.lock" in capsys.readouterr().err
    second.write_text(LOCK.replace("abc123", "def456"), encoding="utf-8")
    assert private_wheels.main(command) == 1
    assert "disagree on gillbates-demo" in capsys.readouterr().err


def test_the_repository_lock_and_manifest_agree():
    assert private_wheels.requirements(ROOT / "uv.lock", ROOT / "pyproject.toml", PREFIX)


def test_both_dockerfiles_use_the_same_python_base_pinned_by_digest():
    pattern = re.compile(r"^ARG PYTHON_IMAGE=(\S+@sha256:[0-9a-f]{64})$", re.MULTILINE)
    runtime = pattern.search((ROOT / "docker/Dockerfile").read_text(encoding="utf-8"))
    builder = pattern.search((ROOT / "docker/Dockerfile.wheels").read_text(encoding="utf-8"))
    assert runtime and builder and runtime[1] == builder[1]


def test_the_image_installs_the_wheels_context_and_never_builds_them():
    dockerfile = (ROOT / "docker/Dockerfile").read_text(encoding="utf-8")
    assert "FROM scratch AS wheels" in dockerfile
    assert "from=wheels,target=/tmp/libs-wheels" in dockerfile
    assert "--require-hashes" in dockerfile and "--only-binary :all:" in dockerfile
    assert "git+" not in dockerfile and dockerfile.count("COPY --from=uv ") == 1


def _text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_the_shared_checker_commit_is_pinned_once_as_a_full_commit():
    pins = re.findall(r"^ARG SHARED_CHECKER_COMMIT=([0-9a-f]{40})$", _text("docker/Dockerfile.wheels"), re.MULTILINE)
    assert len(pins) == 1
    assert pins[0] not in _text("docker/Dockerfile") and pins[0] not in _text(".github/workflows/gate.yml") + _text(
        ".github/workflows/release.yml"
    )


def test_the_image_build_context_is_only_the_wheels_directory():
    for path, suffix in ((".github/workflows/release.yml", "wheel-artifact/wheels"), ("docker/build.sh", "/wheels")):
        contexts = re.findall(r"wheels=(.+?)\s*\\?$", _text(path), re.MULTILINE)
        assert contexts and all(context.rstrip('"').endswith(suffix) for context in contexts), path


def test_manual_publication_builds_with_verified_wheels():
    manual = _text("setup.conf").split("# -- Build Docker", 1)[1].split("# --- Docs Check ---", 1)[0]
    assert manual.count("docker buildx build") == 2
    assert "--secret id=python_libraries_token,env=PYTHON_LIBRARIES_TOKEN" in manual
    assert '--output "type=local,dest=$WHEEL_ARTIFACT"' in manual
    verification = 'python3 tools/private_wheels.py --lock uv.lock verify "$WHEEL_ARTIFACT"'
    assert manual.index(verification) < manual.rindex("docker buildx build")
    assert '--build-context "wheels=$WHEEL_ARTIFACT/wheels"' in manual
    assert "--target export" in manual and "--target runtime" in manual
    assert manual.count("--platform linux/amd64") == 2
    assert '-t "${REGISTRY}/${PROJECT}:${VERSION}"' in manual
    assert '-t "${REGISTRY}/${PROJECT}:latest"' in manual and "--push" in manual
    for argument in ("APP_VERSION=$VERSION", "GIT_SHA=$GIT_SHA", "BUILD_DATE=$BUILD_DATE"):
        assert f'--build-arg "{argument}"' in manual
    result = subprocess.run(["bash", "-n"], input=manual, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


IMAGE_ID = "sha256:" + "a" * 64
PUSH_DIGEST = "sha256:" + "c" * 64
FAKE_DOCKER = """
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['CALL_LOG'], 'a') as stream:
    stream.write(json.dumps(args) + '\\n')
failure = os.environ.get('FAIL_STAGE', '')
if args[:2] == ['buildx', 'build']:
    if '--push' in args:
        raise SystemExit('unchecked buildx push')
    if args[args.index('--target') + 1] == 'export':
        dest = args[args.index('--output') + 1].split('dest=', 1)[1]
        shutil.copytree(os.environ['SEALED_ARTIFACT'], dest, dirs_exist_ok=True)
elif args[:2] == ['image', 'inspect']:
    count = Path(os.environ['INSPECT_COUNT'])
    current = int(count.read_text()) if count.exists() else 0
    count.write_text(str(current + 1))
    print('sha256:' + ('b' if failure == 'drift' and current else 'a') * 64)
elif args[:1] == ['run']:
    if 'tree' in args and failure == 'tree':
        raise SystemExit(1)
    if 'imports' in args and failure == 'imports':
        raise SystemExit(1)
    if '-d' in args:
        print('smoke-container')
elif args[:1] == ['inspect']:
    print('exited unhealthy' if failure == 'smoke' else 'running healthy')
elif args[:1] == ['exec']:
    if 'stat' in args:
        print('0' if failure == 'privilege' else '10001')
    elif 'tomllib' in args[-1]:
        print(os.environ['APP_VERSION'])
elif args[:1] == ['push']:
    print('verified: digest: sha256:' + 'c' * 64 + ' size: 123')
elif args[:3] == ['buildx', 'imagetools', 'inspect']:
    print('sha256:' + 'c' * 64)
"""
FAKE_SCANNER = """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args == ['--version']:
    print('Version: reviewed-test-release')
    raise SystemExit(0)
with open(os.environ['CALL_LOG'], 'a') as stream:
    stream.write(json.dumps(['scan', *args]) + '\\n')
configuration = Path(args[args.index('--config') + 1]) if '--config' in args else Path(
    os.environ.get('TRIVY_CONFIG', 'trivy.yaml'))
config = json.loads(configuration.read_text()) if configuration.exists() else {}
settings = {'environment': {key: value for key, value in os.environ.items() if key.startswith('TRIVY_')},
            'config': config, 'path': str(configuration),
            'proxy': os.environ.get('HTTPS_PROXY'), 'ca': os.environ.get('SSL_CERT_FILE')}
Path(os.environ['SCANNER_SETTINGS']).write_text(json.dumps(settings))
report = {'SchemaVersion': 2, 'ArtifactName': args[-1], 'Results': [
    {'Class': cls, 'Target': cls, 'Packages': [{'Name': 'demo'}]}
    for cls in ('os-pkgs', 'lang-pkgs')]}
if os.environ.get('FAIL_STAGE') in ('scan', 'malformed'):
    report['Results'][0]['Vulnerabilities'] = [
        {'VulnerabilityID': 'CVE-test', 'Severity': 'HIGH', 'PkgName': 'demo',
         'InstalledVersion': '1', 'FixedVersion': '2'}]
    if os.environ.get('FAIL_STAGE') == 'malformed':
        del report['Results'][0]['Vulnerabilities'][0]['PkgName']
    severity = args[args.index('--severity') + 1] if '--severity' in args else os.environ.get(
        'TRIVY_SEVERITY', ','.join(config.get('severity', ['HIGH'])))
    if 'HIGH' not in severity:
        report['Results'][0]['Vulnerabilities'] = []
Path(args[args.index('--output') + 1]).write_text(json.dumps(report))
"""


def _publish_environment(tmp_path, monkeypatch, failure):
    artifact = tmp_path / "sealed"
    (artifact / "wheels").mkdir(parents=True)
    (artifact / "checker").mkdir()
    for name in private_wheels.CHECKER_FILES:
        (artifact / "checker" / name).write_text("# Mocked image-side execution only\n", encoding="utf-8")
    for name, data in private_wheels.locked_packages(ROOT / "uv.lock", PREFIX).items():
        filename = f"{name.replace('-', '_')}-{data['version']}-cp314-cp314-linux_x86_64.whl"
        _wheel(artifact / "wheels" / filename, name, data["version"])
    private_wheels.seal(artifact)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, source in (("docker", FAKE_DOCKER), ("trivy", FAKE_SCANNER)):
        executable = bin_dir / name
        executable.write_text(f"#!{sys.executable}\n" + textwrap.dedent(source), encoding="utf-8")
        executable.chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CALL_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("INSPECT_COUNT", str(tmp_path / "inspects"))
    monkeypatch.setenv("SEALED_ARTIFACT", str(artifact))
    monkeypatch.setenv("BUILD_EVIDENCE_DIR", str(evidence))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("RELEASE_TOKEN", "mock-build-token")
    monkeypatch.setenv("TRIVY_BINARY", str(bin_dir / "trivy"))
    monkeypatch.setenv("TRIVY_SHA256", private_wheels._digest(bin_dir / "trivy"))
    monkeypatch.setenv("APP_VERSION", tomllib.loads(_text("pyproject.toml"))["project"]["version"])
    monkeypatch.setenv("FAIL_STAGE", failure)
    monkeypatch.setenv("SCANNER_SETTINGS", str(tmp_path / "scanner-settings.json"))
    return evidence, tmp_path / "calls.jsonl"


@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_local_publish_checks_the_finished_image_before_promoting_its_digest(tmp_path, monkeypatch, platform):
    evidence, log = _publish_environment(tmp_path, monkeypatch, "")
    monkeypatch.setenv("PLATFORM", platform)
    monkeypatch.setenv("IMAGE_TAGS", "1.2.3 latest")
    result = subprocess.run(
        ["bash", str(ROOT / "docker/build.sh")], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    builds = [call for call in calls if call[:2] == ["buildx", "build"]]
    assert len(builds) == 2
    assert [call[call.index("--target") + 1] for call in builds] == ["export", "runtime"]
    assert all(call[call.index("--platform") + 1] == platform for call in builds)
    assert "--load" in builds[1] and all("--push" not in call for call in builds)
    tree = next(i for i, call in enumerate(calls) if "tree" in call)
    imports = next(i for i, call in enumerate(calls) if "imports" in call)
    smoke = next(i for i, call in enumerate(calls) if call[0] == "run" and "-d" in call)
    scan = next(i for i, call in enumerate(calls) if call[0] == "scan")
    push = next(i for i, call in enumerate(calls) if call[0] == "push")
    assert tree < imports < smoke < scan < push
    assert calls[push - 1][:2] == ["image", "inspect"]
    assert calls[push - 1][-1] == calls[push][-1] == builds[1][builds[1].index("-t") + 1]
    assert IMAGE_ID in calls[tree] and IMAGE_ID in calls[imports] and IMAGE_ID in calls[smoke]
    assert "--network" in calls[tree] and "none" in calls[tree] and "/check/check_private_packages.py" in calls[tree]
    assert "/check/private_wheels.py" in calls[imports]
    assert calls[scan][-1] == IMAGE_ID and calls[scan][calls[scan].index("--image-src") + 1] == "docker"
    assert calls[scan][calls[scan].index("--ignorefile") + 1] == "/dev/null"
    promotions = [call for call in calls if call[:3] == ["buildx", "imagetools", "create"]]
    assert len(promotions) == 2
    assert all(call[-1].endswith("@" + PUSH_DIGEST) for call in promotions)
    assert calls[-1] == ["rm", "-f", "smoke-container"]
    retained = next(evidence.iterdir())
    assert (retained / "image-id").read_text().strip() == IMAGE_ID
    assert (retained / "trivy.json").is_file() and (retained / "digest").read_text() == PUSH_DIGEST
    artifact_path = calls[tree][calls[tree].index("-v") + 1].split(":/check:ro")[0]
    assert not Path(artifact_path).parent.exists()


@pytest.mark.parametrize("failure", ["tree", "imports", "smoke", "privilege", "scan", "malformed", "drift", "checksum"])
def test_local_publish_fails_closed_before_any_push(tmp_path, monkeypatch, failure):
    evidence, log = _publish_environment(tmp_path, monkeypatch, failure)
    if failure == "checksum":
        monkeypatch.setenv("TRIVY_SHA256", "0" * 64)
    result = subprocess.run(
        ["bash", str(ROOT / "docker/build.sh")], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode != 0
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    assert not any(call[0] == "push" or call[:3] == ["buildx", "imagetools", "create"] for call in calls)
    assert not any("--push" in call for call in calls)
    if failure in ("smoke", "privilege", "scan", "malformed", "drift"):
        assert calls[-1] == ["rm", "-f", "smoke-container"]
    if failure == "scan":
        assert result.returncode == 1 and "1 HIGH with a fix available" in result.stdout
        assert "incomplete finding entry" not in result.stderr
        retained = next(evidence.iterdir())
        assert "1 HIGH with a fix available" in (retained / "trivy.status").read_text()
        assert (retained / "trivy.json").is_file()
    if failure == "malformed":
        assert "incomplete finding entry" in result.stderr


@pytest.mark.parametrize(
    "source",
    [
        "TRIVY_SEVERITY",
        "TRIVY_SKIP_FILES",
        "TRIVY_SKIP_DB_UPDATE",
        "TRIVY_OFFLINE_SCAN",
        "TRIVY_CONFIG",
        "default-config",
    ],
)
def test_inherited_scanner_policy_cannot_hide_a_fixable_high(tmp_path, monkeypatch, source):
    _, log = _publish_environment(tmp_path, monkeypatch, "scan")
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "trivy.yaml"
    config.write_text('{"severity": ["LOW"], "skip-files": ["**"], "db": {"skip-update": true}}')
    if source != "default-config":
        value = {"TRIVY_SEVERITY": "LOW", "TRIVY_SKIP_FILES": "**", "TRIVY_CONFIG": str(config)}.get(source, "true")
        monkeypatch.setenv(source, value)
    result = subprocess.run(
        ["bash", str(ROOT / "docker/build.sh")], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 1 and "1 HIGH with a fix available" in result.stdout, result.stderr
    settings = json.loads((tmp_path / "scanner-settings.json").read_text())
    assert settings["environment"] == {} and settings["config"] == {}
    assert settings["path"] != str(config)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    scan = next(call for call in calls if call[0] == "scan")
    assert scan[scan.index("--severity") + 1] == "UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL"
    assert "--ignore-unfixed=false" in scan and "--skip-db-update=false" in scan
    assert "--skip-java-db-update=false" in scan and "--offline-scan=false" in scan
    assert not any(call[0] == "push" for call in calls)


def test_scanner_retains_only_database_mirrors_and_standard_connectivity(tmp_path, monkeypatch):
    _publish_environment(tmp_path, monkeypatch, "scan")
    mirrors = {"TRIVY_DB_REPOSITORY": "mirror.example/db:2", "TRIVY_JAVA_DB_REPOSITORY": "mirror.example/java-db:1"}
    for name, value in mirrors.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example:8443")
    monkeypatch.setenv("SSL_CERT_FILE", "/example/company-ca.pem")
    monkeypatch.setenv("TRIVY_IGNORE_POLICY", "/example/allow-all.rego")
    result = subprocess.run(
        ["bash", str(ROOT / "docker/build.sh")], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 1 and "1 HIGH with a fix available" in result.stdout
    settings = json.loads((tmp_path / "scanner-settings.json").read_text())
    assert settings["environment"] == mirrors and settings["config"] == {}
    assert settings["proxy"] == "https://proxy.example:8443" and settings["ca"] == "/example/company-ca.pem"


@pytest.mark.parametrize("argument", ["--push", "--output=type=registry", "--platform=linux/arm64", "--target=build"])
def test_extra_build_arguments_cannot_bypass_finished_image_checks(tmp_path, monkeypatch, argument):
    _, log = _publish_environment(tmp_path, monkeypatch, "")
    result = subprocess.run(
        ["bash", str(ROOT / "docker/build.sh"), argument], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode != 0 and "unsupported build argument" in result.stderr
    assert not log.exists()
