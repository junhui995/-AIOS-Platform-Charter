# -*- coding: utf-8 -*-
"""flow_model / server 本地测试（不联网、不触碰生产）。

运行：
  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import flow_model as fm  # noqa: E402
import form_meta as fmeta  # noqa: E402
import server as srv  # noqa: E402
import sync_flows as sync  # noqa: E402

FLOWS = BASE / "data" / "flows"


def make_flow(nodes: dict, key="demo", name="演示流程"):
    return {"name": name, "key": key, "type": "flow", "nodeMap": nodes}


def ut(key, name, groups=None, nxt=None):
    return {
        "bpmnType": "bpmn:UserTask",
        "key": key,
        "name": name,
        "handlerGroups": groups if groups is not None else [{}],
        "nextPaths": [{"targetNodeKey": t} for t in (nxt or [])],
    }


def sf(key, s, t, **extra):
    return {"bpmnType": "bpmn:SequenceFlow", "key": key, "sourceNodeKey": s, "targetNodeKey": t, **extra}


class NormalizeSpecTests(unittest.TestCase):
    def test_user_string(self):
        s = fm.normalize_spec({"handlerIds": "1,2", "handlerNames": "张三,李四"})
        self.assertEqual(s["type"], "user")
        self.assertEqual(s["ids"], ["1", "2"])
        self.assertIn("张三", s["descriptor"])

    def test_user_legacy_list(self):
        s = fm.normalize_spec({"modelKey": "users", "handlerIds": [69]})
        self.assertEqual(s["type"], "user")
        self.assertEqual(s["ids"], ["69"])

    def test_creator_wins_over_leftover_fields(self):
        s = fm.normalize_spec(
            {
                "getHandlersMode": "creator",
                "handlerIds": "1",
                "handlerNames": "甲",
                "handlersFromScriptKey": "sponsor_department",
            }
        )
        self.assertEqual(s["type"], "creator")

    def test_script_params_named(self):
        g = {
            "getHandlersMode": "handlersFromScript",
            "handlerIds": "1826234085",
            "handlerNames": "季洪亮",
            "handlersFromScriptKey": "sector_jobs",
            "handlersFromScriptName": "流程(部门岗位)",
            "handlersFromScriptParamMap": {"pid_dept": 3, "pid_job": "5"},
            "handlersFromScriptInputParams": [
                {"id": "pid_dept", "key": "dept_id", "name": "部门id", "compo": {"type": "input-select"}},
                {"id": "pid_job", "key": "job_id", "name": "岗位id", "compo": {"type": "input-select"}},
            ],
        }
        s = fm.normalize_spec(g)
        self.assertEqual(s["type"], "script")
        self.assertEqual(s["params"][0]["key"], "dept_id")
        self.assertEqual(s["params"][0]["value"], 3)
        self.assertIn("脚本：流程(部门岗位)", s["descriptor"])
        self.assertIn("部门id=3", s["descriptor"])

    def test_script_without_mode(self):
        s = fm.normalize_spec({"handlersFromScriptKey": "experiment", "handlersFromScriptName": "实验"})
        self.assertEqual(s["type"], "script")

    def test_fields_and_empty(self):
        f = fm.normalize_spec(
            {
                "getHandlersMode": "handlersFromModelFields",
                "handlersFromModelFields": {"fields": ["approver_id"], "fieldNames": ["审批人ID"]},
            }
        )
        self.assertEqual(f["type"], "fields")
        self.assertIn("审批人ID", f["descriptor"])
        e = fm.normalize_spec({"getHandlersMode": "empty"})
        self.assertEqual(e["type"], "empty")
        e2 = fm.normalize_spec({})
        self.assertEqual(e2["type"], "empty")


class BranchTests(unittest.TestCase):
    def test_parallel_condition_branches_to_same_target(self):
        flow = make_flow(
            {
                "start": {"bpmnType": "bpmn:StartEvent", "key": "start", "name": "开始"},
                "A": ut("A", "发起", [{"getHandlersMode": "creator"}], ["B"]),
                "B": ut("B", "审批", [{"handlerIds": "1", "handlerNames": "甲"}], ["end"]),
                "end": {"bpmnType": "bpmn:EndEvent", "key": "end", "name": "结束"},
                "e1": sf("e1", "start", "A"),
                "e2": sf("e2", "A", "B", cond="flag==1", expression="flag==1"),
                "e3": sf("e3", "A", "B", cond="flag==2", expression="flag==2"),
                "e4": sf("e4", "B", "end"),
            }
        )
        f = fm.parse_flow("demo", flow)
        self.assertTrue(f["valid"])
        self.assertEqual([c["key"] for c in f["columns"]], ["A", "B"])
        # 两条并行条件边指向同一节点：语义上是两个条件分支
        self.assertEqual(f["branch_count"], 2)
        self.assertEqual(f["branches"][0]["label"], "发起: flag==1")
        self.assertIn("B", f["branches"][1]["node_keys"])

    def test_cycle_back_edge_removed(self):
        flow = make_flow(
            {
                "start": {"bpmnType": "bpmn:StartEvent", "key": "start", "name": "开始"},
                "A": ut("A", "审批", [{"handlerIds": "1"}], ["B"]),
                "B": ut("B", "确认", [{"handlerIds": "2"}], ["A", "end"]),
                "end": {"bpmnType": "bpmn:EndEvent", "key": "end", "name": "结束"},
                "e1": sf("e1", "start", "A"),
                "e2": sf("e2", "A", "B"),
                "e3": sf("e3", "B", "A"),
                "e4": sf("e4", "B", "end"),
            }
        )
        f = fm.parse_flow("demo", flow)
        self.assertEqual(f["branch_count"], 1)
        self.assertEqual(f["rework_edge_count"], 1)
        self.assertEqual(f["branches"][0]["node_keys"], ["A", "B"])

    def test_missing_start_end_inferred(self):
        flow = make_flow(
            {
                "A": ut("A", "发起", [{"getHandlersMode": "creator"}], ["B"]),
                "B": ut("B", "处理", [{"handlerIds": "1"}], []),
                "e1": sf("e1", "A", "B"),
            }
        )
        f = fm.parse_flow("demo", flow)
        self.assertEqual(f["branch_count"], 1)
        self.assertEqual(f["branches"][0]["node_keys"], ["A", "B"])

    def test_legacy_flow(self):
        flow = {
            "name": "旧流程",
            "nodeMap": {
                "$start": {"key": "$start", "name": "开始", "nextPaths": [{"targetNodeKey": "t1"}]},
                "t1": {
                    "key": "t1",
                    "name": "审批",
                    "handlerGroups": [{"modelKey": "users", "handlerIds": [69]}],
                    "nextPaths": [{"targetNodeKey": "$end"}],
                },
                "$end": {"key": "$end", "name": "结束"},
            },
        }
        f = fm.parse_flow("legacy", flow)
        self.assertTrue(f["legacy"])
        self.assertEqual(f["branch_count"], 1)
        self.assertEqual(f["columns"][0]["key"], "t1")
        self.assertEqual(f["cells"]["t1"]["groups"][0]["type"], "user")

    @unittest.skipUnless((FLOWS / "AHdrqIHhJfLzyKFkuzoCu.json").is_file(), "缺少生产快照样例")
    def test_real_sample_ahtr(self):
        f = fm.load_flow_file(FLOWS / "AHdrqIHhJfLzyKFkuzoCu.json")
        self.assertTrue(f["valid"])
        self.assertEqual(f["name"], "技术部经理及以上绩效")
        self.assertEqual(f["branch_count"], 2)
        self.assertEqual(f["node_count"], 6)
        self.assertEqual(f["cells"]["Activity_0xruyz9"]["groups"][0]["type"], "script")

    @unittest.skipUnless((FLOWS / "11.json").is_file(), "缺少生产快照样例")
    def test_real_invalid_file(self):
        f = fm.load_flow_file(FLOWS / "11.json")
        self.assertFalse(f["valid"])
        self.assertIn("JSON 对象", f["error"])


class ReplaceTests(unittest.TestCase):
    def setUp(self):
        self.base = {
            "name": "演示",
            "key": "demo",
            "nodeMap": {
                "start": {"bpmnType": "bpmn:StartEvent", "key": "start", "name": "开始"},
                "A": ut(
                    "A",
                    "审批",
                    [
                        {
                            "handlerIds": "1",
                            "handlerNames": "甲",
                            "handlersFilterScriptParamMap": {},
                            "handlersFromScriptKey": "sector_jobs",
                            "handlersFromScriptParamMap": {"pid": 1},
                        }
                    ],
                    ["end"],
                ),
                "end": {"bpmnType": "bpmn:EndEvent", "key": "end", "name": "结束"},
                "e1": sf("e1", "start", "A"),
                "e2": sf("e2", "A", "end"),
            },
        }

    def _preview(self, replacement, flt=None):
        parsed = {"demo": fm.parse_flow("demo", self.base)}
        return fm.preview_replace({"demo": self.base}, parsed, flt or {"types": ["any"]}, replacement)

    def test_replace_script_with_fixed_user_clears_script_fields(self):
        p = self._preview({"type": "user", "ids": "9,10", "names": "丙,丁"})
        self.assertEqual(p["matched_count"], 1)
        after = p["matches"][0]["after_raw"]
        self.assertEqual(after["handlerIds"], "9,10")
        self.assertEqual(after["handlerNames"], "丙,丁")
        self.assertNotIn("getHandlersMode", after)
        self.assertNotIn("handlersFromScriptKey", after)
        self.assertNotIn("handlersFromScriptParamMap", after)
        self.assertIn("handlersFilterScriptParamMap", after)

    def test_replace_with_script_builds_param_map(self):
        input_params = [
            {"id": "pid_dept", "key": "dept_id", "name": "部门id", "compo": {"type": "input-select"}},
            {"id": "pid_job", "key": "job_id", "name": "岗位id", "compo": {"type": "input-select"}},
        ]
        rep = {
            "type": "script",
            "script_key": "sector_jobs",
            "script_id": "sid",
            "script_name": "流程(部门岗位)",
            "input_params": input_params,
            "params": {"dept_id": "3", "job_id": "11", "unused": ""},
        }
        p = self._preview(rep, {"types": ["script"]})
        self.assertEqual(p["matched_count"], 1)
        after = p["matches"][0]["after_raw"]
        self.assertEqual(after["getHandlersMode"], "handlersFromScript")
        self.assertEqual(after["handlersFromScriptParamMap"], {"pid_dept": 3, "pid_job": 11})
        self.assertEqual(after["handlersFromScriptParams"], {"dept_id": 3, "job_id": 11})
        self.assertNotIn("handlerIds", after)

    def test_replace_creator_and_fields(self):
        p = self._preview({"type": "creator"})
        after = p["matches"][0]["after_raw"]
        self.assertEqual(after["getHandlersMode"], "creator")
        self.assertNotIn("handlerIds", after)
        p = self._preview({"type": "fields", "fields": "approver_id", "field_names": "审批人ID"})
        after = p["matches"][0]["after_raw"]
        self.assertEqual(after["getHandlersMode"], "handlersFromModelFields")
        self.assertEqual(after["handlersFromModelFields"], {"fields": ["approver_id"], "fieldNames": ["审批人ID"]})

    def test_keyword_and_type_filter(self):
        p = self._preview({"type": "creator"}, {"types": ["script"], "keyword": "sector_jobs"})
        self.assertEqual(p["matched_count"], 1)
        p = self._preview({"type": "creator"}, {"types": ["user"], "keyword": "sector_jobs"})
        self.assertEqual(p["matched_count"], 0)
        p = self._preview({"type": "creator"}, {"types": ["script"], "keyword": "不存在"})
        self.assertEqual(p["matched_count"], 0)

    def test_invalid_replacements(self):
        with self.assertRaises(ValueError):
            fm.build_replacement({"type": "user", "ids": ""})
        with self.assertRaises(ValueError):
            fm.build_replacement({"type": "user", "ids": "1,2", "names": "只有一个人名"})
        with self.assertRaises(ValueError):
            fm.build_replacement({"type": "script", "script_key": "x", "input_params": [{"id": "a", "key": "k"}], "params": {"bad": "1"}})
        with self.assertRaises(ValueError):
            fm.build_replacement({"type": "unknown"})

    def test_roundtrip_format_preserved(self):
        raw = json.dumps(self.base, ensure_ascii=False, indent=4).encode("utf-8")
        indent, nl = fm.detect_format(raw)
        self.assertEqual((indent, nl), (4, False))
        self.assertEqual(fm.dumps_flow(self.base, indent, nl), raw)


class SyncPushHelperTests(unittest.TestCase):
    def test_handler_diff_nodes_only_changed_handler_groups(self):
        old = make_flow(
            {
                "A": ut("A", "甲", [{"handlerIds": "1"}]),
                "B": ut("B", "乙", [{"handlerIds": "2"}]),
                "C": ut("C", "丙", [{"handlerIds": "3"}], ["D"]),
            }
        )
        new = make_flow(
            {
                "A": ut("A", "甲", [{"handlerIds": "1"}]),
                "B": ut("B", "乙", [{"handlerIds": "9"}]),
                "C": ut("C", "丙改名", [{"handlerIds": "3"}], ["X"]),
                "D": ut("D", "新增", [{"handlerIds": "4"}]),
            }
        )
        self.assertEqual(sync._handler_diff_nodes(old, new), ["B"])

    def test_patch_studio_only_updates_target_nodes_and_keeps_drift(self):
        studio = make_flow(
            {
                "A": ut("A", "审批A", [{"handlerIds": "1"}]),
                "B": ut("B", "审批B", [{"handlerIds": "9"}]),
                "D": ut("D", "设计器独有", [{"handlerIds": "5"}], ["A"]),
            }
        )
        studio["studioOnlyField"] = {"keep": True}
        local = make_flow(
            {
                "A": ut("A", "审批A", [{"handlerIds": "9"}]),
                "B": ut("B", "审批B", [{"handlerIds": "9"}]),
                "C": ut("C", "huafu独有", [{"handlerIds": "7"}]),
            }
        )
        new_flow, patched, missing, unchanged = sync._patch_studio_flow(
            studio, local, ["A", "B", "C"]
        )
        self.assertEqual(patched, ["A"])
        self.assertEqual(unchanged, ["B"])
        self.assertEqual(missing, ["C"])
        # 目标节点更新
        self.assertEqual(new_flow["nodeMap"]["A"]["handlerGroups"], [{"handlerIds": "9"}])
        self.assertEqual(new_flow["nodeMap"]["B"]["handlerGroups"], [{"handlerIds": "9"}])
        # 设计器既有差异与其它字段不被覆盖
        self.assertIn("D", new_flow["nodeMap"])
        self.assertNotIn("C", new_flow["nodeMap"])
        self.assertEqual(new_flow["studioOnlyField"], {"keep": True})
        # 原对象不被修改
        self.assertEqual(studio["nodeMap"]["A"]["handlerGroups"], [{"handlerIds": "1"}])

    def test_studio_patch_write_preserves_format(self):
        studio = make_flow({"A": ut("A", "审批", [{"handlerIds": "1"}])})
        local = make_flow({"A": ut("A", "审批", [{"handlerIds": "2"}])})
        raw = (json.dumps(studio, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        new_flow, patched, _, _ = sync._patch_studio_flow(studio, local, ["A"])
        self.assertEqual(patched, ["A"])
        indent, trailing_nl = sync._detect_format(raw)
        self.assertEqual((indent, trailing_nl), (2, True))
        out = sync._dumps_flow(new_flow, indent, trailing_nl)
        self.assertTrue(out.endswith(b"\n"))
        self.assertEqual(json.loads(out.decode("utf-8"))["nodeMap"]["A"]["handlerGroups"], [{"handlerIds": "2"}])

    def test_equivalent_ignores_format_only_difference(self):
        a = json.dumps({"a": 1, "key": "k"}, ensure_ascii=False, indent=4).encode("utf-8")
        b = json.dumps({"key": "k", "a": 1}, ensure_ascii=False, indent=2).encode("utf-8")
        self.assertTrue(sync._equivalent(a, b))


class FormMetaTests(unittest.TestCase):
    def _fields(self):
        page = {
            "pageConfig": {
                "fieldsCompos": [
                    {
                        "children": [
                            {
                                "type": "pc-field",
                                "modelFieldName": "类型",
                                "modelFieldKey": "type",
                                "valueIdKey": "type_id",
                                "fieldKey": "type",
                                "inputCompo": {
                                    "type": "input-select",
                                    "options": [
                                        {"name": "数据修改", "id": "1"},
                                        {"name": "表单字段修改", "id": "2"},
                                        {"name": "新需求", "id": "4"},
                                        {"name": "日常维护", "id": "6"},
                                    ],
                                },
                            },
                            {
                                "type": "pc-field",
                                "modelFieldName": "紧急程度",
                                "modelFieldKey": "urgency_level",
                                "valueIdKey": "urgency_level_id",
                                "inputCompo": {"type": "input-select", "options": []},
                            },
                        ]
                    }
                ]
            }
        }
        data_model = {
            "fields": [
                {"name": "配合事项", "key": "cooperation_matters"},
                {"name": "job_id", "key": "job_id"},
            ]
        }
        return fmeta.extract_form_fields(page, data_model)

    def test_extract_form_fields(self):
        fields = self._fields()
        self.assertEqual(fields["type_id"]["name"], "类型")
        self.assertEqual(fields["type"]["options"]["4"], "新需求")
        self.assertEqual(fields["type_id"]["options"]["6"], "日常维护")
        self.assertEqual(fields["cooperation_matters"]["name"], "配合事项")
        # 中文名与 key 相同的字段不重复标注
        self.assertEqual(fields["job_id"]["name"], "岗位ID")
        self.assertFalse(fields["job_id"]["is_user"])
        # 内置用户字段
        self.assertTrue(fields["creator_id"]["is_user"])
        self.assertEqual(fields["creator_id"]["name"], "发起人ID")
        self.assertTrue(fields["urgency_level_id"]["is_user"] is False)

    def test_annotate_options_and_field_names(self):
        fields = self._fields()
        out = fmeta.annotate_condition(
            "表单修改: formData.type_id != 4 && formData.type_id != 6", fields
        )
        self.assertIn("formData.type_id(类型) != 4(新需求)", out)
        self.assertIn("formData.type_id(类型) != 6(日常维护)", out)
        # 带引号的值：注解加在引号后面
        out2 = fmeta.annotate_condition("formData.type_id == '2'", fields)
        self.assertEqual(out2, "formData.type_id(类型) == '2'(表单字段修改)")
        # 未知选项值保持不变
        self.assertEqual(
            fmeta.annotate_condition("formData.type_id == 9", fields),
            "formData.type_id(类型) == 9",
        )
        # 非 formData 条件不处理
        self.assertEqual(fmeta.annotate_condition("flag==1", fields), "flag==1")

    def test_annotate_user_ids_only_for_user_fields(self):
        fields = self._fields()
        names = {"1996234418": "胡海东"}
        out = fmeta.annotate_condition(
            "formData.creator_id == 1996234418 && formData.job_id == 1996234418", fields, names
        )
        self.assertIn("formData.creator_id(发起人ID) == 1996234418(胡海东)", out)
        self.assertIn("formData.job_id(岗位ID) == 1996234418", out)
        self.assertNotIn("岗位ID) == 1996234418(胡海东)", out)

    def test_annotate_in_list(self):
        fields = self._fields()
        out = fmeta.annotate_condition("formData.type_id in (1, 2, 9)", fields)
        self.assertEqual(
            out, "formData.type_id(类型) in (1(数据修改), 2(表单字段修改), 9)"
        )

    def test_collect_user_ids(self):
        fields = self._fields()
        text = "formData.creator_id == 1996234418 && formData.job_id == 1996234419"
        self.assertEqual(fmeta.collect_user_ids(text, fields), {"1996234418"})
        text2 = "formData.creator_id in (1, 2)"
        self.assertEqual(fmeta.collect_user_ids(text2, fields), {"1", "2"})


class UserDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fhm-users-"))
        self.orig_cache = srv.USER_CACHE_PATH
        srv.USER_CACHE_PATH = self.tmp / "users-cache.json"

    def tearDown(self):
        srv.USER_CACHE_PATH = self.orig_cache
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_user_directory_tsv(self):
        text = (
            "1\t张三\t研发部\t工程师\n"
            "2\t李\\t四\t部门\\\\组\t岗位\\n名\n"
            "badline\n"
            "1\t重复\t\t\n"
        )
        users = srv.parse_user_directory_tsv(text)
        self.assertEqual(len(users), 2)
        self.assertEqual(users[0], {"id": "1", "name": "张三", "dept_name": "研发部", "job_name": "工程师"})
        self.assertEqual(users[1]["name"], "李\t四")
        self.assertEqual(users[1]["dept_name"], "部门\\组")
        self.assertEqual(users[1]["job_name"], "岗位\n名")

    def test_search_users_ranking_and_fields(self):
        users = [
            {"id": "1996234418", "name": "胡海东", "dept_name": "总经理工作部", "job_name": "董事长助理"},
            {"id": "10553", "name": "陶文1", "dept_name": "业主", "job_name": ""},
            {"id": "3740", "name": "数字化-陶文", "dept_name": "数字化研究中心", "job_name": "数字交付工程师"},
            {"id": "3506", "name": "汤高", "dept_name": "总经理工作部", "job_name": "总经理"},
        ]
        self.assertEqual(srv.search_users(users, "胡海")[0]["id"], "1996234418")
        self.assertEqual(srv.search_users(users, "陶文1")[0]["id"], "10553")
        self.assertEqual(srv.search_users(users, "1996234418")[0]["name"], "胡海东")
        self.assertEqual(srv.search_users(users, "数字交付")[0]["id"], "3740")
        dept_ids = {u["id"] for u in srv.search_users(users, "总经理工作部")}
        self.assertEqual(dept_ids, {"1996234418", "3506"})
        self.assertEqual(len(srv.search_users(users, "总经理工作部", limit=1)), 1)
        self.assertEqual(srv.search_users(users, "   "), [])
        self.assertEqual(srv.search_users(users, "不存在"), [])

    def test_directory_falls_back_to_snapshot_when_remote_fails(self):
        d = srv.UserDirectory()

        def fail():
            raise RuntimeError("ssh down")

        d._fetch_remote = fail
        d._snapshot_users = lambda: [
            {"id": "1", "name": "甲", "dept_name": "", "job_name": ""}
        ]
        res = d.search("甲")
        self.assertEqual(res["source"], "snapshot")
        self.assertTrue(res["stale"])
        self.assertIn("ssh down", res["warning"])
        self.assertEqual(res["users"][0]["id"], "1")

    def test_directory_cache_and_stale_fallback(self):
        d = srv.UserDirectory()
        d._fetch_remote = lambda: [
            {"id": "1996234418", "name": "胡海东", "dept_name": "总经理工作部", "job_name": "董事长助理"}
        ]
        res = d.search("胡海")
        self.assertEqual(res["source"], "remote_mysql")
        self.assertFalse(res["stale"])
        self.assertTrue(srv.USER_CACHE_PATH.is_file())

        # 新实例命中未过期本地缓存，不触发远端查询
        called = []
        d2 = srv.UserDirectory()
        d2._fetch_remote = lambda: called.append(1) or []
        res2 = d2.search("胡海")
        self.assertEqual(called, [])
        self.assertEqual(res2["users"][0]["id"], "1996234418")
        self.assertFalse(res2["stale"])

        # 强制刷新失败时回退到磁盘缓存并标记 stale
        def fail():
            raise RuntimeError("timeout")

        d2._fetch_remote = fail
        res3 = d2.search("胡海", force=True)
        self.assertTrue(res3["stale"])
        self.assertIn("使用本地缓存", res3["warning"])
        self.assertEqual(res3["users"][0]["name"], "胡海东")


class ServerApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fhm-test-"))
        self.orig = {
            "FLOWS_DIR": srv.FLOWS_DIR,
            "MANIFEST_PATH": srv.MANIFEST_PATH,
            "BACKUPS_DIR": srv.BACKUPS_DIR,
            "PUSH_RESULTS_DIR": srv.PUSH_RESULTS_DIR,
            "AUDIT_LOG": srv.AUDIT_LOG,
            "DATA_DIR": srv.DATA_DIR,
            "STORE": srv.STORE,
            "USER_CACHE_PATH": srv.USER_CACHE_PATH,
            "USER_DIR": srv.USER_DIR,
        }
        srv.DATA_DIR = self.tmp
        srv.FLOWS_DIR = self.tmp / "flows"
        srv.FLOWS_DIR.mkdir()
        srv.MANIFEST_PATH = self.tmp / "manifest.json"
        srv.BACKUPS_DIR = self.tmp / "backups"
        srv.PUSH_RESULTS_DIR = self.tmp / "push-results"
        srv.AUDIT_LOG = self.tmp / "audit.log.jsonl"
        srv.STORE = srv.FlowStore()
        srv.USER_CACHE_PATH = self.tmp / "users-cache.json"
        srv.USER_DIR = srv.UserDirectory()
        self.flow = {
            "name": "演示流程",
            "key": "demo",
            "nodeMap": {
                "start": {"bpmnType": "bpmn:StartEvent", "key": "start", "name": "开始"},
                "A": ut("A", "审批", [{"handlerIds": "1", "handlerNames": "甲"}], ["end"]),
                "end": {"bpmnType": "bpmn:EndEvent", "key": "end", "name": "结束"},
                "e1": sf("e1", "start", "A"),
                "e2": sf("e2", "A", "end"),
            },
        }
        raw = json.dumps(self.flow, ensure_ascii=False, indent=4).encode("utf-8")
        (srv.FLOWS_DIR / "demo.json").write_bytes(raw)
        import hashlib

        srv.MANIFEST_PATH.write_text(
            json.dumps({"pulled_at": "2026-01-01 00:00:00", "flows": {"demo": {"file": "demo.json", "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}}}),
            encoding="utf-8",
        )
        self.raw0 = raw

    def tearDown(self):
        for k, v in self.orig.items():
            setattr(srv, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_apply_backup_and_conflict(self):
        raw_flows, parsed = srv.STORE.snapshot()
        flt = {"flow_keys": ["demo"], "types": ["user"], "keyword": "", "node_keyword": ""}
        rep = {"type": "user", "ids": "9", "names": "丙"}
        pv = fm.preview_replace(raw_flows, parsed, flt, rep)
        self.assertEqual(pv["matched_count"], 1)
        res = srv.api_apply(
            {
                "filter": flt,
                "replacement": rep,
                "expected_count": 1,
                "flow_hashes": pv["flow_hashes"],
            }
        )
        self.assertTrue(res["ok"], res)
        new_raw = srv.FLOWS_DIR.joinpath("demo.json").read_bytes()
        obj = json.loads(new_raw.decode("utf-8"))
        g = obj["nodeMap"]["A"]["handlerGroups"][0]
        self.assertEqual(g["handlerIds"], "9")
        self.assertEqual(g["handlerNames"], "丙")
        # 备份包含原文件与 report
        backup = srv.BASE_DIR / res["backup_dir"]
        self.assertEqual((backup / "flows" / "demo.json").read_bytes(), self.raw0)
        self.assertTrue((backup / "report.json").is_file())
        self.assertTrue(srv.AUDIT_LOG.is_file())
        # summary 标记 modified
        summary = srv.STORE.summary()
        self.assertEqual(summary["stats"]["modified"], 1)
        # 旧 hash 再应用 -> 409 冲突
        res2 = srv.api_apply(
            {
                "filter": flt,
                "replacement": rep,
                "expected_count": 1,
                "flow_hashes": pv["flow_hashes"],
            }
        )
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["status"], 409)

    def test_push_requires_confirmation_and_ssh(self):
        res = srv.api_push({"keys": ["demo"], "confirm": ""})
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 400)
        old_pass = srv.os.environ.pop("OA_SSH_PASS", None)
        old_cfg = srv.os.environ.pop("OA_SSH_CONFIG", None)
        try:
            res = srv.api_push({"keys": ["demo"], "confirm": "PUSH"})
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 400)
            self.assertIn("OA_SSH_PASS", res["error"])
        finally:
            if old_pass is not None:
                srv.os.environ["OA_SSH_PASS"] = old_pass
            if old_cfg is not None:
                srv.os.environ["OA_SSH_CONFIG"] = old_cfg


if __name__ == "__main__":
    unittest.main()
