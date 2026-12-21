"""qms_sheets.py — 质量系统单据原文的读取与解析。

客户端把检验单存成 TXT（GBK、CRLF、每行一个值），要看时再按窗体上的格子位置转成表格：
  来料检验单  <共享>\\数据保存\\<记录编号>.txt      记录编号 = 检验单.检验记录，如 261126001.3-N523KB201911Q
  QA 检验单   <共享>\\QA检验记录\\<检验记录>.txt   检验记录 = QA检验单.检验记录，如 QA26110076-Camber25(0JS)
共享根目录默认 \\\\ZLGL\\N-质量管理（客户端 inipath_u.txt 里的路径），可用环境变量 QMS_SHARE_ROOT 覆盖。

来料检验单 2009 年至今版式一致：第 0–11 行是表头，第 12 行起是检验项目，项目之间夹着 "Ac:n"/"Re:n" 抽样判定行，
每个项目占 3 行（检验要求、重缺陷、轻缺陷），每个检验类别的开头多 3 行（抽样水平、抽样数、AQL）。
类别的行数并不固定，所以这里按 Ac/Re 标记行切段、再按 3 行一组来读，不写死行号。
"""
import os
import re
import time

SHARE_ROOT = os.environ.get("QMS_SHARE_ROOT", r"\\ZLGL\N-质量管理")
IQC_DIRNAME = "数据保存"
QA_DIRNAME = "QA检验记录"

DATE_RE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$")
MARK_RE = re.compile(r"^(Ac|Re)\s*[:：]\s*(\S*)$", re.I)
LEVEL_RE = re.compile(r"^(普通|一般|严格|放宽|特宽|S-\d|[ⅠⅡⅢIV]+|/)")
TRIVIAL = ("", "/", "—", "-", "不测")
# 表头里第 12 / 29 / 76 行开始的三个检验类别（标准来料检验单）
# 检验单模板里各类别表头的固定行号（0 基，来自客户端 模板4 的读取顺序）。实际文件里项目数不同，后面的类别会整体后移，
# 所以按“不超过当前行号的最后一个固定行号”来认类别（抽样 710 份，表头只出现在 12/13、29/30、46/47、63/64、76/77、87/88、98/99、120、132 行）
CAT_SLOTS = [(12, "外观"), (29, "尺寸"), (46, "电性能"), (63, "抗电强度"), (76, "材质"), (87, "可焊性"),
             (98, "表面镀层"), (109, "环保特性"), (119, "备用1"), (131, "备用2")]


def cat_name(idx):
    name = "检验项目"
    for at, nm in CAT_SLOTS:
        if at <= idx + 1:
            name = nm
    return name


def read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("gbk", "replace")


def _get(s, i):
    return s[i] if 0 <= i < len(s) else ""


def _ok(v):
    return v.strip() not in TRIVIAL


def _clean_result(v):
    m = re.search(r"[√☑■●]\s*(\S+)", v)
    if m:
        return m.group(1)
    return v.strip()


def _is_header(tri):
    a, b, c = tri
    return bool(LEVEL_RE.match(a)) and bool(re.fullmatch(r"\d{1,4}", b)) and bool(re.fullmatch(r"(\d+(\.\d+)?)?", c))


def _plan_text(tri):
    a, b, c = tri
    t = a
    if b:
        t += "，抽 %s 件" % b
    if c:
        t += "，AQL %s" % c
    return t


def _safe_txt_path(subdir, stem):
    s = str(stem or "")
    if (
        not s.strip()
        or "\x00" in s
        or any(sep in s for sep in ("/", "\\", ":"))
        or s.strip() in (".", "..")
        or ".." in s
    ):
        raise ValueError("非法单据/模板文件名: %r" % (stem,))
    base = os.path.normcase(os.path.abspath(os.path.join(SHARE_ROOT, subdir)))
    target = os.path.normcase(os.path.abspath(os.path.join(SHARE_ROOT, subdir, s + ".txt")))
    if os.path.commonpath([base, target]) != base or target == base:
        raise ValueError("单据/模板路径越界: %r" % (stem,))
    return os.path.join(SHARE_ROOT, subdir, s + ".txt")


def iqc_path(stem):
    return _safe_txt_path(IQC_DIRNAME, stem)


def qa_path(stem):
    return _safe_txt_path(QA_DIRNAME, stem)


def parse_iqc(text):
    s = [x.strip() for x in text.splitlines()]
    n = len(s)
    # 版式（2026 客户端与 2017–2025 历史件一致）：0 级别 / 1 送货单 / 2 订单 / 3 记录编号 / 4 物料名 / 5 规格
    # / 6 供应商 / 7 检验标准 / 8 来料数 / 9 抽样数 / 10 物料编码 / 11 量具，检验项目从第 12 行起。
    # 客户端按顺序取值，中间不得有空行（如有空行则后面整体错位一格）。
    off = 0
    new = False
    # 尾部：不合格内容 / 检验员 / 日期 / 确认人 / 确认日期，从最后几行里的日期行往上认
    date_idx = [i for i in range(max(12, n - 18), n) if DATE_RE.match(s[i])]
    if date_idx:
        d0 = date_idx[0]
        info = dict(bad=_get(s, d0 - 2), inspector=_get(s, d0 - 1), date=s[d0],
                    result="" if new else _clean_result(_get(s, d0 + 1)),
                    signers=[(_get(s, d - 1), s[d]) for d in date_idx[1:]])
        body_hi = min(n, d0 - 3) if not new else min(n, d0 - 2)
    else:
        info = dict(bad="", inspector="", date="", result="", signers=[])
        body_hi = min(n, 143 + off)
    info["record"] = _get(s, 3)
    info["head"] = [
        ("记录编号", _get(s, 3)), ("送货单号", _get(s, 1)), ("送货日期", info["date"]), ("订单号", _get(s, 2)),
        ("物料编码", _get(s, 10 + off)), ("物料名", _get(s, 4)), ("型号规格", _get(s, 5)), ("供应商", _get(s, 6)),
        ("来料数", _get(s, 8 + off)), ("检验标准", _get(s, 7 + off)), ("检验级别", _get(s, 0)),
        ("抽样数", _get(s, 9 + off)), ("量具", _get(s, 11 + off)),
        ("检验结果", info["result"]), ("检验员", info["inspector"]),
    ]
    if info["signers"]:
        info["head"].append(("签名确认", "；".join("%s %s" % (a, b) for a, b in info["signers"])))
    if info["bad"]:
        info["head"].append(("不合格内容", info["bad"]))

    info["items"], info["notes"] = _parse_body(s[12 + off:body_hi], off)
    return info


def _parse_body(body, off=0):
    """检验单的检验项目部分：body 的第 0 行对应单据的第 12（旧版）或 13（新版）行。"""
    marks = {}
    for i, line in enumerate(body):
        m = MARK_RE.match(line)
        if m:
            marks[i] = (m.group(1).lower(), m.group(2))
    items, notes = [], []
    cat, plan, cat_no = "", "", 0
    cat_at = [0] * (len(body) + 1)   # 每行属于第几个检验类别（表头三行算新类别的开始）
    acs, res = {}, {}                # 类别序号 → [(行号, 数字)]，Ac/Re 的数字只在同一个类别里找
    pos = 0
    for i in range(len(body) + 1):
        if i < len(body) and i not in marks:
            continue
        k = pos
        while k + 3 <= i:
            tri = (body[k], body[k + 1], body[k + 2])
            if _is_header(tri):
                cat_no += 1
                cat = cat_name(12 + off + k)
                plan = _plan_text(tri)
            elif not _ok(tri[0]) and sum(1 for x in tri if _ok(x)) == 1:
                rest = [x for x in tri if _ok(x)]   # 没有检验要求、只有一行字的，是备注而不是检验项目
                notes.append("；".join(rest))
            elif any(_ok(x) for x in tri):
                items.append(dict(cat=cat, plan=plan, text=tri[0], maj=tri[1], min=tri[2], ac=k, re=k, line=12 + off + k))
            for j in range(k, k + 3):
                cat_at[j] = cat_no
            k += 3
        if i < len(body):
            cat_at[i] = cat_no
            kind, num = marks[i]
            (acs if kind == "ac" else res).setdefault(cat_no, []).append((i, num))
        rest = [x for x in body[k:i] if _ok(x)]
        if rest:
            notes.append("；".join(rest))
        pos = i + 1

    def _pick(table, k):
        c = cat_at[k]
        same = table.get(c, [])
        before = [num for i, num in same if i < k and num]
        after = [num for i, num in same if i > k and num]
        if table is acs:      # Ac: 先往前找（同一类别前面的判定行），没有再往后
            return before[-1] if before else (after[0] if after else "")
        return after[0] if after else (before[-1] if before else "")   # Re: 先往后找

    for it in items:
        it["ac"], it["re"] = _pick(acs, it["line"] - 12), _pick(res, it["line"] - 12)
        del it["line"]
    return items, notes


CAT_NAME_SET = {nm for _, nm in CAT_SLOTS} | {"表面字符", "厂家编号"}
PLAN_RE = re.compile(r"^(普通|一般|严格|放宽|特宽|S-\d|[ⅠⅡⅢIV]+|/|抽\d|全检|GB|AQL)", re.I)


def _is_plan_line(x):
    """模板里类别名后面的抽样方案行：抽样水平、抽样数、AQL，写几行不一定。"""
    return not _ok(x) or bool(PLAN_RE.match(x)) or bool(re.fullmatch(r"\d+(\.\d+)?", x))


def _parse_template(s):
    """模板文件的检验项目：每个类别以类别名开头（外观 / 尺寸 / 电性能 …），接着是抽样水平、抽样数、AQL（行数不定），
    然后是一条检验要求占一行、后面跟着 "ok" 或空行；没有 Ac/Re 判定行。最后几行是检验标准编号和量具。"""
    footer = next((i for i, x in enumerate(s) if re.fullmatch(r"(标准|设备)\s*[:：]?", x)), len(s))
    starts = [i for i, x in enumerate(s) if x in CAT_NAME_SET and i < footer]
    if not starts or starts[0] != 0:
        starts.insert(0, 0)
    items = []
    num = re.compile(r"\d+(\.\d+)?")
    for c, st in enumerate(starts):
        end = min(starts[c + 1] if c + 1 < len(starts) else len(s), footer)
        cat = s[st]
        k = st + 1
        plan = []
        while k < end and _is_plan_line(s[k]):
            if _ok(s[k]):
                plan.append(s[k])
            k += 1
        plan_text = "，".join(plan)
        while k < end:
            x = s[k]
            if _ok(x) and x.lower() != "ok" and not num.fullmatch(x):   # 单独一行的数字是 AQL，不是检验要求
                items.append([cat, plan_text, x])
            k += 1
    others = [x for x in s[footer:] if _ok(x) and x != "完"]
    return dict(items=items, notes=[], others=others)


IQC_ITEM_HEAD = ["类别", "抽样方案", "检验要求", "重缺陷", "轻缺陷", "Ac", "Re"]


def iqc_item_rows(info):
    return [[it["cat"], it["plan"], it["text"], it["maj"], it["min"], it["ac"], it["re"]] for it in info["items"]]


# ---- 来料检验模板（按物料类别，如 电容 / 铁壳 / 木箱）----
# 客户端录检验单时先按物料的类别调出模板，再往里填结果；模板文件 = 检验单第 12 行往后的内容（没有表头和签名）。
TPL_DIRNAME = "数据列表"
TPL_ITEM_HEAD = ["检验类别", "抽样方案", "检验要求"]


def tpl_dir():
    return os.path.join(SHARE_ROOT, TPL_DIRNAME)


def tpl_path(name):
    return _safe_txt_path(TPL_DIRNAME, name)


def list_templates():
    """模板文件夹里的类别和修改日期：[(类别名, 'YYYY-MM-DD')]。"""
    out = []
    for n in os.listdir(tpl_dir()):
        if n.lower().endswith(".txt"):
            mt = os.stat(os.path.join(tpl_dir(), n)).st_mtime
            out.append((n[:-4], time.strftime("%Y-%m-%d", time.localtime(mt))))
    return sorted(out)


def parse_template(text):
    return _parse_template([x.strip() for x in text.splitlines()])


def parse_qa(text):
    s = [x.strip() for x in text.splitlines()]
    n = len(s)
    def g(i):
        return _get(s, i)

    def blank(v):
        return v in ("", "0", "—", "∕", "-", "/", "□")
    slashes = [i for i, x in enumerate(s) if x == "∕"]
    tail_start = slashes[-1] if slashes else min(n, 156)
    names = [x for x in s[tail_start + 1:] if not blank(x) and not x.isdigit()]
    head = [("检验编号", g(0)), ("型号", g(1)), ("工作电压", g(2)), ("销往国", g(3)), ("订单号", g(4)), ("订单数", g(5)),
            ("检验日期", g(7)), ("送检数", g(8)), ("抽样数", g(9)), ("不合格数", g(10)), ("物料编码", g(13)),
            ("检验方式", g(14)), ("检验内容", g(15)), ("Maj / Min", "%s / %s" % (g(11), g(12))), ("检验结果", g(19))]
    if names:
        head.append(("检验员", names[0]))
    if len(names) > 1:
        head.append(("审核人", names[1]))
    if len(names) > 2:
        head.append(("其他签名", "、".join(names[2:])))
    items = []
    i = 20
    while i < tail_start:
        if blank(s[i]):
            i += 1
            continue
        vals = []
        j = i + 1
        while j < tail_start and blank(s[j]):     # 项目后面跟着的重/轻缺陷数（0 或 —）和空行
            if s[j] and len(vals) < 2:
                vals.append(s[j])
            j += 1
        items.append([s[i], " / ".join(vals)])
        i = j
    return dict(head=head, items=items)


QA_ITEM_HEAD = ["检验项目", "检验情况"]


def _cell(v):
    return str(v).replace("|", "｜").replace("\n", " ")


def markdown(title, head, items, item_head, notes=None, path=None):
    out = ["**%s**" % title, "", "| 项目 | 内容 |", "| --- | --- |"]
    for k, v in head:
        if str(v).strip() != "":
            out.append("| %s | %s |" % (k, _cell(v)))
    if items:
        out += ["", "| %s |" % " | ".join(item_head), "| %s |" % " | ".join("---" for _ in item_head)]
        for row in items:
            out.append("| %s |" % " | ".join(_cell(x) for x in row))
    if notes:
        out += ["", "备注：" + "；".join(notes)]
    if path:
        out += ["", "原件：%s" % path]
    return "\n".join(out)


def write_xlsx(path, title, head, items, item_head, notes=None):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    bold = Font(bold=True)
    fill = PatternFill("solid", fgColor="DDEBF7")
    ws.cell(row=1, column=1, value=title).font = Font(bold=True, size=13)
    r = 2
    for k, v in head:
        if str(v).strip() != "":
            ws.cell(row=r, column=1, value=k).font = bold
            ws.cell(row=r, column=2, value=str(v))
            r += 1
    if items:
        r += 1
        for c, h in enumerate(item_head, 1):
            cell = ws.cell(row=r, column=c, value=h)
            cell.font = bold
            cell.fill = fill
        for row in items:
            r += 1
            for c, v in enumerate(row, 1):
                ws.cell(row=r, column=c, value=v).alignment = Alignment(wrap_text=True, vertical="top")
    if notes:
        r += 2
        ws.cell(row=r, column=1, value="备注：" + "；".join(notes))
    for col, w in zip("ABCDEFG", (14, 26, 16, 30, 12, 12, 10, 10), strict=False):
        ws.column_dimensions[col].width = w
    wb.save(path)
    return path
