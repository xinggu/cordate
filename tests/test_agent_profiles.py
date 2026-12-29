import asyncio
import io
import json
import os
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import yaml

from cordate.app import Node
from cordate.config import agent_profiles, load_project
from cordate.config.sources import profile_library, template_directory
from cordate.errors import ResearchError
from cordate.scaffold import initialize_project
from cordate.web.server import create_app


class AgentProfileTests(unittest.IsolatedAsyncioTestCase):
    def test_default_model_preserves_restricted_inheritance_only_where_used(self):
        from cordate.config.runtime_defaults import change_runtime, keep_restricted_models
        groups = {"worker":{"character":"worker"}, "verification":{"character":"check"},
                  "fixed":{"character":"check","model":"other"}, "pinned_role":{"character":"pinned"},
                  "steps":{"character":"check","execution":{"flow":"fixed_flow"}},
                  "mixed":{"character":"check","execution":{"flow":"mixed_flow"}}}
        agent = {"deployment":{"defaults":{"model":"old"},"instance_groups":groups},
                 "model_policies":{"review":{"allowed_model_ids":["old","other","YOUR_MODEL_ID"]}}}
        roles = {"worker":{}, "check":{"model_policy":"review"}, "pinned":{"model_policy":"review","model":"other"}}
        flows = {"fixed_flow":{"steps":[{"model":"other"}]}, "mixed_flow":{"steps":[{"model":"other"},{}]}}
        self.assertEqual([],change_runtime(agent,{"model":"new"},bind_reserved=False))
        retained = keep_restricted_models(agent,roles,flows,"old","new")
        self.assertEqual({"verification","fixed","pinned_role","mixed"},set(retained))
        self.assertNotIn("model",groups["worker"])
        self.assertNotIn("model",groups["steps"])
        self.assertNotIn("model",groups["pinned_role"])
        self.assertEqual("old",groups["verification"]["model"])
        self.assertEqual("old",groups["mixed"]["model"])
        self.assertEqual("other",groups["fixed"]["model"])
        self.assertEqual(["old","other","YOUR_MODEL_ID"],agent["model_policies"]["review"]["allowed_model_ids"])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        context = patch.dict(os.environ, {"XDG_DATA_HOME":str(self.root/"data")})
        context.start()
        self.addCleanup(context.stop)

    def draft(self, base="blank"):
        view = agent_profiles.source_view(base)
        return {"request_id":uuid.uuid4().hex, "name":"Evidence method","base":base,"base_version":view["version"],
                "documents":{}}

    def test_english_identifiers_are_native_references_and_saved_editor_version_can_be_reused(self):
        data = self.draft()
        data.update(return_source=True,renames={"states":{"notes":"observations"},"characters":{"researcher":"experimenter"}})
        data["documents"]["prompts/researcher.md"] = "读取notes。state.get(material=notes)。保留 notes.tex。"
        first = agent_profiles.save_editor(data,None,None)
        view = first["source"]
        self.assertIn("states/observations.yaml",view["documents"])
        self.assertIn("observations",view["permissions"]["experimenter"])
        self.assertEqual("读取observations。state.get(material=observations)。保留 notes.tex。",view["documents"]["prompts/experimenter.md"])
        second = agent_profiles.save_editor({"request_id":uuid.uuid4().hex,"base":first["id"],"base_version":view["version"],
              "name":first["name"],"renames":{"states":{"observations":"measurements"}},"return_source":True},
              None,None,base=first["id"])
        self.assertEqual(first["id"],second["id"])
        self.assertNotIn("states/observations.yaml",second["source"]["documents"])
        self.assertIn("states/measurements.yaml",second["source"]["documents"])
        self.assertIn("读取measurements",second["source"]["documents"]["prompts/experimenter.md"])

    def test_identifiers_require_english_letters_and_digits(self):
        for invalid in ("实验员", "研究者_1", "café", "角色.one", "not an id"):
            data = self.draft()
            data["renames"] = {"characters": {"researcher": invalid}}
            with self.assertRaises(ResearchError) as caught:
                agent_profiles.save(data)
            self.assertEqual("characters.researcher.identifier", caught.exception.details["path"])

    def test_blank_optional_names_are_omitted_and_default_to_identifiers(self):
        source = agent_profiles.source_view("blank")["documents"]
        data = self.draft()
        data.update(preserve_labels=True, return_source=True, documents={
            "characters/researcher.yaml": {**source["characters/researcher.yaml"], "name": "   "},
            "states/notes.yaml": {**source["states/notes.yaml"], "name": ""},
            "flows/flow.yaml": {"name": " ", "steps": [
                {"id": "step_1", "name": "  ", "prompt": "prompts/researcher.md"},
            ]},
        })
        saved = agent_profiles.save_editor(data, None, None)
        docs = saved["source"]["documents"]
        self.assertNotIn("name", docs["characters/researcher.yaml"])
        self.assertNotIn("name", docs["states/notes.yaml"])
        self.assertNotIn("name", docs["flows/flow.yaml"])
        self.assertNotIn("name", docs["flows/flow.yaml"]["steps"][0])

    def test_editor_labels_are_independent_of_identifiers_and_references(self):
        data = self.draft()
        source = agent_profiles.source_view("blank")["documents"]
        role = {**source["characters/researcher.yaml"], "name": "Planner · 路线规划"}
        material = {**source["states/notes.yaml"], "name": "Proof notes / 证明记录"}
        data.update(preserve_labels=True, return_source=True, documents={
            "characters/researcher.yaml": role,
            "states/notes.yaml": material,
            "flows/review.yaml": {"name": "Review · 验收", "steps": [{"id": "check", "name": "Review the proof"}]},
            "prompts/researcher.md": "工具输入使用 material=notes。",
        })
        saved = agent_profiles.save_editor(data, None, None)
        view = saved["source"]["documents"]
        self.assertEqual(role["name"], view["characters/researcher.yaml"]["name"])
        self.assertEqual(material["name"], view["states/notes.yaml"]["name"])
        self.assertEqual("Review the proof", view["flows/review.yaml"]["steps"][0]["name"])
        self.assertIn("notes", saved["source"]["permissions"]["researcher"])

        update = self.draft(saved["id"])
        update.update(preserve_labels=True, return_source=True, renames={
            "states": {"notes": "proofs"}, "steps": {"review": {"check": "inspect"}},
        })
        revised = agent_profiles.save_editor(update, None, None, base=saved["id"])["source"]
        self.assertEqual(material["name"], revised["documents"]["states/proofs.yaml"]["name"])
        self.assertEqual({"id": "inspect", "name": "Review the proof"}, revised["documents"]["flows/review.yaml"]["steps"][0])
        self.assertIn("proofs", revised["permissions"]["researcher"])
        self.assertIn("material=proofs", revised["documents"]["prompts/researcher.md"])

    def test_invalid_rename_reports_the_specific_identifier(self):
        data = self.draft()
        data["renames"] = {"characters": {"researcher": "not an id"}}
        with self.assertRaises(ResearchError) as caught:
            agent_profiles.save(data)
        self.assertEqual("characters.researcher.identifier", caught.exception.details["path"])

    def test_ordinary_states_drop_legacy_edges_and_preserve_role_destinations(self):
        data = self.draft()
        docs = agent_profiles.source_view("blank")["documents"]
        material = docs["states/notes.yaml"]
        material.update(initial_status="new", status_values=["new","ready","done"],
                        status_transitions=[{"from":["new"],"to":"done"}])
        role = docs["characters/researcher.yaml"]
        role["permissions"] = {"read":{"notes":{}},"write":{"notes":{"actions":["set_status"],
                               "transitions":[{"from":["new"],"to":"done"},{"from":[],"to":"ready"}]}}}
        step = {"id":"review","permissions":{"write":{"notes":{"actions":["set_status"],"transitions":[]}}}}
        data["documents"] = {"states/notes.yaml":material,"characters/researcher.yaml":role,
                             "flows/review.yaml":{"steps":[step]}}
        saved = agent_profiles.save(data)
        native = agent_profiles.source_view(saved["id"])["documents"]
        self.assertNotIn("status_transitions",native["states/notes.yaml"])
        self.assertEqual({"actions":["set_status"],"statuses":["done"]},
                         native["characters/researcher.yaml"]["permissions"]["write"]["notes"])
        self.assertEqual([],native["flows/review.yaml"]["steps"][0]["permissions"]["write"]["notes"]["statuses"])

    def test_mailbox_yaml_preview_applies_form_permissions_and_preserves_mailbox_address(self):
        draft = self.draft()
        mailbox_path = "states/user_messages.yaml"
        role_path = "characters/researcher.yaml"
        draft["documents"][mailbox_path] = {
            "kind": "list",
            "scope": "node_private",
            "show_in_web": False,
            "domain_fields": {
                field: {"type": "string", "description": field, "required": True}
                for field in ("content", "target_instance_id", "target_node_id", "delivery_mode")
            },
        }
        draft["permissions"] = {"researcher": {"user_messages": {"read": True, "write": True}}}
        preview = agent_profiles.yaml_draft(draft, None)
        preview_role = yaml.safe_load(preview[role_path])
        preview_project = agent_profiles.save_editor({**draft, "return_source": True}, None, None)
        self.assertEqual(preview_role, preview_project["source"]["documents"][role_path])
        self.assertTrue(preview_project["source"]["permissions"]["researcher"]["user_messages"]["write"])

        # Save the result of an advanced YAML edit that replaces the form's grant.
        native = self.draft(preview_project["id"])
        native["return_source"] = True
        native["documents"][mailbox_path] = {**yaml.safe_load(preview[mailbox_path]), "name": "工作私信"}
        native["documents"][role_path] = {**preview_role, "permissions": {}, "permission_limits": {}, "tools": []}
        saved = agent_profiles.save_editor(native, None, None, base=preview_project["id"])
        self.assertEqual("工作私信", saved["source"]["documents"][mailbox_path]["name"])
        self.assertNotIn("states/工作私信.yaml", saved["source"]["documents"])
        self.assertFalse(saved["source"]["permissions"]["researcher"]["user_messages"]["write"])
        self.assertEqual([], saved["source"]["documents"][role_path]["tools"])

    def test_saved_prompt_includes_generated_sections_and_symbolic_trigger_input(self):
        draft = self.draft()
        manifest = agent_profiles.source_view("blank")["documents"]["agents.yaml"]
        manifest["deployment"]["instance_groups"] = {"review": {"character":"researcher","max_concurrent":1}}
        manifest["triggers"] = {"submit_review":{"material":"notes","roles":{"researcher":1}}}
        draft["documents"] = {"agents.yaml":manifest,"prompts/researcher.md":"核对材料，最后提交意见。",
                              "flows/independent_flow.yaml":{"steps":[{"id":"calculate","prompt":"prompts/calculate.md"}]},
                              "prompts/calculate.md":"逐项计算。"}
        saved = agent_profiles.save(draft)
        key = saved["id"]
        version = agent_profiles.source_view(key)["version"]
        with patch("cordate.state.StateService.trigger_input", side_effect=AssertionError("unexpected real task")):
            row = agent_profiles.prompt_previews(key,version,role="researcher")["item"]
        self.assertIn("## 材料目录",row["system_prompt"])
        self.assertIn("### notes",row["system_prompt"])
        self.assertIn("核对材料，最后提交意见。",row["system_prompt"])
        self.assertIn("〈任务编号〉",row["prompt"])
        self.assertIn("规则「submit_review」已触发",row["prompt"])
        self.assertIn("state.query",{t["name"] for t in row["tools"]})
        lone = agent_profiles.prompt_previews(key,version,flow="independent_flow",step="calculate")["item"]
        self.assertTrue(lone["unbound"])
        self.assertIn("运行时填入已确认的课题状态", lone["system_prompt"])
        self.assertIn("逐项计算。",lone["system_prompt"])
        agent_profiles.save_revision(key,{**self.draft(key),"documents":{"prompts/researcher.md":"新审核要求。"}})
        with self.assertRaises(ResearchError) as old:
            agent_profiles.prompt_previews(key,version,role="researcher")
        self.assertEqual("version_conflict",old.exception.code)
        new = agent_profiles.source_view(key)["version"]
        self.assertIn("新审核要求。",agent_profiles.prompt_previews(key,new,role="researcher")["item"]["system_prompt"])

    def test_library_dates_follow_edits_and_reset_for_copies_and_imports(self):
        first_time = "2026-04-01T02:00:00+00:00"
        edit_time = "2026-04-02T03:00:00+00:00"
        copy_time = "2026-04-03T04:00:00+00:00"
        with patch.object(agent_profiles, "utc_now", side_effect=[first_time, edit_time, copy_time, copy_time]):
            original = agent_profiles.save(self.draft())
            edit = self.draft(original["id"])
            revised = agent_profiles.save_revision(original["id"], edit)
            self.assertEqual(revised, agent_profiles.save_revision(original["id"], edit))
            copy = agent_profiles.save(self.draft(revised["id"]))
            imported = agent_profiles.import_archive(uuid.uuid4().hex, "Imported", agent_profiles.archive(copy["id"]))
        self.assertEqual((first_time,first_time),(original["created_at"],original["updated_at"]))
        self.assertEqual((first_time,edit_time),(revised["created_at"],revised["updated_at"]))
        for item in (copy, imported):
            self.assertEqual((copy_time,copy_time),(item["created_at"],item["updated_at"]))

        self.assertEqual(original["id"], revised["id"])
        profiles = {p["id"]:p for p in agent_profiles.catalog()["profiles"]}
        self.assertEqual(revised,profiles[revised["id"]])
        self.assertEqual(first_time,agent_profiles.save_revision(revised["id"], self.draft(revised["id"]))["created_at"])

    def test_legacy_layout_migrates_only_latest_to_a_real_folder(self):
        from datetime import datetime

        library = profile_library()
        original = agent_profiles.save(self.draft())
        previous = template_directory(original["id"])
        name = "数学短论文 · 简化（草案）"
        request = {**self.draft(), "name":name}
        first = agent_profiles.save(request)
        package = template_directory(first["id"])
        self.assertEqual(library/name, package)
        for directory, item in ((previous, original), (package, first)):
            path = directory / agent_profiles.METADATA
            metadata = json.loads(path.read_text())
            del metadata["profile"]["created_at"], metadata["profile"]["updated_at"]
            if item == first:
                metadata["previous"] = original["id"]
            path.write_text(json.dumps(metadata))
            seconds = datetime.fromisoformat(item["updated_at"]).timestamp()
            os.utime(path, (seconds, seconds))

        previous.rename(library / original["id"][5:])
        versions = library / ".versions"
        bucket = versions / first["id"][5:]
        bucket.mkdir(parents=True)
        archived = bucket / name
        package.rename(archived)
        if os.name != "nt":
            package.symlink_to(archived.relative_to(library), target_is_directory=True)

        (migrated,) = agent_profiles.catalog()["profiles"]
        self.assertEqual(first["id"], migrated["id"])
        self.assertEqual(original["created_at"], migrated["created_at"])
        self.assertEqual(package, template_directory(first["id"]))
        self.assertFalse(package.is_symlink())
        self.assertFalse(versions.exists())
        with self.assertRaises(ResearchError):
            template_directory(original["id"])

        archive = agent_profiles.archive(first["id"])
        second = agent_profiles.save_revision(first["id"],{**self.draft(first["id"]),"name":name})
        self.assertEqual(package, template_directory(second["id"]))
        self.assertEqual(first["id"], second["id"])
        third = agent_profiles.save_revision(second["id"],{**self.draft(second["id"]),"name":"新名字"})
        self.assertFalse((library/name).exists())
        self.assertEqual(library/"新名字", template_directory(third["id"]))
        self.assertEqual(migrated["created_at"],third["created_at"])
        self.assertFalse(versions.exists())

        another = agent_profiles.import_archive(uuid.uuid4().hex, "新名字", archive)
        self.assertTrue((library/"新名字（2）").samefile(template_directory(another["id"])))
        self.assertTrue((library/"新名字").samefile(template_directory(third["id"])))
        (library/"已有目录").mkdir()
        other = agent_profiles.save({**self.draft(),"name":"已有目录"})
        self.assertTrue((library/"已有目录（2）").samefile(template_directory(other["id"])))
        self.assertEqual([],list((library/"已有目录").iterdir()))
        unsafe = agent_profiles.save({**self.draft(),"name":"甲/乙:资料"})
        self.assertEqual("甲_乙_资料",template_directory(unsafe["id"]).name)

    async def test_saved_edits_replace_profile_and_preserve_existing_project(self):
        initial = agent_profiles.save(self.draft(), owner="node-a")
        base = initial["id"]
        project = initialize_project(self.root / "pinned-project", template=base)
        previous_prompt = project.read_text("prompts/researcher.md")
        edits = self.draft(base)
        edits["documents"]["prompts/researcher.md"] = "Inspect the edited source."
        with self.assertRaises(ResearchError):
            agent_profiles.save_revision(base, edits, scope="node-b")
        with self.assertRaises(ResearchError):
            agent_profiles.save_revision("research", self.draft("research"))
        competing = {**edits, "request_id":uuid.uuid4().hex}
        outcomes = await asyncio.gather(
            *(asyncio.to_thread(agent_profiles.save_revision, base, data, "node-a") for data in (edits, competing)),
            return_exceptions=True,
        )
        success = next(i for i, outcome in enumerate(outcomes) if isinstance(outcome,dict))
        winner = outcomes[success]
        saved_request = (edits,competing)[success]["request_id"]
        self.assertEqual("version_conflict", outcomes[1 - success].code)
        self.assertEqual(winner, agent_profiles.save_revision(base, (edits,competing)[success], scope="node-a"))
        self.assertEqual([winner], agent_profiles.catalog("node-a")["profiles"])
        self.assertEqual([], agent_profiles.catalog("node-b")["profiles"])
        saved_source = agent_profiles.source_view(winner["id"], "node-a")
        self.assertEqual(saved_request, saved_source["save_request_id"])
        self.assertEqual(edits["documents"]["prompts/researcher.md"],
                         saved_source["documents"]["prompts/researcher.md"])
        self.assertEqual(base, winner["id"])
        self.assertEqual(previous_prompt, load_project(project.root).read_text("prompts/researcher.md"))
        self.assertFalse((profile_library() / ".versions").exists())
        copy = agent_profiles.save(self.draft(winner["id"]), owner="node-a")
        self.assertNotIn("save_request_id", agent_profiles.source_view(copy["id"], "node-a"))
        self.assertEqual({winner["id"],copy["id"]}, {p["id"] for p in agent_profiles.catalog("node-a")["profiles"]})
        with self.assertRaisesRegex(ResearchError, "配置已更新"):
            agent_profiles.delete(base, "outdated", scope="node-a")
        self.assertEqual({"deleted":True}, agent_profiles.delete(base, winner["updated_at"], scope="node-a"))
        self.assertFalse((profile_library() / winner["name"]).exists())
        self.assertEqual(previous_prompt, load_project(project.root).read_text("prompts/researcher.md"))

    def test_failed_replacement_restores_the_previous_folder(self):
        profile = agent_profiles.save(self.draft())
        directory = template_directory(profile["id"])
        draft = {**self.draft(profile["id"]), "name":"Renamed"}
        rename = Path.rename

        def fail_install(source, target):
            if Path(target).name == "Renamed":
                raise OSError("interrupted install")
            return rename(source, target)

        with patch.object(Path, "rename", fail_install), self.assertRaisesRegex(OSError, "interrupted install"):
            agent_profiles.save_revision(profile["id"], draft)
        self.assertEqual([profile], agent_profiles.catalog()["profiles"])
        self.assertEqual(directory, template_directory(profile["id"]))
        self.assertFalse((profile_library() / ".replacing-profile").exists())

    def test_flow_library_copies_dependencies_maps_materials_and_respects_scope(self):
        from cordate.config import flow_library
        draft = self.draft()
        step = {"id":"write","prompt":"prompts/step.md","required_assets":["assets/input.txt"],
                "permissions":{"write":{"notes":{"actions":["append"]}}},"output_material":"notes"}
        draft["documents"].update({"flows/cycle.yaml":{"steps":[step, {"id":"review","input_from_step":"write"}]},
                                   "prompts/step.md":"Check assumptions"})
        draft["attachments"] = {"assets/input.txt":"YWJj"}
        saved = flow_library.save({**draft, "flow":"cycle"}, "node-a", "node-a")
        self.assertEqual(saved, flow_library.save({**draft, "flow":"cycle"}, "node-a", "node-a"))
        self.assertEqual([saved], flow_library.catalog(None))
        self.assertEqual([], flow_library.catalog("node-b"))
        with self.assertRaises(ResearchError):
            flow_library.copy_to_draft(saved["key"], draft, "node-b")
        target = self.draft()
        target["documents"].update({"flows/cycle.yaml":{"steps":[{"id":"original"}]},
                                    "states/log.yaml":{"kind":"list","domain_fields":{}},
                                    "prompts/step.md":"Keep existing prompt"})
        target["attachments"] = {"assets/input.txt":"eHl6"}
        copy = flow_library.copy_to_draft(saved["key"], {**target, "materials":{"notes":"log"}}, None)
        self.assertEqual("cycle_2", copy["flow"])
        target["documents"].update(copy["documents"])
        target["attachments"].update(copy["attachments"])
        profile = agent_profiles.save(target)
        config = initialize_project(self.root/"copied-flow", template=profile["id"], model="test")
        first = config.flows["cycle_2"]["steps"][0]
        self.assertEqual("log",first["output_material"])
        self.assertEqual(["log"],list(first["permissions"]["write"]))
        self.assertEqual("Check assumptions",config.read_text(first["prompt"]))
        self.assertEqual("Keep existing prompt",config.read_text("prompts/step.md"))
        self.assertEqual("abc",config.read_text(first["required_assets"][0]))
        self.assertEqual("xyz",config.read_text("assets/input.txt"))
        self.assertEqual("original",config.flows["cycle"]["steps"][0]["id"])
        self.assertEqual("write",config.flows["cycle_2"]["steps"][1]["input_from_step"])

    def test_attaching_a_reference_installs_the_reader_when_missing(self):
        source = agent_profiles._source("blank")
        self.assertNotIn("tools/read_asset.md", source)
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle,"w") as archive:
            for name,data in source.items():
                archive.writestr(name,data)
        base = agent_profiles.import_archive(uuid.uuid4().hex,"无预设工具",bundle.getvalue())["id"]
        view = agent_profiles.source_view(base)
        reader = view["asset_reader"]
        self.assertNotIn(reader,view["tools"])
        draft = self.draft(base)
        path = "characters/researcher.yaml"
        role = view["documents"][path]
        role.update(tools=[reader],reference_assets=["assets/note.txt"])
        draft.update(documents={path:role},attachments={"assets/note.txt":"YWJj"})
        profile = agent_profiles.save(draft)
        config = initialize_project(self.root/"with-reader",template=profile["id"],model="test")
        self.assertEqual("cordate_tools:read_asset",config.tools[reader]["implementation"])
        self.assertEqual([reader],config.characters["researcher"]["tools"])

    def test_design_copy_keeps_capacity_and_policy_without_project_route_overrides(self):
        template = template_directory("research")
        before = load_project(template)
        original = before.source_document("agents.yaml")
        draft = agent_profiles.source_view("research")["documents"]
        design = draft["agents.yaml"]
        self.assertNotIn("executors", design)
        self.assertNotIn("defaults", design["deployment"])
        self.assertEqual(original["model_policies"], design["model_policies"])
        self.assertEqual(2, original["deployment"]["instance_groups"]["research_codex"]["count"])
        group = design["deployment"]["instance_groups"]["research_codex"]
        self.assertEqual(2, group["count"])
        self.assertNotIn("model", group)
        self.assertNotIn("executor", group)
        self.assertEqual("gpt-6-sol", load_project(template).resolve("research_codex")["model"])

    def test_runtime_defaults_round_trip_and_independent_adoption(self):
        import yaml
        draft = self.draft()
        raw = agent_profiles.source_view("blank")["documents"]["agents.yaml"]
        raw["executors"] = {"my-codex":{"kind":"codex","command":"/private/test-command",
                                        "options":{"protocol":"app_server"}}}
        raw["deployment"]["defaults"] = {"executor":"my-codex","model":"test-model","reasoning_effort":"high"}
        raw["deployment"]["instance_groups"]["researcher"]["count"] = 3
        draft["documents"]["agents.yaml"] = raw
        saved = agent_profiles.save(draft)
        bundle = agent_profiles.archive(saved["id"])
        manifest = yaml.safe_load(zipfile.ZipFile(io.BytesIO(bundle)).read("agents.yaml"))
        self.assertNotIn("command",manifest["executors"]["my-codex"])
        copied = agent_profiles.import_archive(uuid.uuid4().hex,"导入默认值",bundle)
        expected = agent_profiles.profile_runtime_defaults(saved["id"])
        self.assertEqual(expected,agent_profiles.profile_runtime_defaults(copied["id"]))
        self.assertEqual({"researcher":{"count":3}},expected["groups"])
        adopted = initialize_project(self.root/"adopt",template=copied["id"],use_config_defaults=True)
        self.assertEqual(expected,agent_profiles.runtime_summary(adopted.source_document("agents.yaml")))
        self.assertEqual("high",adopted.resolve("researcher")["reasoning_effort"])
        self.assertEqual("test-model",adopted.resolve("researcher")["model"])

    def test_math_profile_tiers_survive_preview_copy_and_project_creation(self):
        from collections import Counter

        rosters = {
            "danus": {"workers": (3, "high"), "workers_xhigh": (4, "xhigh")},
            "pharos": {"workers": (3, "xhigh"), "workers_max": (4, "max")},
        }
        for key, roster in rosters.items():
            with self.subTest(profile=key):
                preview = agent_profiles.profile_runtime_defaults(key)
                self.assertEqual("gpt-6.2-astra", preview["model"])
                saved = agent_profiles.save(self.draft(key))
                copied = agent_profiles.import_archive(uuid.uuid4().hex, key + " 副本", agent_profiles.archive(saved["id"]))
                self.assertEqual(preview, agent_profiles.profile_runtime_defaults(copied["id"]))
                for group, (count, effort) in roster.items():
                    self.assertEqual({"count": count, "reasoning_effort": effort}, preview["groups"][group])
                if key == "pharos":
                    self.assertEqual({"count": 1, "reasoning_effort": "ultra"}, preview["groups"]["main"])
                for template in (key, copied["id"]):
                    config = initialize_project(self.root/template.replace(":", "-"), template=template, use_config_defaults=True)
                    totals = Counter()
                    for group_id, group in config.groups.items():
                        self.assertEqual("gpt-6.2-astra", config.resolve(group_id)["model"])
                        if group["character"] == "worker":
                            totals[config.resolve(group_id)["reasoning_effort"]] += group["count"]
                    self.assertEqual({effort: count for count, effort in roster.values()}, totals)
                    if key == "pharos":
                        self.assertEqual("ultra", config.resolve("main")["reasoning_effort"])
                        for group in ("verification", "helpers"):
                            self.assertEqual("max", config.resolve(group)["reasoning_effort"])

    async def test_one_profile_runs_in_two_independent_topics(self):
        draft = self.draft()
        draft["documents"]["prompts/researcher.md"] = "Check sources for the current task."
        saved, retry = await asyncio.gather(*(asyncio.to_thread(agent_profiles.save, draft) for _ in range(2)))
        self.assertEqual(saved, retry)
        self.assertTrue(saved["needs_model"])
        bundle = zipfile.ZipFile(io.BytesIO(agent_profiles.archive(saved["id"])))
        self.assertNotIn("project.yaml", bundle.namelist())
        self.assertIn("agents.yaml", bundle.namelist())
        self.assertNotIn(".cordate", " ".join(bundle.namelist()))
        unbound = initialize_project(self.root/"empty",template=saved["id"])
        self.assertIsNone(unbound.resolve("researcher")["model"])
        from cordate.spaces import load_spaces
        self.assertEqual("idle",load_spaces(self.root/"empty")["execution"]["mode"])
        projects = []
        for problem, model in (("first topic","model-a"),("second topic","model-b")):
            data = {"request_id":uuid.uuid4().hex,"name":problem,"problem":problem,"model":model}
            task = agent_profiles.create_task(saved["id"],data)
            self.assertEqual(task,agent_profiles.create_task(saved["id"],data))
            node = await Node(task["directory"],auto_drive=False).start()
            self.addAsyncCleanup(node.close)
            self.assertEqual(problem,node.config.problem)
            self.assertEqual(saved["name"],agent_profiles.active_profile(node.config)["name"])
            self.assertEqual(model,node.config.resolve("researcher")["model"])
            self.assertEqual("host",node.config.deployment["execution_source"])
            from cordate.spaces import location, profile_path
            project,space=location(node.root)
            self.assertTrue((profile_path(project,space)/"agents.yaml").is_file())
            self.assertTrue(node.store.path.is_relative_to(project/"research-state"/space))
            projects.append(node)
        receipt = await projects[0].state.call("append",{"material":"notes","entry":{"domain":{"body":"first only"}}},projects[0].operator())
        self.assertEqual("committed",receipt["status"])
        self.assertFalse(projects[1].store.list_records("notes"))
        self.assertFalse((template_directory(saved["id"])/"project.yaml").exists())

    async def test_invalid_draft_never_publishes_and_zip_preserves_complete_source(self):
        draft = self.draft("danus")
        draft["documents"]["flows/broken.yaml"] = {"steps":[]}
        with self.assertRaises(ResearchError):
            agent_profiles.save(draft)
        self.assertEqual([],agent_profiles.catalog()["profiles"])
        draft["documents"].clear()
        profile = agent_profiles.save(draft)
        original = load_project(template_directory("danus"))
        with zipfile.ZipFile(io.BytesIO(agent_profiles.archive(profile["id"]))) as bundle:
            for name in ["characters/permission-limits.json","prompts/native_main.md"]:
                self.assertEqual(original._files[name],bundle.read(name))
            self.assertFalse(bundle.read("assets/project/PROBLEM.md"))
        other = agent_profiles.import_archive(uuid.uuid4().hex,"imported",agent_profiles.archive(profile["id"]))
        project = initialize_project(self.root/"restored",template=other["id"],model="gpt-6-sol")
        self.assertEqual(set(original.tools),set(project.tools))
        self.assertEqual(original.characters["main"]["permissions"],project.characters["main"]["permissions"])
        self.assertEqual(set(original.states),set(project.states))
        self.assertEqual("",project.problem)
        bad=io.BytesIO()
        with zipfile.ZipFile(bad,"w") as bundle:
            bundle.writestr("../outside","invalid")
        with self.assertRaises(ResearchError):
            agent_profiles.import_archive(uuid.uuid4().hex,"invalid",bad.getvalue())

    async def test_remote_operator_access_and_isolated_catalog(self):
        config=initialize_project(self.root/"existing",template="demo")
        node=await Node(config.root,auto_drive=False).start()
        self.addAsyncCleanup(node.close)
        app=create_app(node,manage_lifecycle=False)
        headers={"Authorization":"Bearer "+node.auth.token_file.read_text().strip()}
        foreign=agent_profiles.save(self.draft(),owner="other-workbench")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://127.0.0.1:8765") as client:
            self.assertEqual(401,(await client.get("/api/agent-profiles")).status_code)
            r=await client.post("/api/agent-profiles",headers=headers,json=self.draft())
            self.assertEqual(200,r.status_code,r.text)
            owned=r.json()
            listing=(await client.get("/api/agent-profiles",headers=headers)).json()
            self.assertEqual([owned],listing["profiles"])
            self.assertFalse(listing["can_open_folders"])
            with patch("cordate.native_folders.open_folder") as opener:
                result = await client.post("/api/workbench/folders/open", headers=headers,
                                           json={"target":"agent_profile", "key":owned["id"]})
                self.assertEqual("forbidden", result.json()["error"]["code"])
                opener.assert_not_called()
            self.assertNotEqual(200,(await client.get("/api/agent-profiles/"+foreign["id"]+"/archive",headers=headers)).status_code)
            denied = await client.request("DELETE", "/api/agent-profiles/" + foreign["id"], headers=headers,
                                          json={"updated_at":foreign["updated_at"]})
            self.assertFalse(denied.is_success)
            removed = await client.request("DELETE", "/api/agent-profiles/" + owned["id"], headers=headers,
                                           json={"updated_at":owned["updated_at"]})
            self.assertEqual({"deleted":True}, removed.json())
            self.assertEqual([], (await client.get("/api/agent-profiles", headers=headers)).json()["profiles"])
            self.assertEqual(config.version,node.config.version)
        self.assertEqual([foreign], agent_profiles.catalog()["profiles"])
