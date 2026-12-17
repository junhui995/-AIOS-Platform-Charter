# -*- coding: utf-8 -*-
"""同步 OA 流程定义 JSON（只改设计态流程文件，不碰数据库）。

用法：
  python sync_flows.py pull
  python sync_flows.py push --keys KEY1,KEY2
  python sync_flows.py push --diff            # 本地与远端内容不同的文件才推

连接信息从环境变量读取（不要把密码写进仓库）：
  OA_SSH_HOST / OA_SSH_PORT / OA_SSH_USER / OA_SSH_PASS
或者用 --ssh-config 指向保存了 host/user_name/password/port 的 JSON 文件。

远端目录默认 /home/projects/huafu/flows，可用 --remote-dir 覆盖。

推送（push）会做三件事：
  1. 备份并原子写入 /home/projects/huafu/flows/<flowKey>.json（OA 运行端读取）；
  2. 同步新 VS Next 设计器的设计态源文件
     /root/studio-server-docker/volumes/products/flows/local/<flowKey>.flow.json：
       - 若设计器源文件与推送前 huafu 内容语义一致，整文件同步为本地快照；
       - 若设计器源文件与 huafu 存在既有漂移，只对本次被替换的节点定向更新
         handlerGroups，保留设计器里的其它差异，不整文件覆盖；
  3. 调用 OA 运行端与设计器后端的 resetFlow 接口，清理各自的流程内存缓存。
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import os
import posixpath
import re
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOCAL_FLOWS = DATA_DIR / "flows"
MANIFEST = DATA_DIR / "manifest.json"
DEFAULT_REMOTE_DIR = "/home/projects/huafu/flows"
REMOTE_BACKUP_DIR = "/home/projects/huafu/flows_backup/flow-handler-matrix"
DEFAULT_STUDIO_DIR = "/root/studio-server-docker/volumes/products/flows/local"
DEFAULT_OA_RESET_URL = "http://127.0.0.1:80/api/flow/resetFlow"
DEFAULT_STUDIO_RESET_URL = "http://127.0.0.1:3456/studio-server/api/flow/resetFlow"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _connect(args):
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import paramiko  # 延迟导入：只看本地快照时不需要装 paramiko

    host = os.environ.get("OA_SSH_HOST", "47.99.243.183")
    port = int(os.environ.get("OA_SSH_PORT", "22"))
    user = os.environ.get("OA_SSH_USER", "root")
    password = os.environ.get("OA_SSH_PASS") or os.environ.get("FLOW_SSH_PASS", "")
    if args.ssh_config:
        cfg = json.loads(Path(args.ssh_config).read_text(encoding="utf-8"))
        host = cfg.get("host", host)
        port = int(cfg.get("port", port))
        user = cfg.get("user_name") or cfg.get("user") or user
        password = cfg.get("password") or password
    if not password:
        raise SystemExit("缺少 SSH 密码：设置 OA_SSH_PASS 环境变量，或传 --ssh-config <json>")
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(host, port=port, username=user, password=password, timeout=30)
    return cli


def pull(args) -> int:
    cli = _connect(args)
    try:
        sftp = cli.open_sftp()
        remote_dir = args.remote_dir
        entries = sftp.listdir_attr(remote_dir)
        jsons = sorted(
            [e for e in entries if e.filename.endswith(".json")],
            key=lambda e: e.filename,
        )
        LOCAL_FLOWS.mkdir(parents=True, exist_ok=True)
        manifest = {
            "pulled_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "remote_dir": remote_dir,
            "flows": {},
        }
        for i, e in enumerate(jsons, 1):
            remote_path = posixpath.join(remote_dir, e.filename)
            with sftp.open(remote_path, "rb") as f:
                data = f.read()
            local_path = LOCAL_FLOWS / e.filename
            tmp = local_path.with_suffix(".json.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, local_path)
            key = e.filename[:-5]
            manifest["flows"][key] = {
                "file": e.filename,
                "size": len(data),
                "sha256": _sha256(data),
            }
            if i % 25 == 0 or i == len(jsons):
                print(f"  已下载 {i}/{len(jsons)}")
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        MANIFEST.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        # 清理远端已不存在的本地快照
        keep = {e.filename for e in jsons}
        for p in LOCAL_FLOWS.glob("*.json"):
            if p.name not in keep:
                p.unlink()
        print(f"完成：本地快照 {len(jsons)} 个流程 -> {LOCAL_FLOWS}")
        return 0
    finally:
        cli.close()


def _equivalent(a: bytes, b: bytes) -> bool:
    """内容相同，或仅 JSON 对象键顺序/缩进不同但语义相同。"""
    if a == b:
        return True
    try:
        return json.loads(a.decode("utf-8")) == json.loads(b.decode("utf-8"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 推送辅助（纯函数部分可离线单测）
# ---------------------------------------------------------------------------
def _parse_flow_obj(data: bytes | None):
    if data is None:
        return None
    try:
        obj = json.loads(data.decode("utf-8"))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _handler_diff_nodes(old_flow: dict | None, new_flow: dict | None) -> list[str]:
    """列出 new_flow 相对 old_flow 中 handlerGroups 发生变化的已有节点。"""
    if not isinstance(old_flow, dict) or not isinstance(new_flow, dict):
        return []
    old_nm = old_flow.get("nodeMap")
    new_nm = new_flow.get("nodeMap")
    if not isinstance(old_nm, dict) or not isinstance(new_nm, dict):
        return []
    changed: list[str] = []
    for node_key, new_node in new_nm.items():
        if not isinstance(new_node, dict):
            continue
        old_node = old_nm.get(node_key)
        if not isinstance(old_node, dict):
            continue
        if old_node.get("handlerGroups") != new_node.get("handlerGroups"):
            changed.append(node_key)
    return changed


def _patch_studio_flow(studio_flow: dict, local_flow: dict, node_keys: list[str]):
    """在 studio_flow 副本上只更新指定节点的 handlerGroups。

    返回 (new_flow, patched, missing, unchanged)。
    """
    out = copy.deepcopy(studio_flow)
    s_nm = out.get("nodeMap") if isinstance(out.get("nodeMap"), dict) else {}
    l_nm = local_flow.get("nodeMap") if isinstance(local_flow.get("nodeMap"), dict) else {}
    patched: list[str] = []
    missing: list[str] = []
    unchanged: list[str] = []
    for node_key in node_keys:
        s_node = s_nm.get(node_key)
        l_node = l_nm.get(node_key)
        if not isinstance(s_node, dict) or not isinstance(l_node, dict):
            missing.append(node_key)
            continue
        if s_node.get("handlerGroups") == l_node.get("handlerGroups"):
            unchanged.append(node_key)
            continue
        if "handlerGroups" in l_node:
            s_node["handlerGroups"] = copy.deepcopy(l_node["handlerGroups"])
        else:
            s_node.pop("handlerGroups", None)
        patched.append(node_key)
    return out, patched, missing, unchanged


def _detect_format(raw_bytes: bytes):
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


def _dumps_flow(data: dict, indent: int, trailing_nl: bool) -> bytes:
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    if trailing_nl:
        text += "\n"
    return text.encode("utf-8")


def _read_remote(sftp, path: str) -> bytes | None:
    try:
        with sftp.open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write_atomic(sftp, path: str, data: bytes) -> None:
    tmp = path + ".flow-matrix.tmp"
    with sftp.open(tmp, "wb") as f:
        f.write(data)
    sftp.posix_rename(tmp, path)


def _mkdir_p(sftp, path: str) -> None:
    parts = [p for p in path.split("/") if p]
    cur = ""
    for p in parts:
        cur += "/" + p
        try:
            sftp.stat(cur)
        except FileNotFoundError:
            try:
                sftp.mkdir(cur)
            except Exception:
                pass


def _backup_bytes(sftp, path: str, data: bytes) -> None:
    _mkdir_p(sftp, posixpath.dirname(path))
    with sftp.open(path, "wb") as f:
        f.write(data)


def _find_latest_huafu_backup(sftp, backup_root: str, key: str) -> str | None:
    """找到该 flowKey 最近一次推送前的远端 huafu 备份路径。"""
    try:
        entries = sftp.listdir_attr(backup_root)
    except Exception:
        return None
    candidates = []
    for e in entries:
        name = e.filename
        if not name or name == "studio":
            continue
        if not re.match(r"^\d{8}-\d{6}", name):
            continue
        candidates.append(name)
    for name in sorted(candidates, reverse=True):
        path = posixpath.join(backup_root, name, key + ".json")
        try:
            sftp.stat(path)
            return path
        except Exception:
            continue
    return None


def _reset_remote_flow(cli, url: str, flow_key: str, expected: dict | None = None) -> dict:
    """通过本机回环地址调用远端服务 resetFlow，并校验返回的 nodeMap。"""
    payload = json.dumps(
        {"url": url, "flowKey": flow_key, "expected": expected or {}},
        ensure_ascii=False,
    ).encode("utf-8")
    token = base64.b64encode(payload).decode("ascii")
    script = """python3 - <<'PY'
import base64, json, urllib.request, urllib.error
cfg = json.loads(base64.b64decode("%s").decode("utf-8"))
body = json.dumps({"flowKey": cfg["flowKey"]}).encode("utf-8")
req = urllib.request.Request(cfg["url"], data=body, headers={"Content-Type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", "replace")
        status = resp.status
except urllib.error.HTTPError as e:
    raw = e.read().decode("utf-8", "replace")
    print(json.dumps({"ok": False, "status": e.code, "error": raw[:500]}, ensure_ascii=False))
    raise SystemExit(0)
except Exception as e:
    print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
    raise SystemExit(0)
try:
    data = json.loads(raw)
except Exception:
    print(json.dumps({"ok": False, "status": status, "error": "响应不是 JSON: " + raw[:300]}, ensure_ascii=False))
    raise SystemExit(0)
if isinstance(data, dict):
    if data.get("error"):
        print(json.dumps({"ok": False, "status": status, "error": str(data.get("error"))}, ensure_ascii=False))
        raise SystemExit(0)
    if data.get("success") is False:
        msg = data.get("error") or data.get("message") or raw[:300]
        print(json.dumps({"ok": False, "status": status, "error": str(msg)}, ensure_ascii=False))
        raise SystemExit(0)
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    flow = inner.get("flowConfig") if isinstance(inner, dict) else None
    if flow is None and isinstance(inner, dict) and isinstance(inner.get("nodeMap"), dict):
        flow = inner
else:
    flow = None
if not isinstance(flow, dict) or not isinstance(flow.get("nodeMap"), dict):
    print(json.dumps({"ok": False, "status": status, "error": "响应中缺少 flowConfig.nodeMap: " + raw[:200]}, ensure_ascii=False))
    raise SystemExit(0)
node_map = flow.get("nodeMap") or {}
mismatch = []
for nk, expected in (cfg.get("expected") or {}).items():
    node = node_map.get(nk)
    actual = node.get("handlerGroups") if isinstance(node, dict) else None
    if actual != expected:
        mismatch.append({"node_key": nk, "expected": expected, "actual": actual})
out = {"ok": not mismatch, "status": status, "node_count": len(node_map)}
if mismatch:
    out["error"] = "刷新后节点处理人配置与预期不一致"
    out["mismatches"] = mismatch
print(json.dumps(out, ensure_ascii=False))
PY""" % token
    try:
        _, stdout, stderr = cli.exec_command(script, timeout=35)
        out = stdout.read().decode("utf-8", "replace").strip()
        err = stderr.read().decode("utf-8", "replace").strip()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"调用 resetFlow 失败：{exc}"}
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if lines:
        try:
            obj = json.loads(lines[-1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {"ok": False, "error": (out or err or "resetFlow 无输出")[:500]}


def _write_report(path: str | None, report: dict) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


def push(args) -> int:
    if not args.yes:
        print("推送会修改生产 flows/*.json 与设计器源文件（推送前会自动在远端备份）。确认请加 --yes")
        return 2
    cli = _connect(args)
    report = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "remote_dir": args.remote_dir,
        "studio_dir": getattr(args, "studio_dir", DEFAULT_STUDIO_DIR),
        "keys": [],
        "results": [],
        "ok": False,
    }
    try:
        sftp = cli.open_sftp()
        remote_dir = args.remote_dir
        studio_dir = getattr(args, "studio_dir", DEFAULT_STUDIO_DIR)
        oa_reset_url = getattr(args, "oa_reset_url", DEFAULT_OA_RESET_URL)
        studio_reset_url = getattr(args, "studio_reset_url", DEFAULT_STUDIO_RESET_URL)
        if args.keys:
            keys = [k.strip() for k in args.keys.split(",") if k.strip()]
        elif args.diff:
            keys = sorted(p.stem for p in LOCAL_FLOWS.glob("*.json"))
        else:
            raise SystemExit("请指定 --keys KEY1,KEY2 或 --diff")
        report["keys"] = keys

        run_ts = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        huafu_backup_dir = f"{REMOTE_BACKUP_DIR}/{run_ts}"
        studio_backup_dir = f"{REMOTE_BACKUP_DIR}/studio/{run_ts}"

        plans: list[dict] = []
        for key in keys:
            if "/" in key or "\\" in key or ".." in key:
                print(f"  [跳过] 非法 flowKey：{key}")
                continue
            local_path = LOCAL_FLOWS / (key + ".json")
            if not local_path.is_file():
                print(f"  [跳过] 本地不存在 {key}.json")
                continue
            local_data = local_path.read_bytes()
            local_flow = _parse_flow_obj(local_data)
            if local_flow is None:
                print(f"  [跳过] 本地 {key}.json 不是合法 JSON 对象")
                report["results"].append(
                    {"key": key, "error": "本地流程文件不是合法 JSON 对象"}
                )
                continue

            huafu_path = posixpath.join(remote_dir, key + ".json")
            remote_data = _read_remote(sftp, huafu_path)
            remote_flow = _parse_flow_obj(remote_data)
            if remote_data is None:
                huafu_needs_write = True
            elif args.diff:
                huafu_needs_write = not _equivalent(local_data, remote_data)
            else:
                huafu_needs_write = local_data != remote_data

            studio_path = posixpath.join(studio_dir, key + ".flow.json")
            studio_data = _read_remote(sftp, studio_path)
            studio_flow = _parse_flow_obj(studio_data) if studio_data is not None else None
            studio_exists = studio_data is not None

            baseline_flow = None
            handler_nodes: list[str] = []
            backup_src = None
            if huafu_needs_write:
                baseline_flow = remote_flow
                if remote_flow is not None:
                    handler_nodes = _handler_diff_nodes(remote_flow, local_flow)
                elif studio_flow is not None:
                    handler_nodes = _handler_diff_nodes(studio_flow, local_flow)
            else:
                # huafu 已与本地一致：可能是之前推过 huafu 但设计器尚未同步。
                # 用最近一次推送前的备份找出“那一次”改过哪些处理人节点。
                backup_src = _find_latest_huafu_backup(sftp, REMOTE_BACKUP_DIR, key)
                if backup_src:
                    backup_flow = _parse_flow_obj(_read_remote(sftp, backup_src))
                    if backup_flow is not None:
                        baseline_flow = backup_flow
                        pending = _handler_diff_nodes(backup_flow, local_flow)
                        if studio_flow is not None:
                            s_nm = studio_flow.get("nodeMap") or {}
                            l_nm = local_flow.get("nodeMap") or {}
                            for nk in pending:
                                s_node = s_nm.get(nk)
                                l_node = l_nm.get(nk)
                                if (
                                    isinstance(s_node, dict)
                                    and isinstance(l_node, dict)
                                    and s_node.get("handlerGroups")
                                    != l_node.get("handlerGroups")
                                ):
                                    handler_nodes.append(nk)
                        else:
                            handler_nodes = pending

            plan = {
                "key": key,
                "local_data": local_data,
                "local_flow": local_flow,
                "remote_data": remote_data,
                "huafu_needs_write": huafu_needs_write,
                "huafu_path": huafu_path,
                "huafu_backup": None,
                "backup_src": backup_src,
                "studio_path": studio_path,
                "studio_data": studio_data,
                "studio_flow": studio_flow,
                "studio_exists": studio_exists,
                "handler_nodes": handler_nodes,
            }
            if not studio_exists:
                plan["studio"] = {"status": "missing", "path": studio_path}
            elif studio_flow is None:
                plan["studio"] = {
                    "status": "error",
                    "path": studio_path,
                    "error": "设计器源文件不是合法 JSON 对象",
                }
            elif studio_flow == local_flow:
                plan["studio"] = {"status": "up_to_date", "path": studio_path}
            elif baseline_flow is not None and studio_flow == baseline_flow:
                plan["studio"] = {
                    "status": "full",
                    "path": studio_path,
                    "data": local_data,
                    "reason": "设计器源与推送前 huafu 语义一致，整文件同步",
                }
            elif handler_nodes:
                new_flow, patched, missing, unchanged = _patch_studio_flow(
                    studio_flow, local_flow, handler_nodes
                )
                if patched:
                    indent, trailing_nl = _detect_format(studio_data)
                    plan["studio"] = {
                        "status": "patch",
                        "path": studio_path,
                        "data": _dumps_flow(new_flow, indent, trailing_nl),
                        "patched_nodes": patched,
                        "missing_nodes": missing,
                        "unchanged_nodes": unchanged,
                        "reason": "设计器源与 huafu 存在既有漂移，仅定向更新本次变更节点的 handlerGroups",
                    }
                else:
                    plan["studio"] = {
                        "status": "up_to_date",
                        "path": studio_path,
                        "missing_nodes": missing,
                        "unchanged_nodes": unchanged,
                    }
            else:
                plan["studio"] = {
                    "status": "drift_no_change",
                    "path": studio_path,
                    "reason": "设计器源与 huafu 存在既有漂移，且没有可同步的处理人变更",
                }
            plans.append(plan)

        # 先完成所有需要写入文件的远端备份（尚未写入生产）
        for plan in plans:
            key = plan["key"]
            if plan["huafu_needs_write"] and plan["remote_data"] is not None:
                bpath = posixpath.join(huafu_backup_dir, key + ".json")
                _backup_bytes(sftp, bpath, plan["remote_data"])
                plan["huafu_backup"] = bpath
            st = plan["studio"]
            if st["status"] in ("full", "patch") and plan["studio_data"] is not None:
                bpath = posixpath.join(studio_backup_dir, key + ".flow.json")
                _backup_bytes(sftp, bpath, plan["studio_data"])
                st["backup"] = bpath

        print(f"将推送/同步 {len(plans)} 个流程定义：")
        for plan in plans:
            st = plan["studio"]
            huafu_desc = "写入 huafu" if plan["huafu_needs_write"] else "huafu 无变化"
            studio_desc = {
                "full": "设计器源整文件同步",
                "patch": f"设计器源定向更新({','.join(st.get('patched_nodes') or [])})",
                "up_to_date": "设计器源已最新",
                "missing": "设计器源不存在(跳过)",
                "drift_no_change": "设计器源有漂移但无可同步项",
                "error": "设计器源解析失败",
            }.get(st["status"], st["status"])
            print(f"  - {plan['key']}: {huafu_desc}；{studio_desc}")

        any_write = False
        for plan in plans:
            st = plan["studio"]
            if plan["huafu_needs_write"]:
                any_write = True
                _write_atomic(sftp, plan["huafu_path"], plan["local_data"])
                backup_note = plan["huafu_backup"] or "(新文件，无旧备份)"
                print(f"  已写入 {plan['huafu_path']}（备份：{backup_note}）")
            if st["status"] == "full":
                any_write = True
                _write_atomic(sftp, st["path"], st["data"])
                print(f"  已整文件同步设计器源 {st['path']}（备份：{st.get('backup')}）")
            elif st["status"] == "patch":
                any_write = True
                _write_atomic(sftp, st["path"], st["data"])
                print(
                    f"  已定向更新设计器源 {st['path']}：节点 {', '.join(st['patched_nodes'])}"
                    f"（备份：{st.get('backup')}）"
                )
                if st.get("missing_nodes"):
                    print(f"    [警告] 设计器源缺少节点，未同步：{', '.join(st['missing_nodes'])}")
            elif st["status"] == "missing":
                print(f"  [提示] 设计器源文件不存在，跳过：{st['path']}")
            elif st["status"] == "drift_no_change":
                print(f"  [提示] 设计器源与 huafu 存在既有漂移，未发现可同步的处理人变更：{st['path']}")
            elif st["status"] == "error":
                print(f"  [错误] {st.get('error')}：{st['path']}")

        if not any_write:
            print("huafu 与设计器源均没有需要写入的变更。")

        # 刷新 OA 运行端与设计器后端的内存缓存（幂等，确保缓存不会停留在旧配置）
        all_ok = True
        for plan in plans:
            expected = {}
            l_nm = plan["local_flow"].get("nodeMap") or {}
            for nk in plan["handler_nodes"]:
                l_node = l_nm.get(nk)
                if isinstance(l_node, dict):
                    expected[nk] = l_node.get("handlerGroups")
            reset_oa = _reset_remote_flow(cli, oa_reset_url, plan["key"], expected)
            reset_studio = _reset_remote_flow(cli, studio_reset_url, plan["key"], expected)
            plan["resets"] = {"oa": reset_oa, "studio": reset_studio}
            print(
                f"  刷新缓存 {plan['key']}：OA={'成功' if reset_oa.get('ok') else '失败'}"
                f"{'（' + str(reset_oa.get('error')) + '）' if not reset_oa.get('ok') else ''}；"
                f"设计器={'成功' if reset_studio.get('ok') else '失败'}"
                f"{'（' + str(reset_studio.get('error')) + '）' if not reset_studio.get('ok') else ''}"
            )
            if not reset_oa.get("ok") or not reset_studio.get("ok"):
                all_ok = False

        for plan in plans:
            st = plan["studio"]
            studio_res = {
                k: v
                for k, v in st.items()
                if k != "data"
            }
            report["results"].append(
                {
                    "key": plan["key"],
                    "huafu": {
                        "changed": bool(plan["huafu_needs_write"]),
                        "path": plan["huafu_path"],
                        "backup": plan["huafu_backup"],
                    },
                    "handler_nodes": plan["handler_nodes"],
                    "baseline_backup": plan["backup_src"],
                    "studio": studio_res,
                    "resets": plan.get("resets", {}),
                }
            )

        report["ok"] = all_ok
        report["backup_dirs"] = {
            "huafu": huafu_backup_dir,
            "studio": studio_backup_dir,
        }
        if all_ok:
            print(f"完成：推送/同步 {len(plans)} 个流程，缓存已刷新。")
            return 0
        print("部分流程缓存刷新失败，详见上方错误。")
        return 1
    finally:
        report["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_report(getattr(args, "report", None), report)
        cli.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="同步 OA 流程定义 JSON")
    ap.add_argument("action", choices=["pull", "push"])
    ap.add_argument("--ssh-config", help="含 host/user_name/password/port 的 JSON 文件")
    ap.add_argument("--remote-dir", default=DEFAULT_REMOTE_DIR)
    ap.add_argument("--studio-dir", default=DEFAULT_STUDIO_DIR, help="新设计器本地流程源目录")
    ap.add_argument("--oa-reset-url", default=DEFAULT_OA_RESET_URL)
    ap.add_argument("--studio-reset-url", default=DEFAULT_STUDIO_RESET_URL)
    ap.add_argument("--keys", help="push: 逗号分隔的 flowKey")
    ap.add_argument("--diff", action="store_true", help="push: 只推本地与远端不同的")
    ap.add_argument("--yes", action="store_true", help="push: 跳过确认")
    ap.add_argument("--report", help="push: 将本次结果摘要写入指定 JSON 文件")
    args = ap.parse_args(argv)
    if args.action == "pull":
        return pull(args)
    return push(args)


if __name__ == "__main__":
    sys.exit(main())
