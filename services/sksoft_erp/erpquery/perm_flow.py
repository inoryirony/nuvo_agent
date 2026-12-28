r"""ERP 菜单权限的申请 / 审批（规则写死版）

  申请人：已绑定 ERP 账号的企微用户
      apply   记录申请（QX-YYYYMMDD-NN）并发企微通知审批人马凌良
  审批人：企微绑定到 APPROVER_BH 的账号（马凌良本人、MAXU）
      decide 同意 → 以审批人的 ERP 会话（本机宿主自动登录）走 erp.ps1 grant（先 DRY-RUN 再 -Commit -Note）
             → 刷新执行器权限缓存 → 通知申请人
             拒绝 → 通知申请人
  list：机器人能查的功能 + 当前用户有没有权限；审批人额外看到待批申请

写 ERP 的唯一通道仍是 erp.ps1 grant（审批人 010117 权限校验、事务、xt_rz 审计）；
本脚本不拼任何写 SQL，也不把工号/SQL 交给模型。
"""
import argparse
import contextlib
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
sys.path.insert(0, HERE)
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import erp_sql  # noqa: E402
from erp_query import (  # noqa: E402
    DBS,
    WECOM_MAP,
    _pipe_call,
    bh_for_wecom,
    bh_map_for_wecom,
    exec_jobs,
)
from queries_v1 import QUERIES  # noqa: E402


def _wecom_map_path():
    return (os.environ.get("DWS_ERP_WECOM_MAP") or "").strip() or WECOM_MAP


def _permissions_file_path():
    if "NUVO_PERMISSIONS_FILE" in os.environ:
        return (os.environ.get("NUVO_PERMISSIONS_FILE") or "").strip()
    default_path = os.path.join(_PILOT_ROOT, "permissions.json")
    return default_path if os.path.isfile(default_path) else ""


def _perm_id_candidates(raw_id):
    s = str(raw_id or "").strip()
    if not s:
        return set(), False
    if s.startswith("dws:"):
        bare = s[4:].strip()
    elif s.startswith("wecom:"):
        bare = s[6:].strip()
    else:
        bare = s
    if not bare:
        return set(), False
    is_wecom = bare.startswith("wob_") or s.startswith("wecom:")
    if bare.startswith("wob_"):
        return {bare, f"wecom:{bare}", f"dws:{bare}"}, True
    return {bare, f"dws:{bare}"}, is_wecom


def _normalize_target_id(raw_id):
    s = str(raw_id or "").strip()
    if s.startswith("dws:"):
        return s[4:].strip()
    if s.startswith("wecom:"):
        return s[6:].strip()
    return s


@contextlib.contextmanager
def _perm_file_lock(path):
    lock_path = path + ".lock"
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if fh.tell() == 0 and os.fstat(fh.fileno()).st_size == 0:
                fh.write(" ")
                fh.flush()
            deadline = time.monotonic() + 15.0
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待锁超时：{lock_path}") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_bytes(path, raw_bytes):
    parent = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw_bytes)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _atomic_write_json(path, data, *, has_bom=False, use_crlf=False):
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if use_crlf:
        text = text.replace("\n", "\r\n")
    encoding = "utf-8-sig" if has_bom else "utf-8"
    _atomic_write_bytes(path, text.encode(encoding))


def _sync_permissions_erp_binding(target, bh=None, *, force=False):
    """Sync ERP binding to permissions.json SSOT before updating legacy erp-wecom-map.json.

    `bh=None` removes only `accounts["erp"]` without deleting the identity or other roles/accounts.
    Returns `(ok, error_message, meta)` where `meta` carries `bh_by_db`, `prev_bh`, and rollback bytes.
    """
    perm_path = _permissions_file_path()
    if not perm_path or not os.path.isfile(perm_path):
        return True, "", {"changed": False, "prev_bytes": None, "perm_path": "", "bh_by_db": {}, "prev_bh": ""}
    cands, is_wecom = _perm_id_candidates(target)
    bare = _normalize_target_id(target)
    try:
        with _perm_file_lock(perm_path):
            with open(perm_path, "rb") as fb:
                raw_bytes = fb.read()
            has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
            use_crlf = b"\r\n" in raw_bytes
            data = json.loads(raw_bytes.decode("utf-8-sig"))
            if not isinstance(data, dict) or not isinstance(data.get("identities"), dict):
                return False, "permissions.json 缺少有效的 identities 对象，拒绝写入。", {}
            identities = data["identities"]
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
            if len(hits) > 1:
                names = ",".join(sorted(name for name, _ in hits))
                return False, f"permissions.json 中 {target} 同时绑定了多个身份（{names}），拒绝修改以免串号。", {}
            if hits and not isinstance(hits[0][1], dict):
                return False, f"permissions.json 中 {target} 命中历史列表身份 {hits[0][0]}，拒绝自动写入以免冲突。", {}

            if bh is None:
                if not hits:
                    return True, "", {"changed": False, "prev_bytes": None, "perm_path": perm_path, "bh_by_db": {}, "prev_bh": ""}
                accts = hits[0][1].get("accounts")
                if not isinstance(accts, dict) or "erp" not in accts:
                    return True, "", {"changed": False, "prev_bytes": None, "perm_path": perm_path, "bh_by_db": {}, "prev_bh": ""}
                old_erp = accts.pop("erp", None)
                prev_bh = old_erp.strip() if isinstance(old_erp, str) else (str(old_erp.get("newnuvo") or "") if isinstance(old_erp, dict) else "")
                _atomic_write_json(perm_path, data, has_bom=has_bom, use_crlf=use_crlf)
                return True, "", {"changed": True, "prev_bytes": raw_bytes, "perm_path": perm_path, "bh_by_db": {}, "prev_bh": prev_bh}

            bh_by_db = {}
            prev_bh = ""
            if hits:
                entry = hits[0][1]
                accts = entry.setdefault("accounts", {})
                if not isinstance(accts, dict):
                    return False, f"permissions.json identities[{hits[0][0]}].accounts 格式异常，拒绝写入。", {}
                cur_erp = accts.get("erp")
                if isinstance(cur_erp, str):
                    prev_bh = cur_erp.strip()
                    if not force and prev_bh and prev_bh.lower() != "ask" and prev_bh.lower() != bh.lower():
                        return False, f"permissions.json 中该账号已绑定到 {prev_bh}；要改绑请加 force=true 并在 note 写原因。", {}
                    accts["erp"] = {"newnuvo": bh}
                elif isinstance(cur_erp, dict):
                    if not force:
                        active = {
                            str(k).strip().lower(): str(v).strip()
                            for k, v in cur_erp.items()
                            if isinstance(k, str) and isinstance(v, str) and v.strip() and v.strip().lower() != "ask"
                        }
                        diff = {k: v for k, v in active.items() if v.lower() != bh.lower()}
                        if diff:
                            shown = active.get("newnuvo") or ", ".join(f"{k}={v}" for k, v in sorted(active.items()))
                            return False, f"permissions.json 中该账号已绑定到 {shown}；要改绑请加 force=true 并在 note 写原因。", {}
                    updated = {}
                    for k, v in cur_erp.items():
                        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                            updated[k.strip().lower()] = v.strip()
                    prev_bh = updated.get("newnuvo", "")
                    updated["newnuvo"] = bh
                    accts["erp"] = dict(sorted(updated.items()))
                    bh_by_db = {k: v for k, v in accts["erp"].items() if k != "newnuvo" and v.lower() != bh.lower()}
                elif cur_erp is None:
                    accts["erp"] = {"newnuvo": bh}
                else:
                    return False, f"permissions.json identities[{hits[0][0]}].accounts.erp 格式异常（{type(cur_erp).__name__}），拒绝覆盖。", {}
                if not is_wecom:
                    roles = entry.setdefault("roles", [])
                    if isinstance(roles, list) and "erp_reader" not in roles:
                        roles.append("erp_reader")
            else:
                if is_wecom:
                    return True, "", {"changed": False, "prev_bytes": None, "perm_path": perm_path, "bh_by_db": {}, "prev_bh": ""}
                pkey = f"DWS_{bare}"
                if pkey in identities:
                    return False, f"permissions.json 中键名 {pkey} 已存在但未包含 {bare}，拒绝覆盖。", {}
                identities[pkey] = {
                    "ids": [f"dws:{bare}"],
                    "roles": ["erp_reader"],
                    "accounts": {"erp": {"newnuvo": bh}},
                }
            _atomic_write_json(perm_path, data, has_bom=has_bom, use_crlf=use_crlf)
            return True, "", {"changed": True, "prev_bytes": raw_bytes, "perm_path": perm_path, "bh_by_db": bh_by_db, "prev_bh": prev_bh}
    except (OSError, ValueError, TimeoutError) as e:
        return False, f"更新 permissions.json 失败：{e}", {}


def _rollback_permissions_bytes(meta):
    if not meta or not meta.get("changed") or not meta.get("perm_path") or meta.get("prev_bytes") is None:
        return True, ""
    perm_path = meta["perm_path"]
    try:
        with _perm_file_lock(perm_path):
            _atomic_write_bytes(perm_path, meta["prev_bytes"])
        return True, ""
    except (OSError, TimeoutError) as e:
        return False, str(e)


def _agent_config_path():
    return (os.environ.get("DWS_AGENT_CONFIG") or "").strip() or os.path.join(BASE, "prompt", "erp-agent-config.json")


def _service_config_path():
    return (os.environ.get("DWS_SERVICE_CONFIG") or "").strip() or SERVICE_CONFIG


def _agent_config():
    """机器人热配置 prompt/erp-agent-config.json（管理员、系统管理前缀、申请有效期）。缺文件或字段 → 内置默认。"""
    try:
        with open(_agent_config_path(), encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError, AttributeError):
        return {}


_CFG = _agent_config()
_ADMIN = (_CFG.get("admin") or {}) if isinstance(_CFG, dict) else {}
_LIMITS = (_CFG.get("limits") or {}) if isinstance(_CFG, dict) else {}
APPROVER_BH = (str(_ADMIN.get("bh") or "mll")).strip()
APPROVER_NAME = (str(_ADMIN.get("name") or "管理员")).strip()
# 申请通知的投递顺序 = 配置 admin.dingtalk_ids（审批人的钉钉账号，机器人私信）+ admin.wecom_ids（审批人的企微账号，旧通道）
NOTIFY_ORDER = tuple(_ADMIN.get("dingtalk_ids") or ()) + tuple(
    _ADMIN.get("wecom_ids") or ("wob_bGEgAAup96JF9vNuUJaK3v7lTuLg", "wob_bGEgAAxLmKC1naeS98V0qOErpAeA"))
STORE = os.environ.get("PERM_FLOW_STORE") or os.path.join(HERE, "_logs", "perm-requests.jsonl")
ADMIN_PREFIXES = tuple(_LIMITS.get("admin_menu_prefixes") or ("0101",))   # 系统管理（用户/权限/日志…）不经机器人开通
HIGH_PERM = int(_CFG.get("high_perm_threshold") or 100) if isinstance(_CFG, dict) else 100   # 高危账号门槛（权限项数）
QUERY_RE = re.compile(r"查询|统计|分析|报表|台帐|台账|清单|月报|汇总")
SERVICE_CONFIG = (os.environ.get("DWS_SERVICE_CONFIG") or "").strip() or r"D:\work\dws-chat-agent\config.json"
SEND_TIMEOUT = 40
TTL = dt.timedelta(days=int(_LIMITS.get("perm_expiry_days") or 7))   # 未审批的申请有效期（配置 limits.perm_expiry_days）
HOST_MODE_NO_DB = "nuvo"      # erp.ps1 login 宿主模式把 nuvo 当成「没指定库」→ 换成身份库


# ----------------------------------------------------------------------------- helpers
def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _lit(s):
    return "'" + str(s).replace("'", "''") + "'"


def _sql(db, q, max_rows=200):
    res, _, _ = exec_jobs([{"id": "q", "db": db, "sql": q, "max_rows": max_rows}])
    r = res.get("q") or {}
    if r.get("error"):
        raise RuntimeError(r["error"])
    return r.get("cols") or [], r.get("rows") or []


def _tail(text, n=200):
    return " ".join((text or "").split())[-n:]


# ----------------------------------------------------------------------------- menus
def find_menu(term):
    """菜单编码或名称 → {cdbh, name, path, kind, admin, keys}；找不到时返回 (None, 说明)。"""
    term = (term or "").strip()
    if re.fullmatch(r"\d+", term):
        cdbh = term
    else:
        _, rows = _sql("newnuvo", "SELECT cdbh, cdmc FROM xt_xtcd WHERE cdmc = " + _lit(term) + " ORDER BY cdbh")
        leaves = [r for r in rows if len(r[0]) == 6]
        if not leaves:
            _, like = _sql("newnuvo", "SELECT TOP 8 cdbh, cdmc FROM xt_xtcd WHERE cdmc LIKE " + _lit("%" + term + "%")
                           + " AND LEN(cdbh) = 6 ORDER BY cdbh")
            cands = "、".join(f"{r[1]}（{r[0]}）" for r in like)
            return None, f"ERP 里没有叫「{term}」的功能" + (f"，你是不是指：{cands}" if cands else "")
        # 同名功能（「库存总帐查询」在 01 和 09 模块各有一个）优先 企业管理系统(01)
        cdbh = next((r[0] for r in leaves if r[0].startswith("01")), leaves[0][0])
    _, rows = _sql("newnuvo", "SELECT cdbh, cdmc FROM xt_xtcd WHERE cdbh = " + _lit(cdbh))
    if not rows:
        return None, f"菜单编码 {cdbh} 不存在"
    name = rows[0][1]
    if len(cdbh) > 6:
        return None, f"「{name}」（{cdbh}）是子功能，ERP 不能单独开通，请申请它的上级 {cdbh[:6]}"
    if len(cdbh) < 6:
        return None, f"「{name}」（{cdbh}）是菜单分组，请申请具体功能，例如「库存总帐查询」"
    _, anc = _sql("newnuvo", "SELECT cdbh, cdmc FROM xt_xtcd WHERE cdbh IN ("
                 + ",".join(_lit(cdbh[:n]) for n in (2, 4)) + ")")
    names = {r[0]: r[1] for r in anc}
    path = " > ".join(n for n in (names.get(cdbh[:2]), names.get(cdbh[:4])) if n)
    keys = [q["key"] for q in QUERIES if cdbh in [q["cdbh"]] + q.get("cdbh_any", [])]
    return {"cdbh": cdbh, "name": name, "path": path,
            "kind": "查询类" if QUERY_RE.search(name) else "录入/业务操作类",
            "admin": cdbh.startswith(ADMIN_PREFIXES), "keys": keys}, ""


def operator_name(bh, db="newnuvo"):
    try:
        _, rows = _sql(db, "SELECT yhmc FROM xt_yh WHERE LTRIM(RTRIM(yhbh)) = " + _lit(bh))
        return (rows[0][0] if rows else "").strip()
    except RuntimeError:
        return ""


def perm_status(bh, cdbhs):
    """→ {db: {"acct": 该库是否有这个操作员, "granted": [已开通 cdbh], "visible": [仅可见], "error": ""}}"""
    cdbhs = list(cdbhs)
    jobs = []
    for db in DBS:
        jobs.append({"id": f"{db}:n", "db": db, "max_rows": 1,
                     "sql": f"SELECT COUNT(*) FROM xt_yh WHERE LTRIM(RTRIM(yhbh)) = {_lit(bh)}"})
        if cdbhs:
            jobs.append({"id": f"{db}:p", "db": db, "max_rows": max(100, len(cdbhs)),
                         "sql": f"SELECT cdbh, qx, ks FROM xt_yhqx WHERE LTRIM(RTRIM(bh)) = {_lit(bh)} AND cdbh IN ("
                                + ",".join(_lit(c) for c in cdbhs) + ")"})
    res, _, _ = exec_jobs(jobs)
    out = {}
    for db in DBS:
        n_res = res.get(f"{db}:n") or {}
        n_ok = bool(n_res.get("ok"))
        n = ((n_res.get("rows") or [["0"]])[0] or ["0"])[0]
        err = ""
        if not n_ok:
            err = str(n_res.get("error") or "query_failed").strip()
        acct = n_ok and str(n).strip() not in ("0", "")
        st = {"acct": acct, "granted": [], "visible": [], "error": err}
        if cdbhs:
            p_res = res.get(f"{db}:p") or {}
            if not p_res.get("ok"):
                p_err = str(p_res.get("error") or "perm_query_failed").strip()
                st["error"] = f"{err}; {p_err}" if err else p_err
            else:
                for row in p_res.get("rows") or []:
                    cdbh, qx, ks = str(row[0]).strip(), str(row[1]).strip(), str(row[2]).strip()
                    if qx == "1" and ks == "1":
                        st["granted"].append(cdbh)
                    elif ks == "1":
                        st["visible"].append(cdbh)
        out[db] = st
    return out


# ----------------------------------------------------------------------------- request store
def _events():
    if not os.path.exists(STORE):
        return []
    out = []
    with open(STORE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


def _append(ev):
    os.makedirs(os.path.dirname(STORE), exist_ok=True)
    with open(STORE, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def _requests():
    """重放事件日志 → {申请号: 申请}"""
    reqs = {}
    for e in _events():
        rid = e.get("id")
        if e.get("event") == "applied":
            reqs[rid] = dict(e, status="open", grants=[], errors=[])
        elif rid in reqs:
            r = reqs[rid]
            if e["event"] in ("approved", "rejected"):
                r["status"] = e["event"]
                r["decided"] = e.get("ts")
                r["note"] = e.get("note", "")
            elif e["event"] == "grant":
                (r["grants"] if e.get("ok") else r["errors"]).append(e)
            elif e["event"] == "todo":
                r.setdefault("todos", {}).update(e.get("todos") or {})
    now = dt.datetime.now()
    for r in reqs.values():
        try:
            stale = r["status"] == "open" and now - dt.datetime.strptime(r.get("ts", ""), "%Y-%m-%d %H:%M:%S") > TTL
        except ValueError:
            stale = False
        if stale:
            r["status"] = "expired"   # 未审批的申请到期后不再占用，申请人可重新申请
    return reqs


def _new_id():
    today = dt.date.today().strftime("%Y%m%d")
    n = sum(1 for e in _events() if e.get("event") == "applied" and str(e.get("id", "")).startswith(f"QX-{today}-"))
    return f"QX-{today}-{n + 1:02d}"


# ----------------------------------------------------------------------------- wecom
def _wecom_cli():
    node, cli = "node", r"C:/Users/pc/AppData/Roaming/npm/node_modules/@wecom/cli/bin/wecom.js"
    try:
        with open(_service_config_path(), encoding="utf-8") as f:
            w = json.load(f).get("wecom") or {}
        node, cli = w.get("node") or node, w.get("cli_js") or cli
    except (OSError, ValueError, AttributeError):
        pass
    return node, cli


def wecom_send(chat_id, text, notify=True):
    """→ (ok, 说明)。notify=False 时只预览不发送（自测用）。"""
    if not notify:
        return True, "(未发送)"
    node, cli = _wecom_cli()
    args = [node, cli, "message", "aibot", "send", "--chat-id", chat_id, "--msg-type", "markdown",
            "--markdown", json.dumps({"content": text}, ensure_ascii=False)]
    try:
        r = subprocess.run(args, capture_output=True, timeout=SEND_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, type(e).__name__
    out = r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")
    code = re.search(r'"errcode"\s*:\s*(\d+)', out)
    if r.returncode != 0 or (code and code.group(1) != "0"):
        msg = re.search(r'"errmsg"\s*:\s*"([^"]*)"', out)
        return False, (msg.group(1) if msg else _tail(out, 160) or f"rc={r.returncode}")
    return True, ""


def _is_dingtalk(chat_id):
    return bool(chat_id) and not str(chat_id).startswith("wob_")


def notify(order, text, send=True):
    """按 id 前缀路由：钉钉 userId → 机器人私信（应用身份）；wob_ → 旧企微通道。第一个成功即返回。"""
    fails = []
    for chat_id in order:
        ok, detail = (dingtalk_send if _is_dingtalk(chat_id) else wecom_send)(chat_id, text, send)
        if ok:
            return True, chat_id
        fails.append(detail)
    return False, "；".join(fails)


# ----------------------------------------------------------------------------- dingtalk（应用身份 = 机器人，凭证同 Pulsar）
def _dt_creds():
    cid, sec = os.environ.get("DWS_CLIENT_ID") or "", os.environ.get("DWS_CLIENT_SECRET") or ""
    if cid and sec:
        return cid, sec
    try:
        with open(r"D:\work\erp-pilot\pilot-env.json", encoding="utf-8-sig") as f:
            env = json.load(f)
        return env.get("DWS_CLIENT_ID") or "", env.get("DWS_CLIENT_SECRET") or ""
    except (OSError, ValueError):
        return "", ""


_DT_TOKEN = {"at": 0.0, "token": ""}


def _dt_token():
    if _DT_TOKEN["token"] and time.time() - _DT_TOKEN["at"] < 6000:
        return _DT_TOKEN["token"]
    cid, sec = _dt_creds()
    if not cid or not sec:
        return ""
    body = json.dumps({"appKey": cid, "appSecret": sec}).encode("utf-8")
    req = urllib.request.Request("https://api.dingtalk.com/v1.0/oauth2/accessToken", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=SEND_TIMEOUT) as r:
        tok = json.loads(r.read().decode("utf-8"))["accessToken"]
    _DT_TOKEN.update(at=time.time(), token=tok)
    return tok


def _dt_call(method, path, body=None, params=None):
    token = _dt_token()
    if not token:
        raise RuntimeError("没有钉钉应用凭证（DWS_CLIENT_ID / DWS_CLIENT_SECRET）")
    url = path if path.startswith("http") else "https://api.dingtalk.com" + path
    url += ("?" + urllib.parse.urlencode(params)) if params else ""
    req = urllib.request.Request(url, data=(json.dumps(body).encode("utf-8") if body is not None else None), method=method,
                                 headers={"x-acs-dingtalk-access-token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=SEND_TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {_tail(e.read().decode('utf-8', 'replace'), 300)}") from None


def dingtalk_send(user_id, text, notify=True):
    """机器人给钉钉用户发 markdown 私信。→ (ok, 说明)。notify=False 时只预览不发送。"""
    if not notify:
        return True, "(未发送)"
    try:
        _dt_call("POST", "/v1.0/robot/oToMessages/batchSend",
                 {"robotCode": _dt_creds()[0], "userIds": [user_id], "msgKey": "sampleMarkdown",
                  "msgParam": json.dumps({"title": (text or "").splitlines()[0][:40], "text": text}, ensure_ascii=False)})
    except (RuntimeError, OSError, ValueError) as e:
        return False, _tail(str(e), 160)
    return True, ""


def _dt_union_id(user_id):
    try:
        r = _dt_call("POST", "https://oapi.dingtalk.com/topapi/v2/user/get", {"userid": user_id}, params={"access_token": _dt_token()})
        if r.get("errcode") not in (None, 0):
            return ""
        return (r.get("result") or {}).get("unionid") or ""
    except (RuntimeError, OSError, ValueError):
        return ""


def dingtalk_todo(user_id, subject, text, due_days=3):
    """给审批人建一条钉钉待办（执行人 = 创建人 = 该用户）。→ (ok, task_id 或 说明)"""
    union = _dt_union_id(user_id)
    if not union:
        return False, f"查不到 {user_id} 的 unionId"
    due = int((dt.datetime.now() + dt.timedelta(days=due_days)).replace(hour=23, minute=59, second=59).timestamp() * 1000)
    try:
        r = _dt_call("POST", f"/v1.0/todo/users/{union}/tasks",
                     {"subject": subject[:100], "description": (text or "")[:2000], "dueTime": due,
                      "executorUnionIds": [union], "creatorId": union, "participantUnionIds": [union], "priority": 40})
    except (RuntimeError, OSError, ValueError) as e:
        return False, _tail(str(e), 160)
    return True, r.get("id") or ""


def dingtalk_todo_done(user_id, task_id):
    """审批后把待办标记完成；失败不影响审批结果。"""
    union = _dt_union_id(user_id)
    if not union or not task_id:
        return
    try:
        _dt_call("PUT", f"/v1.0/todo/users/{union}/tasks/{task_id}", {"done": True})
    except (RuntimeError, OSError, ValueError):
        pass


def _caller_error(wecom_id):
    """机器人会话里运行时，会话身份（运行时注入的 DWS_TASK_CONTEXT_FILE）必须与 --wecom-id 一致，防止借 bash 冒充审批人。"""
    path = os.environ.get("DWS_TASK_CONTEXT_FILE") or ""
    if not path or not os.path.exists(path):
        return None   # 管理员终端手工运行
    try:
        with open(path, encoding="utf-8") as f:
            cid = str(json.load(f).get("contact_id") or "").strip()
    except (OSError, ValueError):
        return "读不到会话身份文件，拒绝执行"
    if cid and cid != (wecom_id or "").strip():
        return f"拒绝：本会话身份是 {cid}，不能以 {(wecom_id or '').strip()} 的身份操作"
    return None


# ----------------------------------------------------------------------------- 绑定（钉钉账号 ↔ ERP 操作员）
def _map_entries():
    try:
        with open(_wecom_map_path(), encoding="utf-8-sig") as f:
            return json.load(f).get("by_wecom_id") or {}
    except (OSError, ValueError):
        return {}


def _write_map_entry(target, entry=None):
    """只改 by_wecom_id[target] 一项，其它内容原样保留；加锁 + 临时文件原子替换并保留 BOM/行尾。"""
    map_path = _wecom_map_path()
    with _perm_file_lock(map_path):
        with open(map_path, "rb") as fb:
            raw_bytes = fb.read()
        has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
        use_crlf = b"\r\n" in raw_bytes
        data = json.loads(raw_bytes.decode("utf-8-sig"))
        entries = data.setdefault("by_wecom_id", {})
        if entry is None:
            entries.pop(target, None)
            entries.pop(f"dws:{target}", None)
        else:
            entries[target] = entry
        _atomic_write_json(map_path, data, has_bom=has_bom, use_crlf=use_crlf)


def _perm_count(bh):
    try:
        _, rows = _sql("newnuvo", "SELECT COUNT(*) AS n FROM xt_yhqx WHERE LTRIM(RTRIM(bh)) = " + _lit(bh) + " AND qx = 1 AND ks = 1")
        return int((rows[0][0] if rows else "0").strip() or 0)
    except (RuntimeError, ValueError):
        return 0


def bind(caller, target, bh, note="", force=False):
    """管理员把一个聊天账号（钉钉 userId / 企微 userid）绑定到 ERP 操作员——机器人侧唯一的绑定写入路径。
    管理员在自己的会话里操作即视为批准（高危账号亦然），记录 approved_by；非管理员一律拒绝。"""
    cbh, why = bh_for_wecom(caller)
    if not _is_admin(caller, None if why else cbh):
        return False, f"只有{APPROVER_NAME}可以绑定 ERP 账号；请联系他。"
    target, bh = _normalize_target_id(target), (bh or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", target):
        return False, f"账号 id 格式不对：{target!r}（钉钉 userId 是一串数字，先用 whois 按姓名查）"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,30}", bh):
        return False, f"ERP 操作员编号格式不对：{bh!r}"
    st = perm_status(bh, [])["newnuvo"]
    if st.get("error"):
        return False, f"查询 ERP 操作员账号 {bh} 失败（newnuvo）：{st['error']}"
    if not st["acct"]:
        return False, f"ERP 里没有操作员账号 {bh}（newnuvo），请先在 ERP 里建好账号再绑定。"
    cur = _map_entries().get(target) or {}
    cur_bh = str(cur.get("bh") or "").strip()
    if cur_bh and cur_bh.lower() != "ask" and cur_bh.lower() != bh.lower() and not force:
        return False, f"该账号已绑定到 {cur_bh}；要改绑请加 force=true 并在 note 写原因。"
    perms = _perm_count(bh)
    stamp = dt.date.today().isoformat()
    ok_perm, err_perm, meta = _sync_permissions_erp_binding(target, bh, force=force)
    if not ok_perm:
        return False, err_perm
    tag = "[机器人绑定 " + stamp + " by " + (cbh or APPROVER_BH) + f", perms={perms}" + ("，高危账号" if perms >= HIGH_PERM else "") + "]"
    entry = {"bh": bh, "approved_by": cbh or APPROVER_BH, "note": " ".join(x for x in [(note or "").strip(), tag] if x)}
    bh_by_db = dict(meta.get("bh_by_db") or {})
    if not bh_by_db and isinstance(cur.get("bh_by_db"), dict) and not meta.get("changed"):
        bh_by_db = {str(k).strip().lower(): str(v).strip() for k, v in cur["bh_by_db"].items() if isinstance(k, str) and isinstance(v, str) and v.strip().lower() != bh.lower()}
    if bh_by_db:
        entry["bh_by_db"] = dict(sorted(bh_by_db.items()))
    try:
        _write_map_entry(target, entry)
    except (OSError, ValueError, TimeoutError) as e:
        rb_ok, rb_err = _rollback_permissions_bytes(meta)
        if rb_ok:
            return False, f"写入 erp-wecom-map.json 失败（已回滚 permissions.json）：{e}"
        return False, f"permissions.json 已更新，但写入 erp-wecom-map.json 失败且回滚失败（{rb_err}）；请运行 sync_identity_maps.py --sync 对账：{e}"
    return True, (f"已绑定：{target} → ERP 操作员 {bh}（{operator_name(bh) or bh}，newnuvo 权限 {perms} 项）。"
                  f"他在 ERP 里能做什么，按 ERP 自身给该账号的权限；现在可以直接用 ERP 查询了。")


def unbind(caller, target):
    cbh, why = bh_for_wecom(caller)
    if not _is_admin(caller, None if why else cbh):
        return False, f"只有{APPROVER_NAME}可以解除绑定。"
    target = _normalize_target_id(target)
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", target):
        return False, f"账号 id 格式不对：{target!r}"
    cur = _map_entries().get(target)
    ssot_bh, _, ssot_why = bh_map_for_wecom(target)
    if not cur and not ssot_bh:
        return False, f"{target} 没有绑定记录。" + (f"（{ssot_why}）" if ssot_why and "尚未绑定" not in ssot_why else "")
    ok_perm, err_perm, meta = _sync_permissions_erp_binding(target, None)
    if not ok_perm:
        return False, err_perm
    if cur is not None:
        try:
            _write_map_entry(target, None)
        except (OSError, ValueError, TimeoutError) as e:
            rb_ok, rb_err = _rollback_permissions_bytes(meta)
            if rb_ok:
                return False, f"更新 erp-wecom-map.json 失败（已回滚 permissions.json）：{e}"
            return False, f"permissions.json 已解绑，但更新 erp-wecom-map.json 失败且回滚失败（{rb_err}）；请运行 sync_identity_maps.py --sync 对账：{e}"
    old_bh = (cur.get("bh") if isinstance(cur, dict) else None) or meta.get("prev_bh") or ssot_bh or "?"
    return True, f"已解除 {target} 的 ERP 绑定（原操作员 {old_bh}）。"


_DT_DIR_CACHE_PATH = os.path.join(HERE, ".dt_directory_cache.json")
_DT_DIR_LOCK_PATH = os.path.join(HERE, ".dt_directory_cache.lock")
_DT_DIR_CACHE_TTL_S = 600
_DT_DIR_REFRESH_MIN_AGE_S = 30
_PILOT_ROOT = os.path.abspath(os.path.join(BASE, "..", "erp-pilot"))


def _dt_oapi_post(tok, url, body):
    """钉钉 oapi v2 POST 调用：显式校验 errcode，遇到 QPS 限流自动退避重试，绝不静默丢部门/人员。"""
    last_err = None
    for attempt in range(6):
        try:
            r = _dt_call("POST", url, body=body, params={"access_token": tok})
        except (RuntimeError, OSError, ValueError) as e:
            last_err = e
            if attempt < 5:
                time.sleep(0.4 * (1.8 ** attempt))
                continue
            raise
        ec = r.get("errcode")
        if ec in (None, 0):
            return r
        sub = str(r.get("sub_code") or "")
        msg = str(r.get("errmsg") or "")
        is_qps = ec == 88 or sub in ("90018", "90002") or "qps" in msg.lower() or "频率限制" in msg
        if is_qps and attempt < 5:
            time.sleep(0.45 * (1.8 ** attempt) + (attempt * 0.07))
            continue
        raise RuntimeError(f"钉钉通讯录接口报错 errcode={ec} sub={sub}: {msg[:200]}")
    raise RuntimeError(f"钉钉通讯录接口重试耗尽：{last_err}")


def _dt_directory_fetch(tok):
    """全量拉取组织通讯录（部门树 + 部门成员），返回 [(record dict), ...]。"""
    depts, stack = {1: "root"}, [1]
    while stack:
        d = stack.pop()
        r = _dt_oapi_post(tok, "https://oapi.dingtalk.com/topapi/v2/department/listsub", {"dept_id": d})
        for s in r.get("result") or []:
            did = s.get("dept_id")
            if did is not None and did not in depts:
                depts[did] = s.get("name") or ""
                stack.append(did)
    records = []
    for d, dname in depts.items():
        cursor = 0
        while True:
            r = _dt_oapi_post(tok, "https://oapi.dingtalk.com/topapi/v2/user/list",
                              {"dept_id": d, "cursor": cursor, "size": 100,
                               "contain_access_limit": False, "order_field": "entry_asc"})
            res = r.get("result") or {}
            for u in res.get("list") or []:
                uid = str(u.get("userid") or "").strip()
                uname = str(u.get("name") or "").strip()
                if uid and uname:
                    records.append({
                        "name": uname,
                        "userid": uid,
                        "dept": dname,
                        "email": str(u.get("email") or "").strip().lower(),
                        "org_email": str(u.get("org_email") or "").strip().lower(),
                        "job_number": str(u.get("job_number") or "").strip().lower(),
                    })
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor") or 0
    return records


def _read_dt_dir_cache():
    try:
        with open(_DT_DIR_CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("records"), list) and data["records"]:
            return float(data.get("ts") or 0.0), data["records"]
    except (OSError, ValueError, TypeError):
        pass
    return 0.0, []


def _write_dt_dir_cache(records):
    tmp = f"{_DT_DIR_CACHE_PATH}.{os.getpid()}.tmp"
    payload = {"ts": time.time(), "records": records}
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, _DT_DIR_CACHE_PATH)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _dt_directory(force_refresh=False):
    """带跨进程文件锁的 10 分钟通讯录缓存：并发查多人时只打一次钉钉接口，避免 20 QPS 限流。"""
    now = time.time()
    ts, recs = _read_dt_dir_cache()
    if not force_refresh and recs and (now - ts) < _DT_DIR_CACHE_TTL_S:
        return recs, ts

    tok = _dt_token()
    if not tok:
        raise RuntimeError("没有钉钉应用凭证，查不了通讯录")

    lock_f = None
    locked = False
    try:
        lock_f = open(_DT_DIR_LOCK_PATH, "a+b")
        if os.name == "nt":
            import msvcrt
            if os.fstat(lock_f.fileno()).st_size == 0:
                lock_f.write(b"0")
                lock_f.flush()
            deadline = time.time() + 25.0
            while True:
                try:
                    lock_f.seek(0)
                    msvcrt.locking(lock_f.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.time() >= deadline:
                        break
                    time.sleep(0.15)
        # 拿锁后再检查一次：并发请求里的后续进程直接复用刚刷新的缓存
        ts2, recs2 = _read_dt_dir_cache()
        if recs2 and (time.time() - ts2) < (_DT_DIR_REFRESH_MIN_AGE_S if force_refresh else _DT_DIR_CACHE_TTL_S):
            return recs2, ts2
        fresh = _dt_directory_fetch(tok)
        if fresh:
            _write_dt_dir_cache(fresh)
        return fresh, time.time()
    finally:
        if lock_f is not None:
            if locked and os.name == "nt":
                try:
                    import msvcrt
                    lock_f.seek(0)
                    msvcrt.locking(lock_f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            try:
                lock_f.close()
            except OSError:
                pass


def _alias_userids_for_query(q_low):
    """通过 permissions.json + mailboxes.json 支持按邮箱前缀/完整邮箱反查钉钉 userId（如 yanghong -> 杨洪）。"""
    if not q_low:
        return set()
    q_local = q_low.split("@", 1)[0] if "@" in q_low else q_low
    mail_keys = {q_local}
    try:
        mb_path = os.path.join(_PILOT_ROOT, "mailboxes.json")
        with open(mb_path, encoding="utf-8-sig") as f:
            accts = (json.load(f) or {}).get("accounts") or {}
        for acct_key, info in accts.items():
            if not isinstance(info, dict):
                continue
            uname = str(info.get("username") or "").strip().lower()
            from_name = str(info.get("from_name") or "").strip().lower()
            if q_low in (acct_key.lower(), uname, from_name) or (uname and q_local == uname.split("@", 1)[0]):
                mail_keys.add(acct_key.lower())
    except (OSError, ValueError, TypeError):
        pass

    uids = set()
    try:
        perm_path = os.path.join(_PILOT_ROOT, "permissions.json")
        with open(perm_path, encoding="utf-8-sig") as f:
            idents = (json.load(f) or {}).get("identities") or {}
        for ident_key, info in idents.items():
            if not isinstance(info, dict):
                continue
            accts = info.get("accounts") or {}
            m_acct = str(accts.get("mail") or "").strip().lower()
            matched = (q_low == ident_key.lower()) or (m_acct and m_acct in mail_keys)
            if matched:
                for raw_id in info.get("ids") or []:
                    s = str(raw_id or "").strip()
                    if s.startswith("dws:"):
                        uids.add(s[4:])
    except (OSError, ValueError, TypeError):
        pass
    return uids


def _match_dt_records(records, query):
    q = (query or "").strip()
    if not q:
        return []
    q_low = q.lower()
    out, seen = [], set()

    def _add(rec):
        uid = rec["userid"]
        if uid not in seen:
            seen.add(uid)
            out.append((rec["name"], uid, rec["dept"]))

    # 1. 精确姓名匹配
    for rec in records:
        if rec["name"].lower() == q_low:
            _add(rec)
    if out:
        return out

    # 2. 钉钉邮箱 / 邮箱前缀 / userId / permissions+mailboxes 别名匹配（如 yanghong、niwat、chanyanit、Mark）
    q_local = q_low.split("@", 1)[0] if "@" in q_low else q_low
    alias_uids = _alias_userids_for_query(q_low)
    if q_low in ("mark", "mark ma", "马总"):
        alias_uids.add("021928301638672783")
    for rec in records:
        emails = [e for e in (rec.get("email"), rec.get("org_email")) if e]
        email_hit = any(q_low == e or q_local == e.split("@", 1)[0] for e in emails)
        uid_hit = rec["userid"].lower() == q_low
        if email_hit or uid_hit or rec["userid"] in alias_uids:
            _add(rec)
    if out:
        return out

    # 3. 英文/泰文姓名按词精确匹配（如 Niwat 命中 Niwat Patthamakom，Chanyanit 命中 Chanyanit Pleechaisakul）
    if len(q_low) >= 3:
        for rec in records:
            tokens = [t for t in re.split(r"[\s._-]+", rec["name"].lower()) if t]
            if q_low in tokens:
                _add(rec)
    return out


def dt_whois(name):
    """钉钉通讯录按姓名/邮箱前缀找人（应用身份，带防限流重试与跨进程缓存）：→ [(姓名, userId, 部门)]。"""
    name = (name or "").strip()
    if not name:
        return []
    records, ts = _dt_directory(force_refresh=False)
    hits = _match_dt_records(records, name)
    if not hits and (time.time() - ts) >= _DT_DIR_REFRESH_MIN_AGE_S:
        records, _ = _dt_directory(force_refresh=True)
        hits = _match_dt_records(records, name)
    return hits


# ----------------------------------------------------------------------------- grant (the only write path)
# erp.ps1 v5.2+ refuses to hand out the approver's session file by name unless the caller is
# trusted; this marker goes only on the erp.ps1 child process of grant() (erp.ps1 honours it for
# the grant verb only, and the guard denies bot shells setting it - hard_limits.deny_env)
PERM_FLOW_ENV = {"ERP_PERM_FLOW": "1"}


def _ps(script, *args, timeout=120, env=None):
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(BASE, script)] + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=BASE,
                           env=({**os.environ, **env} if env else None))
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, type(e).__name__
    return r.returncode, (r.stdout + r.stderr).decode("gbk", "replace")


def _session_file(db):
    return os.path.join(BASE, "sessions", f"erp-{APPROVER_BH}-{db}.json")


def _session_valid(db):
    try:
        with open(_session_file(db), encoding="utf-8-sig") as f:
            s = json.load(f)
        return s.get("db") == db and dt.datetime.now() < dt.datetime.fromisoformat(s["expires"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _host_is_approver():
    """本机 ERP 宿主身份（erp-identity.json）就是审批人本人。"""
    try:
        with open(os.path.join(BASE, "erp-identity.json"), encoding="utf-8-sig") as f:
            return (json.load(f).get("user") or "").strip() == APPROVER_BH
    except (OSError, ValueError, AttributeError):
        return False


def ensure_session(db):
    """审批人会话。erp.ps1 v5 起管理员会话只来自宿主自动登录（bridge login -Bh mll 会被拒）；
    宿主模式下 nuvo 库会被换成身份库，所以 nuvo 只能 -User 审批人 -FromStore 登录（要 ERP_UNPROTECT=1）。→ (ok, 说明)"""
    if _session_valid(db):
        return True, ""
    if not _host_is_approver():
        return False, f"本机 ERP 宿主身份不是{APPROVER_NAME}（{APPROVER_BH}），建不了审批人会话"
    args = ["login", "-Database", db, "-SessionFile", _session_file(db)]
    env = None
    if db == HOST_MODE_NO_DB:
        args = ["login", "-User", APPROVER_BH, "-FromStore"] + args[1:]
        env = {"ERP_UNPROTECT": "1"}
    rc, out = _ps("erp.ps1", *args, env=env)
    if _session_valid(db):
        return True, ""
    p = _session_file(db)
    if os.path.exists(p):
        os.remove(p)   # 登录没成却留下了文件（库对不上）就不留
    return False, "审批人会话建立失败：" + _tail(out)


def grant(target, cdbh, db, commit=True, note=""):
    """以审批人会话执行 erp.ps1 tx-plan (grant)：DRY-RUN 通过后再 -Commit。→ (ok, 说明)"""
    ok, why = ensure_session(db)
    if not ok:
        return False, why
    try:
        dry_plan = erp_sql.build_grant_plan(target, cdbh, note="")
        commit_plan = erp_sql.build_grant_plan(target, cdbh, note=note) if commit else None
    except ValueError as exc:
        return False, f"参数校验未通过：{exc}"
    env = dict(PERM_FLOW_ENV)
    if target == APPROVER_BH:
        # 审批人给自己开通：erp.ps1 默认拒绝动受保护操作员（mll）；只在 self_grant 这条已核身的通道的子进程里解除
        env["ERP_UNPROTECT"] = "1"
    with erp_sql.write_tx_plan_file(dry_plan) as dry_file:
        rc, out = _ps("erp.ps1", "tx-plan", "-PlanFile", str(dry_file), "-Database", db, "-SessionFile", _session_file(db), env=env)
        if "[dry-run]" not in out:
            return False, "erp.ps1 grant 未通过：" + _tail(out)
    if not commit or commit_plan is None:
        return True, "dry-run ok"
    with erp_sql.write_tx_plan_file(commit_plan) as commit_file:
        rc, out = _ps("erp.ps1", "tx-plan", "-PlanFile", str(commit_file), "-Database", db, "-SessionFile", _session_file(db), "-Commit", env=env)
        if "[committed]" not in out:
            return False, _tail(out)
    return True, ""


def _flush():
    """让常驻执行器丢掉权限缓存（下次查询重新读 xt_yhqx）。"""
    try:
        _pipe_call({"id": "flush", "flush": 1}, timeout=10)
    except Exception:  # noqa: BLE001 - 批处理兜底路径没有缓存
        pass


# ----------------------------------------------------------------------------- texts
def _menu_line(m):
    text = f"{m['name']}（{m['cdbh']}" + (f"，{m['path']}" if m.get("path") else "") + f"，{m['kind']}"
    if m["kind"] != "查询类":
        text += "；非查询功能，开通后在 ERP 客户端操作"
    return text + "）"


def _notice(rid, r, yhmc):
    lines = [f"**ERP 权限申请 {rid}**",
             f"申请人：{r['applicant']}（ERP 账号 {r['bh']}{('，' + yhmc) if yhmc else ''}）",
             "申请功能：" + "；".join(_menu_line(m) for m in r["menus"])]
    if r.get("reason"):
        lines.append("理由：" + r["reason"])
    lines.append(f"回复「同意 {rid}」开通；回复「拒绝 {rid} 原因」驳回。")
    return "\n".join(lines)


def _notify_tail(ok, detail, send, who="申请人"):
    if not send:
        return "（本次未发送通知）"
    return f"已通知{who}。" if ok else f"但通知{who}失败（{detail}）。"


def _result_text(rid, r, decision, note, grants):
    names = "、".join(m["name"] for m in r["menus"])
    if decision == "approved":
        where = "、".join(sorted({g["db"] for g in grants}))
        bots = [m for m in r["menus"] if m.get("keys")]
        lines = [f"你的 ERP 权限申请 {rid} 已通过：{names}（{where}）已开通。"]
        if bots:
            lines.append("现在可以直接让我查：" + "、".join(m["name"] for m in bots) + "。")
        if len(bots) < len(r["menus"]):
            lines.append("其余功能请在 ERP 客户端使用。")
    else:
        lines = [f"你的 ERP 权限申请 {rid} 未通过：{names}。" + (f"原因：{note}" if note else "")]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- actions
def _resolve_menus(terms):
    """菜单名/编码 → 菜单列表；系统管理类（0101xx）不经机器人开通。→ list 或 错误文本"""
    menus = []
    for t in terms:
        m, err = find_menu(t)
        if err:
            return err
        if m["admin"]:
            return (f"「{m['name']}」（{m['cdbh']}）属于系统管理（用户/权限/日志），不能通过机器人申请，"
                    f"请联系{APPROVER_NAME}在 ERP 里处理。")
        if m["cdbh"] not in [x["cdbh"] for x in menus]:
            menus.append(m)
    return menus


def _grant_all(target, menus, note_for, commit=True, rid=None):
    """对账号存在的每个库执行 erp.ps1 grant（DRY-RUN 通过才 -Commit）。→ (成功列表, 失败列表)"""
    grants, errors = [], []
    all_st = perm_status(target, [m["cdbh"] for m in menus])
    for db in DBS:
        st = all_st[db]
        if st.get("error"):
            for m in menus:
                errors.append({"db": db, "cdbh": m["cdbh"], "ok": False, "detail": f"查询账号/权限失败：{st['error']}"})
            continue
        if not st["acct"]:
            continue
        for m in menus:
            if m["cdbh"] in st["granted"]:
                grants.append({"db": db, "cdbh": m["cdbh"], "ok": True, "detail": "already"})
                continue
            ok, detail = grant(target, m["cdbh"], db, commit, note_for(m, db))
            if commit:
                _append({"event": "grant", "ts": _now(), "id": rid, "db": db, "cdbh": m["cdbh"], "ok": ok, "detail": detail})
            (grants if ok else errors).append({"db": db, "cdbh": m["cdbh"], "ok": ok, "detail": detail})
    _flush()
    return grants, errors


def _grant_summary(menus, grants, errors):
    done = "、".join(f"{m['name']}@{'/'.join(sorted({g['db'] for g in grants if g['cdbh'] == m['cdbh']}))}" for m in menus)
    # cdbh 写成「菜单 <编码>（<名称>）」：以前是 010716@newnuvo，被模型当成了「操作员@库」去查用户表
    names = {m["cdbh"]: m["name"] for m in menus}
    bad = "；".join(f"菜单 {e['cdbh']}（{names.get(e['cdbh'], '')}）在 {e['db']} 库：{e['detail']}" for e in errors)
    return done, bad


def self_grant(wecom_id, applicant, terms, reason="", commit=True):
    """审批人本人申请：没有别人能批，直接走审批通道（审批人会话 + erp.ps1 grant，ERP 侧 xt_rz 有审计）给自己开通；
    事件日志照记 applied/grant/approved，便于事后追溯。"""
    menus = _resolve_menus(terms)
    if isinstance(menus, str):
        return False, menus
    st = perm_status(APPROVER_BH, [m["cdbh"] for m in menus])
    if st["newnuvo"].get("error"):
        return False, f"查询 ERP 账号 {APPROVER_BH} 权限失败（newnuvo）：{st['newnuvo']['error']}"
    if not st["newnuvo"]["acct"]:
        return False, f"ERP 里没有操作员账号 {APPROVER_BH}（newnuvo）。"
    already = [m for m in menus if m["cdbh"] in st["newnuvo"]["granted"]]
    todo = [m for m in menus if m["cdbh"] not in st["newnuvo"]["granted"]]
    if already and not todo:
        return True, "这些功能你已经有了，不用开通：" + "、".join(f"{m['name']}（{m['cdbh']}）" for m in already)
    if already:
        return False, (f"{'、'.join(m['name'] for m in already)} 你已经有了；"
                       f"{'、'.join(m['name'] for m in todo)} 还没有，请只为还没有的功能提出开通。")
    rid = _new_id()
    who = (applicant or "").strip() or operator_name(APPROVER_BH) or APPROVER_NAME
    why = (reason or "").strip()
    if commit:
        _append({"event": "applied", "ts": _now(), "id": rid, "wecom_id": wecom_id, "bh": APPROVER_BH, "applicant": who,
                 "menus": [{k: m[k] for k in ("cdbh", "name", "kind", "keys")} for m in todo], "reason": why})
    grants, errors = _grant_all(
        APPROVER_BH, todo,
        lambda m, db: f"{APPROVER_NAME} 本人申请（自动开通）：{m['name']}（{m['cdbh']}）@{db}" + (f"；{why}" if why else ""),
        commit, rid)
    done, bad = _grant_summary(todo, grants, errors)
    if not commit:
        return bool(grants), f"（演练，未写 ERP）{rid} 预演通过：{done}。" + (f" 未成功：{bad}。" if errors else "")
    if not grants:
        return False, (f"{rid} 写入 ERP 失败：{bad}。这是审批通道（审批人会话 / erp.ps1）的问题；"
                       f"请把这段原话转告机器人维护人员。")
    _append({"event": "approved", "ts": _now(), "id": rid, "by": APPROVER_BH, "note": "本人申请，直接开通"})
    bots = [m for m in todo if m.get("keys")]
    text = f"{rid} 已开通（你本人就是审批人，直接生效）：{done}。" + (f" 未成功：{bad}。" if errors else "")
    if bots:
        text += "现在可以直接让我查：" + "、".join(m["name"] for m in bots) + "。"
    if len(bots) < len(todo):
        text += "其余功能请在 ERP 客户端使用。"
    return True, text


def apply(wecom_id, applicant, terms, reason="", send=True, dry_run=False):
    bh, why = bh_for_wecom(wecom_id)
    if why:
        return False, why
    if bh == APPROVER_BH:
        # 审批人本人要开通：没有第二个人能批，走同一条审批通道直接开通（事件日志照记）
        return self_grant(wecom_id, applicant, terms, reason, commit=not dry_run)
    menus = _resolve_menus(terms)
    if isinstance(menus, str):
        return False, menus
    st = perm_status(bh, [m["cdbh"] for m in menus])
    if st["newnuvo"].get("error"):
        return False, f"查询 ERP 账号 {bh} 权限失败（newnuvo）：{st['newnuvo']['error']}"
    if not st["newnuvo"]["acct"]:
        return False, f"ERP 里没有操作员账号 {bh}（newnuvo），请先让管理员在 ERP 里建好账号。"
    already = [m for m in menus if m["cdbh"] in st["newnuvo"]["granted"]]
    if len(already) == len(menus):
        return True, "这些功能你已经有了，不用申请：" + "、".join(f"{m['name']}（{m['cdbh']}）" for m in already)
    todo = [m for m in menus if m["cdbh"] not in st["newnuvo"]["granted"]]
    if already:
        return False, (f"{ '、'.join(m['name'] for m in already)} 你已经有了；"
                       f"{'、'.join(m['name'] for m in todo)} 还没有，请只为还没有的功能提交申请。")
    for r in _requests().values():
        if r["status"] == "open" and r["bh"] == bh and set(m["cdbh"] for m in todo) & set(m["cdbh"] for m in r["menus"]):
            return True, (f"已经有一条待审批的申请 {r['id']}（{'、'.join(m['name'] for m in r['menus'])}），"
                          f"{APPROVER_NAME}处理后你会收到通知。")
    rid = _new_id()
    who = (applicant or "").strip() or operator_name(bh) or bh
    _append({"event": "applied", "ts": _now(), "id": rid, "wecom_id": wecom_id, "bh": bh, "applicant": who,
             "menus": [{k: m[k] for k in ("cdbh", "name", "kind", "keys")} for m in todo],
             "reason": (reason or "").strip()})
    notice = _notice(rid, {"applicant": who, "bh": bh, "menus": todo, "reason": (reason or "").strip()}, operator_name(bh))
    if send:
        # 审批人的钉钉账号各建一条待办；待办 id 记进事件日志，审批后标记完成
        todos = {}
        for admin_id in _ADMIN.get("dingtalk_ids") or []:
            if admin_id == wecom_id:
                continue
            ok_todo, task_id = dingtalk_todo(admin_id, f"ERP 权限申请 {rid}：{who} 申请 {'、'.join(m['name'] for m in todo)}", notice)
            if ok_todo:
                todos[admin_id] = task_id
        if todos:
            _append({"event": "todo", "ts": _now(), "id": rid, "todos": todos})
    ok, detail = notify(NOTIFY_ORDER, notice, send)
    if not send:
        return True, f"已登记申请 {rid}（{'、'.join(m['name'] for m in todo)}）（本次未发送通知）。"
    if ok:
        return True, (f"已提交申请 {rid}（{'、'.join(m['name'] for m in todo)}），已通知{APPROVER_NAME}（钉钉私信 + 待办），"
                      f"他同意后你会收到通知。")
    return True, (f"已登记申请 {rid}，但通知{APPROVER_NAME}失败（{detail}），"
                  f"请让他直接对 ERP 助手说「同意 {rid}」。")


def _finish_todos(r):
    for admin_id, task_id in (r.get("todos") or {}).items():
        dingtalk_todo_done(admin_id, task_id)


def _is_admin(wecom_id, bh=None):
    """审批人 = 账号在配置 admin.dingtalk_ids / admin.wecom_ids 里，或该账号绑定的 ERP 账号 == admin.bh。"""
    if (wecom_id or "").strip() in NOTIFY_ORDER:
        return True
    return bool(bh) and bh == APPROVER_BH


def decide(wecom_id, rid, decision, note="", send=True, commit=True):
    bh, why = bh_for_wecom(wecom_id)
    if not _is_admin(wecom_id, None if why else bh):
        return False, f"只有{APPROVER_NAME}可以审批权限申请。"
    rid = (rid or "").strip().upper()
    r = _requests().get(rid)
    if not r:
        return False, f"没有申请号 {rid}。"
    if r["status"] == "expired":
        return False, f"{rid} 超过 {TTL.days} 天未审批已过期；需要的话请让申请人重新申请。"
    if r["status"] != "open":
        return False, f"{rid} 已处理（{'已开通' if r['status'] == 'approved' else '已拒绝'}）。"
    target = r["bh"]
    if decision == "reject":
        if not commit:
            return True, f"（演练）将拒绝 {rid}，不写记录、不发通知。"
        _append({"event": "rejected", "ts": _now(), "id": rid, "by": bh, "note": note})
        _finish_todos(r)
        ok, detail = notify([r["wecom_id"]], _result_text(rid, r, "rejected", note, []), send)
        return True, f"已拒绝 {rid}，" + _notify_tail(ok, detail, send)
    grants, errors = _grant_all(
        target, r["menus"],
        lambda m, db: f"{APPROVER_NAME} 同意 {rid}：{r['applicant']}（{target}）{m['name']}（{m['cdbh']}）@{db}"
                      + (f"；{note}" if note else ""),
        commit, rid)
    done, bad = _grant_summary(r["menus"], grants, errors)
    if not commit:
        text = f"（演练，未写 ERP）{rid} 预演通过：{done}。" + (f" 未成功：{bad}。" if errors else "")
        return bool(grants), text
    if not grants:
        return False, (f"{rid} 写入 ERP 失败：{bad}。这是审批通道（审批人会话 / erp.ps1）的问题，与申请人无关；"
                       f"申请仍是待审批状态，不要让申请人重新申请，请把这段原话转告机器人维护人员。")
    _append({"event": "approved", "ts": _now(), "id": rid, "by": bh, "note": note})
    _finish_todos(r)
    ok, detail = notify([r["wecom_id"]], _result_text(rid, r, "approved", note, grants), send)
    text = f"{rid} 已开通：{done}。" + (f"未成功：{bad}。" if errors else "")
    text += _notify_tail(ok, detail, send)
    return True, text


def listing(wecom_id):
    bh, why = bh_for_wecom(wecom_id)
    lines = []
    if bh:
        st = perm_status(bh, sorted({c for q in QUERIES for c in [q["cdbh"]] + q.get("cdbh_any", [])}))
        if st["newnuvo"].get("error"):
            return False, f"查询 ERP 账号 {bh} 权限失败（newnuvo）：{st['newnuvo']['error']}"
        have = [q for q in QUERIES if set([q["cdbh"]] + q.get("cdbh_any", [])) & set(st["newnuvo"]["granted"])]
        lack = [q for q in QUERIES if q not in have]
        lines.append(f"ERP 账号 {bh}（{operator_name(bh) or bh}）在 newnuvo 的机器人查询权限：")
        lines.append(f"已开通 {len(have)} 项：" + "、".join(f"{q['name']}({q['key']})" for q in have))
        lines.append(f"未开通 {len(lack)} 项（可申请）：" + "、".join(f"{q['name']} {q['cdbh']}({q['key']})" for q in lack))
        if _is_admin(wecom_id, bh):
            openr = [r for r in _requests().values() if r["status"] == "open"]
            lines.append(f"待审批 {len(openr)} 条：" + ("；".join(
                f"{r['id']} {r['applicant']} 申请 {'、'.join(m['name'] for m in r['menus'])}" for r in openr) or "无"))
    else:
        lines.append(f"（{why}）机器人可查的功能：" + "、".join(f"{q['name']} {q['cdbh']}({q['key']})" for q in QUERIES))
    lines.append("申请方式：对我说「申请 <功能名> 权限」（可给菜单名或编码，ERP 里其它功能也可以申请，开通后在 ERP 客户端使用）；"
                 f"审批人是{APPROVER_NAME}，通过后立即生效并有通知；系统管理类（0101xx）不能经机器人开通。")
    return True, "\n".join(lines)


# ----------------------------------------------------------------------------- cli
def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="perm_flow.py", description="ERP 权限申请/审批")
    sub = ap.add_subparsers(dest="action", required=True)
    a = sub.add_parser("apply", help="提交权限申请")
    a.add_argument("--wecom-id", required=True)
    a.add_argument("--applicant", default="", help="申请人显示名")
    a.add_argument("--menu", action="append", required=True, help="菜单名或 6 位菜单编码，可重复")
    a.add_argument("--reason", default="")
    d = sub.add_parser("decide", help="审批")
    d.add_argument("--wecom-id", required=True)
    d.add_argument("--id", required=True, help="申请号 QX-YYYYMMDD-NN")
    d.add_argument("--decision", choices=["approve", "reject"], required=True)
    d.add_argument("--note", default="")
    l = sub.add_parser("list", help="功能清单与当前权限")
    l.add_argument("--wecom-id", default="")
    b = sub.add_parser("bind", help="绑定聊天账号 ↔ ERP 操作员（仅管理员）")
    b.add_argument("--wecom-id", required=True, help="操作者（管理员）的账号 id")
    b.add_argument("--target", required=True, help="要绑定的钉钉 userId（或企微 userid）")
    b.add_argument("--bh", required=True, help="ERP 操作员编号")
    b.add_argument("--note", default="")
    b.add_argument("--force", action="store_true", help="已绑定到别的操作员时改绑")
    u = sub.add_parser("unbind", help="解除绑定（仅管理员）")
    u.add_argument("--wecom-id", required=True)
    u.add_argument("--target", required=True)
    w = sub.add_parser("whois", help="钉钉通讯录按姓名找 userId")
    w.add_argument("--wecom-id", default="")
    w.add_argument("--name", required=True, help="姓名（精确匹配）")
    for p in (a, d, l, b, u, w):
        p.add_argument("--no-send", action="store_true", help="自测：不真正发通知")
        p.add_argument("--dry-run", action="store_true", help="自测：审批只演练不写 ERP")
    o = ap.parse_args(argv)
    try:
        if o.action != "list" and (why := _caller_error(o.wecom_id)):
            ok, text = False, why
        elif o.action == "apply":
            ok, text = apply(o.wecom_id, o.applicant, o.menu, o.reason, send=not o.no_send, dry_run=o.dry_run)
        elif o.action == "decide":
            ok, text = decide(o.wecom_id, o.id, o.decision, o.note, send=not o.no_send, commit=not o.dry_run)
        elif o.action == "bind":
            ok, text = bind(o.wecom_id, o.target, o.bh, o.note, o.force)
        elif o.action == "unbind":
            ok, text = unbind(o.wecom_id, o.target)
        elif o.action == "whois":
            hits = dt_whois(o.name)
            lines = []
            for n, i, d in hits:
                bound, _, bwhy = bh_map_for_wecom(i)
                state = (f"已绑定 ERP 操作员 {bound}（{operator_name(bound) or bound}）" if bound
                         else "ERP 绑定待审批" if (bwhy and "待管理员审批" in bwhy)
                         else "未绑定 ERP")
                lines.append(f"- {n}  userId={i}  部门：{d}  {state}")
            ok, text = (True, f"通讯录里找到 {len(hits)} 个「{o.name}」：\n" + "\n".join(lines)) if hits \
                else (False, f"钉钉通讯录里没有找到「{o.name}」（支持姓名或邮箱前缀精确匹配）。")
        else:
            ok, text = listing(o.wecom_id)
    except Exception as e:  # noqa: BLE001 - 把异常变成模型可读的中文
        ok, text = False, f"权限流程出错：{type(e).__name__}: {str(e)[:200]}"
    print(text)
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
