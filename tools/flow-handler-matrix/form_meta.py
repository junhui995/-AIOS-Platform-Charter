# -*- coding: utf-8 -*-
"""表单字段元数据与流程条件表达式注解（纯函数，可离线单测）。

流程条件里的 ``formData.type_id != 4`` 这类表达式，会注解为
``formData.type_id(类型) != 4(新需求)``：

- 字段中文名来自设计器页面配置（``pages/<modelKey>/pc-item.json``）中的
  ``modelFieldName`` / ``name``，其次来自数据模型（``data-models/<modelKey>.data-model.json``）；
- 选项值来自页面字段的 ``inputCompo.options``（即平台上的选项字典）；
- 员工 ID 的名称由用户目录（``_user_infos``）解析，只对「用户类字段」生效，
  避免把 ``job_id``、``project_name_id`` 等非员工字段误标成人名。
"""
from __future__ import annotations

import re

# 系统内置字段（页面里通常不出现）的中文名
BUILTIN_FIELD_NAMES = {
    "id": "ID",
    "creator": "发起人",
    "creator_id": "发起人ID",
    "created_at": "创建时间",
    "updated_at": "更新时间",
    "deleted_at": "删除时间",
    "dept_name": "部门名称",
    "job_id": "岗位ID",
    "job_name": "岗位名称",
}

# 明确属于系统用户字段的 key
BUILTIN_USER_FIELDS = {"creator", "creator_id", "submitter", "submitter_id"}

# 用户类字段：key 形如 *_user_id / *_person / handler_id / approver_id ...
USER_FIELD_RE = re.compile(
    r"(^|_)(creator|user|users|person|people|personnel|employee|staff|handler|handlers|"
    r"approver|applicant|submitter|agent|referee|director|quiter|contact|sender|send|"
    r"leader|manager)(_id)?$",
    re.I,
)

# 字段中文名中包含这些词时也视为用户字段
USER_NAME_HINTS = (
    "发起人",
    "审批人",
    "处理人",
    "申请人",
    "提交人",
    "员工",
    "人员",
    "用户",
    "负责人",
    "总监",
    "联系人",
    "签收人",
    "经办人",
)

FORM_FIELD_RE = re.compile(r"formData\.([A-Za-z0-9_]+)(?!\()")
_CMP_OPS = r"==|!=|>=|<=|>|<"
_LITERAL = r"'(?:[^']*)'|\"(?:[^\"]*)\"|[A-Za-z0-9_\-\.]+"
CMP_RE = re.compile(
    r"(formData\.([A-Za-z0-9_]+)(?:\([^)]*\))?)\s*(" + _CMP_OPS + r")\s*(" + _LITERAL + r")"
)
IN_RE = re.compile(
    r"(formData\.([A-Za-z0-9_]+)(?:\([^)]*\))?)\s+(in|not\s+in)\s*([\[\(])([^\]\)]*)([\]\)])",
    re.I,
)


def _clean_name(value) -> str:
    return str(value or "").strip()


def is_user_field(key: str, name: str = "") -> bool:
    """判断字段是否代表「员工/用户」（用于 ID → 姓名注解）。"""
    k = str(key or "")
    if k in BUILTIN_USER_FIELDS:
        return True
    if k and USER_FIELD_RE.search(k):
        return True
    n = str(name or "")
    return bool(n) and any(h in n for h in USER_NAME_HINTS)


def _add_field(fields: dict[str, dict], key, name, options=None, is_user=None) -> None:
    key = _clean_name(key)
    if not key:
        return
    ent = fields.get(key)
    if ent is None:
        ent = {"key": key, "name": "", "options": {}, "is_user": False}
        fields[key] = ent
    name = _clean_name(name)
    if name and not ent["name"]:
        ent["name"] = name
    if options:
        for k, v in options.items():
            ent["options"].setdefault(str(k), str(v))
    if is_user:
        ent["is_user"] = True


def extract_form_fields(page, data_model=None) -> dict[str, dict]:
    """从设计器页面配置 + 数据模型中提取字段名/选项字典/是否用户字段。

    返回 ``{fieldKey: {key, name, options: {id: label}, is_user}}``，
    同一个字段会以 fieldKey / modelFieldKey / valueIdKey 三个别名登记。
    """
    fields: dict[str, dict] = {}

    def walk(node) -> None:
        if isinstance(node, dict):
            input_compo = node.get("inputCompo")
            if isinstance(input_compo, dict):
                name = (
                    node.get("modelFieldName")
                    or node.get("titleContent")
                    or node.get("name")
                    or node.get("fieldName")
                )
                options = {}
                for opt in input_compo.get("options") or []:
                    if isinstance(opt, dict) and opt.get("id") is not None:
                        options[str(opt["id"])] = _clean_name(opt.get("name"))
                key_hint = node.get("fieldKey") or node.get("modelFieldKey") or node.get("valueIdKey")
                user = is_user_field(str(key_hint or ""), _clean_name(name))
                for k in (node.get("fieldKey"), node.get("modelFieldKey"), node.get("valueIdKey")):
                    _add_field(fields, k, name, options, user)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    if isinstance(page, dict):
        walk(page.get("pageConfig") if isinstance(page.get("pageConfig"), dict) else page)

    if isinstance(data_model, dict):
        for f in data_model.get("fields") or []:
            if not isinstance(f, dict):
                continue
            key = f.get("key")
            name = _clean_name(f.get("name"))
            if name == _clean_name(key):
                name = ""
            _add_field(fields, key, name, None, is_user_field(str(key or ""), name))

    for key, name in BUILTIN_FIELD_NAMES.items():
        _add_field(fields, key, name, None, key in BUILTIN_USER_FIELDS)
    return fields


def _unquote(literal: str) -> str:
    lit = literal.strip()
    if len(lit) >= 2 and lit[0] == lit[-1] and lit[0] in ("'", '"'):
        return lit[1:-1]
    return lit


def _value_label(field: dict | None, literal: str, user_names: dict[str, str]) -> str:
    if not field:
        return ""
    val = _unquote(literal)
    if not val:
        return ""
    options = field.get("options") or {}
    if val in options:
        return options[val]
    if field.get("is_user"):
        return user_names.get(val, "")
    return ""


def annotate_condition(text: str, fields: dict[str, dict], user_names: dict[str, str] | None = None) -> str:
    """给条件表达式加中文注解：字段名、选项字典值、员工姓名。"""
    if not isinstance(text, str) or not text:
        return text
    user_names = user_names or {}

    def field_label(key: str) -> str:
        ent = fields.get(key) or {}
        name = ent.get("name") or ""
        return name if name and name != key else ""

    # 1) 字段名：formData.type_id -> formData.type_id(类型)
    def add_field(m: re.Match) -> str:
        key = m.group(1)
        lab = field_label(key)
        return f"{m.group(0)}({lab})" if lab else m.group(0)

    out = FORM_FIELD_RE.sub(add_field, text)

    # 2) in / not in 列表
    def add_in(m: re.Match) -> str:
        key = m.group(2)
        field = fields.get(key)
        items = [it.strip() for it in m.group(5).split(",") if it.strip()]
        new_items = []
        for it in items:
            lab = _value_label(field, it, user_names)
            new_items.append(f"{it}({lab})" if lab and lab != _unquote(it) else it)
        return f"{m.group(1)} {m.group(3)} {m.group(4)}{', '.join(new_items)}{m.group(6)}"

    out = IN_RE.sub(add_in, out)

    # 3) 比较运算：== != > < >= <=
    def add_cmp(m: re.Match) -> str:
        key = m.group(2)
        field = fields.get(key)
        lit = m.group(4)
        lab = _value_label(field, lit, user_names)
        if lab and lab != _unquote(lit):
            return f"{m.group(1)} {m.group(3)} {lit}({lab})"
        return m.group(0)

    out = CMP_RE.sub(add_cmp, out)
    return out


def annotate_conditions(texts, fields, user_names=None) -> list[str]:
    return [annotate_condition(t, fields, user_names) for t in (texts or [])]


def collect_user_ids(text: str, fields: dict[str, dict]) -> set[str]:
    """收集条件里属于用户字段的字面量 ID（用于批量解析员工姓名）。"""
    ids: set[str] = set()
    if not isinstance(text, str) or not text:
        return ids
    for rx, key_group, lit_group in ((CMP_RE, 2, 4), (IN_RE, 2, 5)):
        for m in rx.finditer(text):
            field = fields.get(m.group(key_group))
            if not field or not field.get("is_user"):
                continue
            raw = m.group(lit_group)
            parts = [p.strip() for p in raw.split(",")] if rx is IN_RE else [raw]
            for p in parts:
                v = _unquote(p)
                if v and re.fullmatch(r"[0-9A-Za-z_\-]+", v):
                    ids.add(v)
    return ids
