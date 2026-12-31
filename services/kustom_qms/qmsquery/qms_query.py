"""qms_query.py — 质量系统查询入口（只读），给企业微信机器人调用，也能手工运行。

用法:
  python qms_query.py list                                  列出能查的内容
  python qms_query.py <key> [--kw 关键词] [--since 2026-11-01] [--until 2026-11-26] [--month 2026-11] [--year 2026]
                              [--line 生产线] [--dept 部门] [--supplier 供应商] [--model 型号] [--item 物料编码]
                              [--type 类别] [--status 结果] [--days 最近几天] [--limit 行数] [--detail]
                              [--out 文件名]            导出 Excel / CSV（最多 5 万行）
                              (--wecom-id 企微id | --account 质量系统账号)

身份与权限：按企微 id 在对照表里找到这个人在对应库里质量系统的登录账号，再按客户端的规矩判断能不能查 ——
系统管理员（QX = -1）全能查；账号在权限设置里有记录的，只查勾过的菜单对应的内容；从没设置过权限的账号，客户端默认菜单全开，这里同样放行。
输出一律 UTF-8。退出码：0 成功，2 用法错误/没开通/没权限（文字可直接发给用户），3 查询出错。
"""
import argparse
import csv
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if __package__:
    from . import qms_queries as Q, qms_sheets as S
else:
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import qms_queries as Q
    import qms_sheets as S

DEFAULT_QMS_ROOT = r"D:\work\kustom-qms"
EXEC = os.path.join(HERE, "qms_exec.ps1")
LOG_DIR = os.path.join(HERE, "_logs")


def resolve_qms_root(env=None):
    e = os.environ if env is None else env
    return (e.get("NUVO_QMS_ROOT") or "").strip() or DEFAULT_QMS_ROOT


def resolve_qms_path(rel_name, env_keys=(), *, prefer_parent_if_exists=False, parent_dir=None, env=None):
    e = os.environ if env is None else env
    for key in env_keys:
        val = (e.get(key) or "").strip()
        if val:
            return val
    if (e.get("NUVO_QMS_ROOT") or "").strip():
        return os.path.join(resolve_qms_root(e), rel_name)
    if prefer_parent_if_exists:
        parent_candidate = os.path.join(parent_dir or os.path.dirname(HERE), rel_name)
        if os.path.exists(parent_candidate):
            return parent_candidate
    return os.path.join(resolve_qms_root(e), rel_name)


EXPORT_DIR = resolve_qms_path("exports", ("DWS_QMS_EXPORT_DIR",))
MAP_FILE = resolve_qms_path(
    "qms-wecom-map.json",
    ("DWS_QMS_WECOM_MAP", "QMS_WECOM_MAP"),
    prefer_parent_if_exists=True,
)
DBNAME = {"nuvo": "NUVOSQL", "kustom": "KUSTOMSQL"}

DEFAULT_LIMIT = 200
MAX_LIMIT = 2000
EXPORT_LIMIT = 50000
SHEET_CANDIDATES = 20
REC_RE = re.compile(r"^(\d{9})(?:\.(\d+))?$")
QA_RE = re.compile(r"^QA\d+$", re.I)


class Deny(Exception):
    """不能查；异常文字就是给用户看的话"""


class Usage(Exception):
    """参数不对；异常文字就是给用户看的话"""


# ---------------------------------------------------------------- 执行 SQL
WIN_PS51_MODULE_PATH = r"C:\Windows\system32\WindowsPowerShell\v1.0\Modules"


def winps_env():
    """Pin PSModulePath to WindowsPowerShell 5.1 modules even from pwsh 7 / SSH env."""
    env = os.environ.copy()
    if os.name == "nt":
        for k in [k for k in env if k.lower() == "psmodulepath"]:
            env.pop(k, None)
        env["PSModulePath"] = WIN_PS51_MODULE_PATH
    return env


def _decode_ps_output(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "replace")


def _load_qms_sql_mod():
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
    if os.path.isdir(os.path.join(repo_root, "adapters", "qms")) and repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    try:
        from adapters.qms import _qms_sql
    except ImportError:
        return None
    return _qms_sql


def _run_sql_python(jobs, max_rows=DEFAULT_LIMIT + 1, timeout=90, *, config_path=None, connector=None, db_config=None):
    sql_mod = _load_qms_sql_mod()
    if sql_mod is None:
        raise RuntimeError("Python pytds backend helper adapters.qms._qms_sql is unavailable.")
    if db_config is None:
        cfg = sql_mod.load_qms_db_config(
            config_path=str(config_path or ""),
            prefer_readonly=True,
            use_config_database=True,
            allowed_databases=None,
            allow_env_fallback=False,
            allow_env_db_override=False,
            default_config_path=resolve_qms_path("qms-db.json", prefer_parent_if_exists=True),
        )
    else:
        cfg = db_config
    conn = sql_mod.connect_qms_sql(
        cfg,
        readonly=True,
        timeout=int(timeout),
        login_timeout=8,
        app_name="qms-query",
        as_dict=False,
        connector=connector,
    )
    results = []
    limit = max(0, int(max_rows))
    try:
        for job_id, sql in jobs:
            t0 = time.monotonic()
            res = {"id": str(job_id), "ok": False, "backend": "python"}
            cur = None
            conn_broken = False
            try:
                sql_str = str(sql)
                sql_mod.validate_readonly_sql(sql_str)
                if conn is None:
                    conn = sql_mod.connect_qms_sql(
                        cfg,
                        readonly=True,
                        timeout=int(timeout),
                        login_timeout=8,
                        app_name="qms-query",
                        as_dict=False,
                        connector=connector,
                    )
                cur = conn.cursor()
                cur.execute(sql_str)
                cols = sql_mod.cursor_columns(cur)
                rows = []
                trunc = False
                while True:
                    raw_row = cur.fetchone()
                    if raw_row is None:
                        break
                    if len(rows) >= limit:
                        trunc = True
                        cancel = getattr(cur, "cancel", None)
                        if callable(cancel):
                            try:
                                cancel()
                            except Exception:
                                conn_broken = True
                        break
                    vals = sql_mod.row_to_list(raw_row, cols)
                    rows.append([
                        sql_mod.serialize_sql_value(
                            v,
                            date_fmt="%Y-%m-%d %H:%M:%S",
                            strip_str=False,
                            bool_as_int=False,
                        )
                        for v in vals
                    ])
                res["cols"] = cols
                res["rows"] = rows
                res["n"] = len(rows)
                res["truncated"] = trunc
                res["ok"] = True
            except Exception as exc:
                res["error"] = re.sub(r"[\r\n\t]+", " ", str(exc))
            finally:
                if cur is not None:
                    close_cur = getattr(cur, "close", None)
                    if callable(close_cur):
                        try:
                            close_cur()
                        except Exception:
                            pass
                if conn_broken and conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
            res["ms"] = int((time.monotonic() - t0) * 1000)
            results.append(res)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return results


def run_sql(jobs, max_rows=DEFAULT_LIMIT + 1, timeout=90, exec_script=None, *, connector=None, config_path=None, db_config=None):
    """jobs = [(id, sql), ...] → [{id, ok, ms, cols, rows} | {id, ok: False, ms, error}]"""
    raw_backend = (os.environ.get("NUVO_QMS_SQL_BACKEND") or "auto").strip().lower() or "auto"
    sql_mod = _load_qms_sql_mod()
    valid_backends = sql_mod.VALID_BACKENDS if sql_mod is not None else frozenset({"auto", "python", "ps1"})
    if raw_backend not in valid_backends:
        raise ValueError(f"Invalid NUVO_QMS_SQL_BACKEND={raw_backend!r}; expected 'auto', 'python', or 'ps1'.")
    if exec_script is None or connector is not None or raw_backend == "python":
        if sql_mod is not None:
            backend = sql_mod.resolve_sql_backend(connector=connector, prefer_readonly=True)
            if backend == "python":
                return _run_sql_python(
                    jobs,
                    max_rows=max_rows,
                    timeout=timeout,
                    config_path=config_path,
                    connector=connector,
                    db_config=db_config,
                )
        elif raw_backend == "python":
            raise RuntimeError("NUVO_QMS_SQL_BACKEND=python requires adapters.qms._qms_sql and python-tds (pytds).")
    script = str(EXEC if exec_script is None else exec_script)
    env = winps_env()
    if not any(k.lower() == "nuvo_qms_db_config" and (env.get(k) or "").strip() for k in env):
        db_cfg = resolve_qms_path("qms-db.json", ("NUVO_QMS_DB_CONFIG",), prefer_parent_if_exists=True, env=env)
        if os.path.isfile(db_cfg):
            env["NUVO_QMS_DB_CONFIG"] = db_cfg
    with tempfile.TemporaryDirectory(prefix="qms-q-", ignore_cleanup_errors=True) as tmp:
        jp, op = os.path.join(tmp, "job.json"), os.path.join(tmp, "out.json")
        with open(jp, "w", encoding="utf-8") as f:
            json.dump([{"id": i, "sql": s} for i, s in jobs], f, ensure_ascii=False)
        p = subprocess.run(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", script,
                "-Job", jp, "-Out", op,
                "-MaxRows", str(int(max_rows)),
                "-Timeout", str(int(timeout)),
            ],
            capture_output=True,
            env=env,
            timeout=max(30, int(timeout) + 30),
        )
        if p.returncode != 0 or not os.path.exists(op):
            raw_err = (p.stderr or b"").strip() or (p.stdout or b"").strip()
            err = _decode_ps_output(raw_err).strip() if raw_err else ""
            raise RuntimeError("查询程序没有返回结果（%s）" % (err[:300] or "退出码 %s" % p.returncode))
        with open(op, encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise RuntimeError(f"查询程序返回了无效 JSON 类型：{type(data).__name__}")
        for item in data:
            if isinstance(item, dict):
                item["backend"] = "ps1"
        return data


def fetch(sql, n, rec=None):
    """一条查询 → (cols, rows)；出错抛 RuntimeError"""
    r = run_sql([("q", sql)], n, 240 if n > MAX_LIMIT else 90)[0]
    if rec is not None:
        if r.get("ms") is not None:
            rec["ms"] = max(rec.get("ms") or 0, r["ms"])
        if r.get("backend"):
            rec["backend"] = r["backend"]
    if not r.get("ok"):
        raise RuntimeError(r.get("error") or "未知的查询错误")
    return r["cols"], r["rows"]


def dicts(cols, rows):
    return [dict(zip(cols, r, strict=False)) for r in rows]


# ---------------------------------------------------------------- 身份与权限
def _permissions_path():
    if "NUVO_PERMISSIONS_FILE" in os.environ:
        return (os.environ.get("NUVO_PERMISSIONS_FILE") or "").strip()
    default_path = os.path.join(os.path.dirname(resolve_qms_root()), "erp-pilot", "permissions.json")
    return default_path if os.path.isfile(default_path) else ""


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


def _lookup_qms_from_permissions(wecom_id, db):
    """Resolve QMS account from permissions.json SSOT.

    Returns `(account_name, folder_label)` when bound, or `None` only when the user is
    not enrolled in permissions.json (caller may fall back to qms-wecom-map.json).
    Once a dict identity matches, missing `accounts.qms` raises Deny (no legacy fallback).
    String `accounts.qms` maps to `{"nuvo": s}` only, matching qms-wecom-map.json semantics.
    """
    perm_path = _permissions_path()
    if not perm_path or not os.path.isfile(perm_path):
        return None
    try:
        with open(perm_path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as err:
        raise Deny(f"permissions.json 不可读：{err}") from err
    identities = data.get("identities") if isinstance(data, dict) else None
    if not isinstance(identities, dict):
        raise Deny("permissions.json 缺少有效的 identities 对象。")
    cands = _perm_id_candidates(wecom_id)
    if not cands:
        raise Deny("缺少联系人身份（服务未注入 contact_id）。")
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
        return None
    if len(hits) > 1:
        names = ",".join(sorted(name for name, _ in hits))
        raise Deny(f"permissions.json 中 {wecom_id} 绑定了多个身份（{names}），拒绝解析以免串号。")
    if not isinstance(hits[0][1], dict):
        # Legacy list-only alias entry (e.g. WeCom wob_ pointer): no accounts dict in SSOT.
        return None
    accts = hits[0][1].get("accounts")
    if accts is None:
        raise Deny("你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。")
    if not isinstance(accts, dict):
        raise Deny(f"permissions.json 中 {wecom_id} 的 accounts 格式无效。")
    if "qms" not in accts or accts["qms"] is None:
        raise Deny("你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。")
    raw_qms = accts["qms"]
    target_db = str(db).strip().lower()
    if isinstance(raw_qms, str):
        name = raw_qms.strip()
        if not name:
            raise Deny("你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。")
        if name.lower() == "ask":
            raise Deny("你的质量系统查询已经登记，还在等管理员确认，确认后就能用了。")
        if target_db != "nuvo":
            raise Deny("你的账号还没有关联到这部分数据，我去请管理员补上。")
        return name, name
    if isinstance(raw_qms, dict):
        if not raw_qms:
            raise Deny("你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。")
        norm = {}
        for k, v in raw_qms.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise Deny(f"permissions.json 中 {wecom_id} 的 accounts.qms 含非字符串值。")
            dk, dv = k.strip().lower(), v.strip()
            if not dk or not dv:
                raise Deny(f"permissions.json 中 {wecom_id} 的 accounts.qms 含空键或空值。")
            norm[dk] = dv
        name = norm.get(target_db)
        if not name:
            raise Deny("你的账号还没有关联到这部分数据，我去请管理员补上。")
        if name.lower() == "ask":
            raise Deny("你的质量系统查询已经登记，还在等管理员确认，确认后就能用了。")
        folder_label = norm.get("nuvo") or name
        return name, folder_label
    raise Deny(f"permissions.json 中 {wecom_id} 的 accounts.qms 格式无效。")


def load_map():
    try:
        with open(MAP_FILE, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def session_contact():
    """机器人会话注入的联系人 id（DWS_TASK_CONTEXT_FILE / DWS_TASK_CONTEXT 里的 contact_id）；管理员终端手工运行为 None。"""
    f = os.environ.get("DWS_TASK_CONTEXT_FILE")
    env_raw = os.environ.get("DWS_TASK_CONTEXT")
    if not f and not env_raw:
        return None
    raw = ""
    if f:
        try:
            with open(f, encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as err:
            raise Deny("会话身份上下文文件无法读取，已拒绝查询。") from err
    raw = raw or env_raw or ""
    try:
        cid = str((json.loads(raw) or {}).get("contact_id") or "").strip()
    except (ValueError, AttributeError) as err:
        raise Deny("会话身份上下文格式异常，已拒绝查询。") from err
    if not cid:
        raise Deny("会话身份上下文缺少联系人标识，已拒绝查询。")
    return cid


def resolve_identity(a, db):
    """→ (质量系统登录账号, 身份来源, 导出目录用的个人文件夹名)
    会话内（有联系人上下文）身份只能是会话本人绑定的账号：--account / --wecom-id 不得指向他人，没带参数就按会话身份解析。"""
    contact = session_contact()
    if contact and a.wecom_id and a.wecom_id.strip() != contact:
        raise Deny("拒绝：会话内不能用 --wecom-id 指定别的账号，只能用你本人绑定的账号查询。")
    if a.account and contact:
        bound = argparse.Namespace(account=None, wecom_id=contact)
        try:
            same = resolve_identity(bound, db)[0]
        except (Deny, Usage):
            same = None
        if not same or same.strip().lower() != a.account.strip().lower():
            raise Deny("拒绝：会话内不能用 --account 指定别的账号，只能用你本人绑定的账号查询。")
        return same, "wecom", contact
    if not a.account and not a.wecom_id and contact:
        a.wecom_id = contact
    if a.account:
        return a.account.strip(), "account", a.account.strip()
    if a.wecom_id:
        perm_hit = _lookup_qms_from_permissions(a.wecom_id, db)
        if perm_hit is not None:
            return perm_hit[0], "wecom", perm_hit[1]
        ent = (load_map().get("by_wecom_id") or {}).get(a.wecom_id)
        if not ent:
            raise Deny("你还没有开通质量系统查询。请告诉我你的质量系统登录账号，我核对后给你开通。")
        if ent.get("yxq") == "ask" or ent.get("pending"):
            raise Deny("你的质量系统查询已经登记，还在等管理员确认，确认后就能用了。")
        acc = ent.get("accounts")
        if isinstance(acc, dict):
            name = acc.get(db)
        elif isinstance(acc, str):
            name = acc
        else:                                   # 旧格式：只登记了一个账号名
            name = ent.get("name")
        if not name:
            raise Deny("你的账号还没有关联到这部分数据，我去请管理员补上。")
        return name, "wecom", ent.get("name") or name
    raise Usage("需要 --wecom-id 或 --account 指明是谁在查。")


def check_perm(db, account, d):
    """按客户端的规矩判断能不能查，返回 {account, yhxm, ksmc, admin}"""
    dbname = DBNAME[db]
    cols, rows = fetch("SELECT TOP 1 YXQ, NAME, yhxm, ksmc, QX FROM %s.dbo.system WITH (NOLOCK) WHERE NAME = %s ORDER BY lastlogintime DESC"
                       % (dbname, Q.esc(account)), 5)
    if not rows:
        raise Deny("质量系统里没有找到「%s」这个登录账号，请核对后告诉我。" % account)
    yxq, name, yhxm, ksmc, qx = rows[0][:5]
    who = dict(account=name or account, yhxm=yhxm or "", ksmc=ksmc or "", admin=False)
    if qx == -1 or str(qx) == "-1":
        who["admin"] = True
        return who
    res = run_sql([
        ("g", "SELECT COUNT(*) FROM %s.dbo.sys002 WITH (NOLOCK) WHERE userid = '%s' AND qxh = '%s' AND qx = '1'" % (dbname, int(yxq), d["menu"])),
        ("n", "SELECT COUNT(*) FROM %s.dbo.sys002 WITH (NOLOCK) WHERE userid = '%s'" % (dbname, int(yxq))),
    ], 5)
    if not res[0].get("ok"):
        raise RuntimeError(res[0].get("error") or "权限查询失败")
    if len(res) < 2 or not res[1].get("ok"):
        raise RuntimeError((res[1].get("error") if len(res) >= 2 else None) or "权限总数查询失败")
    granted = res[0]["rows"][0][0] if res[0]["rows"] else 0
    total = res[1]["rows"][0][0] if res[1]["rows"] else 0
    # NUVOSQL legacy desktop QMS convention: 27/28 non-admin users have 0 rows in
    # sys002 (only 1 user has explicit rows). Treat 0 rows as unrestricted for
    # read-only queries to match desktop client parity, while keeping strict
    # per-menu enforcement for accounts with explicit sys002 rows (e.g. KUSTOMSQL).
    # New bindings of 0-row accounts remain gated in qms-bridge.ps1 Test-HighPerm.
    if granted or not total:
        return who
    who_ = "%s（%s）" % (who["yhxm"], who["ksmc"]) if who["yhxm"] else account
    raise Deny("你的质量系统账号%s里没有开通「%s」，所以这项暂时不能查。我去请质量管理员在质量系统的权限设置里给你勾上「%s」，开通后就能查了。"
               % (who_, d["menu_name"] or d["name"], d["menu_name"] or d["name"]))


# ---------------------------------------------------------------- 输出
def cond_text(a):
    p = []
    if a.kw:
        p.append("关键词「%s」" % a.kw)
    if a.supplier:
        p.append("供应商 %s" % a.supplier)
    if a.item:
        p.append("物料编码 %s" % a.item)
    if a.model:
        p.append("型号 %s" % a.model)
    if a.line:
        p.append("生产线 %s" % a.line)
    if a.dept:
        p.append("部门 %s" % a.dept)
    if a.status:
        p.append("结果 %s" % a.status)
    if a.type:
        p.append("类别 %s" % a.type)
    if a.since or a.until:
        p.append("%s ～ %s" % (a.since or "最早", a.until or "今天"))
    elif a.month:
        p.append("%s" % a.month)
    elif a.year:
        p.append("%s 年" % a.year)
    elif a.days:
        p.append("最近 %d 天" % a.days)
    return "，".join(p)


def fmt_cell(v):
    if v is None:
        return ""
    if isinstance(v, float):
        if v != v:
            return ""
        s = ("%.6f" % v).rstrip("0").rstrip(".")
        return "0" if s in ("-0", "") else s
    s = str(v)
    if s.endswith(" 00:00:00"):
        s = s[:10]
    return s.replace("|", "｜").replace("\r", " ").replace("\n", " ")


def to_md(cols, rows):
    out = ["| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for r in rows:
        out.append("| " + " | ".join(fmt_cell(v) for v in r) + " |")
    return "\n".join(out)


def export_path(out, who):
    out = (out or "").strip()
    if (
        not out
        or "\x00" in out
        or os.path.isabs(out)
        or any(sep in out for sep in ("/", "\\", ":"))
        or out in (".", "..")
    ):
        raise Usage("导出文件名只允许填纯文件名（不能带路径、盘符或 ..），例如 report.xlsx。")
    name = out
    if not os.path.splitext(name)[1]:
        name += ".xlsx"
    raw_dir = re.sub(r'[\\/:*?"<>|\x00]', "_", str(who.get("label") or who["account"])).strip().strip(".")
    user_dir = raw_dir if raw_dir and raw_dir not in (".", "..") else "default"
    base = os.path.realpath(EXPORT_DIR)
    root = os.path.realpath(os.path.join(base, user_dir))
    target = os.path.realpath(os.path.join(root, name))
    if os.path.commonpath([base, target]) != base or target == base:
        raise Usage("导出路径越界，已拒绝。")
    os.makedirs(root, exist_ok=True)
    return target


def _num(v):
    """导出时编号/编码列保持文字，其余数字转成数值"""
    if isinstance(v, (int, float)):
        return v
    s = str(v)
    try:
        return int(s) if re.fullmatch(r"-?\d+", s) else float(s)
    except ValueError:
        return s


_ID_COL = re.compile(r"(编码|编号|单号|序号|ID|id|型号|订单|记录|月份|年份|年度)")


def write_export(path, cols, rows):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        with open(path, "w", encoding="utf-8") as f:
            json.dump([dict(zip(cols, r, strict=False)) for r in rows], f, ensure_ascii=False, default=str)
    elif ext == ".csv":
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for r in rows:
                w.writerow([fmt_cell(v) for v in r])
    else:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = "数据"
        ws.append(cols)
        for c in range(1, len(cols) + 1):
            cell = ws.cell(row=1, column=c)
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="DDEBF7")
        keep = [bool(_ID_COL.search(c)) for c in cols]
        for r in rows:
            ws.append([v if (keep[i] or v is None) else _num(v) for i, v in enumerate(r)])
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(cols)), max(1, len(rows) + 1))
        for i, c in enumerate(cols, 1):
            width = max([len(str(c))] + [len(fmt_cell(r[i - 1])) for r in rows[:500]]) + 2
            ws.column_dimensions[get_column_letter(i)].width = min(max(width, 8), 40)
        wb.save(path)


def check_args(a):
    for v in (a.since, a.until):
        if v and not re.fullmatch(r"\d{4}[-/.]?\d{1,2}(?:[-/.]?\d{1,2})?", v):
            raise Usage("日期要写成 2026-11-26 这样（也可以只写到月份：2026-11）。")
        if v:
            try:
                datetime.datetime.strptime(Q._d(v), "%Y%m%d")
            except ValueError as err:
                raise Usage("日期「%s」不存在，请核对一下。" % v) from err
    if a.month and not re.fullmatch(r"(?:\d{4}[-/.]?)?\d{1,2}", a.month):
        raise Usage("月份要写成 2026-11 这样。")
    if a.year and not re.fullmatch(r"\d{2,4}", a.year):
        raise Usage("年份要写成 2026 这样。")
    if a.days is not None and a.days <= 0:
        raise Usage("天数要大于 0。")
    if a.since and a.until and Q._d(a.since) > Q._d(a.until):
        raise Usage("开始日期比结束日期还晚，请核对一下。")


# ---------------------------------------------------------------- 普通查询
# ---------------------------------------------------------------- 结果再加工
RT_DIRNAME = "例行试验"
POST = {}                                      # key -> f(cols, rows)，就地把某些列换成文件里的实际情况


def _rt_files(cols, rows):
    """例行试验的 Word 报告：文件名写法换过几次（2014051 例行试验记录.doc / 20261012003 产品例行试验记录.doc），
    按编号、再按试验日期去服务器文件夹里对，对不上就直说没有电子原件。"""
    if "报告文件" not in cols:
        return
    i = cols.index("报告文件")
    j = cols.index("编号")
    k = cols.index("试验日期")
    try:
        names = sorted(n for n in os.listdir(os.path.join(S.SHARE_ROOT, RT_DIRNAME)) if not n.startswith("~$"))
    except OSError as exc:
        for r in rows:
            r[i] = "（共享盘不可达：%s）" % (exc.strerror or type(exc).__name__)
        return
    for r in rows:
        code = str(r[j] or "").strip()
        hit = [n for n in names if code and n.startswith(code)]
        if not hit:
            day = fmt_cell(r[k])[:10].replace("-", "")[2:]
            hit = [n for n in names if day and n.startswith(day)]
        r[i] = hit[0] if len(hit) == 1 else ("当天有多份：%s" % "、".join(hit) if hit else "（没有电子原件）")


POST["routine_tests"] = _rt_files


# ---------------------------------------------------------------- 结果输出
def handle_query(a, d, who, rec):
    export = bool(a.out)
    limit = EXPORT_LIMIT if export else max(1, min(a.limit or DEFAULT_LIMIT, MAX_LIMIT))
    a.limit = limit + 1                      # 多取一行，用来判断是不是没列全
    sql = d["build"](a)
    cols, rows = fetch(sql, limit + 1, rec)
    post = POST.get(a.key)
    if post:
        post(cols, rows)
    more = len(rows) > limit
    rows = rows[:limit]
    rec["rows"] = len(rows)
    cond = cond_text(a)
    where = "（%s）" % cond if cond else ""
    if not rows:
        txt = "没有查到符合条件的%s记录%s。" % (d["name"], where)
        if not d["live"]:
            txt += "\n这个模块已经停止登记%s，只能查以前的数据。" % ("（最后一笔在 %s）" % d["stopped"] if re.search(r"\d", d["stopped"] or "") else "")
        elif d.get("table") and d.get("date_col"):
            r = run_sql([("t", "SELECT CONVERT(varchar(10), MAX(%s), 120) FROM %s WITH (NOLOCK)" % (d["date_col"], d["table"]))], 5, 60)[0]
            if rec is not None and r.get("backend"):
                rec["backend"] = r["backend"]
            if r.get("ok") and r["rows"] and r["rows"][0][0]:
                txt += "\n这项数据最新一条记录的日期是 %s。" % r["rows"][0][0]
        return txt
    if export:
        path = export_path(a.out, who)
        write_export(path, cols, rows)
        rec["out"] = path
        return "已导出 %s：%s%s，共 %d 行、%d 列%s。\n文件：%s" % (
            os.path.basename(path), d["name"], where, len(rows), len(cols),
            "；符合条件的不止这些，文件里只是其中一部分" if more else "", path)
    head = "%s%s　%s" % (d["name"], where, "符合条件的超过 %d 条，这里列出最新的 %d 条（要看全部请让我导出 Excel）" % (limit, limit) if more
                     else "共 %d 条" % len(rows))
    return head + "\n" + to_md(cols, rows) + ("\n\n" + d["note"] if d.get("note") else "")


# ---------------------------------------------------------------- 单据原文
def _others(title, rows, cols):
    return "%s（要看哪一份，把记录编号告诉我）：\n\n%s" % (title, to_md([c for _, c in cols], [[r.get(k) for k, _ in cols] for r in rows]))


def _sheet_export(a, who, rec, default_name, title, head, items, item_head, notes):
    path = export_path(a.out or default_name, who)
    S.write_xlsx(path, title, head, items, item_head, notes)
    rec["out"] = path
    return "已导出 %s：%s，共 %d 个检验项目。\n文件：%s" % (os.path.basename(path), title, len(items), path)


def _probe_share_file(path):
    """Return (exists, unreachable_error). Distinguishes SMB OSError from missing file."""
    parent = os.path.dirname(path)
    try:
        if parent:
            os.stat(parent)
    except OSError as exc:
        return False, str(exc)
    try:
        os.stat(path)
        return True, None
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return False, str(exc)


def sheet_iqc(a, who, rec):
    kw = (a.kw or "").strip()
    sel = ("检验记录, 送货日期, 物料编码, 物料名, 型号规格, 供应商名, 数量, 合格数, 不合格数, 检验结果, 检验人员, 不合格处理, "
           "RoHS结论, 采购, CAST(ISNULL(不合格内容, N'') AS nvarchar(2000)) AS 不合格内容")
    if REC_RE.match(kw):
        where = " WHERE 检验记录 LIKE %s" % Q.esc(kw + "%")
    else:
        where = Q.join(Q._iqc_where(a))
    rows = dicts(*fetch("SELECT TOP %d %s FROM %s检验单 WITH (NOLOCK)%s ORDER BY 送货日期 DESC, id DESC"
                        % (SHEET_CANDIDATES, sel, Q.NUVO, where), SHEET_CANDIDATES, rec))
    if not rows and REC_RE.match(kw):
        return "没有找到记录编号是 %s 的来料检验单。请核对一下编号（在检验单右上角，形如 261126001.3）。" % kw
    if not rows:
        cond = cond_text(a)
        return "没有找到符合条件的来料检验单%s。" % ("（%s）" % cond if cond else "")
    first = rows[0]
    stem = str(first.get("检验记录") or "").strip()
    parts = []
    iqc_file = S.iqc_path(stem) if stem else ""
    iqc_exists, iqc_err = _probe_share_file(iqc_file) if iqc_file else (False, None)
    if stem and iqc_exists:
        info = S.parse_iqc(S.read_text(iqc_file))
        items = S.iqc_item_rows(info)
        if a.out:
            return _sheet_export(a, who, rec, "来料检验单_%s.xlsx" % stem, "来料检验单 %s" % stem, info["head"], items,
                                 S.IQC_ITEM_HEAD, info["notes"])
        parts.append(S.markdown("来料检验单 %s" % stem, info["head"], items, S.IQC_ITEM_HEAD, info["notes"], iqc_file))
        extra = []
        for k, v in (("检验结果", first.get("检验结果")), ("不合格处理", first.get("不合格处理")), ("RoHS结论", first.get("RoHS结论")),
                     ("不合格内容", info["bad"] or first.get("不合格内容")), ("采购员", first.get("采购"))):
            if v is not None and str(v).strip():
                extra.append("%s：%s" % (k, fmt_cell(v)))
        if extra:
            parts.append("系统登记：" + "，".join(extra))
    elif iqc_err:
        parts.append("系统里有这条来料检验记录，但共享盘不可达，暂时无法读取检验单原件（登记的文件编号：%s，错误：%s）。登记的信息是：%s %s，物料 %s %s，供应商 %s，"
                     "数量 %s，合格 %s，不合格 %s，结果 %s，检验员 %s，不合格内容 %s" % (
                         stem or "无", iqc_err, fmt_cell(first.get("送货日期"))[:10], first.get("物料编码"), first.get("物料名"),
                         first.get("型号规格"), first.get("供应商名"), fmt_cell(first.get("数量")), fmt_cell(first.get("合格数")),
                         fmt_cell(first.get("不合格数")), first.get("检验结果"), first.get("检验人员"), fmt_cell(first.get("不合格内容"))))
    else:
        parts.append("系统里有这条来料检验记录，但没有找到对应的检验单文件（登记的文件编号：%s）。登记的信息是：%s %s，物料 %s %s，供应商 %s，"
                     "数量 %s，合格 %s，不合格 %s，结果 %s，检验员 %s，不合格内容 %s" % (
                         stem or "无", fmt_cell(first.get("送货日期"))[:10], first.get("物料编码"), first.get("物料名"),
                         first.get("型号规格"), first.get("供应商名"), fmt_cell(first.get("数量")), fmt_cell(first.get("合格数")),
                         fmt_cell(first.get("不合格数")), first.get("检验结果"), first.get("检验人员"), fmt_cell(first.get("不合格内容"))))
    if len(rows) > 1:
        parts.append(_others("其它符合条件的来料检验单", rows[1:],
                             [("检验记录", "记录编号"), ("送货日期", "日期"), ("物料编码", "物料编码"), ("物料名", "物料名"),
                              ("供应商名", "供应商"), ("检验结果", "结果"), ("检验人员", "检验员")]))
    return "\n\n".join(parts)


def sheet_qa(a, who, rec):
    kw = (a.kw or "").strip()
    sel = "检验记录, 检验编号, 检验日期, 整机名称, 型号规格, 物料编码, 订单号, 客户名, 订单数, 送检数, 抽样数, 合格数, 不合格数, 检验结果, 检验员, 审核人"
    if QA_RE.match(kw):
        where = " WHERE 检验编号 = %s" % Q.esc(kw)
    else:
        where = Q.join(Q._qa_where(a))
    rows = dicts(*fetch("SELECT TOP %d %s FROM %sQA检验单 WITH (NOLOCK)%s ORDER BY 检验日期 DESC, 序号 DESC"
                        % (SHEET_CANDIDATES, sel, Q.NUVO, where), SHEET_CANDIDATES, rec))
    if not rows:
        cond = cond_text(a)
        return "没有找到符合条件的 QA 检验单%s。" % ("（%s）" % cond if cond else "")
    first = rows[0]
    stem = str(first.get("检验记录") or "").strip()
    parts = []
    qa_file = S.qa_path(stem) if stem else ""
    qa_exists, qa_err = _probe_share_file(qa_file) if qa_file else (False, None)
    if stem and qa_exists:
        info = S.parse_qa(S.read_text(qa_file))
        if a.out:
            return _sheet_export(a, who, rec, "QA检验单_%s.xlsx" % stem, "QA检验单 %s" % stem, info["head"], info["items"],
                                 S.QA_ITEM_HEAD, None)
        parts.append(S.markdown("QA检验单 %s" % stem, info["head"], info["items"], S.QA_ITEM_HEAD, None, qa_file))
    elif qa_err:
        parts.append("系统里有这条 QA 检验记录，但共享盘不可达，暂时无法读取检验单原件（登记的文件编号：%s，错误：%s）。登记的信息是：%s，产品 %s %s，订单 %s，"
                     "客户 %s，送检 %s，抽样 %s，不合格 %s，结果 %s，检验员 %s，审核人 %s" % (
                         stem or "无", qa_err, fmt_cell(first.get("检验日期"))[:10], first.get("整机名称"), first.get("型号规格"),
                         first.get("订单号"), first.get("客户名"), fmt_cell(first.get("送检数")), fmt_cell(first.get("抽样数")),
                         fmt_cell(first.get("不合格数")), first.get("检验结果"), first.get("检验员"), first.get("审核人")))
    else:
        parts.append("系统里有这条 QA 检验记录，但没有找到对应的检验单文件（登记的文件编号：%s）。登记的信息是：%s，产品 %s %s，订单 %s，"
                     "客户 %s，送检 %s，抽样 %s，不合格 %s，结果 %s，检验员 %s，审核人 %s" % (
                         stem or "无", fmt_cell(first.get("检验日期"))[:10], first.get("整机名称"), first.get("型号规格"),
                         first.get("订单号"), first.get("客户名"), fmt_cell(first.get("送检数")), fmt_cell(first.get("抽样数")),
                         fmt_cell(first.get("不合格数")), first.get("检验结果"), first.get("检验员"), first.get("审核人")))
    if len(rows) > 1:
        parts.append(_others("其它符合条件的 QA 检验单", rows[1:],
                             [("检验记录", "文件编号"), ("检验编号", "检验编号"), ("检验日期", "日期"), ("整机名称", "产品"),
                              ("型号规格", "型号"), ("客户名", "客户"), ("检验结果", "结果"), ("检验员", "检验员")]))
    return "\n\n".join(parts)


# ---------------------------------------------------------------- 来料检验模板
TPL_COLS = ["物料大类", "检验类别", "检验标准", "物料数", "模板", "模板最后修改"]
SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n]')


def _tpl_key(name):
    """比对用的写法：去掉空格，不分大小写。"""
    return re.sub(r"\s+", "", name or "").lower()


def _tpl_loose(name):
    """物料分类名里的 ▲ 是关键件标记，带不带它是两个类别、两份模板（电阻 / ▲电阻）；只有按名字模糊找时才去掉。"""
    return _tpl_key(name).replace("▲", "")


def _tpl_index():
    """{比对用的名字: (文件里的名字, 最后修改日期)}"""
    return {_tpl_key(n): (n, mt) for n, mt in S.list_templates()}


def tpl_list(a, who, rec):
    """来料检验模板类别：物料分类字典 + 服务器上有没有这个类别的模板文件 + 每类物料数。"""
    limit = EXPORT_LIMIT if a.out else max(1, min(a.limit or DEFAULT_LIMIT, MAX_LIMIT))
    w = Q.join(["c.分类 <> N'全部'"] + Q.like(["c.分类"], a.kw) + Q.like(["c.类别"], a.type))
    cols, rows = fetch(
        "SELECT TOP %d c.类别, c.分类, ISNULL(c.标准, N'') AS 检验标准, ISNULL(g.n, 0) AS 物料数 FROM %s分类表 c WITH (NOLOCK) "
        "LEFT JOIN (SELECT 分类, COUNT(*) AS n FROM %s商品表 WITH (NOLOCK) GROUP BY 分类) g ON g.分类 = c.分类%s ORDER BY c.所属, c.id"
        % (limit + 1, Q.NUVO, Q.NUVO, w), limit + 1, rec)
    tpls = _tpl_index()
    seen = set()
    out = []
    for big, raw_cat, std, n in rows:
        cat = (raw_cat or "").strip()
        hit = tpls.get(_tpl_key(cat))
        if not hit and not n:
            continue                          # 既没有模板、物料表里也没有物料用到的分类（试建的名字），不列
        seen.add(_tpl_key(cat))
        out.append([big, cat, str(std or "").strip(), n, "有" if hit else "没有", hit[1] if hit else ""])
    more = len(out) > limit
    out = out[:limit]
    if not a.kw and not a.type:                       # 不筛选时，把字典里没有、但服务器上已有的模板也列出来
        extra = [[n, n, "", 0, "有", mt] for k, (n, mt) in sorted(tpls.items()) if k not in seen]
        extra.sort(key=lambda r: r[1])
        room = max(0, limit - len(out))
        out += extra[:room]
        more = more or len(extra) > room
    rec["rows"] = len(out)
    if not out:
        return "没有找到名字里带「%s」的检验类别。" % (a.kw or a.type or "")
    have = sum(1 for r in out if r[4] == "有")
    cond = cond_text(a)
    if a.out:
        path = export_path(a.out, who)
        write_export(path, TPL_COLS, out)
        rec["out"] = path
        return "已导出 %s：来料检验模板类别%s，共 %d 行、%d 列。\n文件：%s" % (
            os.path.basename(path), "（%s）" % cond if cond else "", len(out), len(TPL_COLS), path)
    head = "来料检验模板类别%s　共 %d 类，其中 %d 类在服务器上建有模板%s" % (
        "（%s）" % cond if cond else "", len(out), have,
        "；符合条件的超过 %d 类，这里只列了 %d 类（要看全部请让我导出 Excel）" % (limit, limit) if more else "")
    return head + "\n" + to_md(TPL_COLS, out)


def _tpl_labels(others):
    """模板末尾的「标准：/ W18 / 设备：/ 图纸、卷尺…」整理成一行。"""
    labels, order, cur = {}, [], None
    for x in others:
        if x.endswith(("：", ":")):
            cur = x.rstrip("：:").strip()
            labels.setdefault(cur, [])
            order.append(cur)
        elif cur:
            labels[cur].append(x)
        else:
            labels.setdefault("其他", [])
            order.append("其他")
            cur = "其他"
            labels[cur].append(x)
    return "；".join("%s %s" % (k, "、".join(labels[k])) for k in dict.fromkeys(order))


def tpl_show(a, who, rec):
    kw = (a.kw or "").strip()
    item = (a.item or "").strip()
    jobs = [("dic", "SELECT 分类, 类别, ISNULL(标准, N'') FROM %s分类表 WITH (NOLOCK)" % Q.NUVO),
            ("cnt", "SELECT 分类, COUNT(*) FROM %s商品表 WITH (NOLOCK) GROUP BY 分类" % Q.NUVO)]
    if item:
        jobs.append(("mat", "SELECT TOP 5 物料编码, 物料名称, 型号规格, 分类, 类别名称 FROM %s商品表 WITH (NOLOCK) WHERE 物料编码 LIKE %s "
                           "ORDER BY CASE WHEN 物料编码 = %s THEN 0 ELSE 1 END, 物料编码" % (Q.NUVO, Q.esc(item + "%"), Q.esc(item))))
    raw_res = run_sql(jobs, 500, 60)
    if rec is not None:
        for row_res in raw_res:
            if isinstance(row_res, dict) and row_res.get("backend"):
                rec["backend"] = row_res["backend"]
                break
    res = {r["id"]: r for r in raw_res}
    for job_id, _ in jobs:
        r = res.get(job_id)
        if not r or not r.get("ok"):
            raise RuntimeError((r.get("error") if r else None) or ("模板查询失败: %s" % job_id))
    dic = {_tpl_key(r[0]): (r[0], r[1] or "", str(r[2] or "").strip()) for r in res["dic"].get("rows", [])}
    cnt = {_tpl_key(r[0]): r[1] for r in res["cnt"].get("rows", [])}
    tpls = _tpl_index()
    mat = None
    if item:
        mats = [dict(zip(("code", "name", "spec", "cat", "big"), r, strict=False)) for r in res["mat"].get("rows", [])]
        if not mats:
            return "物料表里没有以 %s 开头的物料编码，请核对一下。" % item
        mat = mats[0]
        kw = kw or (mat["cat"] or "").strip()
        if not kw:
            big = (mat["big"] or "").strip()
            built = [v[0] for k, v in tpls.items() if dic.get(k, ("", ""))[1] == big] if big else []
            return "物料 %s %s %s 在物料表里没有登记检验类别%s。请直接告诉我类别名%s。" % (
                mat["code"], mat["name"], mat["spec"] or "", "（大类：%s）" % big if big else "",
                "，这个大类下已建好的模板有：%s" % "、".join(sorted(built)) if built else "")
    if not kw:
        raise Usage("请告诉我要看哪个类别的检验模板：--kw 类别名（如 电容、铁壳、木箱），或者 --item 物料编码。全部类别请用 iqc_templates 查。")

    def with_big(names):
        return "、".join("%s（%s）" % (n, dic[_tpl_key(n)][1]) if dic.get(_tpl_key(n), ("", ""))[1] else n for n in sorted(names))

    name = tpls.get(_tpl_key(kw), (None, None))[0]
    if not name:                                            # 名字带不带 ▲、带不带空格的写法不一定和文件名一致，模糊找一次
        loose = _tpl_loose(kw)
        cand = [v[0] for k, v in tpls.items() if _tpl_loose(k) == loose] or [v[0] for k, v in tpls.items() if loose in _tpl_loose(k)]
        if len(cand) > 1:
            return "有 %d 个模板的名字里带「%s」：%s。请说完整一点，或者直接给我物料编码。" % (len(cand), kw, with_big(cand))
        name = cand[0] if cand else None
    if not name:
        txt = "服务器上还没有「%s」这个类别的来料检验模板" % kw
        big = dic.get(_tpl_key(kw), ("", "", ""))[1] or (mat["big"] if mat else "")
        if mat:
            txt = "物料 %s %s %s 的检验类别是「%s」，%s" % (mat["code"], mat["name"], mat["spec"] or "", kw, txt)
        built = [v[0] for k, v in tpls.items() if dic.get(k, ("", ""))[1] == big] if big else []
        if built:
            txt += "。同一大类里已建好的模板有：%s" % "、".join(sorted(built))
        return txt + "。"
    info = S.parse_template(S.read_text(S.tpl_path(name)))
    cat, big, std = dic.get(_tpl_key(name), (name, "", ""))
    head = [("检验类别", cat)]
    if mat:
        head.insert(0, ("物料", "%s %s %s" % (mat["code"], mat["name"], mat["spec"] or "")))
    if big:
        head.append(("物料大类", big))
    if cnt.get(_tpl_key(name)):
        head.append(("物料数", cnt[_tpl_key(name)]))
    labels = _tpl_labels(info["others"])
    tail = "；".join(x for x in (std, labels) if x)
    if tail:
        head.append(("检验标准 / 量具", tail))
    title = "来料检验模板 %s" % name
    if a.out:
        return _sheet_export(a, who, rec, "来料检验模板_%s.xlsx" % SAFE_NAME_RE.sub("_", name), title, head, info["items"], S.TPL_ITEM_HEAD, None)
    txt = S.markdown(title, head, info["items"], S.TPL_ITEM_HEAD, None, S.tpl_path(name))
    if mat:
        txt += "\n\n要看这个物料实际检验的结果，请用 来料检验单原文 查（物料编码 %s）。" % mat["code"]
    return txt


# ---------------------------------------------------------------- 日志
def _log(rec):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        rec = dict(rec)
        rec["ts"] = datetime.datetime.now(datetime.UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        with open(os.path.join(LOG_DIR, "query-log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def build_parser():
    ap = argparse.ArgumentParser(prog="qms_query.py", description="质量系统只读查询")
    ap.add_argument("key", help="要查的内容；list = 列出全部")
    ap.add_argument("--kw", help="关键词（物料/供应商/单号/记录编号…）")
    ap.add_argument("--since", help="开始日期 2026-11-01")
    ap.add_argument("--until", help="结束日期（含当天）2026-11-26")
    ap.add_argument("--days", type=int, help="最近几天")
    ap.add_argument("--month", help="月份 2026-11")
    ap.add_argument("--year", help="年份 2026")
    ap.add_argument("--line", help="生产线")
    ap.add_argument("--dept", help="部门")
    ap.add_argument("--supplier", help="供应商")
    ap.add_argument("--model", help="型号")
    ap.add_argument("--item", help="物料编码")
    ap.add_argument("--type", help="类别")
    ap.add_argument("--status", help="结果")
    ap.add_argument("--limit", type=int, help="最多列多少行（默认 %d，最多 %d）" % (DEFAULT_LIMIT, MAX_LIMIT))
    ap.add_argument("--detail", action="store_true", help="带出更多的列")
    ap.add_argument("--json", action="store_true", help="按 JSON 输出")
    ap.add_argument("--out", help="导出成文件（.xlsx/.csv/.json）")
    ap.add_argument("--wecom-id", dest="wecom_id", help="企业微信 userid")
    ap.add_argument("--account", help="质量系统登录账号（手工/管理员用）")
    return ap


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    a = build_parser().parse_args(argv)
    if a.key == "list":
        print(Q.catalog_text())
        return 0
    d = Q.QUERIES.get(a.key)
    if not d:
        print("没有「%s」这项查询。可以查的内容如下：\n\n%s" % (a.key, Q.catalog_text()))
        return 2
    params = {k: v for k, v in vars(a).items() if k not in ("key", "wecom_id", "account") and v not in (None, False, "")}
    rec = dict(via="wecom" if a.wecom_id else ("account" if a.account else "cli"), wecom=a.wecom_id or "", db=d["db"], key=a.key, params=params)
    t0 = time.time()
    try:
        check_args(a)
        account, via, label = resolve_identity(a, d["db"])
        who = check_perm(d["db"], account, d)
        who["label"] = label
        rec["account"] = who["account"]
        if a.json and d["build"] is not None:
            lim = max(1, min(a.limit or DEFAULT_LIMIT, MAX_LIMIT))
            cols, rows = fetch(d["build"](argparse.Namespace(**dict(vars(a), limit=lim))), lim, rec)
            if a.key in POST:
                POST[a.key](cols, rows)
            rec["rows"] = len(rows)
            rec["ok"] = True
            print(json.dumps(dict(key=a.key, name=d["name"], db=d["db"], cols=cols, rows=rows), ensure_ascii=False, default=str))
            return 0
        if d["build"] is None:
            text = {"iqc_sheet": sheet_iqc, "qa_sheet": sheet_qa, "iqc_templates": tpl_list, "iqc_template": tpl_show}[a.key](a, who, rec)
        else:
            text = handle_query(a, d, who, rec)
        print(text)
        rec["ok"] = True
        return 0
    except Deny as e:
        print(e)
        rec.update(ok=False, error="deny: %s" % e)
        return 2
    except Usage as e:
        print(e)
        rec.update(ok=False, error="usage: %s" % e)
        return 2
    except ModuleNotFoundError as e:
        # 换了解释器/环境时 openpyxl 可能不在：把是哪个 Python、带了什么启动参数说清楚，日志里也记下
        fl = [n for n in ("no_site", "isolated", "no_user_site", "ignore_environment", "safe_path") if getattr(sys.flags, n, 0)]
        print("导出 Excel 需要的库没装（%s）。当前 Python：%s %s，请用它执行 pip install openpyxl。"
              % (e.name, sys.executable, ("启动参数 " + " ".join("-" + {"no_site": "S", "isolated": "I", "no_user_site": "s", "ignore_environment": "E", "safe_path": "P"}[n] for n in fl)) if fl else ""))
        rec.update(ok=False, error=str(e), py=sys.executable, py_flags=" ".join(fl))
        return 3
    except Exception as e:                  # SQL 报错、共享盘连不上等
        print("查询出错，请稍后再试或告诉我你要查的内容，我换个办法。（%s）" % e)
        rec.update(ok=False, error=str(e))
        return 3
    finally:
        rec["ms_total"] = int((time.time() - t0) * 1000)
        _log(rec)


if __name__ == "__main__":
    sys.exit(main())
