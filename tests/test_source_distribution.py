import json
from pathlib import Path
import base64
import tomllib
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile


class SourceDistributionTests(unittest.TestCase):
    def test_only_cordate_entrypoints_are_published(self):
        root = Path(__file__).resolve().parents[1]
        core = tomllib.loads((root/"pyproject.toml").read_text())["project"]
        profiles = tomllib.loads((root/"profiles/pyproject.toml").read_text())["project"]
        self.assertEqual({"cordate":"cordate.cli:main"}, core["scripts"])
        self.assertEqual({"cordate.templates"}, set(profiles["entry-points"]))

    def test_archived_workspace_cannot_create_fresh_node_state(self):
        from cordate.app import Node
        from cordate.errors import ResearchError
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root/".research-agent").mkdir()
            with self.assertRaises(ResearchError) as rejected:
                Node(root)
            self.assertEqual("incompatible_workspace", rejected.exception.code)
            self.assertFalse((root/".cordate").exists())

    def test_invites_are_scoped_to_the_new_protocol(self):
        from cordate.network import join_token
        from cordate.errors import ResearchError
        body = {"project":"test", "issuer":"node", "secret":"a"*43, "route":{},
                "contact":{"public_key":"a"*64}}
        payload = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
        self.assertEqual(body, join_token.decode("cordate-join1." + payload))
        with self.assertRaises(ResearchError) as rejected:
            join_token.decode("rajoin1." + payload)
        self.assertEqual("invalid_join_token", rejected.exception.code)

    def test_plugin_launcher_keeps_its_executable_mode(self):
        root = Path(__file__).resolve().parents[1]
        launcher = "plugins/cordate-workbench/bin/start"
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/"source.zip"
            subprocess.run([sys.executable, str(root/"scripts/package_source.py"), "--output", str(output)],
                           capture_output=True, check=True)
            with zipfile.ZipFile(output) as archive:
                prefix = "cordate/"
                mode = archive.getinfo(prefix + launcher).external_attr >> 16
                self.assertTrue(stat.S_IMODE(mode) & stat.S_IXUSR)
                manifest = json.loads(archive.read(prefix + "source-manifest.json"))
                files = {entry["path"] for entry in manifest["files"]}
                self.assertIn(launcher, files)
                self.assertTrue({"README.md", "README.en.md", "docs/localization.md"} <= files)
