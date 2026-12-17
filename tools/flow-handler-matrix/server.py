# -*- coding: utf-8 -*-
"""流程处理人矩阵：本地 HTTP 服务（纯标准库）。

启动：
  python server.py            # http://127.0.0.1:8787

数据只读写本地 data/flows 快照；推送生产需要在前端二次确认，并调用
sync_flows.py push（推送前自动备份远端旧文件）。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import flow_model as fm  # noqa: E402
import form_meta as fmeta  # noqa: E402
import sync_flows as sync  # noqa: E402

DATA_DIR = BASE_DIR / "data"
FLOWS_DIR = DATA_DIR / "flows"
MANIFEST_PATH = DATA_DIR / "manifest.json"
BACKUPS_DIR = DATA_DIR / "backups"
PUSH_RESULTS_DIR = DATA_DIR / "push-results"
AUDIT_LOG = DATA_DIR / "audit.log.jsonl"
STATIC_DIR = BASE_DIR / "static"
SYNC_SCRIPT = BASE_DIR / "sync_flows.py"
USER_CACHE_PATH = DATA_DIR / "users-cache.json"
USER_CACHE_TTL = 12 * 3600
USER_FALLBACK_RETRY = 120
FORM_META_DIR = DATA_DIR / "form-meta"
FORM_META_TTL = 12 * 3600
FORM_META_RETRY = 120
REMOTE_DB_CONFIG = "/home/projects/huafu/dataSources/huafu_sj.json"
REMOTE_PAGES_DIR = "/root/studio-server-docker/volumes/products/pages"
REMOTE_MODELS_DIR = "/root/studio-server-docker/volumes/products/data-models"
SAFE_MODEL_KEY = re.compile(r"^[A-Za-z0-9_\-\.]+$")
MAX_CONDITION_TEXTS = 500
MAX_CONDITION_LEN = 4000

MAX_BODY = 4 * 1024 * 1024
LOCK = threading.Lock()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_hash(data: dict) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class FlowStore:
    def __init__(self):
        self._cache: dict[str, dict] = {}
        self._manifest: dict = {}

    # ---- manifest ----
    def manifest(self, reload: bool = False) -> dict:
        if reload or not self._manifest:
            if MANIFEST_PATH.is_file():
                try:
                    self._manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
                except Exception:
                    self._manifest = {}
            else:
                self._manifest = {}
        return self._manifest

    # ---- flow files ----
    def refresh(self) -> None:
        FLOWS_DIR.mkdir(parents=True, exist_ok=True)
        seen = set()
        for p in sorted(FLOWS_DIR.glob("*.json")):
            key = p.stem
            seen.add(key)
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            ent = self._cache.get(key)
            if ent and ent["mtime"] == st.st_mtime_ns and ent["size"] == st.st_size:
                continue
            raw_bytes = p.read_bytes()
            indent, trailing_nl = fm.detect_format(raw_bytes)
            try:
                raw = json.loads(raw_bytes.decode("utf-8"))
                err = None
            except Exception as exc:  # noqa: BLE001
                raw = None
                err = f"JSON 解析失败：{exc}"
            parsed = fm.parse_flow(key, raw, p.name)
            if err:
                parsed["error"] = err
            self._cache[key] = {
                "mtime": st.st_mtime_ns,
                "size": st.st_size,
                "raw_bytes": raw_bytes,
                "raw": raw,
                "parsed": parsed,
                "indent": indent,
                "trailing_nl": trailing_nl,
            }
        for key in list(self._cache):
            if key not in seen:
                del self._cache[key]

    def snapshot(self):
        self.refresh()
        raw_flows = {}
        parsed_flows = {}
        for key, ent in self._cache.items():
            if isinstance(ent["raw"], dict):
                raw_flows[key] = ent["raw"]
                parsed_flows[key] = ent["parsed"]
        return raw_flows, parsed_flows

    def entry(self, key: str) -> dict | None:
        self.refresh()
        return self._cache.get(key)

    def modified_keys(self) -> set[str]:
        manifest = self.manifest()
        mflows = manifest.get("flows") or {}
        out = set()
        for key, ent in self._cache.items():
            base_hash = (mflows.get(key) or {}).get("sha256")
            cur_hash = _sha256_bytes(ent["raw_bytes"])
            if base_hash != cur_hash:
                out.add(key)
        return out

    def summary(self) -> dict:
        self.refresh()
        modified = self.modified_keys()
        manifest = self.manifest()
        flows = []
        totals = {"valid": 0, "invalid": 0, "nodes": 0, "groups": 0, "modified": 0}
        mode_counts = {"user": 0, "creator": 0, "script": 0, "fields": 0, "empty": 0, "other": 0}
        for key in sorted(self._cache, key=lambda k: (self._cache[k]["parsed"].get("name") or k)):
            ent = self._cache[key]
            pf = ent["parsed"]
            groups_total = 0
            script_count = 0
            for cell in pf.get("cells", {}).values():
                for g in cell.get("groups", []):
                    groups_total += 1
                    t = g.get("type", "other")
                    mode_counts[t] = mode_counts.get(t, 0) + 1
                    if t == "script":
                        script_count += 1
            item = {
                "key": key,
                "name": pf.get("name") or key,
                "valid": bool(pf.get("valid")),
                "error": pf.get("error"),
                "legacy": bool(pf.get("legacy")),
                "node_count": pf.get("node_count", 0),
                "branch_count": pf.get("branch_count", 0),
                "truncated": bool(pf.get("truncated")),
                "group_count": groups_total,
                "script_count": script_count,
                "warning_count": len(pf.get("warnings") or []),
                "modified": key in modified,
                "folder_path": pf.get("folder_path", ""),
            }
            flows.append(item)
            if item["valid"]:
                totals["valid"] += 1
            else:
                totals["invalid"] += 1
            totals["nodes"] += item["node_count"]
            totals["groups"] += groups_total
            if key in modified:
                totals["modified"] += 1
        return {
            "flows": flows,
            "stats": {**totals, "modes": mode_counts, "total": len(flows)},
            "pulled_at": manifest.get("pulled_at"),
            "last_pushed_at": manifest.get("last_pushed_at"),
            "ssh_configured": bool(os.environ.get("OA_SSH_PASS") or os.environ.get("OA_SSH_CONFIG")),
        }

    def detail(self, key: str) -> dict | None:
        ent = self.entry(key)
        if not ent:
            return None
        pf = copy.deepcopy(ent["parsed"])
        pf["modified"] = key in self.modified_keys()
        pf["sha256"] = _sha256_bytes(ent["raw_bytes"])
        pf["max_paths"] = fm.MAX_PATHS
        return pf

    def options(self) -> dict:
        _, parsed = self.snapshot()
        scripts: dict[str, dict] = {}
        users: dict[str, dict] = {}
        fields: dict[str, dict] = {}
        for key, pf in parsed.items():
            if not pf.get("valid"):
                continue
            for cell in pf.get("cells", {}).values():
                for spec in cell.get("groups", []):
                    t = spec.get("type")
                    if t == "script":
                        sk = spec.get("script_key") or ""
                        if not sk:
                            continue
                        item = scripts.setdefault(
                            sk,
                            {
                                "script_key": sk,
                                "script_name": spec.get("script_name", ""),
                                "script_id": spec.get("script_id", ""),
                                "input_params": [],
                                "example_params": [],
                                "count": 0,
                            },
                        )
                        item["count"] += 1
                        if not item["input_params"] and spec.get("input_params"):
                            item["input_params"] = spec["input_params"]
                        if spec.get("script_name") and not item["script_name"]:
                            item["script_name"] = spec["script_name"]
                        named = {p["key"]: p["value"] for p in spec.get("params", [])}
                        if named and len(item["example_params"]) < 5:
                            if named not in item["example_params"]:
                                item["example_params"].append(named)
                    elif t == "user":
                        ids = spec.get("ids", [])
                        names = spec.get("names", [])
                        for i, uid in enumerate(ids):
                            uname = names[i] if i < len(names) else ""
                            u = users.setdefault(uid, {"id": uid, "name": uname, "count": 0})
                            u["count"] += 1
                            if uname and not u["name"]:
                                u["name"] = uname
                    elif t == "fields":
                        fkeys = spec.get("fields", [])
                        fnames = spec.get("field_names", [])
                        for i, fk in enumerate(fkeys):
                            fn = fnames[i] if i < len(fnames) else ""
                            f = fields.setdefault(fk, {"field": fk, "name": fn, "count": 0})
                            f["count"] += 1
                            if fn and not f["name"]:
                                f["name"] = fn
        return {
            "scripts": sorted(scripts.values(), key=lambda x: (-x["count"], x["script_key"])),
            "users": sorted(users.values(), key=lambda x: (-x["count"], x["name"], x["id"])),
            "fields": sorted(fields.values(), key=lambda x: (-x["count"], x["field"])),
        }

    def invalidate(self, key: str | None = None) -> None:
        if key is None:
            self._cache.clear()
        else:
            self._cache.pop(key, None)


STORE = FlowStore()


# ---------------------------------------------------------------------------
# 用户目录（用于替换面板输入姓名自动搜索）
# ---------------------------------------------------------------------------
def _unescape_mysql_batch(value: str) -> str:
    """还原 mysql --batch 输出中的反斜杠转义（\\t、\\n、\\\\ 等）。"""
    if "\\" not in value:
        return value
    mapping = {"t": "\t", "n": "\n", "r": "\r", "0": "\0", "\\": "\\"}
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append(mapping.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_user_directory_tsv(text: str) -> list[dict]:
    """解析远端 mysql 批量查询结果：id\\tname\\tdept_name\\tjob_name。"""
    users: list[dict] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        uid = _unescape_mysql_batch(parts[0]).strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        users.append(
            {
                "id": uid,
                "name": _unescape_mysql_batch(parts[1]).strip() if len(parts) > 1 else "",
                "dept_name": _unescape_mysql_batch(parts[2]).strip() if len(parts) > 2 else "",
                "job_name": _unescape_mysql_batch(parts[3]).strip() if len(parts) > 3 else "",
            }
        )
    return users


def search_users(users: list[dict], query: str, limit: int | None = 20) -> list[dict]:
    """按姓名 / ID / 部门 / 岗位搜索用户，结果按相关度排序。"""
    q = (query or "").strip().lower()
    if not q:
        return []
    ranked: list[tuple] = []
    for u in users:
        if not isinstance(u, dict):
            continue
        uid = str(u.get("id") or "")
        name = str(u.get("name") or "")
        dept = str(u.get("dept_name") or "")
        job = str(u.get("job_name") or "")
        nl, il, dl, jl = name.lower(), uid.lower(), dept.lower(), job.lower()
        score = None
        if (nl and nl == q) or (il and il == q):
            score = 0
        elif nl and nl.startswith(q):
            score = 1
        elif il and il.startswith(q):
            score = 2
        elif q in nl:
            score = 3
        elif q in il:
            score = 4
        elif q in dl:
            score = 5
        elif q in jl:
            score = 6
        if score is not None:
            ranked.append((score, len(nl), nl or il, il, name, dept, job, uid))
    ranked.sort(key=lambda item: item[:4])
    out: list[dict] = []
    for item in ranked:
        out.append(
            {
                "id": item[7],
                "name": item[4],
                "dept_name": item[5],
                "job_name": item[6],
            }
        )
        if limit is not None and len(out) >= limit:
            break
    return out


class UserDirectory:
    """远端 _user_infos 用户目录，带本地缓存；远端不可用时回退到流程快照。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._users: list[dict] | None = None
        self._source = ""
        self._fetched_ts = 0.0
        self._stale = False
        self._warning = ""
        self._valid_until = 0.0

    def _load_cache(self) -> tuple[list[dict] | None, float]:
        if not USER_CACHE_PATH.is_file():
            return None, 0.0
        try:
            data = json.loads(USER_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return None, 0.0
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            return None, 0.0
        clean: list[dict] = []
        seen: set[str] = set()
        for u in data["users"]:
            if not isinstance(u, dict):
                continue
            uid = str(u.get("id") or "").strip()
            if not uid or uid in seen:
                continue
            seen.add(uid)
            clean.append(
                {
                    "id": uid,
                    "name": str(u.get("name") or ""),
                    "dept_name": str(u.get("dept_name") or ""),
                    "job_name": str(u.get("job_name") or ""),
                }
            )
        if not clean:
            return None, 0.0
        ts = data.get("fetched_ts")
        if not isinstance(ts, (int, float)):
            ts = 0.0
        return clean, float(ts)

    def _save_cache(self, users: list[dict], ts: float) -> None:
        try:
            USER_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                "fetched_ts": int(ts),
                "source": "remote_mysql",
                "count": len(users),
                "users": users,
            }
            tmp = USER_CACHE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, USER_CACHE_PATH)
        except Exception:
            pass

    def _fetch_remote(self) -> list[dict]:
        ssh_config = os.environ.get("OA_SSH_CONFIG") or None
        if not (ssh_config or os.environ.get("OA_SSH_PASS") or os.environ.get("FLOW_SSH_PASS")):
            raise RuntimeError("未配置 SSH 凭据（OA_SSH_CONFIG / OA_SSH_PASS）")
        args = argparse.Namespace(ssh_config=ssh_config, remote_dir=sync.DEFAULT_REMOTE_DIR)
        try:
            cli = sync._connect(args)
        except SystemExit as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            script = r"""python3 - <<'PY'
import json, os, subprocess, sys
cfg = json.load(open(%s, encoding="utf-8"))
env = dict(os.environ)
env["MYSQL_PWD"] = str(cfg.get("password") or "")
cmd = [
    "mysql",
    "-h", str(cfg.get("host") or "127.0.0.1"),
    "-P", str(cfg.get("port") or "3306"),
    "-u", str(cfg.get("username") or "root"),
    "--default-character-set=utf8mb4",
    "-B", "-N",
    str(cfg.get("database") or "huafu"),
    "-e",
    "SELECT id, IFNULL(name,''), IFNULL(dept_name,''), IFNULL(job_name,'') FROM _user_infos WHERE deleted_at IS NULL",
]
p = subprocess.run(cmd, capture_output=True, env=env, timeout=30)
if p.returncode != 0:
    sys.stderr.write(p.stderr.decode("utf-8", "replace")[:1000])
    sys.exit(p.returncode)
sys.stdout.write(p.stdout.decode("utf-8", "replace"))
PY""" % json.dumps(REMOTE_DB_CONFIG)
            _, stdout, stderr = cli.exec_command(script, timeout=40)
            out = stdout.read().decode("utf-8", "replace")
            err = stderr.read().decode("utf-8", "replace")
            code = stdout.channel.recv_exit_status()
        finally:
            cli.close()
        if code != 0:
            raise RuntimeError((err.strip() or f"远端查询退出码 {code}")[:300])
        users = parse_user_directory_tsv(out)
        if not users:
            raise RuntimeError("远端 _user_infos 未返回用户数据")
        return users

    def _snapshot_users(self) -> list[dict]:
        out: list[dict] = []
        for u in STORE.options().get("users", []):
            uid = str(u.get("id") or "").strip()
            if not uid:
                continue
            out.append(
                {
                    "id": uid,
                    "name": str(u.get("name") or ""),
                    "dept_name": "",
                    "job_name": "",
                }
            )
        return out

    def _set_state(
        self,
        users: list[dict],
        source: str,
        fetched_ts: float,
        stale: bool,
        warning: str,
        valid_until: float,
    ) -> None:
        self._users = users
        self._source = source
        self._fetched_ts = fetched_ts
        self._stale = stale
        self._warning = warning
        self._valid_until = valid_until

    @staticmethod
    def _result(info: dict) -> dict:
        return {
            "users": info["users"],
            "source": info["source"],
            "fetched_at": info["fetched_at"],
            "stale": info["stale"],
            "warning": info["warning"],
        }

    def _current_result(self) -> dict:
        ts = self._fetched_ts
        return self._result(
            {
                "users": self._users or [],
                "source": self._source,
                "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else None,
                "stale": self._stale,
                "warning": self._warning,
            }
        )

    def get_users(self, force: bool = False) -> dict:
        with self._lock:
            now = time.time()
            if not force and self._users is not None and now < self._valid_until:
                return self._current_result()
            cached, cached_ts = self._load_cache()
            if not force and cached and cached_ts and (now - cached_ts) < USER_CACHE_TTL:
                self._set_state(cached, "remote_mysql", cached_ts, False, "", cached_ts + USER_CACHE_TTL)
                return self._current_result()
            try:
                users = self._fetch_remote()
                self._save_cache(users, now)
                self._set_state(users, "remote_mysql", now, False, "", now + USER_CACHE_TTL)
                return self._current_result()
            except Exception as exc:  # noqa: BLE001
                err = str(exc) or exc.__class__.__name__
                fallback_users: list[dict] | None = None
                fallback_source = ""
                fallback_ts = now
                if cached:
                    fallback_users = cached
                    fallback_source = "remote_mysql"
                    fallback_ts = cached_ts or now
                    warning = f"实时获取远端用户目录失败（{err}），使用本地缓存"
                elif self._users:
                    fallback_users = self._users
                    fallback_source = self._source
                    fallback_ts = self._fetched_ts or now
                    warning = f"实时获取远端用户目录失败（{err}），使用上次结果"
                else:
                    try:
                        fallback_users = self._snapshot_users()
                    except Exception:
                        fallback_users = []
                    fallback_source = "snapshot"
                    warning = f"无法获取远端用户目录（{err}），已回退到流程快照中的用户"
                self._set_state(
                    fallback_users,
                    fallback_source,
                    fallback_ts,
                    True,
                    warning,
                    now + USER_FALLBACK_RETRY,
                )
                return self._current_result()

    def search(self, query: str, limit: int = 20, force: bool = False) -> dict:
        q = (query or "").strip()
        if not q:
            return {
                "ok": True,
                "users": [],
                "total": 0,
                "source": None,
                "fetched_at": None,
                "stale": False,
                "warning": "",
            }
        info = self.get_users(force=force)
        hits = search_users(info["users"], q, limit=None)
        return {
            "ok": True,
            "users": hits[: max(1, limit)],
            "total": len(hits),
            "source": info["source"],
            "fetched_at": info["fetched_at"],
            "stale": info["stale"],
            "warning": info["warning"],
        }

    def resolve_ids(self, ids) -> dict[str, str]:
        """按精确 ID 解析用户名称，返回 {id: name}（找不到的 ID 不返回）。"""
        wanted = {str(i).strip() for i in (ids or []) if str(i).strip()}
        if not wanted:
            return {}
        info = self.get_users()
        out: dict[str, str] = {}
        for u in info["users"]:
            uid = str(u.get("id") or "")
            if uid in wanted and u.get("name"):
                out[uid] = str(u["name"])
        return out

    def warmup(self) -> None:
        try:
            self.get_users()
        except Exception:
            pass


USER_DIR = UserDirectory()


def _flow_model_key(flow_key: str) -> str:
    ent = STORE.entry(flow_key)
    if ent and isinstance(ent.get("raw"), dict):
        mk = ent["raw"].get("modelKey")
        if mk:
            return str(mk)
    return flow_key


class FormMetaDirectory:
    """设计器页面/数据模型的字段元数据缓存（用于条件表达式中文注解）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._mem: dict[str, dict] = {}

    def _cache_path(self, model_key: str) -> Path:
        return FORM_META_DIR / f"{model_key}.json"

    def _load_disk(self, model_key: str):
        p = self._cache_path(model_key)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("fields"), dict):
            return None
        return data

    def _save_disk(self, model_key: str, payload: dict) -> None:
        try:
            FORM_META_DIR.mkdir(parents=True, exist_ok=True)
            p = self._cache_path(model_key)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            pass

    def _read_remote_text(self, sftp, path: str) -> str | None:
        try:
            with sftp.open(path, "rb") as f:
                return f.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return None

    def _fetch_remote(self, model_key: str) -> dict:
        ssh_config = os.environ.get("OA_SSH_CONFIG") or None
        if not (ssh_config or os.environ.get("OA_SSH_PASS") or os.environ.get("FLOW_SSH_PASS")):
            raise RuntimeError("未配置 SSH 凭据（OA_SSH_CONFIG / OA_SSH_PASS）")
        args = argparse.Namespace(ssh_config=ssh_config, remote_dir=sync.DEFAULT_REMOTE_DIR)
        try:
            cli = sync._connect(args)
        except SystemExit as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            sftp = cli.open_sftp()
            page_text = self._read_remote_text(sftp, f"{REMOTE_PAGES_DIR}/{model_key}/pc-item.json")
            model_text = self._read_remote_text(sftp, f"{REMOTE_MODELS_DIR}/{model_key}.data-model.json")
        finally:
            cli.close()
        if page_text is None:
            raise RuntimeError(f"设计器页面配置不存在：pages/{model_key}/pc-item.json")
        try:
            page = json.loads(page_text)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"页面配置不是合法 JSON：{exc}") from exc
        data_model = None
        if model_text is not None:
            try:
                data_model = json.loads(model_text)
            except Exception:
                data_model = None
        fields = fmeta.extract_form_fields(page, data_model)
        model_name = ""
        if isinstance(data_model, dict):
            model_name = str(data_model.get("name") or "")
        return {
            "model_key": model_key,
            "model_name": model_name,
            "fields": fields,
            "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "fetched_ts": int(time.time()),
        }

    def get(self, model_key: str, force: bool = False) -> dict:
        model_key = str(model_key or "").strip()
        if not model_key or not SAFE_MODEL_KEY.fullmatch(model_key) or ".." in model_key:
            return {
                "model_key": model_key,
                "fields": {},
                "source": "unavailable",
                "fetched_at": None,
                "stale": False,
                "warning": "非法的模型 Key",
            }
        now = time.time()
        with self._lock:
            ent = self._mem.get(model_key)
            if not force and ent and now < ent.get("valid_until", 0):
                return ent["result"]
            disk = self._load_disk(model_key)
            if (
                not force
                and disk
                and isinstance(disk.get("fetched_ts"), (int, float))
                and (now - float(disk["fetched_ts"])) < FORM_META_TTL
            ):
                result = {
                    "model_key": model_key,
                    "model_name": disk.get("model_name", ""),
                    "fields": disk.get("fields") or {},
                    "source": "cache",
                    "fetched_at": disk.get("fetched_at"),
                    "stale": False,
                    "warning": "",
                }
                self._mem[model_key] = {"valid_until": float(disk["fetched_ts"]) + FORM_META_TTL, "result": result}
                return result
            try:
                payload = self._fetch_remote(model_key)
                self._save_disk(model_key, payload)
                result = {
                    "model_key": model_key,
                    "model_name": payload.get("model_name", ""),
                    "fields": payload.get("fields") or {},
                    "source": "remote_studio",
                    "fetched_at": payload.get("fetched_at"),
                    "stale": False,
                    "warning": "",
                }
                self._mem[model_key] = {"valid_until": now + FORM_META_TTL, "result": result}
                return result
            except Exception as exc:  # noqa: BLE001
                err = str(exc) or exc.__class__.__name__
                if disk:
                    result = {
                        "model_key": model_key,
                        "model_name": disk.get("model_name", ""),
                        "fields": disk.get("fields") or {},
                        "source": "cache",
                        "fetched_at": disk.get("fetched_at"),
                        "stale": True,
                        "warning": f"读取设计器表单配置失败（{err}），使用本地缓存",
                    }
                else:
                    result = {
                        "model_key": model_key,
                        "model_name": "",
                        "fields": {},
                        "source": "unavailable",
                        "fetched_at": None,
                        "stale": False,
                        "warning": f"读取设计器表单配置失败（{err}），条件将保持英文原文",
                    }
                self._mem[model_key] = {"valid_until": now + FORM_META_RETRY, "result": result}
                return result


FORM_META = FormMetaDirectory()


def _normalize_filter(flt) -> dict:
    if not isinstance(flt, dict):
        raise ValueError("filter 必须是对象")
    flow_keys = flt.get("flow_keys") or []
    if not isinstance(flow_keys, list):
        raise ValueError("flow_keys 必须是数组")
    types = flt.get("types") or ["any"]
    if not isinstance(types, list):
        raise ValueError("types 必须是数组")
    allowed = {"any", "user", "creator", "script", "fields", "empty", "other"}
    bad = [t for t in types if t not in allowed]
    if bad:
        raise ValueError(f"未知的 types：{bad}")
    return {
        "flow_keys": [str(k) for k in flow_keys if k],
        "node_keyword": str(flt.get("node_keyword") or ""),
        "types": [str(t) for t in types],
        "keyword": str(flt.get("keyword") or ""),
    }


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(BASE_DIR))
    except ValueError:
        return str(path)


def _audit(record: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), **record}
    with AUDIT_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def api_apply(body: dict) -> dict:
    with LOCK:
        flt = _normalize_filter(body.get("filter") or {})
        replacement = body.get("replacement") or {}
        expected_count = body.get("expected_count")
        client_hashes = body.get("flow_hashes") or {}
        raw_flows, parsed_flows = STORE.snapshot()
        preview = fm.preview_replace(raw_flows, parsed_flows, flt, replacement)
        if expected_count is not None and int(expected_count) != preview["matched_count"]:
            return {
                "ok": False,
                "status": 409,
                "error": "本地文件在预览后已发生变化（匹配数量不一致），请重新预览",
                "current_matched_count": preview["matched_count"],
            }
        for fk, h in client_hashes.items():
            if fk not in raw_flows or _canonical_hash(raw_flows[fk]) != h:
                return {
                    "ok": False,
                    "status": 409,
                    "error": f"流程 {fk} 在预览后已被修改，请重新预览",
                }
        if preview["matched_count"] == 0:
            return {
                "ok": False,
                "status": 400,
                "error": "没有匹配到任何处理人配置，未做修改",
            }

        ts = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        backup_dir = BACKUPS_DIR / ts
        backup_flows = backup_dir / "flows"
        backup_flows.mkdir(parents=True, exist_ok=True)
        affected_keys = sorted({m["flow_key"] for m in preview["matches"]})
        for fk in affected_keys:
            ent = STORE.entry(fk)
            (backup_flows / f"{fk}.json").write_bytes(ent["raw_bytes"])

        new_raw, matches, rep = fm.apply_replace(raw_flows, parsed_flows, flt, replacement)
        written = []
        counts: dict[str, int] = {}
        for m in matches:
            counts[m["flow_key"]] = counts.get(m["flow_key"], 0) + 1
        for fk in affected_keys:
            ent = STORE.entry(fk)
            out_bytes = fm.dumps_flow(new_raw[fk], ent["indent"], ent["trailing_nl"])
            # 写前自检
            json.loads(out_bytes.decode("utf-8"))
            target = FLOWS_DIR / f"{fk}.json"
            tmp = target.with_suffix(".json.tmp")
            tmp.write_bytes(out_bytes)
            os.replace(tmp, target)
            STORE.invalidate(fk)
            written.append(
                {
                    "flow_key": fk,
                    "flow_name": parsed_flows[fk]["name"],
                    "count": counts.get(fk, 0),
                }
            )

        report = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "action": "apply-replace",
            "backup_dir": str(backup_dir),
            "filter": flt,
            "replacement": rep,
            "matched_count": preview["matched_count"],
            "written": written,
            "matches": [
                {
                    "flow_key": m["flow_key"],
                    "node_key": m["node_key"],
                    "group_index": m["group_index"],
                    "before": m["before"],
                    "after": m["after"],
                    "before_raw": m["before_raw"],
                    "after_raw": m["after_raw"],
                }
                for m in preview["matches"]
            ],
        }
        (backup_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        shown_backup = _display_path(backup_dir)
        _audit(
            {
                "action": "apply-replace",
                "backup_dir": shown_backup,
                "matched_count": preview["matched_count"],
                "written": written,
                "filter": flt,
                "replacement": {
                    k: v
                    for k, v in rep.items()
                    if k in ("type", "ids", "names", "script_key", "script_name", "fields", "field_names")
                },
            }
        )
        return {
            "ok": True,
            "matched_count": preview["matched_count"],
            "written": written,
            "backup_dir": shown_backup,
        }


def api_push(body: dict) -> dict:
    with LOCK:
        if body.get("confirm") != "PUSH":
            return {"ok": False, "status": 400, "error": "需要输入 PUSH 确认才能推送到生产"}
        keys = body.get("keys") or []
        if not isinstance(keys, list) or not keys:
            return {"ok": False, "status": 400, "error": "没有指定要推送的流程"}
        import re

        keys = sorted({str(k) for k in keys})
        if any(not re.fullmatch(r"[A-Za-z0-9_\-\.]+", k) or ".." in k for k in keys):
            return {"ok": False, "status": 400, "error": "包含非法 flowKey"}
        STORE.refresh()
        missing = [k for k in keys if not (FLOWS_DIR / f"{k}.json").is_file()]
        if missing:
            return {"ok": False, "status": 400, "error": f"本地不存在这些流程：{missing}"}
        if not (os.environ.get("OA_SSH_PASS") or os.environ.get("OA_SSH_CONFIG")):
            return {
                "ok": False,
                "status": 400,
                "error": "未配置 SSH 凭据：启动服务前设置环境变量 OA_SSH_PASS（或 OA_SSH_CONFIG 指向凭据 JSON）",
            }
        PUSH_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        result_ts = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        push_report_path = PUSH_RESULTS_DIR / f"{result_ts}.json"
        cmd = [
            sys.executable,
            str(SYNC_SCRIPT),
            "push",
            "--keys",
            ",".join(keys),
            "--yes",
            "--report",
            str(push_report_path),
        ]
        if os.environ.get("OA_SSH_CONFIG"):
            cmd += ["--ssh-config", os.environ["OA_SSH_CONFIG"]]
        try:
            # Windows 下子进程默认用 GBK 输出到管道，父进程按 UTF-8 解码会乱码；
            # 显式要求子进程使用 UTF-8，并屏蔽 paramiko/cryptography 的弃用告警。
            child_env = os.environ.copy()
            child_env["PYTHONUTF8"] = "1"
            child_env["PYTHONIOENCODING"] = "utf-8"
            child_env["PYTHONWARNINGS"] = "ignore"
            proc = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                env=child_env,
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": 500, "error": f"调用同步脚本失败：{exc}"}
        output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        sync_report = None
        if push_report_path.is_file():
            try:
                sync_report = json.loads(push_report_path.read_text(encoding="utf-8"))
            except Exception:
                sync_report = None
        ok = proc.returncode == 0
        if ok:
            manifest = copy.deepcopy(STORE.manifest())
            mflows = manifest.setdefault("flows", {})
            for k in keys:
                p = FLOWS_DIR / f"{k}.json"
                data = p.read_bytes()
                mflows[k] = {"file": p.name, "size": len(data), "sha256": _sha256_bytes(data)}
            manifest["last_pushed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            MANIFEST_PATH.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            STORE.manifest(reload=True)
        _audit(
            {
                "action": "push",
                "keys": keys,
                "returncode": proc.returncode,
                "ok": ok,
                "report_file": _display_path(push_report_path),
                "sync_report": sync_report,
                "output_tail": output[-2000:],
            }
        )
        return {
            "ok": ok,
            "status": 200 if ok else 500,
            "returncode": proc.returncode,
            "output": output,
            "keys": keys,
            "report_file": _display_path(push_report_path),
            "sync_report": sync_report,
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "FlowHandlerMatrix/1.0"

    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    # ---- helpers ----
    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"请求体不是合法 JSON：{exc}") from exc
        if not isinstance(body, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return body

    def _serve_static(self, rel: str):
        if rel in ("", "/"):
            rel = "index.html"
        rel = rel.lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return
        if not target.is_file():
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    # ---- GET ----
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path == "/api/flows":
                self._json(200, STORE.summary())
            elif path.startswith("/api/flows/"):
                key = path[len("/api/flows/"):]
                detail = STORE.detail(key)
                if detail is None:
                    self._json(404, {"ok": False, "error": f"流程不存在：{key}"})
                else:
                    self._json(200, detail)
            elif path == "/api/options":
                self._json(200, STORE.options())
            elif path == "/api/users/search":
                params = parse_qs(parsed.query)
                q = (params.get("q") or [""])[0]
                try:
                    limit = int((params.get("limit") or ["20"])[0])
                except (TypeError, ValueError):
                    limit = 20
                limit = max(1, min(limit, 50))
                force = (params.get("refresh") or [""])[0].lower() in ("1", "true", "yes")
                self._json(200, USER_DIR.search(q, limit=limit, force=force))
            elif path == "/api/users/resolve":
                params = parse_qs(parsed.query)
                ids = (params.get("ids") or [""])[0].split(",")
                ids = [i.strip() for i in ids if i.strip()][:200]
                names = USER_DIR.resolve_ids(ids)
                self._json(
                    200,
                    {
                        "users": [{"id": i, "name": names[i]} for i in ids if i in names],
                        "unknown": [i for i in ids if i not in names],
                    },
                )
            elif path.startswith("/api/form-meta/"):
                flow_key = path[len("/api/form-meta/"):]
                params = parse_qs(parsed.query)
                force = (params.get("refresh") or [""])[0].lower() in ("1", "true", "yes")
                model_key = _flow_model_key(flow_key)
                self._json(200, {"ok": True, "flow_key": flow_key, "model_key": model_key, **FORM_META.get(model_key, force=force)})
            elif path == "/api/changes":
                summary = STORE.summary()
                modified = [f for f in summary["flows"] if f["modified"]]
                self._json(
                    200,
                    {
                        "modified": modified,
                        "pulled_at": summary["pulled_at"],
                        "last_pushed_at": summary["last_pushed_at"],
                        "ssh_configured": summary["ssh_configured"],
                    },
                )
            elif path == "/api/audit":
                lines = []
                if AUDIT_LOG.is_file():
                    for line in AUDIT_LOG.read_text(encoding="utf-8").splitlines()[-100:]:
                        try:
                            lines.append(json.loads(line))
                        except Exception:
                            pass
                self._json(200, {"entries": list(reversed(lines))})
            elif path == "/" or path.startswith("/static/"):
                self._serve_static(path[len("/static/"):] if path.startswith("/static/") else path)
            else:
                self._json(404, {"ok": False, "error": "not found"})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"服务器内部错误：{exc}"})

    # ---- POST ----
    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            body = self._read_json()
            if path == "/api/preview-replace":
                with LOCK:
                    raw_flows, parsed_flows = STORE.snapshot()
                    flt = _normalize_filter(body.get("filter") or {})
                    preview = fm.preview_replace(
                        raw_flows, parsed_flows, flt, body.get("replacement") or {}
                    )
                self._json(200, {"ok": True, **preview})
            elif path == "/api/apply-replace":
                res = api_apply(body)
                status = 200 if res.get("ok") else int(res.get("status", 400))
                self._json(status, res)
            elif path == "/api/annotate-conditions":
                flow_key = str(body.get("flow_key") or "").strip()
                texts = body.get("texts")
                if not isinstance(texts, list) or not texts:
                    raise ValueError("texts 必须是非空数组")
                if len(texts) > MAX_CONDITION_TEXTS:
                    raise ValueError(f"texts 最多 {MAX_CONDITION_TEXTS} 条")
                texts = [str(t)[:MAX_CONDITION_LEN] if t is not None else "" for t in texts]
                model_key = _flow_model_key(flow_key)
                meta = FORM_META.get(model_key)
                fields = meta.get("fields") or {}
                user_ids: set[str] = set()
                for t in texts:
                    user_ids |= fmeta.collect_user_ids(t, fields)
                user_names = USER_DIR.resolve_ids(sorted(user_ids)) if user_ids else {}
                self._json(
                    200,
                    {
                        "ok": True,
                        "flow_key": flow_key,
                        "model_key": model_key,
                        "texts": fmeta.annotate_conditions(texts, fields, user_names),
                        "source": meta.get("source"),
                        "stale": bool(meta.get("stale")),
                        "warning": meta.get("warning") or "",
                    },
                )
            elif path == "/api/push":
                res = api_push(body)
                status = 200 if res.get("ok") else int(res.get("status", 400))
                self._json(status, res)
            else:
                self._json(404, {"ok": False, "error": "not found"})
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"服务器内部错误：{exc}"})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="流程处理人矩阵本地服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args(argv)
    FLOWS_DIR.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    # 后台预热用户目录缓存，避免首次输入姓名时等待 SSH/MySQL 查询
    threading.Thread(target=USER_DIR.warmup, name="user-directory-warmup", daemon=True).start()
    print(f"流程处理人矩阵已启动：http://{args.host}:{args.port}")
    print(f"本地快照目录：{FLOWS_DIR}")
    if not any(FLOWS_DIR.glob("*.json")):
        print("提示：data/flows 为空，请先运行 python sync_flows.py pull 拉取流程定义")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
