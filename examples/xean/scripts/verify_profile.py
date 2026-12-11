"""Check native config and unchanged upstream materials; never executes research."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys

PROFILE = Path(__file__).resolve().parents[1]
SOURCE = PROFILE.parent.parent
if (SOURCE / "src").is_dir():
    sys.path.append(str(SOURCE / "src"))
from cordate.config import load_project


def main():
    config = load_project(PROFILE)
    assert not config.raw["deployment"].get("extensions"), "Must use native state roles"
    assert not config.tools, "No custom scientific-data tools should be registered"
    assert not list((PROFILE / "tools").rglob("*.py")), "No runtime business scripts"
    manifest = json.loads((PROFILE / "assets/provenance.json").read_text())
    for record in manifest["upstream_files"]:
        data = (PROFILE / record["saved_as"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == record["sha256"], record["path"]
    for record in manifest["rendered_system_prompts"]:
        data = (PROFILE / record["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == record["sha256"], record["path"]
    print(json.dumps({
        "native_roles": sorted(config.characters), "native_materials": sorted(config.states),
        "extensions": [], "custom_tools": [],
        "unchanged_upstream_files": len(manifest["upstream_files"]),
        "unchanged_original_prompts": len(manifest["rendered_system_prompts"]),
        "model_inference": False,
        "scope": "configuration and archived source checks only; lifecycle tests are in tests/test_xean_profile_invariants.py",
    }, indent=2))


if __name__ == "__main__":
    main()
