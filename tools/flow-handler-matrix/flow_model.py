# -*- coding: utf-8 -*-
"""OA 流程定义 JSON 解析模型：分支表 + 处理人 spec 归一化 + 批量替换。

纯标准库。每个流程解析为：
  - columns: 流程中所有处理人节点（UserTask / 旧版处理节点），按拓扑顺序
  - branches: 从开始到结束的分支路径（去掉回退边、带环保护），每行一个分支
  - cells:   nodeKey -> 该节点的 handlerGroups（归一化后的 spec）
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path

MAX_PATHS = 200

TYPE_LABELS = {
    "user": "固定人选",
    "creator": "发起人",
    "script": "脚本",
    "fields": "表单字段",
    "empty": "未设置",
    "other": "其他",
}

# 只在脚本处理人模式下有意义的字段（含历史旧字段名）
SCRIPT_KEYS = (
    "handlersFromScriptKey",
    "handlersFromScriptId",
    "handlersFromScriptName",
    "handlersFromScriptParamMap",
    "handlersFromScriptInputParams",
    "handlersFromScriptParams",
    "handlersFromScript",
    "handlersFromScripId",
    "scriptParamMap",
    "scriptInputParams",
    "scriptName",
    "scriptKey",
)
MODEL_KEYS = ("handlersFromModelFields",)
USER_KEYS = ("handlerIds", "handlerNames")


# ---------------------------------------------------------------------------
# spec 归一化
# ---------------------------------------------------------------------------
def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v not in (None, "")]
    if isinstance(value, (int, float)):
        return [str(value)]
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _pick(group: dict, *keys, default=None):
    for k in keys:
        if k in group and group[k] not in (None, ""):
            return group[k]
    return default


def _script_input_params(group: dict) -> list[dict]:
    raw = _pick(group, "handlersFromScriptInputParams", "scriptInputParams", default=[]) or []
    return [p for p in raw if isinstance(p, dict)]


def normalize_spec(group: dict) -> dict:
    """把一个 handlerGroup 归一化成便于展示/匹配/比较的 spec。"""
    if not isinstance(group, dict):
        return {"type": "empty", "descriptor": TYPE_LABELS["empty"], "raw": group}

    mode = group.get("getHandlersMode")
    script_key = _pick(group, "handlersFromScriptKey", "handlersFromScript", "scriptKey")
    fields_obj = group.get("handlersFromModelFields")
    has_fields = isinstance(fields_obj, dict) and bool(fields_obj.get("fields"))

    if mode in (None, "", "empty"):
        if script_key:
            mode = "handlersFromScript"
        elif has_fields:
            mode = "handlersFromModelFields"
        elif group.get("handlerIds") or group.get("handlerNames"):
            mode = "user"
        else:
            mode = "empty"

    spec: dict = {"include_creator": bool(group.get("handlersIncludeCreator"))}

    if mode == "empty":
        spec["type"] = "empty"
        spec["descriptor"] = TYPE_LABELS["empty"]
    elif mode == "creator":
        spec["type"] = "creator"
        spec["descriptor"] = "发起人"
    elif mode == "handlersFromScript" or (script_key and mode != "creator"):
        spec["type"] = "script"
        script_name = _pick(group, "handlersFromScriptName", "scriptName", default="") or ""
        script_id = _pick(group, "handlersFromScriptId", "handlersFromScripId", default="") or ""
        param_map = _pick(group, "handlersFromScriptParamMap", "scriptParamMap", default={}) or {}
        named_raw = group.get("handlersFromScriptParams")
        if not isinstance(param_map, dict):
            param_map = {}
        if not isinstance(named_raw, dict):
            named_raw = {}
        input_params = _script_input_params(group)
        by_id = {str(p.get("id")): p for p in input_params if p.get("id") is not None}
        params = []
        for pid, val in param_map.items():
            ip = by_id.get(str(pid), {})
            key = ip.get("key") or str(pid)
            label = ip.get("name") or key
            display = _option_display(ip, val)
            params.append(
                {
                    "id": str(pid),
                    "key": str(key),
                    "name": str(label),
                    "value": val,
                    "display": display,
                }
            )
        params.sort(key=lambda p: (p["key"], p["id"]))
        # 兼容旧版以 key 为键的 handlersFromScriptParams
        params_by_key = {p["key"]: p["value"] for p in params}
        for k, v in named_raw.items():
            if k not in params_by_key and v is not None:
                ip = next((p for p in input_params if p.get("key") == k), {})
                params.append(
                    {
                        "id": str(ip.get("id") or k),
                        "key": str(k),
                        "name": str(ip.get("name") or k),
                        "value": v,
                        "display": _option_display(ip, v),
                    }
                )
                params_by_key[k] = v
        params.sort(key=lambda p: (p["key"], p["id"]))
        spec.update(
            {
                "script_key": str(script_key or ""),
                "script_id": str(script_id),
                "script_name": str(script_name),
                "params": params,
                "input_params": input_params,
                "param_map": param_map,
            }
        )
        parts = ", ".join(f"{p['name']}={p['display']}" for p in params)
        name = script_name or str(script_key or "(未知脚本)")
        spec["descriptor"] = f"脚本：{name}" + (f"[{parts}]" if parts else "")
    elif mode == "handlersFromModelFields":
        spec["type"] = "fields"
        fields = _as_list(fields_obj.get("fields") if isinstance(fields_obj, dict) else [])
        field_names = _as_list(fields_obj.get("fieldNames") if isinstance(fields_obj, dict) else [])
        spec["fields"] = fields
        spec["field_names"] = field_names
        shown = field_names or fields
        spec["descriptor"] = "表单字段：" + ("，".join(shown) if shown else "(未配置)")
    elif mode == "user" or mode is None:
        ids = _as_list(group.get("handlerIds"))
        names = _as_list(group.get("handlerNames"))
        if not ids and not names:
            spec["type"] = "empty"
            spec["descriptor"] = TYPE_LABELS["empty"]
        else:
            spec["type"] = "user"
            spec["ids"] = ids
            spec["names"] = names
            if names and len(names) == len(ids):
                shown = "，".join(f"{n}({i})" for n, i in zip(names, ids))
            elif names:
                shown = "，".join(names)
            elif ids:
                shown = "，".join(ids)
            else:
                shown = ""
            spec["descriptor"] = "固定人选：" + shown
    else:
        spec["type"] = "other"
        spec["mode"] = str(mode)
        spec["descriptor"] = f"其他模式：{mode}"

    if spec["include_creator"] and spec["type"] in ("user", "script", "fields", "creator"):
        if spec["type"] != "creator":
            spec["descriptor"] += "（含发起人）"
    return spec


def _option_display(ip: dict, value) -> str:
    compo = ip.get("compo") if isinstance(ip.get("compo"), dict) else {}
    options = compo.get("options") if isinstance(compo.get("options"), list) else []
    vals = value if isinstance(value, list) else str(value).split(",")
    labels = []
    for v in vals:
        hit = None
        for o in options:
            if isinstance(o, dict) and str(o.get("id")) == str(v).strip():
                hit = o.get("name")
                break
        labels.append(str(hit) if hit is not None else str(v))
    return "，".join(labels)


def spec_search_text(spec: dict) -> str:
    parts = [spec.get("descriptor", ""), TYPE_LABELS.get(spec.get("type", ""), "")]
    if spec.get("type") == "user":
        parts += spec.get("ids", []) + spec.get("names", [])
    elif spec.get("type") == "script":
        parts += [spec.get("script_key", ""), spec.get("script_name", ""), spec.get("script_id", "")]
        for p in spec.get("params", []):
            parts += [p["id"], p["key"], p["name"], str(p["value"]), p["display"]]
    elif spec.get("type") == "fields":
        parts += spec.get("fields", []) + spec.get("field_names", [])
    return " ".join(str(x) for x in parts if x not in (None, "")).lower()


# ---------------------------------------------------------------------------
# 流程解析
# ---------------------------------------------------------------------------
def _is_dict(v) -> bool:
    return isinstance(v, dict)


def _condition_text(edge: dict) -> str:
    for k in ("cond", "expression"):
        v = edge.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _split_nodes(node_map: dict):
    """返回 (tasks, start_nodes, end_nodes, adjacency, edge_meta, legacy, warnings)."""
    warnings: list[str] = []
    entries = [(k, v) for k, v in node_map.items() if _is_dict(v)]
    legacy = not any(n.get("bpmnType") for _, n in entries)

    if legacy:
        task_nodes = [k for k, _ in entries if k not in ("$start", "$end")]
        starts = ["$start"] if "$start" in node_map else []
        ends = ["$end"] if "$end" in node_map else []
        adj: dict[str, list[dict]] = {k: [] for k in node_map}
        for k, n in entries:
            for i, p in enumerate(n.get("nextPaths") or []):
                if not isinstance(p, dict):
                    continue
                t = p.get("targetNodeKey")
                if t not in node_map:
                    warnings.append(f"节点 {k} 的连线指向不存在的节点 {t}")
                    continue
                label = _condition_text(p) or str(p.get("actionContent") or "")
                adj[k].append(
                    {
                        "id": p.get("pathKey") or f"{k}#{i}",
                        "source": k,
                        "target": t,
                        "label": label,
                    }
                )
        if not starts:
            targets = {e["target"] for es in adj.values() for e in es}
            starts = [k for k, _ in entries if k not in targets and k in task_nodes]
        if not ends:
            starts_set = set(starts)
            ends = [k for k, _ in entries if not adj.get(k) and k not in starts_set]
        return task_nodes, starts, ends, adj, legacy, warnings

    task_nodes = [k for k, n in entries if n.get("bpmnType") == "bpmn:UserTask"]
    starts = [k for k, n in entries if n.get("bpmnType") == "bpmn:StartEvent"]
    ends = [k for k, n in entries if n.get("bpmnType") == "bpmn:EndEvent"]
    adj = {k: [] for k in node_map}
    for k, n in entries:
        if n.get("bpmnType") == "bpmn:SequenceFlow":
            s, t = n.get("sourceNodeKey"), n.get("targetNodeKey")
            if s not in node_map or t not in node_map:
                warnings.append(f"连线 {k} 的端点不存在：{s} -> {t}")
                continue
            adj.setdefault(s, []).append(
                {
                    "id": k,
                    "source": s,
                    "target": t,
                    "label": _condition_text(n),
                }
            )
    if not starts:
        targets = {e["target"] for es in adj.values() for e in es}
        starts = [k for k, n in entries if k in task_nodes and k not in targets]
        warnings.append("流程缺少 bpmn:StartEvent，按入度为 0 的节点推断起点")
    if not ends:
        ends = [k for k, n in entries if k in task_nodes and not adj.get(k)]
        if ends:
            warnings.append("流程缺少 bpmn:EndEvent，按出度为 0 的节点推断终点")
    return task_nodes, starts, ends, adj, legacy, warnings


def _find_back_edges(adj: dict[str, list[dict]], all_nodes: list[str]) -> set[str]:
    """DFS 找回退边（指向当前递归栈中的节点），返回需要剔除的 edge id。"""
    state: dict[str, int] = {}
    back: set[str] = set()

    def dfs(u: str):
        state[u] = 1
        for e in adj.get(u, []):
            v = e["target"]
            st = state.get(v, 0)
            if st == 1:
                back.add(e["id"])
            elif st == 0:
                dfs(v)
        state[u] = 2

    for n in all_nodes:
        if state.get(n, 0) == 0:
            try:
                dfs(n)
            except RecursionError:
                # 极深流程：保守放弃环检测，靠路径枚举的 on-stack 检查兜底
                break
    return back


def _order_tasks(task_nodes: list[str], adj: dict[str, list[dict]], all_nodes: list[str],
                 back: set[str]) -> list[str]:
    """按去环后的拓扑序排列处理人节点，平级按 nodeMap 原始顺序。"""
    index = {k: i for i, k in enumerate(all_nodes)}
    indeg = {k: 0 for k in all_nodes}
    out: dict[str, list[str]] = {k: [] for k in all_nodes}
    seen_edges = set()
    for s, es in adj.items():
        for e in es:
            if e["id"] in back:
                continue
            t = e["target"]
            if t not in indeg:
                continue
            pair = (s, t)
            if pair in seen_edges:
                continue
            seen_edges.add(pair)
            out[s].append(t)
            indeg[t] += 1
    ready = sorted([k for k in all_nodes if indeg.get(k, 0) == 0], key=lambda k: index.get(k, 0))
    order: list[str] = []
    while ready:
        u = ready.pop(0)
        order.append(u)
        for v in out.get(u, []):
            indeg[v] -= 1
            if indeg[v] == 0:
                ready.append(v)
                ready.sort(key=lambda k: index.get(k, 0))
    for k in all_nodes:
        if k not in order:
            order.append(k)
    task_set = set(task_nodes)
    return [k for k in order if k in task_set]


def parse_flow(key: str, data, source_file: str | None = None) -> dict:
    base = {
        "key": key,
        "file": source_file or f"{key}.json",
        "name": key,
        "valid": False,
        "error": None,
        "legacy": False,
        "columns": [],
        "branches": [],
        "cells": {},
        "warnings": [],
        "truncated": False,
        "node_count": 0,
    }
    if not isinstance(data, dict):
        base["error"] = f"流程文件内容不是 JSON 对象（实际为 {type(data).__name__}）"
        return base
    node_map = data.get("nodeMap")
    if not isinstance(node_map, dict) or not node_map:
        base["error"] = "缺少有效的 nodeMap"
        base["name"] = str(data.get("name") or key)
        return base

    base["name"] = str(data.get("name") or key)
    base["valid"] = True
    base["folder_path"] = data.get("folderPath") or ""

    task_nodes, starts, ends, adj, legacy, warnings = _split_nodes(node_map)
    base["legacy"] = legacy
    all_nodes = [k for k, v in node_map.items() if _is_dict(v)]
    back = _find_back_edges(adj, all_nodes)
    ordered_tasks = _order_tasks(task_nodes, adj, all_nodes, back)
    base["warnings"] = warnings
    base["rework_edge_count"] = len(back)

    # 单元格（处理人配置）
    cells = {}
    for k in ordered_tasks:
        n = node_map[k]
        groups = n.get("handlerGroups")
        if not isinstance(groups, list):
            groups = []
        specs = []
        for gi, g in enumerate(groups):
            spec = normalize_spec(g)
            spec["group_index"] = gi
            specs.append(spec)
        cells[k] = {
            "node_key": k,
            "node_name": str(n.get("name") or k),
            "groups": specs,
        }
    base["cells"] = cells
    base["columns"] = [
        {
            "key": k,
            "name": cells[k]["node_name"],
        }
        for k in ordered_tasks
    ]
    base["node_count"] = len(ordered_tasks)

    # 分支枚举：去掉回退边后的 DAG 上枚举 start -> end 路径
    start_set, end_set = set(starts), set(ends)
    branches: list[dict] = []
    on_stack: set[str] = set()

    def dfs(u: str, path_edges: list[dict]):
        if len(branches) >= MAX_PATHS:
            return
        on_stack.add(u)
        if u in end_set or not any(e["id"] not in back for e in adj.get(u, [])):
            branches.append({"edges": list(path_edges), "node_keys": [u]})
            on_stack.discard(u)
            return
        for e in adj.get(u, []):
            if e["id"] in back:
                continue
            v = e["target"]
            if v in on_stack:
                continue
            path_edges.append(e)
            dfs(v, path_edges)
            path_edges.pop()
            if len(branches) >= MAX_PATHS:
                break
        on_stack.discard(u)

    if legacy or any(k in node_map for k in starts):
        for s in starts:
            dfs(s, [])
            if len(branches) >= MAX_PATHS:
                break
    if len(branches) >= MAX_PATHS:
        base["truncated"] = True
        base["warnings"].append(f"分支数量超过 {MAX_PATHS}，仅展示前 {MAX_PATHS} 条")

    def edge_cond_label(e: dict) -> str:
        if not e.get("label"):
            return ""
        src_name = str(node_map.get(e["source"], {}).get("name") or e["source"])
        return f"{src_name}: {e['label']}"

    task_set = set(ordered_tasks)
    branch_rows = []
    seen_keys = set()
    for i, b in enumerate(branches, 1):
        edges = b["edges"]
        # 路径上的节点（含起止）
        nodes_path = []
        if edges:
            nodes_path.append(edges[0]["source"])
            nodes_path += [e["target"] for e in edges]
        else:
            nodes_path = list(b.get("node_keys") or [])
        task_path = [k for k in nodes_path if k in task_set]
        labels = []
        for e in edges:
            lab = edge_cond_label(e)
            if lab and lab not in labels:
                labels.append(lab)
        cond_label = "；".join(labels)
        if cond_label:
            label = cond_label
        elif len(branches) == 1:
            label = "主流程"
        else:
            label = f"分支 {i}"
        route = " → ".join(
            str(node_map.get(k, {}).get("name") or k) for k in nodes_path
        )
        dedupe_key = (tuple(task_path), cond_label)
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        branch_rows.append(
            {
                "id": f"b{i}",
                "label": label,
                "route": route,
                "node_keys": task_path,
                "conditions": labels,
            }
        )

    if not branch_rows:
        # 没有 StartEvent/EndEvent 或图断开：退化为单行，保证所有处理人节点都可见
        branch_rows.append(
            {
                "id": "b1",
                "label": "主流程" if not legacy else "主流程（旧版结构）",
                "route": " → ".join(cells[k]["node_name"] for k in ordered_tasks),
                "node_keys": list(ordered_tasks),
                "conditions": [],
            }
        )
        if not warnings:
            base["warnings"].append("未找到完整的开始→结束路径，已按单行展示所有处理人节点")

    base["branches"] = branch_rows
    base["branch_count"] = len(branch_rows)
    return base


def load_flow_file(path: Path) -> dict:
    key = path.stem
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        out = parse_flow(key, None, path.name)
        out["error"] = f"JSON 解析失败：{exc}"
        return out
    return parse_flow(key, data, path.name)


# ---------------------------------------------------------------------------
# 匹配 + 替换
# ---------------------------------------------------------------------------
def group_matches(spec: dict, flow: dict, cell: dict, flt: dict) -> bool:
    types = flt.get("types") or ["any"]
    if "any" not in types and spec.get("type") not in types:
        return False
    node_kw = (flt.get("node_keyword") or "").strip().lower()
    if node_kw:
        name = str(cell.get("node_name") or "").lower()
        nkey = str(cell.get("node_key") or "").lower()
        if node_kw not in name and node_kw not in nkey:
            return False
    kw = (flt.get("keyword") or "").strip().lower()
    if kw:
        hay = " ".join(
            [
                spec_search_text(spec),
                str(cell.get("node_name") or "").lower(),
                str(flow.get("name") or "").lower(),
                str(flow.get("key") or "").lower(),
            ]
        )
        tokens = [t for t in re.split(r"\s+", kw) if t]
        if not all(t in hay for t in tokens):
            return False
    return True


def find_matches(flows: dict[str, dict], flt: dict) -> list[dict]:
    """flows: key -> parsed flow（需带 _raw 原始字典）。返回匹配的单元格列表。"""
    scope = flt.get("flow_keys") or []
    scope_set = set(scope)
    out = []
    for key in sorted(flows):
        flow = flows[key]
        if not flow.get("valid"):
            continue
        if scope_set and key not in scope_set:
            continue
        for col in flow.get("columns", []):
            nk = col["key"]
            cell = flow["cells"][nk]
            for spec in cell["groups"]:
                if group_matches(spec, flow, cell, flt):
                    out.append(
                        {
                            "flow_key": key,
                            "flow_name": flow["name"],
                            "node_key": nk,
                            "node_name": cell["node_name"],
                            "group_index": spec["group_index"],
                            "before": spec,
                        }
                    )
    return out


def _parse_int_if_possible(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        s = value.strip()
        # 前导 0 保留字符串
        if len(s.lstrip("-")) > 1 and s.lstrip("-").startswith("0"):
            return value
        try:
            return int(s)
        except ValueError:
            return value
    return value


def build_replacement(replacement: dict) -> dict:
    """校验并规范化前端传来的替换规则，返回可直接落盘的 payload。"""
    if not isinstance(replacement, dict):
        raise ValueError("replacement 必须是对象")
    rtype = replacement.get("type")
    if rtype == "user":
        ids = _as_list(replacement.get("ids"))
        if not ids:
            raise ValueError("固定人选替换需要至少一个用户 ID")
        ids = [i.strip() for i in ids if i.strip()]
        if not ids:
            raise ValueError("固定人选替换需要至少一个用户 ID")
        names = _as_list(replacement.get("names"))
        for i in ids:
            if not re.fullmatch(r"[0-9A-Za-z_\-]+", i):
                raise ValueError(f"非法用户 ID：{i}")
        if names and len(names) != len(ids):
            raise ValueError("用户名称数量与 ID 数量不一致（没有名称时请留空）")
        if any("," in n for n in names):
            raise ValueError("用户名称中不能包含英文逗号")
        return {"type": "user", "ids": ids, "names": names}
    if rtype == "creator":
        return {"type": "creator"}
    if rtype == "fields":
        fields = _as_list(replacement.get("fields"))
        if not fields:
            raise ValueError("表单字段替换需要至少一个字段 key")
        field_names = _as_list(replacement.get("field_names"))
        if field_names and len(field_names) != len(fields):
            raise ValueError("字段名称数量与字段 key 数量不一致")
        for f in fields:
            if not re.fullmatch(r"[A-Za-z0-9_\-\.]+", f):
                raise ValueError(f"非法字段 key：{f}")
        return {"type": "fields", "fields": fields, "field_names": field_names}
    if rtype == "script":
        script_key = str(replacement.get("script_key") or "").strip()
        if not script_key:
            raise ValueError("脚本替换需要 script_key")
        input_params = replacement.get("input_params") or []
        if not isinstance(input_params, list):
            raise ValueError("input_params 必须是数组")
        param_values = replacement.get("params") or {}
        if not isinstance(param_values, dict):
            raise ValueError("params 必须是对象")
        # param_values: {inputParam.key: value}
        by_key = {str(p.get("key")): p for p in input_params if isinstance(p, dict) and p.get("key")}
        param_map = {}
        named_params = {}
        for k, v in param_values.items():
            if v is None or (isinstance(v, str) and v.strip() == ""):
                continue
            ip = by_key.get(str(k))
            if not ip or ip.get("id") is None:
                raise ValueError(f"脚本参数 {k} 不在 input_params 中")
            val = _parse_int_if_possible(v) if isinstance(v, str) else v
            param_map[str(ip["id"])] = val
            named_params[str(k)] = val
        return {
            "type": "script",
            "script_key": script_key,
            "script_id": str(replacement.get("script_id") or ""),
            "script_name": str(replacement.get("script_name") or ""),
            "input_params": input_params,
            "param_map": param_map,
            "named_params": named_params,
        }
    raise ValueError(f"不支持的替换类型：{rtype}")


def _set_fixed_ids(group: dict, ids: list[str], names: list[str]) -> None:
    original = group.get("handlerIds")
    if isinstance(original, list):
        new_ids = []
        for i in ids:
            new_ids.append(int(i) if re.fullmatch(r"\d+", i) else i)
        group["handlerIds"] = new_ids
    else:
        group["handlerIds"] = ",".join(ids)
    if original is not None and isinstance(names, list) and names:
        group["handlerNames"] = ",".join(names)
    elif names:
        group["handlerNames"] = ",".join(names)
    else:
        group.pop("handlerNames", None)


def apply_replacement_to_group(group: dict, rep: dict) -> dict:
    """原地修改一个 handlerGroup，返回修改后的 group。"""
    if not isinstance(group, dict):
        group = {}
    rtype = rep["type"]
    # 公共清理：模式切换时清掉可能冲突的旧字段
    def clean_common(keep_mode: bool):
        for k in SCRIPT_KEYS + MODEL_KEYS + USER_KEYS:
            group.pop(k, None)
        group.pop("handlersIncludeCreator", None)
        group.pop("handlerGroups", None)  # 旧版嵌套残留
        if not keep_mode:
            group.pop("getHandlersMode", None)

    if rtype == "user":
        original_mode = group.get("getHandlersMode")
        original_ids = group.get("handlerIds")
        clean_common(keep_mode=False)
        # 保留旧版 handlerIds 的 list 形态
        if isinstance(original_ids, list):
            group["handlerIds"] = [int(i) if re.fullmatch(r"\d+", i) else i for i in rep["ids"]]
        else:
            group["handlerIds"] = ",".join(rep["ids"])
        if rep.get("names"):
            group["handlerNames"] = ",".join(rep["names"])
        _ = original_mode
    elif rtype == "creator":
        clean_common(keep_mode=True)
        group["getHandlersMode"] = "creator"
    elif rtype == "fields":
        clean_common(keep_mode=True)
        group["getHandlersMode"] = "handlersFromModelFields"
        obj = {"fields": list(rep["fields"])}
        if rep.get("field_names"):
            obj["fieldNames"] = list(rep["field_names"])
        group["handlersFromModelFields"] = obj
    elif rtype == "script":
        clean_common(keep_mode=True)
        group["getHandlersMode"] = "handlersFromScript"
        group["handlersFromScriptKey"] = rep["script_key"]
        if rep.get("script_id"):
            group["handlersFromScriptId"] = rep["script_id"]
        if rep.get("script_name"):
            group["handlersFromScriptName"] = rep["script_name"]
        group["handlersFromScriptParamMap"] = dict(rep["param_map"])
        group["handlersFromScriptInputParams"] = copy.deepcopy(rep["input_params"])
        if rep.get("named_params"):
            group["handlersFromScriptParams"] = dict(rep["named_params"])
        else:
            group["handlersFromScriptParams"] = {}
    else:  # pragma: no cover
        raise ValueError(f"不支持的替换类型：{rtype}")
    return group


def preview_replace(raw_flows: dict[str, dict], parsed_flows: dict[str, dict],
                    flt: dict, replacement: dict) -> dict:
    rep = build_replacement(replacement)
    matches = find_matches(parsed_flows, flt)
    flow_hashes = {}
    flow_counts: dict[str, int] = {}
    enriched = []
    for m in matches:
        fk = m["flow_key"]
        if fk not in flow_hashes:
            raw_bytes = json.dumps(
                raw_flows[fk], ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            flow_hashes[fk] = hashlib.sha256(raw_bytes).hexdigest()
        flow_counts[fk] = flow_counts.get(fk, 0) + 1
        group = raw_flows[fk]["nodeMap"][m["node_key"]]["handlerGroups"][m["group_index"]]
        new_group = apply_replacement_to_group(copy.deepcopy(group), rep)
        after_spec = normalize_spec(new_group)
        enriched.append(
            {
                "flow_key": fk,
                "flow_name": m["flow_name"],
                "node_key": m["node_key"],
                "node_name": m["node_name"],
                "group_index": m["group_index"],
                "before": m["before"],
                "before_raw": copy.deepcopy(group),
                "after_raw": new_group,
                "after": after_spec,
            }
        )
    affected = [
        {"flow_key": fk, "flow_name": parsed_flows[fk]["name"], "count": c}
        for fk, c in sorted(flow_counts.items(), key=lambda kv: parsed_flows[kv[0]]["name"])
    ]
    return {
        "matched_count": len(enriched),
        "affected_flows": affected,
        "matches": enriched,
        "flow_hashes": flow_hashes,
        "replacement": rep,
    }


def apply_replace(raw_flows: dict[str, dict], parsed_flows: dict[str, dict],
                  flt: dict, replacement: dict) -> tuple[dict[str, dict], list[dict], dict]:
    """返回 (修改后的 raw_flows 深拷贝, matches, 规范化后的 replacement)。"""
    rep = build_replacement(replacement)
    matches = find_matches(parsed_flows, flt)
    out = copy.deepcopy(raw_flows)
    for m in matches:
        group = out[m["flow_key"]]["nodeMap"][m["node_key"]]["handlerGroups"][m["group_index"]]
        new_group = apply_replacement_to_group(copy.deepcopy(group), rep)
        group.clear()
        group.update(new_group)
    return out, matches, rep


# ---------------------------------------------------------------------------
# 写回 JSON：尽量保持原缩进/结尾换行，减少无意义 diff
# ---------------------------------------------------------------------------
def detect_format(raw_bytes: bytes):
    try:
        text = raw_bytes.decode("utf-8")
    except Exception:
        return 4, False
    indent = 4
    m = re.match(r"\{\r?\n( +)\"", text)
    if m:
        indent = len(m.group(1))
    trailing_nl = text.endswith("\n")
    return indent, trailing_nl


def dumps_flow(data: dict, indent: int, trailing_nl: bool) -> bytes:
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    if trailing_nl:
        text += "\n"
    return text.encode("utf-8")
