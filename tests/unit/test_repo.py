"""L0 checks that need no build: manifest rules, version lockstep, licences, brand spelling."""
import importlib.util
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manifest_passes_the_strict_desktop_rules():
    manifest = json.loads((ROOT / "manifest.json").read_text())
    for key in ("name", "display_name", "description", "version", "entry_point", "repository"):
        assert isinstance(manifest.get(key), str) and manifest[key].strip(), key
    assert isinstance(manifest["env_vars"], list)
    assert manifest["name"] == "opencomputeruseagent" and manifest["name"] != "computercontroller"
    assert manifest["tools_count"] == 12
    assert (ROOT / manifest["entry_point"]).is_file()
    assert "copilot" not in manifest["display_name"].lower()
    spec = importlib.util.spec_from_file_location("extension_metadata", ROOT / "src/opencomputeruseagent/__init__.py")
    metadata = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(metadata)
    assert manifest["display_name"] == metadata.DISPLAY_NAME
    assert manifest["repository"] == "https://github.com/BaranziniLab/biorouter-open-computer-use"


def test_versions_agree():
    assert load("version").check() == []


def test_checkout_distinguishes_unreleased_source_from_tracked_bundle():
    source_version = json.loads((ROOT / "manifest.json").read_text())["version"]
    with zipfile.ZipFile(ROOT / "extensions/opencomputeruseagent.brxt") as bundle:
        release_version = json.loads(bundle.read("manifest.json"))["version"]
    readme = (ROOT / "README.md").read_text()
    source_notice = f"Version {source_version} is unreleased."
    if source_version != release_version:
        assert source_notice in readme
        assert f"The latest release and the bundle tracked here are {release_version}." in readme
    else:
        assert source_notice not in readme


def test_licences_and_notices_are_present():
    assert "Apache License" in (ROOT / "LICENSE").read_text()
    notice = (ROOT / "NOTICE").read_text()
    assert "Open Computer Use 1.1.5" in notice and "Cua Driver" in notice and "yabai" in notice
    assert "MIT License" in (ROOT / "vendor/open-computer-use/LICENSE").read_text()
    vendor_notice = (ROOT / "vendor/open-computer-use/NOTICE").read_text()
    assert "Cua AI" in vendor_notice and "Vikane" in vendor_notice
    provenance = (ROOT / "PROVENANCE.md").read_text()
    assert "Made by the Baranzini Lab (Wanjun Gu, UCSF)" in provenance
    assert "PROVENANCE.md" in load("build_brxt").TOP_FILES


def test_brand_spelling():
    assert load("check_brand").check_repo() == []


def test_pin_records_the_current_upstream_repository():
    pin = json.loads((ROOT / "vendor/open-computer-use/pin.json").read_text())
    assert pin["repository"] == "https://github.com/iFurySt/open-computer-use.git"
    assert pin["bundle_identifier"] == "edu.ucsf.baranzinilab.opencomputeruseagent"
    for prefix in ("org.biorouter.computer-use", "edu.ucsf.biorouter.", "com.electron.biorouter."):
        assert not pin["bundle_identifier"].startswith(prefix)
    assert not pin["app_name"].endswith("Copilot")
