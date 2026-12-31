"""Host capability registration using real credentials and persistent storage."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from cordate.auth import Auth, token_hash
from cordate.errors import ResearchError
from cordate.state import SQLiteStore
from cordate.util import canonical_json


class HostCapabilityRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        directory = Path(self.temp.name)
        self.store = SQLiteStore(directory / "state.sqlite3")
        self.auth = Auth(self.store, directory / "auth")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_terminal_tool_and_separate_system_capabilities_accept_boolean_values(self):
        for terminal in (False, True):
            for separate in (False, True):
                with self.subTest(
                    end_on_tool=terminal, separate_system_prompt=separate
                ):
                    capabilities = {
                        "tools": True,
                        "end_on_tool": terminal,
                        "separate_system_prompt": separate,
                    }
                    registered = self.auth.issue_host(
                        "fixture-controller", "fixture-model", capabilities
                    )
                    identity = self.auth.authenticate(registered["token"], "host")
                    self.assertEqual(registered["host_id"], identity["host_id"])
                    self.assertIs(terminal, identity["capabilities"]["end_on_tool"])
                    self.assertIs(
                        separate, identity["capabilities"]["separate_system_prompt"]
                    )
                    self.assertEqual(
                        ["fixture-model"], identity["capabilities"]["models"]
                    )
                    self.assertEqual(
                        {
                            "model": "fixture-model",
                            "source": "host:fixture-controller",
                            "selection": "registered_host",
                        },
                        identity["model_admission"],
                    )

    def test_host_capabilities_cannot_inject_a_model_admission(self):
        with self.assertRaises(ResearchError) as caught:
            self.auth.issue_host(
                "fixture-controller",
                "fixture-model",
                {
                    "model_admission": {
                        "model": "other-model",
                        "source": "other",
                        "selection": "provider_catalog",
                    }
                },
            )
        self.assertEqual("invalid_capabilities", caught.exception.code)
        self.assertFalse(self.store.list_local("auth_host"))

    def test_new_capabilities_reject_non_boolean_values_without_issuing_credentials(
        self,
    ):
        for name in ("end_on_tool", "separate_system_prompt", "conversation_messages"):
            for value in (None, 0, 1, "true", [], {}):
                with self.subTest(capability=name, value=value):
                    with self.assertRaises(ResearchError) as caught:
                        self.auth.issue_host(
                            "fixture-controller", "fixture-model", {name: value}
                        )
                    self.assertEqual("invalid_capabilities", caught.exception.code)
        self.assertFalse(self.store.list_local("auth_host"))

    def test_conversation_message_capability_is_saved_in_host_identity(self):
        for supported in (False, True):
            registered = self.auth.issue_host(
                "meeting-controller",
                "fixture-model",
                {"conversation_messages": supported},
            )
            identity = self.auth.authenticate(registered["token"], "host")
            self.assertIs(supported, identity["capabilities"]["conversation_messages"])

    def test_host_environment_capability_is_boolean_and_persisted(self):
        for supported in (False, True):
            registered = self.auth.issue_host(
                "host-controller", "fixture-model", {"host_environment": supported}
            )
            identity = self.auth.authenticate(registered["token"], "host")
            self.assertIs(supported, identity["capabilities"]["host_environment"])
        with self.assertRaises(ResearchError) as caught:
            self.auth.issue_host("bad-controller", "fixture-model", {"host_environment": "yes"})
        self.assertEqual("invalid_capabilities", caught.exception.code)

    def test_unknown_capability_remains_rejected(self):
        with self.assertRaises(ResearchError) as caught:
            self.auth.issue_host(
                "fixture-controller", "fixture-model", {"allow_arbitrary_tools": True}
            )
        self.assertEqual("invalid_capabilities", caught.exception.code)
        self.assertFalse(self.store.list_local("auth_host"))

    def test_existing_execution_credentials_stay_bound_across_upgrade_and_retirement(self):
        host = self.auth.issue_host("first", "fixture-model", {"instant_message":True})
        other = self.auth.issue_host("second", "fixture-model", {})
        tokens = [self.auth.issue_execution("target", host["host_id"]) for _ in range(2)]
        local_token = self.auth.issue_execution("local-run")
        other_token = self.auth.issue_execution("unrelated", other["host_id"])
        for execution in ("target", "unrelated", "local-run"):
            self.store.put_local("mcp_sessions", execution, {"execution_id":execution})
        with self.store.transaction():
            self.store.db.execute("DROP INDEX active_auth_host_id")
            self.store.db.execute("DROP INDEX auth_host_history_id")
            self.store.db.execute("DROP INDEX local_execution_access")
        path = self.store.path
        self.store.close()
        self.store = SQLiteStore(path)
        self.auth = Auth(self.store, path.parent / "auth")

        for token in tokens:
            self.assertEqual("target", self.auth.authenticate(token, "execution")["execution_id"])
        self.assertTrue(self.store.has_active_auth_host(host["host_id"], instant_message=True))
        self.assertFalse(self.store.has_active_auth_host(other["host_id"], instant_message=True))
        self.auth.revoke_host(host["host_id"])
        self.assertFalse(self.store.has_active_auth_host(host["host_id"], instant_message=True))
        for owner in (host["host_id"], "host_missing"):
            with self.assertRaises(ResearchError) as caught:
                self.auth.authenticate(self.auth.issue_execution("unbound", owner), "execution")
            self.assertEqual("unauthorized", caught.exception.code)
        rotated = self.auth.rotate_host(host["host_id"])
        self.assertEqual(host["host_id"], self.auth.authenticate(rotated["token"], "host")["host_id"])
        for token in tokens:
            with self.assertRaises(ResearchError) as caught:
                self.auth.authenticate(token, "execution")
            self.assertEqual("unauthorized", caught.exception.code)

        current = self.auth.issue_execution("target", host["host_id"])
        self.store.retire_execution_access("target")
        with self.assertRaises(ResearchError) as caught:
            self.auth.authenticate(current, "execution")
        self.assertEqual("unauthorized", caught.exception.code)
        self.assertIsNone(self.store.get_local("mcp_sessions", "target"))
        self.assertEqual("local-run", self.auth.authenticate(local_token, "execution")["execution_id"])
        self.assertEqual("unrelated", self.auth.authenticate(other_token, "execution")["execution_id"])
        self.assertIsNotNone(self.store.get_local("mcp_sessions", "unrelated"))

        self.store.put_local("executions", "unrelated", {"status":"finished"})
        self.store.put_local("executions", "local-run", {"status":"running"})
        self.store.retire_execution_access()
        self.assertIsNone(self.store.get_local("mcp_sessions", "unrelated"))
        self.assertIsNotNone(self.store.get_local("mcp_sessions", "local-run"))

    def test_execution_authorization_and_cleanup_skip_unrelated_credentials(self):
        host = self.auth.issue_host("active", "fixture-model", {})
        token = self.auth.issue_execution("active", host["host_id"])
        db = self.store.db

        def vm_batches(operation):
            batches = 0

            def count():
                nonlocal batches
                batches += 1
                return 0

            db.set_progress_handler(count, 100)
            try:
                operation()
            finally:
                db.set_progress_handler(None, 0)
            return batches

        def authenticate():
            self.assertEqual("active", self.auth.authenticate(token, "execution")["execution_id"])

        def retire():
            self.store.retire_execution_access("another-run")

        empty = [vm_batches(operation) for operation in (authenticate, retire)]
        rows = {
            "auth_host":{"host_id":host["host_id"], "revoked":True},
            "auth_execution":{"execution_id":"long-running-execution"},
            "mcp_sessions":{"execution_id":"long-running-execution"},
        }
        with self.store.transaction():
            for namespace, value in rows.items():
                raw = canonical_json(value)
                db.executemany("INSERT INTO local VALUES(?,?,?)", ((namespace, str(i), raw) for i in range(4096)))
        for initial, operation in zip(empty, (authenticate, retire)):
            with self.subTest(operation=operation.__name__):
                self.assertLessEqual(vm_batches(operation), initial + 2)

    def test_rotation_removes_only_sessions_bound_to_revoked_execution_credentials(self):
        host = self.auth.issue_host("rotated", "fixture-model", {})
        other = self.auth.issue_host("other", "fixture-model", {})
        protected = {}
        for owner in (other["host_id"], "local"):
            token = self.auth.issue_execution("running", owner)
            protected[owner] = token
            self.store.put_local("mcp_sessions", owner, {
                "execution_id":"running", "token_hash":token_hash(token),
            })
        for number in range(5):
            with self.subTest(rotation=number):
                token = self.auth.issue_execution("running", host["host_id"])
                self.store.put_local("mcp_sessions", "rotating", {
                    "execution_id":"running", "token_hash":token_hash(token),
                })
                replacement = self.auth.rotate_host(host["host_id"])
                self.assertEqual(host["host_id"], replacement["host_id"])
                self.assertIsNone(self.store.get_local("mcp_sessions", "rotating"))
                with self.assertRaises(ResearchError) as denied:
                    self.auth.authenticate(token, "execution")
                self.assertEqual("unauthorized", denied.exception.code)
                for owner, existing in protected.items():
                    self.assertEqual(owner, self.auth.authenticate(existing, "execution")["owner"])
                    self.assertIsNotNone(self.store.get_local("mcp_sessions", owner))
        self.assertEqual({token_hash(token) for token in protected.values()},
                         self.store.list_local("auth_execution").keys())

    def test_legacy_revoked_session_cleanup_and_migration_marker_roll_back_together(self):
        host = self.auth.issue_host("recoverable", "fixture-model", {})
        old = self.auth.issue_execution("running", host["host_id"])
        active = self.auth.issue_execution("running", host["host_id"])
        old_hash, active_hash = token_hash(old), token_hash(active)
        previous = self.store.get_local("auth_execution", old_hash)
        self.store.put_local("auth_execution", old_hash, {**previous, "revoked":True})
        self.store.put_local("mcp_sessions", "old", {"execution_id":"running", "token_hash":old_hash})
        self.store.put_local("mcp_sessions", "active", {"execution_id":"running", "token_hash":active_hash})
        with self.assertRaisesRegex(RuntimeError, "interrupt"), self.store.transaction():
            self.store.retire_execution_access()
            raise RuntimeError("interrupt")
        self.assertIsNotNone(self.store.get_local("mcp_sessions", "old"))
        self.assertIsNotNone(self.store.get_local("auth_execution", old_hash))

        self.store.retire_execution_access()
        self.assertIsNone(self.store.get_local("mcp_sessions", "old"))
        self.assertIsNone(self.store.get_local("auth_execution", old_hash))
        self.assertIsNotNone(self.store.get_local("mcp_sessions", "active"))
        self.assertEqual("running", self.auth.authenticate(active, "execution")["execution_id"])

    def test_repeated_rotation_preserves_latest_capability_changes_and_removals(self):
        host_tokens = sorted((f"fixture-host-token-{index:02}" for index in range(4)), key=token_hash)
        with patch("cordate.auth.secrets.token_urlsafe", side_effect=host_tokens):
            first = self.auth.issue_host("controller", "fixture-model",
                                         {"instant_message":False, "resume_session":True})
            host_id = first["host_id"]
            second = self.auth.rotate_host(host_id)
            self.auth.update_host_capabilities(host_id, {"instant_message":True})
            third = self.auth.rotate_host(host_id)
            self.assertTrue(third["capabilities"]["instant_message"])
            self.assertNotIn("resume_session", third["capabilities"])

            self.auth.update_host_capabilities(host_id, {"conversation_messages":True})
            self.auth.revoke_host(host_id)
            latest = self.auth.rotate_host(host_id)
        for retired in (first, second, third):
            with self.assertRaises(ResearchError) as caught:
                self.auth.authenticate(retired["token"], "host")
            self.assertEqual("unauthorized", caught.exception.code)
        current = self.auth.authenticate(latest["token"], "host")
        self.assertEqual(host_id, current["host_id"])
        self.assertEqual({"conversation_messages":True, "models":["fixture-model"]}, current["capabilities"])

    def test_operator_rotation_serializes_with_a_capability_update(self):
        host = self.auth.issue_host("controller", "fixture-model", {"instant_message":False})
        host_id = host["host_id"]
        execution_token = self.auth.issue_execution("existing", host_id)
        validating, release, rotating, rotated = (Event() for _ in range(4))
        validate = self.auth._host_capabilities

        def hold_validation(model, capabilities):
            validating.set()
            if not release.wait(3):
                raise TimeoutError("capability update fixture was not released")
            return validate(model, capabilities)

        def rotate():
            rotating.set()
            try:
                return self.auth.rotate_host(host_id)
            finally:
                rotated.set()

        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(
            self.auth, "_host_capabilities", side_effect=hold_validation
        ):
            update = pool.submit(self.auth.update_host_capabilities, host_id, {"instant_message":True})
            try:
                self.assertTrue(validating.wait(2))
                rotation = pool.submit(rotate)
                self.assertTrue(rotating.wait(2))
                self.assertFalse(rotated.wait(.1))
            finally:
                release.set()
            update.result(timeout=2)
            newest = rotation.result(timeout=2)
        self.assertTrue(newest["capabilities"]["instant_message"])
        for token, scope in ((host["token"], "host"), (execution_token, "execution")):
            with self.assertRaises(ResearchError) as caught:
                self.auth.authenticate(token, scope)
            self.assertEqual("unauthorized", caught.exception.code)
