#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""erp_query — business-noun ERP queries for the chat agent (v1).

  python erp_query.py list                                  # catalog (key, cdbh, name, params, intent)
  python erp_query.py stock --item 00KSC10LBAAQ [--db newnuvo] [--all-dbs] [--bh zyl] [--limit 50] [--json]
  python erp_query.py --request '{"key":"price","kw":"KIA7815","bh":"zyl","format":"json"}'
  python erp_query.py stock_sum --out 库存汇总.xlsx          # file export (.xlsx/.csv/.json), cap 50000 rows/db, no data through the model

Flow: key + business params -> catalog SQL (build.render) -> permission check (xt_yhqx by cdbh, when --bh)
      -> resident executor over \\.\pipe\erp-exec (fallback: one-shot batch.ps1) -> markdown/JSON/file + usage log.
"""
import argparse
import csv
import json
import os
import re
import sys
import time
import datetime as _dt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from queries_v1 import QUERIES, BY_KEY          # noqa: E402
from build import render, MAX_LIMIT             # noqa: E402

PIPE = os.environ.get("DWS_ERP_PIPE_PATH") or r"\\.\pipe\erp-exec"
BATCH_PS1 = os.path.join(HERE, "_extract", "batch.ps1")
DBS = ["newnuvo", "nuvo", "maixu", "hangka"]
DEFAULT_DB = "newnuvo"
# master-data queries default to all four dbs (the same part may live in an old company db)
FANOUT_DEFAULT = {"stock", "stock_sum", "item", "bom", "bom_where", "bom_tree", "price", "price_supply", "supplier", "payable"}
LOG = os.environ.get("ERP_QUERY_LOG", os.path.join(HERE, "_logs", "query-log.jsonl"))
# tables a query needs; used to say "该库无此功能" instead of a raw SQL error on fan-out
MISSING_HINT = "对象名"
# file exports: bare file names land here and are not capped by MAX_LIMIT
EXPORT_LIMIT = 50000
EXPORT_DIR = os.path.join(os.path.dirname(HERE), "exports")


def _export_path(name):
    """absolute path for --out: a bare file name goes to D:/work/sksoft-erp/exports/."""
    return name if os.path.isabs(name) or os.path.dirname(name) else os.path.join(EXPORT_DIR, name)


# ----------------------------------------------------------------------------- executor client
def _pipe_call(req, timeout=60):
    t = time.time()
    f = None
    for _ in range(40):  # the executor swaps pipe instances between clients; retry briefly instead of falling back
        try:
            f = open(PIPE, "r+b")
            break
        except OSError:
            # 并发调用时（模型一次发两个 erp_query）后到的客户端拿到的是 ERROR_PIPE_BUSY，
            # Python 对命名管道报的是 OSError(EINVAL) 而不是 PermissionError —— 必须捕获整个 OSError 才会重试，
            # 否则直接掉到 batch 兜底（≈2 s）。
            time.sleep(0.025)
    if f is None:
        raise FileNotFoundError(PIPE)
    try:
        f.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        f.flush()
        chunks = []
        while True:   # chunked read: byte-at-a-time `+=` is O(n^2) and cost ~14 s on a 2.4 MB export
            ch = f.read(65536)
            if not ch:
                break
            chunks.append(ch)
            if ch.endswith(b"\n"):
                break
        line = b"".join(chunks)
    finally:
        f.close()
    if not line.strip():
        raise RuntimeError("executor returned nothing")
    return json.loads(line.decode("utf-8")), int((time.time() - t) * 1000)


def _batch_call(req):
    """Fallback: one PowerShell process per request (≈1.3 s incl. login) when no executor is running.
    Uses unique per-call temp files so parallel erp_query invocations never overwrite each other's jobs/results."""
    import subprocess
    import uuid
    log_dir = os.path.join(HERE, "_logs")
    os.makedirs(log_dir, exist_ok=True)
    tag = f"{os.getpid()}_{uuid.uuid4().hex[:8]}"
    jp = os.path.join(log_dir, f"job.{tag}.json")
    op = os.path.join(log_dir, f"job.{tag}.out.tsv")
    expanded, perms = [], []
    for j in req["jobs"]:
        if "perm" in j:
            expanded += _perm_sql_jobs(j); perms.append(j)
        else:
            expanded.append(j)
    t = time.time()
    try:
        with open(jp, "w", encoding="utf-8") as jf:
            json.dump(expanded, jf, ensure_ascii=False)
        mr = max([int(j.get("max_rows") or 200) for j in req["jobs"]] + [1])
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", BATCH_PS1,
                            "-Job", jp, "-Out", op, "-MaxRows", str(mr)], capture_output=True)
        out = open(op, encoding="utf-8").read().splitlines() if os.path.exists(op) else []
    finally:
        for tmp_f in (jp, op):
            try:
                if os.path.exists(tmp_f):
                    os.remove(tmp_f)
            except OSError:
                pass
    if not out:
        raise RuntimeError("batch runner failed: " + r.stdout.decode("gbk", "replace")[-300:] + r.stderr.decode("gbk", "replace")[-300:])
    results, cur = [], None
    for l in out:
        if l.startswith("###\t"):
            _, id_, db, ms, ok, n, err = l.split("\t", 6)
            cur = {"id": id_, "db": db, "ms": int(ms), "ok": ok == "True", "n": int(n), "cols": [], "rows": [], "error": err}
            results.append(cur)
        elif cur is not None:
            if not cur["cols"]:
                cur["cols"] = l.split("\t")
            else:
                cur["rows"].append(l.split("\t"))
    by = {r["id"]: r for r in results}
    def _first_int(entry):
        rows = (entry or {}).get("rows") or []
        if not rows or not rows[0]:
            return 0
        try:
            return int(rows[0][0] or 0)
        except (TypeError, ValueError):
            return 0
    for pj in perms:
        n_ent = by.get(pj["id"] + ":n") or {}
        any_ent = by.get(pj["id"] + ":any") or {}
        if not n_ent.get("ok", False):
            err_msg = n_ent.get("error") or "权限查询失败"
            results = [r for r in results if not r["id"].startswith(pj["id"] + ":")]
            results.append({"id": pj["id"], "db": pj["db"], "ms": 0, "ok": False, "n": 0, "cols": [], "rows": [],
                            "allowed": False, "noacct": False, "error": err_msg})
            continue
        n = _first_int(n_ent)
        any_ = _first_int(any_ent)
        results = [r for r in results if not r["id"].startswith(pj["id"] + ":")]
        results.append({"id": pj["id"], "db": pj["db"], "ms": 0, "ok": True, "n": 0, "cols": [], "rows": [],
                        "allowed": n > 0, "noacct": any_ == 0})
    return {"id": req.get("id"), "results": results}, int((time.time() - t) * 1000)


def exec_jobs(jobs):
    """jobs: [{id, db, sql, max_rows}] -> (results dict by id, via, wall_ms)."""
    req = {"id": _dt.datetime.now().strftime("%H%M%S%f")[:-3], "jobs": jobs}
    try:
        resp, wall = _pipe_call(req)
        via = "pipe"
    except (FileNotFoundError, OSError):
        resp, wall = _batch_call(req)
        via = "batch"
    for r in resp.get("results", []):
        r["cols"] = [c.strip() for c in r.get("cols", [])]
        r["rows"] = [[(c or "").strip() for c in row] for row in r.get("rows", [])]   # char columns come back padded
    return {r["id"]: r for r in resp.get("results", [])}, via, wall


# ----------------------------------------------------------------------------- permission
def perm_cdbhs(key):
    """menu codes that grant this query (primary anchor first)."""
    q = BY_KEY[key]
    return [q["cdbh"]] + [c for c in q.get("cdbh_any", []) if c != q["cdbh"]]


def perm_job(key, bh, db):
    """Resolved inside the executor from a cached per-user permission set (xt_yhqx, qx=1 AND ks=1)."""
    return {"id": f"perm:{db}", "db": db, "perm": {"bh": bh, "cdbh": perm_cdbhs(key)}}


def _perm_sql_jobs(pj):
    """Batch fallback: the same check as two plain SQL jobs."""
    bh, cl = pj["perm"]["bh"], pj["perm"]["cdbh"]
    inl = ",".join(f"'{c}'" for c in cl)
    return [{"id": pj["id"] + ":n", "db": pj["db"], "max_rows": 1,
             "sql": f"SELECT COUNT(*) AS n FROM xt_yhqx WHERE LTRIM(RTRIM(bh)) = '{bh}' AND cdbh IN ({inl}) AND qx = 1 AND ks = 1"},
            {"id": pj["id"] + ":any", "db": pj["db"], "max_rows": 1,
             "sql": f"SELECT COUNT(*) AS n FROM xt_yhqx WHERE LTRIM(RTRIM(bh)) = '{bh}'"}]


_DEFAULT_WECOM_MAP = os.path.join(os.path.dirname(HERE), "erp-wecom-map.json")
_DEFAULT_PERMISSIONS_FILE = os.path.join(os.path.dirname(os.path.dirname(HERE)), "erp-pilot", "permissions.json")
_DEFAULT_AGENT_CONFIG = os.path.join(os.path.dirname(HERE), "prompt", "erp-agent-config.json")
WECOM_MAP = (os.environ.get("DWS_ERP_WECOM_MAP") or "").strip() or _DEFAULT_WECOM_MAP


def _wecom_map_path():
    return (os.environ.get("DWS_ERP_WECOM_MAP") or "").strip() or WECOM_MAP


def _permissions_path():
    if "NUVO_PERMISSIONS_FILE" in os.environ:
        return (os.environ.get("NUVO_PERMISSIONS_FILE") or "").strip()
    return _DEFAULT_PERMISSIONS_FILE if os.path.isfile(_DEFAULT_PERMISSIONS_FILE) else ""


def _perm_id_candidates(raw_id):
    s = str(raw_id or "").strip()
    if not s:
        return set()
    if s.startswith("dws:"):
        bare = s[4:].strip()
    elif s.startswith("wecom:"):
        bare = s[6:].strip()
    else:
        bare = s
    if not bare:
        return set()
    if bare.startswith("wob_"):
        return {bare, f"wecom:{bare}", f"dws:{bare}"}
    return {bare, f"dws:{bare}"}


def _lookup_erp_from_permissions(wecom_id):
    """Resolve ERP operator binding from permissions.json SSOT.

    Returns `(default_bh, bh_by_db, reason)` where `reason is None` means not enrolled in
    permissions.json (caller may fall back to erp-wecom-map.json).
    Once a dict identity matches in permissions.json, missing `accounts.erp` fails closed
    (no fallback to legacy map, preventing revoked bindings from resurrecting).
    """
    perm_path = _permissions_path()
    if not perm_path or not os.path.isfile(perm_path):
        return None, {}, None
    try:
        with open(perm_path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return None, {}, f"permissions.json 不可读：{e}"
    identities = data.get("identities") if isinstance(data, dict) else None
    if not isinstance(identities, dict):
        return None, {}, "permissions.json 缺少有效的 identities 对象"
    cands = _perm_id_candidates(wecom_id)
    if not cands:
        return None, {}, "缺少联系人身份（服务未注入 contact_id）"
    hits = []
    for pname, pval in identities.items():
        if isinstance(pval, list):
            ids = pval
        elif isinstance(pval, dict):
            ids = pval.get("ids")
        else:
            continue
        if isinstance(ids, list) and any(isinstance(i, str) and i.strip() in cands for i in ids):
            hits.append((str(pname), pval))
    if not hits:
        return None, {}, None
    if len(hits) > 1:
        names = ",".join(sorted(name for name, _ in hits))
        return None, {}, f"permissions.json 中 {wecom_id} 绑定了多个身份（{names}），拒绝解析以免串号"
    if not isinstance(hits[0][1], dict):
        # Legacy list-only alias entry (e.g. WeCom wob_ pointer): no accounts dict in SSOT.
        return None, {}, None
    accts = hits[0][1].get("accounts")
    if accts is None:
        return None, {}, "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）"
    if not isinstance(accts, dict):
        return None, {}, f"permissions.json 中 {wecom_id} 的 accounts 格式无效"
    if "erp" not in accts or accts["erp"] is None:
        return None, {}, "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）"
    raw_erp = accts["erp"]
    if isinstance(raw_erp, str):
        bh = raw_erp.strip()
        if not bh:
            return None, {}, "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）"
        if bh.lower() == "ask":
            return None, {}, "该用户的 ERP 绑定待管理员审批（bh=ask）"
        return bh, {}, ""
    if isinstance(raw_erp, dict):
        if not raw_erp:
            return None, {}, "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）"
        bh_by_db = {}
        for k, v in raw_erp.items():
            if not isinstance(k, str) or not isinstance(v, str):
                return None, {}, f"permissions.json 中 {wecom_id} 的 accounts.erp 含非字符串值"
            dk, dv = k.strip().lower(), v.strip()
            if not dk or not dv:
                return None, {}, f"permissions.json 中 {wecom_id} 的 accounts.erp 含空键或空值"
            if dv.lower() == "ask":
                return None, {}, f"该用户的 ERP 绑定待管理员审批（{dk}=ask）"
            bh_by_db[dk] = dv
        if "newnuvo" not in bh_by_db:
            return None, {}, "permissions.json 中 accounts.erp 缺少主账套 newnuvo 绑定"
        return bh_by_db["newnuvo"], bh_by_db, ""
    return None, {}, f"permissions.json 中 {wecom_id} 的 accounts.erp 格式无效"


def _agent_config_path():
    return (os.environ.get("DWS_AGENT_CONFIG") or "").strip() or _DEFAULT_AGENT_CONFIG


def bh_map_for_wecom(wecom_id):
    """Resolve a WeCom/DingTalk user id to `(default_bh, bh_by_db, reason)` (permissions.json SSOT, map fallback)."""
    if not wecom_id:
        return None, {}, "缺少联系人身份（服务未注入 contact_id）"
    p_bh, p_by_db, p_reason = _lookup_erp_from_permissions(wecom_id)
    if p_reason is not None:
        return p_bh, p_by_db, p_reason
    try:
        with open(_wecom_map_path(), encoding="utf-8-sig") as f:
            ent = json.load(f).get("by_wecom_id", {}).get(wecom_id)
    except (OSError, ValueError) as e:
        return None, {}, f"绑定表不可读：{e}"
    if not ent:
        return None, {}, "该用户尚未绑定 ERP 账号（需先经管理员核实绑定）"
    bh = str(ent.get("bh") or "").strip()
    if not bh or bh.lower() == "ask":
        return None, {}, "该用户的 ERP 绑定待管理员审批（bh=ask）"
    bh_by_db = {}
    raw_by_db = ent.get("bh_by_db") if isinstance(ent, dict) else None
    if isinstance(raw_by_db, dict):
        for k, v in raw_by_db.items():
            if isinstance(k, str) and isinstance(v, str):
                dk, dv = k.strip().lower(), v.strip()
                if dk and dv and dv.lower() != "ask":
                    bh_by_db[dk] = dv
    return bh, bh_by_db, ""


def bh_for_wecom(wecom_id, db=None):
    """Resolve a WeCom user id to its ERP operator code through the binding map written by erp-bridge.ps1 bind.
    Returns (bh, reason). reason is set when there is no usable binding."""
    bh, bh_by_db, why = bh_map_for_wecom(wecom_id)
    if not bh:
        return None, why
    if db:
        return bh_by_db.get(str(db).strip().lower()) or bh, ""
    return bh, ""


def session_contact():
    """机器人会话注入的联系人 id（DWS_TASK_CONTEXT_FILE / DWS_TASK_CONTEXT 里的 contact_id）；管理员终端手工运行为 None。"""
    raw = ""
    f = os.environ.get("DWS_TASK_CONTEXT_FILE")
    if f and os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            raw = fh.read()
    raw = raw or os.environ.get("DWS_TASK_CONTEXT") or ""
    try:
        return str((json.loads(raw) or {}).get("contact_id") or "").strip() or None
    except ValueError:
        return None


def session_identity_error(wecom_id, bh, db=None):
    """会话内运行时的身份硬卡：--wecom-id 必须等于会话身份；--bh 必须是该身份在对应账套绑定的操作员，除非该身份是管理员。
    机器人会话之外（管理员终端）不限制。返回 None 表示放行。"""
    contact = session_contact()
    if not contact:
        return None
    if wecom_id and wecom_id.strip() != contact:
        return f"拒绝：本会话身份是 {contact}，不能用 {wecom_id} 查询"
    if not bh:
        return None
    bh = bh.strip()
    bound, why = bh_for_wecom(contact, db=db)
    if bound and bound == bh:
        return None
    try:
        with open(_agent_config_path(), encoding="utf-8-sig") as fh:
            admin = json.load(fh).get("admin") or {}
        admin_ids = set(admin.get("dingtalk_ids") or []) | set(admin.get("wecom_ids") or [])
        if contact in admin_ids or (bound and bound == str(admin.get("bh") or "")):
            return None
    except (OSError, ValueError, AttributeError):
        pass
    if not bound:
        return f"拒绝：本会话身份尚未绑定 ERP 账号（{why}），不能借 --bh {bh} 查询；请让管理员绑定"
    return f"拒绝：本会话身份绑定的是 {bound}，不能以 {bh} 查询"


# ----------------------------------------------------------------------------- formatting
def fmt_cell(s):
    s = (s or "").strip()
    if s == "":
        return ""
    # decimal-looking values: drop trailing zeros ("689.0000" -> "689", "4.1810" -> "4.181")
    neg = s.startswith("-")
    core = s[1:] if neg else s
    if core.isdigit() or (core.count(".") == 1 and core.replace(".", "").isdigit()):
        try:
            v = float(core)
            if abs(v) >= 1e15:
                return s
            core = f"{v:.6f}".rstrip("0").rstrip(".")
            if core in ("", "-0"):
                core = "0"
            return ("-" if neg and core != "0" else "") + core
        except ValueError:
            return s
    return s.replace("|", "\\|")


def to_md(key, sections, truncated=False):
    q = BY_KEY[key]
    lines = []
    denied = [s for s in sections if not s["ok"] and "无权限" in s.get("error", "")]
    if denied and len(denied) == len(sections) and len({s["error"] for s in sections}) == 1:
        return f"{denied[0]['error']}（{('、'.join(s['db'] for s in sections))} 均未授权）"
    for sec in sections:
        head = f"查询：{q['name']}({q['cdbh']})　库：{sec['db']}　行数：{sec['n']}" + (f"　根物料：{sec['root']}" if sec.get("root") else "") + ("（已达上限，结果被截断，可缩小条件或提高 limit）" if sec.get("truncated") else "") + f"　耗时：{sec['ms']}ms"
        lines.append(head)
        if not sec["ok"]:
            lines.append(f"错误：{sec['error']}")
            continue
        if sec["n"] == 0:
            lines.append("（无数据）" + (f"。{sec['hint']}" if sec.get("hint") else ""))
            continue
        cols = [c.strip() for c in sec["cols"]]
        lines.append("| " + " | ".join(cols) + " |")
        lines.append("|" + "---|" * len(cols))
        for r in sec["rows"]:
            r = list(r) + [""] * (len(cols) - len(r))
            lines.append("| " + " | ".join(fmt_cell(x) for x in r[:len(cols)]) + " |")
        lines.append("")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- queries
def _clean(s):
    """cell value for files: same numeric normalisation as fmt_cell but without markdown escaping."""
    return fmt_cell(s).replace("\\|", "|")


_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_ID_COL = re.compile(r"号|编号|编码|代码|电话|手机|传真|邮编|code|no\.?$", re.I)


def _typed(v, col=""):
    """xlsx cell typing: quantities/prices become real numbers so Excel can sort/sum them.
    Identifier-like columns (单号/编号/编码…) and values with leading zeros stay text — "00128" must not become 128."""
    if isinstance(v, str) and _NUM_RE.fullmatch(v) and not _ID_COL.search(col or ""):
        if len(v) <= 15 and not (len(v) > 1 and v.lstrip("-").startswith("0") and not v.lstrip("-0").startswith(".")):
            return float(v) if "." in v else int(v)
    return v


def _disp(s):
    s = str(s)
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in s)


def write_export(path, sections):
    """Write ok sections to path (.xlsx / .csv / .json). Returns a one-line summary, or None when there is nothing to export."""
    good = [s for s in sections if s.get("ok") and s.get("cols")]
    total = sum(len(s["rows"]) for s in good)
    if not good or total == 0:
        return None
    sheets = [s for s in good if s["rows"]] or good[:1]   # dbs without rows get no sheet (but a single empty result still yields a header-only file)
    cols = good[0]["cols"]
    multi = any(s["rows"] for s in good[1:])
    part = "；".join(f"{s['db']} {len(s['rows'])} 行" + ("（已达导出上限）" if s.get("truncated") else "") for s in good)
    ext = os.path.splitext(path)[1].lower()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if ext == ".json":
        with open(path, "w", encoding="utf-8") as f:
            json.dump({s["db"]: {"cols": s["cols"], "rows": [[_clean(c) for c in r] for r in s["rows"]]} for s in sheets}, f, ensure_ascii=False)
    elif ext == ".csv":
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow((["库"] if multi else []) + cols)
            for s in sheets:
                for r in s["rows"]:
                    w.writerow(([s["db"]] if multi else []) + [_clean(c) for c in r])
    elif ext == ".xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        wb = Workbook()
        ws = wb.active
        # one flat table with a leading 库 column, so the user can sort/filter across dbs (same shape as the csv)
        ws.title = (sheets[0]["db"] if len(sheets) == 1 else ",".join(s["db"] for s in sheets))[:31]
        heads = (["库"] if multi else []) + cols
        data = [([s["db"]] if multi else []) + [_typed(_clean(c), col) for c, col in zip(r, cols)] for s in sheets for r in s["rows"]]
        ws.append(heads)
        for c in ws[1]:
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="DDEBF7")
            c.alignment = Alignment(vertical="center")
        for r in data:
            ws.append(r)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(heads))}{len(data) + 1}"
        for i, col in enumerate(heads, 1):
            width = max([_disp(col)] + [_disp(r[i - 1]) for r in data[:3000]]) + 2
            ws.column_dimensions[get_column_letter(i)].width = min(width, 40)
        wb.save(path)
    else:
        raise ValueError(f"不支持的导出格式 {ext or '(无扩展名)'}，请用 .xlsx / .csv / .json")
    return f"已导出 {os.path.abspath(path)}：{part}，共 {total} 行 × {len(cols)} 列"


def run(key, params, bh=None, db=None, all_dbs=None, fmt="md", limit=None, out_path=None, bh_by_db=None):
    q = BY_KEY[key]
    params = dict(params)
    cap = EXPORT_LIMIT if out_path else MAX_LIMIT
    if limit:
        params["limit"] = min(int(limit), cap)
    elif out_path:
        params["limit"] = EXPORT_LIMIT
    # master-data queries default to all four dbs (the same part may live in an old company db); exports always cover all dbs
    dbs = list(DBS) if (all_dbs or (all_dbs is None and (key in FANOUT_DEFAULT or out_path) and not db)) else [db or DEFAULT_DB]
    out = {"key": key, "cdbh": q["cdbh"], "name": q["name"], "dbs": dbs, "sections": [], "ok": False}
    t0 = time.time()
    try:
        db_bh_map = {str(k).strip().lower(): str(v).strip() for k, v in (bh_by_db or {}).items() if str(v).strip()}
        if key == "bom_tree":
            sections, via = bom_tree(params, bh, dbs, bh_by_db=db_bh_map)
        else:
            sql = render(key, params, max_limit=cap)
            max_rows = min(int(params.get("limit") or 200), cap)
            jobs = []
            if bh or db_bh_map:
                jobs += [perm_job(key, db_bh_map.get(d.lower()) or bh, d) for d in dbs if (db_bh_map.get(d.lower()) or bh)]
            jobs += [{"id": f"q:{d}", "db": d, "sql": sql, "max_rows": max_rows} for d in dbs]
            res, via, wall = exec_jobs(jobs)
            sections = []
            for d in dbs:
                if bh:
                    p = res.get(f"perm:{d}") or {}
                    if p.get("ok") is False and p.get("error"):
                        sections.append({"db": d, "ok": False, "n": 0, "cols": [], "rows": [], "ms": p.get("ms", 0),
                                         "error": f"权限核查异常：{p['error']}"})
                        continue
                    if not p.get("allowed"):
                        sections.append({"db": d, "ok": False, "n": 0, "cols": [], "rows": [], "ms": p.get("ms", 0),
                                         "error": ("该库无此操作员账号" if p.get("noacct") else f"无权限：{q['name']}（菜单 {q['cdbh']}）。可以让我帮你向马凌良申请开通")})
                        continue
                r = res.get(f"q:{d}")
                if not r:
                    sections.append({"db": d, "ok": False, "n": 0, "cols": [], "rows": [], "ms": 0, "error": "no result"})
                    continue
                err = r.get("error", "")
                if err and MISSING_HINT in err and len(dbs) > 1:
                    sections.append({"db": d, "ok": False, "n": 0, "cols": [], "rows": [], "ms": r["ms"], "error": "该库无此功能"})
                    continue
                sec = {"db": d, "ok": r["ok"], "n": r["n"], "cols": r["cols"], "rows": r["rows"], "ms": r["ms"], "error": err}
                sec["truncated"] = bool(r.get("truncated")) or (r["n"] > len(r["rows"]))
                sections.append(sec)
        out.update(sections=sections, ok=any(s["ok"] for s in sections), via=via, ms=int((time.time() - t0) * 1000))
    except Exception as e:  # noqa: BLE001
        out.update(error=str(e), ms=int((time.time() - t0) * 1000))
    if out_path:
        try:
            out["export"] = write_export(out_path, out["sections"])
        except Exception as e:  # noqa: BLE001
            out.update(error=f"导出失败：{e}")
    _log(out, params, bh)
    if fmt == "dict":
        return out
    if fmt == "json":
        return json.dumps(out, ensure_ascii=False, indent=1)
    if out_path and out.get("export"):
        return out["export"]
    return to_md(key, out["sections"]) if out["sections"] else f"错误：{out.get('error')}"


def bom_tree(params, bh, dbs, levels=None, bh_by_db=None):
    """Multi-level BOM: one statement per level (SQL2000 has no recursive CTE). Returns sections."""
    from queries_v1 import esc
    levels = max(1, min(int(levels or params.get("levels") or 3), 6))
    root = params.get("item")
    if not root:
        raise ValueError("bom_tree needs item (物料编号)")
    sql0 = ("SELECT i.item_no, i.item_name, i.xhgg, i.unit, ISNULL(v.amount_now,0) AS stock FROM jc_itemdata i "
            f"LEFT JOIN v_kc_kczz_01 v ON v.item_no = i.item_no WHERE i.item_no = '{esc(root)}'")
    t0 = time.time()
    sections = []
    for db in ([params["db"]] if params.get("db") else list(dbs)):
        d_bh = (bh_by_db or {}).get(db.lower()) or bh
        jobs = ([perm_job("bom_tree", d_bh, db)] if d_bh else []) + [{"id": "root", "db": db, "sql": sql0, "max_rows": 1}]
        res, via, _ = exec_jobs(jobs)
        if d_bh:
            p = res.get(f"perm:{db}") or {}
            if p.get("ok") is False:
                sections.append({"db": db, "ok": False, "n": 0, "cols": [], "rows": [], "ms": p.get("ms", 0),
                                 "error": f"权限核查异常：{p.get('error') or '未知错误'}"})
                continue
            if not p.get("allowed"):
                sections.append({"db": db, "ok": False, "n": 0, "cols": [], "rows": [], "ms": 0,
                                 "error": "该库无此操作员账号" if p.get("noacct") else "无权限：物料清单查询（菜单 010409）。可以让我帮你向马凌良申请开通"})
                continue
        root_res = res.get("root") or {}
        if root_res.get("ok") is False:
            sections.append({"db": db, "ok": False, "n": 0, "cols": [], "rows": [], "ms": root_res.get("ms", 0),
                             "error": f"查询物料根节点失败：{root_res.get('error') or '未知错误'}"})
            continue
        root_row = (root_res.get("rows") or [[]])[0]
        if not root_row:
            continue
        rows = []  # [level, item_no, name, xhgg, unit, per_unit, cumulative, stock]
        # Track active ancestor sets per path to reject true cycles while preserving
        # cross-level shared subassemblies (e.g. R->A(2) and R->B(1)->A(3)).
        root_key = str(root or "").strip().upper()
        frontier = [(root, root_key, 1.0, frozenset({root_key}))]
        any_truncated = False
        edge_budget = MAX_LIMIT * 4
        for lvl in range(1, levels + 1):
            # Collapse identical (item_key, ancestors) only when safe; keep distinct ancestor sets for cycle safety.
            mult_by_key = {}
            anc_by_key = {}
            disp_by_key = {}
            for raw_item, ik, m, ancs in frontier:
                if not ik:
                    continue
                mult_by_key[ik] = mult_by_key.get(ik, 0.0) + m
                disp_by_key.setdefault(ik, str(raw_item or "").strip())
                anc_by_key[ik] = anc_by_key.get(ik, frozenset()) | ancs
            parents = list(disp_by_key.values())
            if not parents:
                break
            inlist = ",".join(f"'{esc(i)}'" for i in parents)
            sql = ("SELECT b.f_item_no, b.item_no, c.item_name, c.xhgg, c.unit, ISNULL(b.amount, 0), ISNULL(v.amount_now,0) "
                   "FROM jc_bom b JOIN jc_itemdata c ON c.item_no = b.item_no LEFT JOIN v_kc_kczz_01 v ON v.item_no = b.item_no "
                   f"WHERE b.f_item_no IN ({inlist}) ORDER BY b.f_item_no, b.item_no")
            r, via, _ = exec_jobs([{"id": "lvl", "db": db, "sql": sql, "max_rows": MAX_LIMIT}])
            r = r.get("lvl") or {"ok": False, "error": "no result", "rows": []}
            if not r["ok"]:
                sections.append({"db": db, "ok": False, "n": 0, "cols": [], "rows": [], "ms": 0, "error": r.get("error", "")})
                rows = None
                break
            any_truncated = any_truncated or bool(r.get("truncated")) or (r.get("n", 0) > len(r.get("rows") or []))
            next_frontier = {}
            for f_item, item, name, xhgg, unit, amount, stock in r["rows"]:
                f_disp = str(f_item or "").strip()
                i_disp = str(item or "").strip()
                f_key = f_disp.upper()
                i_key = i_disp.upper()
                if not i_key or i_key == f_key or i_key in anc_by_key.get(f_key, frozenset()):
                    continue
                if f_key not in mult_by_key:
                    any_truncated = True
                    continue
                try:
                    per = float(amount or 0)
                except ValueError:
                    per = 0.0
                cum = mult_by_key[f_key] * per
                rows.append([str(lvl), i_disp, name, xhgg, unit, fmt_cell(amount), fmt_cell(f"{cum:.6f}"), fmt_cell(stock)])
                if len(rows) >= edge_budget:
                    any_truncated = True
                    break
                if i_key in next_frontier:
                    raw_i, prev_m, prev_ancs = next_frontier[i_key]
                    next_frontier[i_key] = (raw_i, prev_m + cum, prev_ancs | anc_by_key.get(f_key, frozenset()) | {i_key})
                else:
                    next_frontier[i_key] = (i_disp, cum, anc_by_key.get(f_key, frozenset()) | {i_key})
            if len(rows) >= edge_budget:
                break
            frontier = [(raw_i, ik, m, ancs) for ik, (raw_i, m, ancs) in next_frontier.items()]
        if rows is None:
            continue
        root_name = " ".join(x for x in root_row[1:3] if x)
        sections.append({"db": db, "ok": True, "n": len(rows), "cols": [], "rows": rows, "ms": int((time.time() - t0) * 1000),
                         "truncated": any_truncated, "root": f"{root} {root_name}".strip()})
        if rows:
            break                     # the first db that has this item's BOM wins
    if not sections:
        sections = [{"db": dbs[0] if dbs else DEFAULT_DB, "ok": True, "n": 0, "cols": [], "rows": [], "ms": 0, "error": "", "root": root}]
    if all(s["ok"] and s["n"] == 0 for s in sections):
        del sections[1:]          # one "no data" line is enough
        sections[0]["hint"] = "该物料没有下级 BOM（通常是最底层物料或本库未建 BOM）；查它被用在哪些产品上请用 bom_where"
    via = "pipe"
    cols = ["层级", "物料编号", "物料名称", "规格", "单位", "单件数量", "累计数量", "当前库存"]
    root_name = " ".join(x for x in (root_row or [])[1:3] if x) if root_row else ""
    for sec in sections:
        sec["cols"] = cols
    return sections, via


def _log(out, params, bh):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        rec = {"ts": _dt.datetime.now().isoformat(timespec="seconds"), "bh": bh, "key": out["key"], "params": params,
               "dbs": out["dbs"], "via": out.get("via"), "ms": out.get("ms"), "ok": out.get("ok"),
               "rows": sum(s.get("n", 0) for s in out.get("sections", [])), "error": out.get("error") or "; ".join(s["error"] for s in out.get("sections", []) if s.get("error"))}
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ----------------------------------------------------------------------------- CLI
def catalog_md(keys=None):
    lines = ["| key | 菜单 | 名称 | 参数 | 用途 |", "|---|---|---|---|---|"]
    for q in QUERIES:
        if keys and q["key"] not in keys:
            continue
        ps = " ".join(q["params"])
        lines.append(f"| {q['key']} | {q['cdbh']} | {q['name']} | {ps} | {q['intent']} |")
    lines.append("")
    lines.append("通用参数：limit（默认200，上限2000）、db（newnuvo/nuvo/maixu/hangka，默认 newnuvo；主数据类默认四库）、since/until（YYYY-MM-DD）。")
    return "\n".join(lines)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    if argv and argv[0] == "--request":
        req = json.loads(argv[1])
        key = req.pop("key")
        fmt = req.pop("format", "json")
        out_path = _export_path(req.pop("out")) if req.get("out") else None
        req_db = req.pop("db", None)
        req_bh = req.pop("bh", None)
        req_bh_by_db = {}
        # 会话内没显式给身份时一律按会话身份走：未绑定就拒绝，绝不以"无操作员"身份免检查询
        req_wecom = req.pop("wecom_id", None) or (None if req_bh else session_contact())
        why = session_identity_error(req_wecom, req_bh, db=req_db)
        if why:
            sys.exit(_emit(f"错误：{why}", 2))
        if not req_bh and req_wecom:
            req_bh, req_bh_by_db, why = bh_map_for_wecom(req_wecom)
            if not req_bh:
                sys.exit(_emit(f"错误：{why}", 2))
            if req_db:
                req_bh = req_bh_by_db.get(str(req_db).strip().lower()) or req_bh
        sys.exit(_emit(run(key, req, bh=req_bh, db=req_db, all_dbs=req.pop("all_dbs", None), fmt=fmt,
                         limit=req.pop("limit", None), out_path=out_path, bh_by_db=req_bh_by_db)))
    ap = argparse.ArgumentParser(prog="erp_query", description="ERP 业务查询（sksoft 四库，只读）")
    ap.add_argument("key", help="查询 key，或 list")
    ap.add_argument("--item"), ap.add_argument("--kw"), ap.add_argument("--no"), ap.add_argument("--client")
    ap.add_argument("--since"), ap.add_argument("--until"), ap.add_argument("--days"), ap.add_argument("--limit")
    ap.add_argument("--warehouse"), ap.add_argument("--type"), ap.add_argument("--dept"), ap.add_argument("--event")
    ap.add_argument("--state"), ap.add_argument("--planner")
    ap.add_argument("--levels"), ap.add_argument("--include-closed", action="store_true"), ap.add_argument("--uninvoiced", action="store_true")
    ap.add_argument("--db", help="newnuvo/nuvo/maixu/hangka"), ap.add_argument("--all-dbs", action="store_true")
    ap.add_argument("--bh", help="ERP 操作员编号（传入则按 xt_yhqx 校验该菜单权限）")
    ap.add_argument("--wecom-id", help="聊天账号 userid（钉钉/企微）；服务侧从会话上下文注入并经 erp-wecom-map.json 解析为 ERP 操作员（优先于 --bh）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 而非 Markdown")
    ap.add_argument("--out", help="导出到文件（.xlsx/.csv/.json）；裸文件名存到 D:/work/sksoft-erp/exports/，导出不受 2000 行限制（每库上限 5 万行）")
    a = ap.parse_args(argv)
    if a.key == "list":
        sys.exit(_emit(catalog_md()))
    if a.key not in BY_KEY:
        sys.exit(_emit(f"未知查询 key：{a.key}。可用：{', '.join(BY_KEY)}（或 erp_query.py list）", code=2))
    # 会话内没带 --wecom-id 时按会话身份解析（未绑定则下面会拒绝）；服务端手工终端没有会话上下文，照旧
    a.wecom_id = a.wecom_id or session_contact()
    why = session_identity_error(a.wecom_id, a.bh, db=a.db)
    if why:
        sys.exit(_emit(f"错误：{why}", code=2))
    params = {k: v for k, v in dict(item=a.item, kw=a.kw, no=a.no, client=a.client, since=a.since, until=a.until, days=a.days,
                                    warehouse=a.warehouse, type=a.type, dept=a.dept, event=a.event, state=a.state, planner=a.planner, levels=a.levels,
                                    include_closed=a.include_closed or None, uninvoiced=a.uninvoiced or None).items() if v not in (None, "")}
    bh = a.bh
    bh_by_db = {}
    if a.wecom_id:
        bh, bh_by_db, why = bh_map_for_wecom(a.wecom_id)
        if not bh:
            sys.exit(_emit(f"错误：{why}", code=2))
        if a.db:
            bh = bh_by_db.get(str(a.db).strip().lower()) or bh
    out_path = _export_path(a.out) if a.out else None
    text = run(a.key, params, bh=bh, db=a.db, all_dbs=True if a.all_dbs else None, fmt="json" if a.json else "md", limit=a.limit, out_path=out_path, bh_by_db=bh_by_db)
    code = 0
    if not a.json:
        if text.startswith("未知"):
            code = 2
        elif "无权限" in text and "行数" not in text:
            code = 2
        elif text.startswith("错误") or "错误：" in text:
            code = 3
    else:
        code = 0 if json.loads(text).get("ok") else 3
    sys.exit(_emit(text, code))


def _emit(text, code=0):
    print(text)
    return code


if __name__ == "__main__":
    main()
