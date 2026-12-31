#!/usr/bin/env python3
"""云汉芯城（ICKey）开放平台只读查询：型号查价 / SKU 查价 / BOM 配单询价 / 订单查询。

企微机器人的 ickey_query 工具调用本脚本（--wecom-id 由工具从会话上下文注入，是否开通在这里查白名单），
也可在服务器上手工执行（--operator <姓名>）。只用标准库（导出 Excel 需要 openpyxl）。
凭证只从环境变量读：ICKEY_APPID / ICKEY_APPKEY / ICKEY_BASE；模型和对话都碰不到。

用法：
  ickey_query.py list
  ickey_query.py search  --kw BAV99 [--qty 100] [--maf DIODES] [--exact] [--supplier 云汉优选]
  ickey_query.py sku     --sku 100070144951825 [--sku …]
  ickey_query.py quote   --bom "1N4148W|VISHAY|100" --bom "BAV99||10" [--instead] [--replace-maf] [--hk]
  ickey_query.py orders  [--since 2026-11-01] [--until 2026-11-27] [--page 1] [--page-size 10]
  ickey_query.py order   --order SC190505307980
  通用（写在子命令之后）：--wecom-id <企微 userid>（机器人调用时必带）或 --operator <姓名>（服务器手工执行）；--export 文件名.xlsx

环境变量：
  ICKEY_APPID / ICKEY_APPKEY   开放平台凭证（必填）
  ICKEY_BASE                   接口域名（必填；沙箱 http://sandbox-api.ickey.cn）
  ICKEY_WECOM_MAP              白名单文件（默认 <脚本目录>/../ickey-wecom-map.json）
  ICKEY_EXPORT_DIR             导出根目录（默认 <脚本目录>/../exports）
  ICKEY_LOG_DIR                审计日志目录（默认 <脚本目录>/../_logs）
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MAP_FILE = os.environ.get("ICKEY_WECOM_MAP") or os.path.join(ROOT, "ickey-wecom-map.json")
EXPORT_DIR = os.environ.get("ICKEY_EXPORT_DIR") or os.path.join(ROOT, "exports")
LOG_DIR = os.environ.get("ICKEY_LOG_DIR") or os.path.join(ROOT, "_logs")

HTTP_TIMEOUT = 30
MAX_BOM_ROWS = 300      # offer 接口单次上限
POLL_EVERY = 3          # 文档建议每隔 3 秒轮询一次
POLL_MAX_ROUNDS = 15    # 45 秒封顶
POLL_IDLE_ROUNDS = 5    # 连续 5 轮没有新结果就停（文档：轮询 5 次没有新结果视为失败）
MARKET_SUPPLIERS = ("国内现货", "海外现货")   # 市场货源，不是原厂授权渠道


class Deny(Exception):
    """没开通：正文是给对方看的中文原话。"""


class Usage(Exception):
    """参数不对或环境没配好。"""


class ApiError(Exception):
    """云汉芯城接口报错或连不上。"""


# ---------- 身份 ----------

def _admin_contact() -> str:
    return os.environ.get("NUVO_ADMIN_CONTACT", "").strip() or "系统管理员"


def load_map():
    try:
        with open(MAP_FILE, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        raise Deny(f"云汉芯城查询还没有配置好（白名单文件缺失），请联系{_admin_contact()}。") from exc


def _session_ctx_dict():
    raw = ""
    f = os.environ.get("DWS_TASK_CONTEXT_FILE")
    if f and os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            raw = fh.read()
    raw = raw or os.environ.get("DWS_TASK_CONTEXT") or ""
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def session_contact():
    """机器人会话注入的联系人 id（DWS_TASK_CONTEXT_FILE / DWS_TASK_CONTEXT 里的 contact_id）；管理员终端手工运行为 None。"""
    return str(_session_ctx_dict().get("contact_id") or "").strip() or None


def _normalize_channel(raw: str) -> str:
    ch = (raw or "").strip().lower()
    if ch == "dingtalk":
        return "dws"
    return ch


def _lookup_map_entry(by_id: dict, raw_id: str, session_channel: str = ""):
    """对齐 ickey_adapter._lookup_map_entry 的前缀兼容与跨渠道防串号规则。"""
    uid = (raw_id or "").strip()
    if not uid or not isinstance(by_id, dict):
        return None, ""
    channel = _normalize_channel(session_channel)
    bare_uid = uid
    if ":" in uid:
        prefix, rest = uid.split(":", 1)
        pref_low = _normalize_channel(prefix)
        if pref_low in ("dws", "wecom"):
            channel = pref_low
            bare_uid = rest.strip()
    if channel in ("dws", "wecom"):
        prefixed_key = f"{channel}:{bare_uid}"
        if prefixed_key in by_id:
            return by_id[prefixed_key], channel
        bare_ok = (not bare_uid.startswith("wob_")) if channel == "dws" else bare_uid.startswith("wob_")
        if bare_ok:
            return by_id.get(bare_uid), channel
        return None, channel
    return by_id.get(uid), channel


def resolve_identity(a):
    """谁在查：会话内（session_contact() 非空）强制锁死为 contact，禁止用 --wecom-id/--operator 冒充他人；
    会话缺失时默认 fail-closed 拒绝裸 --operator 跳过白名单，除非显式设置 ICKEY_ALLOW_CLI_OPERATOR=1。"""
    if a.wecom_id and a.operator:
        raise Usage("--wecom-id 和 --operator 只能给一个。")
    contact = session_contact()
    if contact:
        if a.wecom_id and a.wecom_id.strip() != contact:
            raise Deny("拒绝：会话内不能用 --wecom-id 覆盖为其他人的身份，只能使用当前会话本人。")
        if a.operator:
            ent = load_map().get("by_wecom_id", {}).get(contact) or {}
            if ent and not ent.get("disabled") and a.operator.strip() == str(ent.get("name") or "").strip():
                return dict(via="wecom", wecom=contact, name=ent.get("name") or contact)
            raise Deny("拒绝：会话内不能用 --operator 指定别人查询，只能用你本人登记的身份。")
        target_id = contact
    elif a.wecom_id:
        target_id = a.wecom_id.strip()
    elif a.operator:
        if os.environ.get("ICKEY_ALLOW_CLI_OPERATOR", "").strip() != "1":
            raise Deny("拒绝：缺少会话上下文时禁止使用 --operator 跳过白名单（受控本地执行请显式设置 ICKEY_ALLOW_CLI_OPERATOR=1）。")
        op_name = a.operator.strip()
        if not op_name:
            raise Usage("--operator 不能为空。")
        return dict(via="cli", wecom="", name=op_name)
    else:
        raise Usage("需要 --wecom-id 或 --operator 指明是谁在查。")

    session_ch = _normalize_channel(str(_session_ctx_dict().get("channel") or "")) if contact else ""
    ent, resolved_ch = _lookup_map_entry(load_map().get("by_wecom_id", {}), target_id, session_ch)
    if not ent:
        if resolved_ch == "dws":
            raise Deny(
                '你还没有开通云汉芯城查询。可在私聊中调用 access_self_grant(kind="ickey", target="ickey") '
                "自助即时开通（群聊请转私聊办理）；若无法自助开通，请通过钉钉自助申请流程或由IT管理员在后台核查。"
            )
        raise Deny(
            f"你还没有开通云汉芯城查询。请通过权限申请流程开通，或由{_admin_contact()}在后台核查。"
        )
    if ent.get("disabled"):
        raise Deny(f"你的云汉芯城查询已经停用，有事请联系{_admin_contact()}。")
    return dict(via="wecom", wecom=target_id, name=ent.get("name") or target_id)


# ---------- HTTP ----------

def http(method, url, params, as_json=False):
    headers = {"User-Agent": "dws-ickey-query/1.0"}
    if as_json:
        body = json.dumps(params, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif method == "GET":
        body = None
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
    else:
        body = urllib.parse.urlencode(params, doseq=True).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    status = "?"
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            status = r.status
            raw = r.read()
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read()                      # 业务错误也可能以 4xx/5xx 返回，正文照读
    except (urllib.error.URLError, OSError) as e:
        raise ApiError("连不上云汉芯城接口（{}），请稍后再试。".format(getattr(e, "reason", e))) from e
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as e:
        raise ApiError(f"云汉芯城接口返回了无法解析的内容（HTTP {status}），请稍后再试。") from e


def sign(ts, appid, appkey):
    raw = f"_t={ts}&appid={appid}|{appkey}"
    return hashlib.md5(raw.encode("utf-8"), usedforsecurity=False).hexdigest()


def brief(data):
    if isinstance(data, dict):
        return " / ".join(str(data.get(k) or "") for k in ("message", "errorCode")).strip(" /")
    return str(data)[:200]


class Client:
    def __init__(self):
        self.base = os.environ.get("ICKEY_BASE", "").rstrip("/")
        appid = os.environ.get("ICKEY_APPID", "")
        appkey = os.environ.get("ICKEY_APPKEY", "")
        if not (self.base and appid and appkey):
            raise Usage(f"云汉芯城接口还没有配置好（缺少接口域名或 APP ID/KEY），请联系{_admin_contact()}。")
        ts = str(int(time.time()))
        data = http("POST", self.base + "/v2/new-token/create",
                    {"_t": ts, "appid": appid, "sign": sign(ts, appid, appkey)}, as_json=True)
        token = (data.get("result") or {}).get("token") if isinstance(data, dict) else None
        if not token:
            raise ApiError(f"云汉芯城接口没有给出令牌：{brief(data)}")
        self.token = token

    def call(self, method, path, params):
        p = dict(params)
        p["token"] = self.token
        p["_t"] = str(int(time.time()))
        data = http(method, self.base + path, p)
        if not isinstance(data, dict) or not data.get("success"):
            msg = str(data.get("message") or "") if isinstance(data, dict) else ""
            code = str(data.get("errorCode") or "") if isinstance(data, dict) else ""
            if code == "203001107" or "没有此接口权限" in msg:
                raise ApiError(f"这个云汉芯城接口还没有开通，请联系{_admin_contact()}补申请。")
            raise ApiError("云汉芯城接口报错：{}{}".format(msg or "没有说明", f"（错误码 {code}）" if code else ""))
        return data.get("result")


# ---------- 格式 ----------

def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def price(v):
    f = _num(v)
    if f is None:
        return "" if v in (None, "") else str(v)
    return (f"{f:.6f}").rstrip("0").rstrip(".")


def ladder(nums, prices):
    if not nums or not prices:
        return ""
    return " / ".join(f"{n}+:{price(p)}" for n, p in zip(nums, prices, strict=False))


def to_md(cols, rows):
    def cell(v):
        return ("" if v is None else str(v)).replace("|", "\\|").replace("\n", " ")

    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(cell(v) for v in r) + " |" for r in rows]
    return "\n".join(out)


def _sanitize_export_folder(who):
    raw = str(who or "").strip()
    if raw in (".", ".."):
        raise Usage("非法的导出目录名（禁止 . 或 ..）。")
    if not raw:
        return "anon"
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", raw).strip("._")
    if not cleaned or cleaned in (".", ".."):
        raise Usage("非法的导出目录名（禁止 . 或 ..）。")
    return cleaned


def _validate_export_target(path):
    raw = str(path or "").strip()
    if not raw or "\x00" in raw:
        raise Usage("导出路径不能为空或包含非法字符。")
    if ".." in re.split(r"[\\/]+", raw):
        raise Usage("导出路径禁止包含 '..'。")
    target = Path(raw).resolve()
    export_root = Path(EXPORT_DIR).resolve()
    if not target.parent.is_relative_to(export_root) or not target.is_relative_to(export_root):
        raise Usage("导出路径越界：必须位于导出根目录内。")
    if target.suffix.lower() != ".xlsx":
        raise Usage("导出后缀仅允许 .xlsx（拒绝 .csv/.json 等非 xlsx 后缀写出二进制工作簿）。")
    return target


def export_path(out, who):
    raw_out = str(out or "").strip()
    if not raw_out or "\x00" in raw_out:
        raise Usage("导出文件名不能为空。")
    base = os.path.basename(raw_out)
    if not base or base in (".", ".."):
        raise Usage("非法的导出文件名。")
    stem, ext = os.path.splitext(base)
    if not stem or stem in (".", ".."):
        raise Usage("非法的导出文件名。")
    if not ext:
        base += ".xlsx"
    elif ext.lower() != ".xlsx":
        raise Usage("导出后缀仅允许 .xlsx（拒绝 .csv/.json 等非 xlsx 后缀）。")
    folder_name = _sanitize_export_folder(who)
    export_root = Path(EXPORT_DIR).resolve()
    folder = (export_root / folder_name).resolve()
    if not folder.is_relative_to(export_root) or folder == export_root:
        raise Usage("导出目录越界：必须位于导出根目录子目录内。")
    return str(_validate_export_target(str(folder / base)))


def write_export(path, title, cols, rows, notes, extra=None):
    target = _validate_export_target(path)
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise Usage("导出 Excel 需要的库没装（openpyxl）。") from exc
    os.makedirs(target.parent, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=12)
    for c, name in enumerate(cols, 1):
        cell = ws.cell(row=3, column=c, value=name)
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
        cell.alignment = Alignment(horizontal="center")
    for r, row in enumerate(rows, 4):
        for c, v in enumerate(row, 1):
            f = _num(v) if isinstance(v, (int, float)) else None
            ws.cell(row=r, column=c, value=f if f is not None else ("" if v is None else str(v)))
    for c, name in enumerate(cols, 1):
        width = max([len(str(name))] + [len(str(r[c - 1])) for r in rows if len(r) >= c] or [8])
        ws.column_dimensions[get_column_letter(c)].width = min(12 + width * 1.2, 60)
    if notes:
        ws.cell(row=len(rows) + 5, column=1, value=notes).alignment = Alignment(wrap_text=True, vertical="top")
    if extra:
        ws2 = wb.create_sheet("原始字段")
        for c, name in enumerate(extra[0], 1):
            ws2.cell(row=1, column=c, value=name).font = Font(bold=True)
        for r, row in enumerate(extra[1], 2):
            for c, v in enumerate(row, 1):
                ws2.cell(row=r, column=c, value=v)
    wb.save(str(target))


def _log(rec):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "query-log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------- 查询 ----------

SEARCH_COLS = ["型号", "厂牌", "供应商", "库存", "起订量", "单价(¥)", "阶梯价", "货期(内地)", "封装", "分类", "SKU"]
SKU_COLS = SEARCH_COLS


def cmd_search(c, a):
    params = {"keyword": a.kw, "pro_num": a.qty, "is_exact_match": 1 if a.exact else 0}
    if a.maf:
        params["pro_maf"] = a.maf
    if a.supplier:
        params["display_supplier_ids"] = a.supplier
    items = c.call("POST", "/search-v1/products/get-single-goods-new", params) or []
    rows, raw = [], []
    for it in items:
        rows.append([it.get("pro_name"), it.get("pro_maf"), it.get("supplier"), it.get("stock"), it.get("moq"),
                     price(it.get("unit_price")), ladder(it.get("nums"), it.get("rmb")), it.get("lead_time_cn"),
                     it.get("package") or it.get("footprint"), it.get("cate_name"), str(it.get("sku") or "")])
        raw.append([it.get("pro_name"), it.get("pro_maf"), it.get("supplier"), it.get("sku"), it.get("stock"), it.get("moq"),
                    it.get("spq"), it.get("unit_price"), ladder(it.get("nums"), it.get("rmb")), it.get("lead_time_cn"),
                    it.get("lead_time_hk"), it.get("pro_desc"), it.get("package"), it.get("footprint"), it.get("cate_name"),
                    it.get("is_cwh"), it.get("is_yx"), it.get("detail_url")])
    head = f"云汉芯城查「{a.kw}」：{len(rows)} 条（按需求 {a.qty} 个）"
    note = "单价是人民币、未税、不含运费；阶梯价是按数量档位（1+ / 3000+ …）；货期指内地交货。"
    links = [(f"详情页：{r[0]} {r[10]} {u}") for r, u in zip(rows, [x.get("detail_url") for x in items], strict=False) if u]
    return SEARCH_COLS, rows, head, note, ("\n".join(links) if links else ""), \
        (["型号", "厂牌", "供应商", "SKU", "库存", "起订量", "spq", "单价", "阶梯价", "货期(内地)", "货期(香港)", "描述",
          "包装", "封装", "分类", "云汉在库", "云汉优选", "详情页"], raw)


def cmd_sku(c, a):
    skus = [s.strip() for s in a.sku if s.strip()]
    if not skus:
        raise Usage("sku 查询至少给一个 SKU。")
    params = {f"sku[{i}]": s for i, s in enumerate(skus)}
    res = c.call("POST", "/search-v1/products/sku-info", params)
    items = list(res.values()) if isinstance(res, dict) else (res or [])
    rows, raw = [], []
    for it in items:
        rmb = it.get("rmb") or []
        unit = it.get("unit_price") if it.get("unit_price") not in (None, "") else (rmb[0] if rmb else None)
        rows.append([it.get("pro_name"), it.get("pro_maf"), it.get("supplier") or "见详情页", it.get("stock"), it.get("moq"),
                     price(unit), ladder(it.get("nums"), it.get("rmb")), it.get("lead_time_cn"),
                     it.get("package") or "", it.get("category_name"), str(it.get("sku") or "")])
        raw.append([it.get("sku"), it.get("pro_name"), it.get("pro_maf"), it.get("supplier"), it.get("stock"), it.get("moq"),
                    it.get("spq"), unit, ladder(it.get("nums"), it.get("rmb")), it.get("lead_time_cn"),
                    it.get("lead_time_hk"), it.get("pro_desc"), it.get("category_name"), it.get("detail_url")])
    head = f"云汉芯城 SKU 查价：{len(skus)} 个，查到 {len(rows)} 个"
    note = "单价是人民币、未税、不含运费。" + ("没查到的：{}".format("、".join(s for s in skus if s not in {str(r[0]) for r in raw})) if len(rows) < len(skus) else "")
    links = [f"详情页：{r[0]} {r[10]} {u}" for r, u in zip(rows, [x.get("detail_url") for x in items], strict=False) if u]
    return SKU_COLS, rows, head, note, ("\n".join(links) if links else ""), \
        (["SKU", "型号", "厂牌", "供应商", "库存", "起订量", "spq", "单价", "阶梯价", "货期(内地)", "货期(香港)", "描述", "分类", "详情页"], raw)


def parse_bom_line(line):
    """一行 BOM：`型号|厂牌|数量`；也容忍 `型号 厂牌 数量`（空格/Tab/逗号分隔，最后一段是数量）。"""
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    if "|" in s:
        parts = [p.strip() for p in s.split("|")]
        kw = parts[0]
        maf = parts[1] if len(parts) >= 2 else ""
        qty_s = parts[2] if len(parts) >= 3 else "1"
    else:
        parts = [p for p in re.split(r"[\s\t,，;；]+", s) if p]
        if not parts:
            return None
        kw = parts[0]
        if len(parts) >= 2 and _num(parts[-1]) is not None:
            qty_s, maf = parts[-1], " ".join(parts[1:-1])
        else:
            qty_s, maf = "1", " ".join(parts[1:])
    if not kw:
        return None
    try:
        qty = int(float(qty_s))
    except (TypeError, ValueError):
        qty = 1
        maf = (maf + " " + qty_s).strip()
    return [kw, maf, qty]


def cmd_quote(c, a):
    rows_in = []
    for line in a.bom or []:
        r = parse_bom_line(line)
        if r:
            rows_in.append(r)
    if a.bom_json:
        try:
            for r in json.loads(a.bom_json):
                rows_in.append(parse_bom_line("|".join(str(x) for x in r)))
        except (TypeError, ValueError) as exc:
            raise Usage("--bom-json 不是合法的二维数组。") from exc
    rows_in = [r for r in rows_in if r]
    if not rows_in:
        raise Usage("BOM 配单至少要一行，每行：型号|厂牌|数量。")
    if len(rows_in) > MAX_BOM_ROWS:
        raise Usage(f"一次最多 {MAX_BOM_ROWS} 行，请分批。")

    params = {"looking_instead": 1 if a.instead else 0, "replace_maf": 1 if a.replace_maf else 0,
              "trading_location": "香港" if a.hk else "内地"}
    if a.supplier:
        params["supplier"] = a.supplier
    for i, (kw, maf, qty) in enumerate(rows_in):
        params[f"items[{i}][keyword]"] = kw
        params[f"items[{i}][pro_num]"] = str(qty)
        if maf:
            params[f"items[{i}][pro_maf]"] = maf
    submitted = c.call("POST", "/search-v1/products/offer", params) or []
    if not submitted:
        raise ApiError("云汉芯城没有接受这份 BOM，请稍后再试。")
    codes = [r.get("row_code") for r in submitted if r.get("row_code")]

    results, pending, idle = {}, list(codes), 0
    for _ in range(POLL_MAX_ROUNDS):
        if not pending:
            break
        time.sleep(POLL_EVERY)
        before = len(results)
        for i in range(0, len(pending), 3):
            q = {f"row_code[{j}]": rc for j, rc in enumerate(pending[i:i + 3])}
            for item in c.call("GET", "/search-v1/products/polling-offer", q) or []:
                if item.get("done"):
                    results[item.get("row_code")] = item
        pending = [rc for rc in pending if rc not in results]
        idle = idle + 1 if len(results) == before else 0
        if idle >= POLL_IDLE_ROUNDS:
            break

    cols = ["#", "需求型号", "厂牌", "需求数量", "匹配型号", "品牌", "供应商", "报价数量", "单价", "小计", "货期", "备注"]
    rows, raw, total, with_stock, currencies = [], [], 0.0, 0, set()
    for i, r in enumerate(submitted):
        code = r.get("row_code")
        kw, maf, qty = r.get("original_keyword") or rows_in[i][0], r.get("original_pro_maf") or "", r.get("original_pro_num") or rows_in[i][2]
        it = results.get(code)
        data = (it or {}).get("data") or []
        if not it:
            rows.append([i + 1, kw, maf, qty, "", "", "", "", "", "", "", "还没出结果，请稍后重查这一行"])
            continue
        if not data:
            why = str(it.get("message") or "").strip() or "没有找到货源"
            rows.append([i + 1, kw, maf, qty, "", "", "", "", "", "", "", why])
            continue
        if not isinstance(data, dict):
            why = str(it.get("message") or "").strip() or "接口返回的报价数据格式异常"
            rows.append([i + 1, kw, maf, qty, "", "", "", "", "", "", "", why])
            continue
        with_stock += 1
        notes = []
        if str(data.get("risk_msg") or "").strip():
            notes.append(str(data["risk_msg"]))
        if _num(data.get("pro_num")) != _num(qty):
            notes.append("按起订量取整")
        if (data.get("supplier") or "") in MARKET_SUPPLIERS:
            notes.append("市场货源，非原厂授权渠道")
        cur = str(data.get("currency") or "人民币")
        currencies.add(cur)
        unit, sub = _num(data.get("unit_price")), _num(data.get("subtotal"))
        total += sub or 0
        rows.append([i + 1, kw, maf, qty, data.get("pro_sno"), data.get("pro_maf"), data.get("supplier"), data.get("pro_num"),
                     price(unit), (f"{sub:.2f}") if sub is not None else "", data.get("leadtime"), "；".join(notes)])
        raw.append([i + 1, kw, maf, qty, data.get("sku"), data.get("pro_sno"), data.get("pro_maf"), data.get("supplier"),
                    data.get("moq"), data.get("mpq"), data.get("spq"), data.get("pro_num"), data.get("unit_price"),
                    data.get("subtotal"), data.get("leadtime"), cur, data.get("risk_msg"), data.get("is_cwh"), data.get("is_yx"),
                    data.get("cate_name"), data.get("package"), data.get("pro_desc"), data.get("detail_url")])
    if any(c != "人民币" for c in currencies):
        cols = [("{}({})".format(x, "/".join(sorted(currencies))) if x in ("单价", "小计") else x) for x in cols]
    head = f"BOM 配单询价（云汉芯城）：{len(rows)} 行，{with_stock} 行有货，小计合计 ¥{total:.2f}"
    note = ("报价数量按云汉的起订量取整（需求数量低于起订量时按起订量报），小计 = 报价数量 × 单价；单价未税、不含运费；"
            "「市场货源」是国内/海外现货商，不是原厂授权渠道；备注里带风险提示的是替代料（型号或厂牌与需求不一致）。")
    return cols, rows, head, note, "", \
        (["#", "需求型号", "厂牌", "需求数量", "SKU", "匹配型号", "品牌", "供应商", "起订量", "mpq", "spq", "报价数量", "单价",
          "小计", "货期", "币种", "风险提示", "云汉在库", "云汉优选", "分类", "包装", "描述", "详情页"], raw)


def cmd_orders(c, a):
    today = date.today()
    since = a.since or today.replace(day=1).isoformat()
    until = a.until or today.isoformat()
    params = {"start_time": since, "end_time": until, "page": a.page or 1, "page_size": min(a.page_size or 10, 20)}
    res = c.call("GET", "/api-v1/order/get-list", params)
    lst = res.get("list") if isinstance(res, dict) else res
    lst = lst or []
    cols = ["订单号", "状态", "收货人", "金额", "下单时间"]
    rows = [[o.get("order_code"), o.get("order_status_msg"), o.get("consignee"), o.get("total_amount"), o.get("order_time")] for o in lst]
    total = res.get("totalCount") if isinstance(res, dict) else len(rows)
    head = f"云汉芯城订单（{since} 至 {until}）：共 {total} 条，本页第 {params['page']} 页 {len(rows)} 条"
    return cols, rows, head, "", "", (cols, rows)


def cmd_order(c, a):
    res = c.call("GET", "/api-v1/order/get-details", {"order_code": a.order}) or {}
    cols = ["SKU", "型号", "厂牌", "数量", "单价", "小计", "状态", "货期"]
    rows = [[g.get("sku"), g.get("pro_sno"), g.get("pro_maf"), g.get("pro_num"), g.get("unit_price"), g.get("subtotal"),
             g.get("pro_sno_status_msg"), g.get("lead_time")] for g in res.get("goodsList") or []]
    head = "云汉芯城订单 {}：{}，金额 {}，{}，{}".format(a.order, res.get("orderStatusDesc") or "状态未知", res.get("total_amount") or "",
                                             res.get("paytimeTypeDesc") or "", res.get("invoiceStatusDesc") or "")
    return cols, rows, head, "", "", (cols, rows)


LIST_TEXT = """云汉芯城查询（ickey_query）可查项：
- search：按型号关键字查货。参数 kw 型号、qty 需求数量（默认 1，只返回库存和起订量都够买的货）、maf 厂牌、exact 型号精确匹配、supplier 供应商类型。
- sku：按云汉 SKU（13 位数字）查价，可多个。
- quote：BOM 配单询价。参数 bom 每行 型号|厂牌|数量（最多 300 行）；instead 接受替代料；replace_maf 接受替代厂牌；hk 香港交货；supplier 供应商类型。1 分钟 1 次，几十秒出结果。
- orders：本公司的云汉订单列表（since/until 跨度不超过 3 个月，page/page_size 每页最多 20 条）。
- order：订单明细，参数 order 订单号。
通用：export 导出 Excel 文件名。权限按发起人是否在开通名单里校验。"""


def summarize(a):
    d = {k: v for k, v in vars(a).items() if k not in ("wecom_id", "operator", "cmd", "bom", "bom_json")}
    if a.cmd == "quote":
        rows = [r for r in (parse_bom_line(x) for x in (a.bom or [])) if r]
        d["bom_rows"] = len(rows)
        d["bom_head"] = ["|".join(str(x) for x in r) for r in rows[:50]]
    return d


HANDLERS = {"search": cmd_search, "sku": cmd_sku, "quote": cmd_quote, "orders": cmd_orders, "order": cmd_order}


def parse_args(argv):
    p = argparse.ArgumentParser(prog="ickey_query.py", description="云汉芯城只读查询")
    # 公共参数挂在子命令上，必须写在子命令之后（argparse 子解析器会用自己的默认值覆盖主解析器先解析到的值）
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--wecom-id", help="企微 userid（机器人调用时由工具注入，按白名单校验）")
    common.add_argument("--operator", help="服务器手工执行时的操作人姓名")
    common.add_argument("--export", help="导出文件名（.xlsx）")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="列出可查项", parents=[common])
    s = sub.add_parser("search", help="按型号查货", parents=[common])
    s.add_argument("--kw", required=True, help="型号关键字")
    s.add_argument("--qty", type=int, default=1, help="需求数量")
    s.add_argument("--maf", help="厂牌（完全一致）")
    s.add_argument("--exact", action="store_true", help="型号精确匹配")
    s.add_argument("--supplier", help="供应商类型，如 云汉优选 / 国内现货")
    s = sub.add_parser("sku", help="按 SKU 查价", parents=[common])
    s.add_argument("--sku", action="append", help="云汉 SKU，可重复")
    s = sub.add_parser("quote", help="BOM 配单询价", parents=[common])
    s.add_argument("--bom", action="append", help="一行 BOM：型号|厂牌|数量，可重复")
    s.add_argument("--bom-json", help="BOM 二维数组 JSON：[[型号,厂牌,数量],…]")
    s.add_argument("--instead", action="store_true", help="接受替代料")
    s.add_argument("--replace-maf", action="store_true", help="接受替代厂牌")
    s.add_argument("--hk", action="store_true", help="香港交货")
    s.add_argument("--supplier", help="供应商类型，逗号分隔的编号")
    s = sub.add_parser("orders", help="订单列表", parents=[common])
    s.add_argument("--since", help="起始日期 YYYY-MM-DD（默认本月 1 日）")
    s.add_argument("--until", help="结束日期 YYYY-MM-DD（默认今天）")
    s.add_argument("--page", type=int, default=1)
    s.add_argument("--page-size", type=int, default=10)
    s = sub.add_parser("order", help="订单明细", parents=[common])
    s.add_argument("--order", required=True, help="订单号")
    return p.parse_args(argv)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    a = parse_args(argv)
    rec = dict(ts=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"), cmd=a.cmd)
    t0 = time.time()
    try:
        who = dict(via="cli", wecom="", name="") if a.cmd == "list" else resolve_identity(a)
        rec.update(who)
        rec["params"] = summarize(a)
        if a.cmd == "list":
            print(LIST_TEXT)
            rec["ok"] = True
            return 0
        cols, rows, head, note, links, extra = HANDLERS[a.cmd](Client(), a)
        if "sandbox" in os.environ.get("ICKEY_BASE", ""):
            note = (note + "\n" if note else "") + "注意：当前连的是云汉芯城沙箱环境，商品和报价只是示例数据。"
        body = head + "\n\n" + to_md(cols, rows) + ("\n\n" + note if note else "") + ("\n" + links if links else "")
        if a.export:
            path = export_path(a.export, who["name"])
            write_export(path, head, cols, rows, note, extra)
            print(f"已导出 {head}：{os.path.basename(path)}，共 {len(rows)} 行、{len(cols)} 列。\n{note}\n文件：{path}")
        else:
            print(body)
        rec.update(ok=True, rows=len(rows))
        return 0
    except (Deny, Usage) as e:
        print(str(e))
        rec.update(ok=False, err=type(e).__name__.lower())
        return 2
    except ApiError as e:
        print(str(e))
        rec.update(ok=False, err="api", msg=str(e))
        return 2
    except Exception as e:  # 兜底：不让 traceback 进对话
        print(f"云汉芯城查询出错了（{type(e).__name__}: {e}），请稍后再试。")
        rec.update(ok=False, err="crash", msg=f"{type(e).__name__}: {e}")
        return 1
    finally:
        rec["ms"] = int((time.time() - t0) * 1000)
        _log(rec)


if __name__ == "__main__":
    sys.exit(main())
