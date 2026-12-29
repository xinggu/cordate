"""CLI/scaffold integration without an account login or provider API call."""

from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
import yaml

from cordate.config.sources import local_directory
from cordate.cli import _secure_url, main, save_invitation
from cordate.config import load_project
from cordate.config.publication import merge_published_config
from cordate.errors import ResearchError
from cordate.network.security import (
    SigningKey,
    b64,
    create_invitation,
    create_publication,
)
from cordate.scaffold import initialize_project, join_project, write_private_json


class ScaffoldTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def error(self, code, function):
        with self.assertRaises(ResearchError) as caught:
            function()
        self.assertEqual(code, caught.exception.code, caught.exception.to_dict())

    def publication(
        self, *, endpoint_public=None, expires_at=None, extra_file=None, default_master=False, template="api"
    ):
        config = initialize_project(
            self.root / "publisher",
            template=template,
            model="explicit-model",
            participation="network",
            node_id="node-a",
        )
        if default_master:
            source = config.source_document("agents.yaml")
            source["project"].pop("master_node_id", None)
            (local_directory(config.root) / "agents.yaml").write_text(
                yaml.safe_dump(source, sort_keys=False), encoding="utf-8"
            )
            config = load_project(config.root)
        key = SigningKey()
        files = dict(config._files)
        if extra_file:
            files[extra_file] = b"Not a project category"
        bundle, encryption = create_publication(
            files, config.project_id, config.common_version, key
        )
        info = {
            "format": "cordate-join/1",
            "project_id": config.project_id,
            "publisher": key.public,
            "publication": bundle,
            "publication_md5": bundle["body"]["md5"],
            "publication_sha256": bundle["body"]["sha256"],
            "common_version": config.common_version,
            "encryption_key": b64(encryption),
            "invitation": create_invitation(
                key, config.project_id, "node-b", endpoint_public, expires_at=expires_at
            ),
            "peers": [
                {
                    "node_id": "node-a",
                    "contact": {
                        "endpoint_id": "test-contact",
                        "addresses": ["127.0.0.1:12345"],
                    },
                }
            ],
        }
        path = write_private_json(self.root / "join.json", info)
        return config, path, info

    def test_offline_join_preparation_leaves_time_admission_to_the_network(self):
        import time
        deadline = time.time() + 120
        _, invitation, _ = self.publication(expires_at=deadline)
        with patch("time.time",return_value=deadline+3600):
            joined = join_project(invitation,self.root/"ahead-clock",node_id="node-b",execution_source="host")
        self.assertEqual("node-b",joined.node_id)

    def test_danus_invite_preserves_all_research_assets(self):
        source, path, _ = self.publication(template="danus")
        joined = join_project(path, self.root / "joined", node_id="node-b")
        assets = {p: data for p, data in source._files.items() if p.startswith("assets/")}
        self.assertEqual(assets, {p: data for p, data in joined._files.items() if p.startswith("assets/")})

    def test_separate_topic_and_agent_settings(self):
        root = self.root / "split"
        config = initialize_project(root, template="aletheia", model="test-model")
        topic = config.source_document("project.yaml")
        self.assertNotIn("deployment", topic)
        self.assertFalse((local_directory(root) / "project.yaml").exists())
        agents = (local_directory(root) / "agents.yaml").read_bytes()
        self.assertTrue(config.groups)
        topic["problem"] = "Fresh question on the next cycle."
        (root / "project.yaml").write_text(yaml.safe_dump(topic))
        updated = load_project(root)
        self.assertEqual(agents, (local_directory(root) / "agents.yaml").read_bytes())
        self.assertIn(topic["problem"], updated.resolve("coordinator")["prompt"])
        self.assertNotIn(topic["problem"], updated.resolve("verifier")["prompt"])
        self.assertNotIn(topic["problem"], config.resolve("coordinator")["prompt"])

    def test_api_init_requires_explicit_model_and_clears_every_inherited_hard_limit(
        self,
    ):
        self.error(
            "model_required",
            lambda: initialize_project(self.root / "missing", template="api"),
        )
        self.assertFalse((self.root / "missing").exists())
        config = initialize_project(
            self.root / "api", template="api", model="actual-model"
        )
        self.assertEqual("configured_executor", config.deployment["execution_source"])
        self.assertEqual(
            ["actual-model"],
            config.raw["model_policies"]["reviewer_models"]["allowed_model_ids"],
        )
        self.assertIsNone(config.project["limits"].get("token_limit"))
        self.assertIsNone(config.project["limits"].get("execution_time_limit"))
        source = config.source_document("agents.yaml")
        self.assertNotIn("limits", source["project"])
        self.assertNotIn("participation", source["project"])
        self.assertNotIn("state_storage", source["deployment"])
        self.assertNotIn("state_directory", source["deployment"])
        self.assertNotIn("execution_source", source["deployment"])
        self.assertEqual(
            {"model": "actual-model", "executor": "pi"},
            source["deployment"]["defaults"],
        )
        for group in source["deployment"]["instance_groups"].values():
            self.assertNotIn("model", group)
            self.assertNotIn("executor", group)
            self.assertNotIn("limits", group)

        def check(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in {"token_limit", "execution_time_limit"}:
                        self.assertIsNone(item)
                    else:
                        check(item)
            elif isinstance(value, list):
                for item in value:
                    check(item)

        for value in (config.raw, config.characters, config.flows):
            check(value)
        for group in config.groups.values():
            self.assertEqual("pi", group["executor"])
            self.assertEqual("actual-model", group["model"])

    def test_bounded_research_template_is_preserved_and_lan_has_no_public_helpers(self):
        config = initialize_project(
            self.root / "research", model="actual-model", lan=True, executor="deepseek"
        )
        self.assertEqual("network", config.project["participation"])
        self.assertEqual(
            {"relay_profile": "disabled", "address_lookup": "disabled"},
            config.deployment["network"]["iroh"],
        )
        self.assertEqual(
            {"kind": "deepseek_harness"},
            config.source_document("agents.yaml")["executors"]["deepseek"],
        )
        self.assertEqual(
            12000,
            config.resolve("research_codex", "select")["limits"]["round"][
                "token_limit"
            ],
        )
        self.assertIn(
            "custom.read_asset",
            config.resolve("research_codex", "select")["tools_selections"][-1],
        )

    def test_unbounded_clears_only_resource_limits_and_preserves_business_fields(self):
        template = self.root / "source-template"
        from cordate.config.sources import template_directory
        import shutil
        shutil.copytree(template_directory("research"), template)
        initial = load_project(template)
        source = initial.source_document("agents.yaml")
        source["project"]["limits"] = {"token_limit": 900, "execution_time_limit": 20}
        business_schema = {
            "type": "object",
            "properties": {
                "token_limit": {"type": "integer"},
                "execution_time_limit": {"type": "number"},
            },
        }
        source["executors"]["own_api"] = {"kind":"custom_api"}
        source["executors"]["own_api"]["options"] = {
            "text": {"format": {"type": "json_schema", "schema": business_schema}}
        }
        (template / "agents.yaml").write_text(yaml.safe_dump(source), encoding="utf-8")
        role = initial.source_document("characters/researcher.yaml")
        role["limits"] = {"round": {"token_limit": 400, "on_limit": "resume_session"}}
        (template / "characters/researcher.yaml").write_text(
            yaml.safe_dump(role), encoding="utf-8"
        )
        state = initial.source_document("states/discussion.yaml")
        state["domain_fields"]["token_limit"] = {
            "type": "integer",
            "description": "A research measurement, not a budget.",
        }
        (template / "states/discussion.yaml").write_text(
            yaml.safe_dump(state), encoding="utf-8"
        )
        entry = SimpleNamespace(name="business_fixture", load=lambda: lambda: template)
        with patch(
            "cordate.config.sources.importlib.metadata.entry_points",
            return_value=[entry],
        ):
            config = initialize_project(
                self.root / "unbounded",
                template="business_fixture",
                model="actual-model",
                unbounded=True,
            )
        saved = config.source_document("agents.yaml")
        self.assertNotIn("limits", saved["project"])
        self.assertTrue(
            all(
                "limits" not in group
                for group in saved["deployment"]["instance_groups"].values()
            )
        )
        self.assertEqual(
            business_schema,
            saved["executors"]["own_api"]["options"]["text"]["format"]["schema"],
        )
        self.assertEqual(state, config.source_document("states/discussion.yaml"))
        self.assertEqual(
            {"round": {"on_limit": "resume_session"}},
            config.source_document("characters/researcher.yaml")["limits"],
        )
        flow = config.source_document("flows/research_cycle.yaml")
        self.assertNotIn("limits", flow)
        self.assertTrue(all("limits" not in step for step in flow["steps"]))

    def test_no_existing_file_is_overwritten_even_when_project_yaml_is_absent(self):
        destination = self.root / "existing"
        destination.mkdir()
        (destination / "keep.txt").write_text("Keep me")
        self.error(
            "destination_not_empty",
            lambda: initialize_project(destination, template="api", model="actual"),
        )
        self.assertEqual("Keep me", (destination / "keep.txt").read_text())

    def test_join_verifies_package_and_keeps_common_rules_while_localizing_node(self):
        original, invitation, info = self.publication()
        joined = join_project(
            invitation, self.root / "node-b", node_id="node-b", lan=True
        )
        self.assertEqual(original.common_version, joined.common_version)
        self.assertEqual(original.triggers, joined.triggers)
        source = joined.source_document("agents.yaml")
        self.assertNotIn("participation", source["project"])
        self.assertNotIn("transport", source["project"]["network"])
        self.assertNotIn("state_storage", source["deployment"])
        self.assertNotIn("state_directory", source["deployment"])
        self.assertNotIn("endpoint_key_ref", source["deployment"]["network"])
        self.assertEqual(
            ".cordate/join.json",
            source["deployment"]["network"]["join_info_file"],
        )
        for group in joined.groups.values():
            if joined.characters[group["character"]]["placement"] == "master_only":
                self.assertEqual(0, group.get("count", group.get("max_concurrent")))
        self.assertEqual("node-b", joined.node_id)
        self.assertEqual("host", joined.deployment["execution_source"])
        self.assertEqual(
            "disabled", joined.deployment["network"]["iroh"]["relay_profile"]
        )
        self.assertEqual(
            str(Path("research-state") / local_directory(joined.root).name), joined.deployment["state_storage"]["directory"]
        )
        for filename in ("join.json", "endpoint.key"):
            self.assertEqual(
                0o600,
                (joined.root / ".cordate" / filename).stat().st_mode & 0o777,
            )
        self.assertEqual(
            info, json.loads((joined.root / ".cordate/join.json").read_text())
        )
        self.assertTrue(
            all(
                name in {"agents.yaml", "project.yaml"}
                or name.split("/")[0]
                in {"states", "characters", "flows", "prompts", "assets", "tools"}
                for name in joined._files
            )
        )

    def test_join_rejects_checksum_mismatch_and_wrong_invited_identity(self):
        original, invitation, info = self.publication()
        info["publication_md5"] = "0" * 32
        invitation.write_text(json.dumps(info))
        self.error(
            "publication_checksum",
            lambda: join_project(invitation, self.root / "bad", node_id="node-b"),
        )
        self.assertFalse((self.root / "bad").exists())
        info["publication_md5"] = info["publication"]["body"]["md5"]
        invitation.write_text(json.dumps(info))
        self.error(
            "invalid_invitation",
            lambda: join_project(
                invitation, self.root / "wrong-node", node_id="node-c"
            ),
        )

    def test_publication_preserves_omitted_network_master_and_local_path_meaning(self):
        published, invitation, _ = self.publication(default_master=True)
        joined = join_project(invitation, self.root / "node-b", node_id="node-b")
        self.assertEqual("node-a", joined.project["master_node_id"])
        self.assertEqual(published.common_version, joined.common_version)
        source = joined.source_document("agents.yaml")
        self.assertNotIn("master_node_id", source["project"])
        source["executors"]["codex"]["command"] = "bin/local-codex"
        source["executors"]["own_api"] = {"kind":"custom_api"}
        source["executors"]["own_api"]["options"] = {
            "auth": {"type": "oauth", "token_file": ".cordate/oauth.json"}
        }
        (local_directory(joined.root) / "agents.yaml").write_text(
            yaml.safe_dump(source, sort_keys=False), encoding="utf-8"
        )
        local = load_project(joined.root)
        merged = merge_published_config(
            local, dict(published._files), self.root / "publication-cache"
        )
        saved = merged.source_document("agents.yaml")
        self.assertEqual(published.common_version, merged.common_version)
        self.assertEqual("node-a", merged.project["master_node_id"])
        self.assertNotIn("master_node_id", saved["project"])
        self.assertEqual(
            str(local.root / local.deployment["state_storage"]["directory"]),
            saved["deployment"]["state_directory"],
        )
        self.assertEqual(
            str(local.root / ".cordate/endpoint.key"),
            saved["deployment"]["network"]["endpoint_key_ref"],
        )
        self.assertEqual(
            str(local.root / ".cordate/join.json"),
            saved["deployment"]["network"]["join_info_file"],
        )
        self.assertEqual(
            str(local.root / "bin/local-codex"),
            saved["executors"]["codex"]["command"],
        )
        self.assertEqual(
            str(local.root / ".cordate/oauth.json"),
            saved["executors"]["own_api"]["options"]["auth"]["token_file"],
        )

    def test_signed_package_still_cannot_write_outside_seven_categories(self):
        _, invitation, _ = self.publication(extra_file="install.py")
        self.error(
            "publication_path",
            lambda: join_project(invitation, self.root / "bad", node_id="node-b"),
        )
        self.assertFalse((self.root / "bad").exists())

    def test_endpoint_bound_invitation_requires_the_matching_existing_key(self):
        key_file = self.root / "matching.key"
        key = SigningKey.load(key_file, create=True)
        _, invitation, _ = self.publication(endpoint_public=key.public)
        self.error(
            "invalid_invitation",
            lambda: join_project(invitation, self.root / "wrong-key", node_id="node-b"),
        )
        config = join_project(
            invitation, self.root / "right-key", node_id="node-b", endpoint_key=key_file
        )
        self.assertEqual(
            key.secret, (config.root / ".cordate/endpoint.key").read_bytes()
        )

    def test_join_cannot_relax_published_review_model_policy(self):
        _, invitation, _ = self.publication()
        self.error(
            "model_forbidden",
            lambda: join_project(
                invitation,
                self.root / "bad-model",
                node_id="node-b",
                model="not-approved",
            ),
        )
        self.assertFalse((self.root / "bad-model").exists())

    def test_cli_doctor_checks_actual_dsh_name(self):
        buffer = io.StringIO()
        with patch(
            "cordate.cli.shutil.which",
            side_effect=lambda name: "/bin/dsh" if name == "dsh" else None,
        ), contextlib.redirect_stdout(buffer):
            self.assertEqual(0, main(["doctor"]))
        result = json.loads(buffer.getvalue())
        self.assertTrue(result["binaries"]["dsh"])
        self.assertNotIn("deepseek-harness", result["binaries"])
        self.assertFalse(result["online_services_tested"])

        project = initialize_project(
            self.root / "harness", template="danus", executor="deepseek", model="test-model"
        )
        runtime = SimpleNamespace(resolve_bundled_launch_args=lambda: ("/sdk/runtime",))
        buffer = io.StringIO()
        with patch.dict("sys.modules", {"deepseek_harness_runtime": runtime}), patch(
            "cordate.cli.shutil.which",
            side_effect=lambda name: name if name == "/sdk/runtime" else None,
        ), contextlib.redirect_stdout(buffer):
            self.assertEqual(0, main(["doctor", str(project.root)]))
        result = json.loads(buffer.getvalue())
        self.assertFalse(result["binaries"]["dsh"])
        self.assertTrue(result["configured_commands"]["deepseek"]["available"])

    def test_login_and_accounts_use_sdk_without_printing_tokens(self):
        class FakeSIWC:
            def __init__(self, directory):
                pass

            async def login(self, **kwargs):
                return {
                    "account_id": "account",
                    "email": "researcher@example.test",
                    "credential_file": "private/account.json",
                    "access_token": "must-not-print",
                }

            def accounts(self):
                return [{"account_id": "account", "email": "researcher@example.test"}]

        with patch.dict(
            "sys.modules",
            {"cordate_executors.siwc": SimpleNamespace(SIWCAuth=FakeSIWC)},
        ):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(
                io.StringIO()
            ):
                self.assertEqual(
                    0, main(["login", "--directory", str(self.root / "accounts")])
                )
            self.assertNotIn("must-not-print", buffer.getvalue())
            self.assertEqual("account", json.loads(buffer.getvalue())["account_id"])
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                self.assertEqual(
                    0, main(["accounts", "--directory", str(self.root / "accounts")])
                )
            self.assertEqual(
                "account", json.loads(buffer.getvalue())["accounts"][0]["account_id"]
            )


class WorkbenchCommandTests(unittest.TestCase):
    def test_terminal_language_localizes_help_and_keeps_error_codes(self):
        for locale, help_text, message in (
            ("en", "Start the standalone local workbench", "--open-browser requires --developer."),
            ("zh-CN", "启动独立的本机工作台首页", "--open-browser 需要同时指定 --developer"),
        ):
            with self.subTest(locale=locale), patch.dict(os.environ, {"CORDATE_LANG": locale, "COLUMNS": "100"}):
                with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as exit:
                    main(["--help"])
                self.assertEqual(0, exit.exception.code)
                self.assertIn(help_text, out.getvalue())

                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(2, main(["workbench", "--open-browser"]))
                self.assertEqual({"error": {"code": "invalid_arguments", "message": message}}, json.loads(err.getvalue()))

    def test_repeated_launch_recognizes_only_the_standalone_workbench(self):
        from cordate.web.home import landing_page

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/" else 404)
                self.send_header("Content-Type", "text/html")
                if marker:
                    self.send_header("X-Cordate-Service", marker)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
            port = httpd.server_port
            thread = Thread(target=httpd.serve_forever)
            thread.start()
            try:
                for name, marker, body, expected in (
                    ("workbench", "workbench", b"", 0),
                    ("older workbench", None, '<html data-node="false"><head><title>Cordate 科研工作台</title>'.encode(), 0),
                    ("project node", None, landing_page(node=True).body, 2),
                    ("other service", None, b"<title>Another service</title>", 2),
                ):
                    with (
                        self.subTest(name),
                        contextlib.redirect_stdout(io.StringIO()) as out,
                        contextlib.redirect_stderr(io.StringIO()) as err,
                    ):
                        self.assertEqual(expected, main(["workbench", "--port", str(port)]))
                        if expected == 0:
                            self.assertIn("已在运行", out.getvalue())
                            self.assertIn(f"http://127.0.0.1:{port}/", out.getvalue())
                            self.assertEqual("", err.getvalue())
                        else:
                            self.assertEqual("port_busy", json.loads(err.getvalue())["error"]["code"])
                            self.assertEqual("", out.getvalue())
            finally:
                httpd.shutdown()
                thread.join()


class InviteTests(unittest.IsolatedAsyncioTestCase):
    async def test_invite_uses_operator_auth_and_writes_secret_file_without_echo(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = root / "operator.token"
            token.write_text("operator-secret\n")

            def request(request):
                self.assertEqual(
                    "Bearer operator-secret", request.headers["authorization"]
                )
                self.assertEqual("/api/network/invite", request.url.path)
                self.assertEqual("node-b", json.loads(request.content)["node_id"])
                return httpx.Response(
                    200,
                    json={
                        "format": "cordate-join/1",
                        "project_id": "p",
                        "publication": {},
                        "encryption_key": "never-print",
                    },
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(request)
            ) as client:
                result = await save_invitation(
                    "http://127.0.0.1:8765",
                    token,
                    root / "join.json",
                    node_id="node-b",
                    client=client,
                )
            self.assertNotIn("never-print", json.dumps(result))
            self.assertEqual(0o600, (root / "join.json").stat().st_mode & 0o777)
            self.assertEqual(
                "never-print",
                json.loads((root / "join.json").read_text())["encryption_key"],
            )

    async def test_control_bearers_never_use_public_plain_http_or_embedded_credentials(
        self,
    ):
        for url in (
            "http://example.test",
            "http://192.168.0.5:8765",
            "https://user:pass@example.test",
            "https://example.test?token=secret",
        ):
            with self.subTest(url=url), self.assertRaises(ResearchError):
                _secure_url(url)
        self.assertEqual("http://127.0.0.1:8765", _secure_url("http://127.0.0.1:8765/"))
        self.assertEqual(
            "https://research.example.test",
            _secure_url("https://research.example.test"),
        )


if __name__ == "__main__":
    unittest.main()
