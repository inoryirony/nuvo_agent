"""qms_queries.py — 质量系统查询目录（只读）。每条查询 = 一段按参数拼装的 SELECT。

质量系统在服务器上其实是两套库（客户端都用 sa 连接，能看什么菜单在应用层按操作员判断）：
  nuvo    NUVOSQL    主库 —— 来料检验 / QA / 过程失效 / 巡检 / 供应商 / 物料跟踪 / 文件 / 仪器 等，每天在写
  kustom  KUSTOMSQL  车间库 —— 插件过程检验 / 排产看板 / 质量目标（在用）；客检 / 不符合项 / 月度报告（历史）
每条查询固定落在一个库上，菜单权限也在那个库里校验（两套库里同一个人的操作员编号并不相同，所以按账号名绑定）。

约定: build(a) 里的 a 是参数对象（kw/since/until/days/month/year/line/dept/supplier/model/item/type/status/limit/detail），
a.limit 已含"多取一行"的余量（调用方用它判断结果是否被截断），只能经 top(a) 使用。
"""
import datetime
import re

NUVO = "NUVOSQL.dbo."
KUST = "KUSTOMSQL.dbo."

# 菜单码 → 权限设置里显示的名称（两套库的菜单字典不同，分开列）
MENU_NAMES = {
    "nuvo": {
        "R_312": "来料质量查询", "R_313": "供应商质量状况", "R_314": "ROHS测试查询", "R_33": "QA检验",
        "R_422": "失效查询", "R_322": "QC质量查询", "R_412": "报废查询", "R_4": "过程控制", "R_52": "持续改进",
        "R_23": "物料清单查询", "R_24": "物料清单反查", "R_432": "物料跟踪查询", "R_622": "供应商查询",
        "R_623": "供应商评估", "R_615": "程序查询", "R_733": "仪器查询", "R_722": "记录查询", "R_55": "月度质量分析",
    },
    "kustom": {
        "R_322": "QC质量查询", "R_914": "部门目标完成查询", "R_913": "年度目标查询",
        "R_811": "验货录入", "R_812": "不符合项录入", "R_58": "月度质量分析报告",
    },
}
DB_LABEL = {"nuvo": "NUVOSQL（质量系统主库）", "kustom": "KUSTOMSQL（车间检验库）"}
DB_SHORT = {"nuvo": "质量系统", "kustom": "车间检验"}

QUERIES = {}
GROUPS = []


def q(key, name, menu, desc, params, build, db="nuvo", live=True, stopped=None, table=None, date_col=None, note=None):
    QUERIES[key] = dict(key=key, name=name, db=db, menu=menu, menu_name=MENU_NAMES[db].get(menu, ""), desc=desc,
                        params=params, build=build, live=live, stopped=stopped, table=table, date_col=date_col, note=note)


# ---------------------------------------------------------------- 通用拼装
def esc(v):
    return "'" + str(v).replace("'", "''") + "'"


def join(w):
    return (" WHERE " + " AND ".join(w)) if w else ""


def like(cols, kw):
    """任一列包含关键词"""
    if not kw:
        return []
    k = esc("%" + str(kw).strip() + "%")
    return ["(" + " OR ".join("%s LIKE %s" % (c, k) for c in cols) + ")"]


def eq(col, v):
    return ["%s = %s" % (col, esc(v))] if v else []


def _clean_crlf(col):
    return "LTRIM(RTRIM(REPLACE(REPLACE(ISNULL(%s, N''), CHAR(13), N''), CHAR(10), N'')))" % col


def _ym(s):
    """'2026-11' / '202611' / '2026年11月' / '11月'(当年) → (2026, 11)"""
    p = re.findall(r"\d+", str(s))
    if len(p) == 1:
        digits = p[0]
        if len(digits) == 6:
            y, m = int(digits[:4]), int(digits[4:])
        elif 1 <= len(digits) <= 2:
            y, m = datetime.datetime.now(datetime.UTC).astimezone().year, int(digits)
        else:
            raise ValueError("月份不对: %s" % s)
    elif len(p) >= 2:
        y, m = int(p[0]), int(p[1])
    else:
        raise ValueError("月份不对: %s" % s)
    if not 1 <= m <= 12:
        raise ValueError("月份不对: %s" % s)
    return y, m


def _year(s):
    p = re.findall(r"\d+", str(s))
    y = int(p[0])
    return 2000 + y if y < 100 else y


def _d(s):
    """日期 → 'YYYYMMDD'（这种写法不受服务器日期格式影响）；'2026-11' 按 11 月 1 日算"""
    p = re.findall(r"\d+", str(s))
    if len(p) == 1 and len(p[0]) in (6, 8):
        digits = p[0]
        y, m = int(digits[:4]), int(digits[4:6])
        d = int(digits[6:8]) if len(digits) == 8 else 1
    elif len(p) >= 2:
        y, m = int(p[0]), int(p[1])
        d = int(p[2]) if len(p) > 2 else 1
    else:
        raise ValueError("日期不对: %s" % s)
    return "%04d%02d%02d" % (y, m, d)


def _d2(s):
    y = _d(s)
    return y[:4] + "-" + y[4:6] + "-" + y[6:]


def dates(a, col, default_days=None):
    """按 since/until（含当天）/month/year/days 过滤一个日期时间列；都没给且给了 default_days 就回看这么多天"""
    w = []
    if a.since:
        w.append("%s >= CAST('%s' AS datetime)" % (col, _d(a.since)))
    if a.until:
        u = _d(a.until)
        up = re.findall(r"\d+", a.until)
        step = "MONTH" if (len(up) == 2 or (len(up) == 1 and len(up[0]) == 6)) else "DAY"
        w.append("%s < DATEADD(%s, 1, CAST('%s' AS datetime))" % (col, step, u))
    if a.month:
        y, m = _ym(a.month)
        w.append("CONVERT(varchar(7), %s, 120) = '%04d-%02d'" % (col, y, m))
    if a.year:
        w.append("YEAR(%s) = %d" % (col, _year(a.year)))
    if w:
        return w
    d = a.days if a.days else default_days
    if d:
        w.append("%s >= CAST(CONVERT(varchar(8), DATEADD(day, -%d, GETDATE()), 112) AS datetime)" % (col, int(d)))
    return w


def ym_filter(a, col):
    """文本型月份列（'yyyy-MM'）的过滤：month / year / since / until"""
    w = []
    if a.since:
        y, m = _ym(a.since)
        w.append("%s >= '%04d-%02d'" % (col, y, m))
    if a.until:
        y, m = _ym(a.until)
        w.append("%s <= '%04d-%02d'" % (col, y, m))
    if a.month:
        y, m = _ym(a.month)
        w.append("%s = '%04d-%02d'" % (col, y, m))
    if a.year:
        w.append("LEFT(%s, 4) = '%04d'" % (col, _year(a.year)))
    return w


def top(a):
    return "TOP %d " % int(a.limit)


def month_of(col):
    return "CONVERT(varchar(7), %s, 120)" % col


# ---------------------------------------------------------------- 车间检验库（KUSTOMSQL，在用）
def _qc_cols(a):
    return (dates(a, "生产日期", 7) + like(["生产线"], a.line)
            + like(["段落", "检验单号", "在检型号", "生产型号"], a.kw) + like(["在检型号", "生产型号"], a.model))


def _qc_daily(a):
    return ("SELECT %s工序ID, 生产线, 生产日期, LTRIM(RTRIM(段落)) AS 段落, 在检型号, 生产型号, 订单数, 排产数, "
            "检验数量, 不良数量, 不良率, 检验单号 FROM %sQC工序表%s ORDER BY 生产日期 DESC, 工序ID DESC"
            % (top(a), KUST, join(_qc_cols(a))))


def _clean_num_expr(col):
    return "LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(ISNULL(%s, N''), CHAR(13), N''), CHAR(10), N''), CHAR(9), N'')))" % col


def _is_safe_num(col):
    c = _clean_num_expr(col)
    return (
        "(%(c)s <> N'' AND %(c)s COLLATE Latin1_General_BIN NOT LIKE N'%%[^0-9.-]%%' "
        "AND %(c)s NOT LIKE N'_%%-%%' "
        "AND %(c)s NOT LIKE N'%%.%%.%%' "
        "AND %(c)s NOT IN (N'-', N'.', N'-.') "
        "AND LEN(%(c)s) <= 15)"
        % {"c": c}
    )


def _qc_month(a):
    return ("SELECT %s%s AS 月份, 生产线, COUNT(*) AS 记录数, SUM(ISNULL(检验数量, 0)) AS 检验数量, SUM(ISNULL(不良数量, 0)) AS 不良数量, "
            "CAST(100.0 * (1 - SUM(ISNULL(不良数量, 0)) * 1.0 / NULLIF(SUM(ISNULL(检验数量, 0)), 0)) AS decimal(10,2)) AS 合格率, "
            "CAST(AVG(不良率) AS decimal(10,2)) AS 平均不良率 FROM %sQC工序表%s GROUP BY %s, 生产线 ORDER BY 月份 DESC, 生产线"
            % (top(a), month_of("生产日期"), KUST, join(dates(a, "生产日期", 365) + like(["生产线"], a.line)), month_of("生产日期")))


def _qc_defect(a):
    sums = ", ".join("SUM(ISNULL(工序%d, 0)) AS 工序%d" % (i, i) for i in range(1, 21))
    cols = ", ".join("工序%d" % i for i in range(1, 21))
    return ("SELECT %s月份, 生产线, 工序, 不良数 FROM (SELECT %s AS 月份, 生产线, %s FROM %sQC工序表%s "
            "GROUP BY %s, 生产线) p UNPIVOT (不良数 FOR 工序 IN (%s)) u WHERE 不良数 <> 0 ORDER BY 月份 DESC, 生产线, 不良数 DESC"
            % (top(a), month_of("生产日期"), sums, KUST, join(dates(a, "生产日期", 365) + like(["生产线"], a.line)),
               month_of("生产日期"), cols))


def _qc_schedule(a):
    parts = []
    for i in range(1, 13):
        parts.append("SELECT 生产线, 责任人, 工号, %d AS 槽位, 段落%d AS 段落, 计划生产%d AS 计划生产, 计划数量%d AS 计划数量, "
                     "订单数%d AS 订单数, 状态%d AS 状态, 完成数%d AS 完成数, 实际产量%d AS 实际产量, 投产日期%d AS 投产日期, "
                     "工序设置%d AS 工序设置 FROM %s三工段插件 WHERE LTRIM(RTRIM(ISNULL(计划生产%d, ''))) <> ''"
                     % (i, i, i, i, i, i, i, i, i, i, KUST, i))
    w = like(["生产线", "责任人"], a.line) + like(["计划生产"], a.model) \
        + like(["计划生产", "生产线", "责任人"], a.kw)
    return "SELECT %s* FROM (%s) s%s ORDER BY 生产线, 槽位" % (top(a), " UNION ALL ".join(parts), join(w))


def _qc_inspectors(a):
    w = like(["工段"], a.line) + like(["工种"], a.status) + like(["姓名", "工种", "工段"], a.kw)
    return ("SELECT %sSYID, 姓名, 工种, 工段, 编号 FROM %sQC检验员%s ORDER BY 工段, 工种, 姓名"
            % (top(a), KUST, join(w)))


def _goal_cols(a):
    return (like(["部门"], a.dept) + like(["生产线"], a.line) + like(["项目"], a.status)
            + like(["项目", "部门", "生产线"], a.kw))


def _goal_progress(a):
    extra = ", 未达成原因, 改进措施, 验证结果, 考核频次, 计算方法" if a.detail else ""
    w = _goal_cols(a)
    if a.since or a.until or a.month or a.year:
        w += ym_filter(a, "月份")
    else:
        c_ym = _clean_crlf("月份")
        max_ym = (
            "(SELECT MAX(%(c)s) FROM %(db)s目标完成统计 "
            "WHERE %(c)s COLLATE Latin1_General_BIN LIKE N'[12][0-9][0-9][0-9]-0[1-9]' "
            "OR %(c)s COLLATE Latin1_General_BIN LIKE N'[12][0-9][0-9][0-9]-1[0-2]')"
            % {"c": c_ym, "db": KUST}
        )
        w.append(
            "月份 >= CONVERT(varchar(7), DATEADD(month, -3, "
            "CONVERT(datetime, REPLACE(ISNULL(%s, '1900-01'), '-', '') + '01', 112)), 120)"
            % max_ym
        )
    return ("SELECT %s月份, 部门, 生产线, 项目, 目标, 实际达成, "
            "CASE WHEN %s AND %s THEN CASE WHEN CAST(%s AS float) + 0.000001 >= CAST(%s AS float) "
            "THEN N'达成' ELSE N'未达成' END ELSE N'' END AS 达成%s FROM %s目标完成统计%s ORDER BY 月份 DESC, 部门, 生产线, 项目"
            % (top(a), _is_safe_num("目标"), _is_safe_num("实际达成"), _clean_num_expr("实际达成"), _clean_num_expr("目标"), extra, KUST, join(w)))


def _goal_annual(a):
    w = _goal_cols(a)
    if a.year:
        w.append("年度 = '%04d'" % _year(a.year))
    return ("SELECT %s年度, 部门, 生产线, 项目, 目标, 考核频次, 计算方法 FROM %s目标分解%s ORDER BY 年度 DESC, 部门, 生产线, 项目"
            % (top(a), KUST, join(w)))


def _customer_inspection(a):
    w = dates(a, "检验日期") + like(["客户名称", "验货公司", "商检号", "产品名称", "型号规格"], a.kw) \
        + like(["产品名称", "型号规格"], a.model) + like(["检验结果"], a.status)
    return ("SELECT %sID, 检验日期, 客户名称, 验货公司, 商检号, 产品名称, 型号规格, 数量, 抽样数, 合格数, 不合格数, "
            "Cr, Maj, Min, 检验结果, 缺陷说明 FROM %s客检记录%s ORDER BY 检验日期 DESC, ID DESC" % (top(a), KUST, join(w)))


def _nc_records(a):
    w = dates(a, "检查日期") + like(["检查类别", "检查属性", "检查方式", "受检方", "受检部门", "不符合种类", "不符合条款", "检查员"], a.kw) \
        + like(["受检部门", "受检方"], a.dept) + like(["检查类别"], a.type)
    return ("SELECT %sID, 检查日期, 检查类别, 检查属性, 检查方式, 受检方, 受检部门, 不符合种类, 不符合条款, 不符合事实陈述, "
            "纠正措施简述, 完成时间, 检查员 FROM %s不符合记录%s ORDER BY 检查日期 DESC, ID DESC" % (top(a), KUST, join(w)))


def _monthly_report(a):
    w = like(["记录编号", "名称", "保存部门"], a.kw)
    if a.year:
        w.append("年度 = '%04d'" % _year(a.year))
    return ("SELECT %sID, 年度, 月份, 记录编号, 名称, 保存部门, 保存期限, 位置 FROM %s月度质量报告%s ORDER BY 年度 DESC, 月份 DESC"
            % (top(a), KUST, join(w)))


# ---------------------------------------------------------------- 主库：来料检验（NUVOSQL，在用）
IQC_COLS = ("id AS 序号, 送货单号, 送货日期, 物料编码, 物料名, 型号规格, 供应商名, 数量, 合格数, 不合格数, 检验结果, RoHS结论, "
            "不合格处理, 检验人员, 采购, 订单号, 检验记录")


def _iqc_where(a):
    return (dates(a, "送货日期")
            + like(["物料编码", "物料名", "型号规格", "供应商名", "订单号", "检验记录", "CAST(送货单号 AS varchar(30))"], a.kw)
            + like(["供应商名"], a.supplier) + like(["物料名", "型号规格"], a.model)
            + eq("物料编码", a.item) + like(["检验结果"], a.status) + like(["不合格处理"], a.type))


def _iqc_records(a):
    return "SELECT %s%s FROM %s检验单%s ORDER BY 送货日期 DESC, id DESC" % (top(a), IQC_COLS, NUVO, join(_iqc_where(a)))


def _iqc_reject(a):
    w = _iqc_where(a) + ["(ISNULL(不合格数, 0) > 0 OR %s <> N'合格')" % _clean_crlf("检验结果")]
    return ("SELECT %s%s, CAST(ISNULL(不合格内容, N'') AS nvarchar(1000)) AS 不合格内容 FROM %s检验单%s ORDER BY 送货日期 DESC, id DESC"
            % (top(a), IQC_COLS, NUVO, join(w)))


_OK = "SUM(CASE WHEN %s = N'合格' THEN 1 ELSE 0 END)"


def _ok_expr():
    return _OK % _clean_crlf("检验结果")


def _iqc_supplier(a):
    w = (dates(a, "送货日期") + like(["供应商名", "物料名", "物料编码", "型号规格"], a.kw)
         + like(["供应商名"], a.supplier) + like(["物料名", "型号规格"], a.model) + eq("物料编码", a.item))
    sup_clean = _clean_crlf("供应商名")
    ok_e = _ok_expr()
    return ("SELECT %s%s AS 供应商名, COUNT(*) AS 批次, %s AS 合格批, COUNT(*) - %s AS 不合格批, SUM(ISNULL(退货批, 0)) AS 退货批, "
            "SUM(ISNULL(回用批, 0)) AS 回用批, SUM(ISNULL(不合格数, 0)) AS 不合格数, "
            "CAST(100.0 * %s / NULLIF(COUNT(*), 0) AS decimal(6,2)) AS 批次合格率 "
            "FROM %s检验单%s GROUP BY %s ORDER BY 批次 DESC"
            % (top(a), sup_clean, ok_e, ok_e, ok_e, NUVO, join(w), sup_clean))


def _iqc_buyer(a):
    w = dates(a, "送货日期") + like(["采购"], a.dept) + like(["采购", "供应商名", "物料名"], a.kw) + like(["供应商名"], a.supplier)
    buyer_clean = _clean_crlf("采购")
    ok_e = _ok_expr()
    return ("SELECT %s%s AS 采购员, COUNT(*) AS 批次, %s AS 合格批, COUNT(*) - %s AS 不合格批, SUM(ISNULL(不合格数, 0)) AS 不合格数, "
            "SUM(ISNULL(退货批, 0)) AS 退货批, SUM(ISNULL(回用批, 0)) AS 回用批, "
            "CAST(100.0 * %s / NULLIF(COUNT(*), 0) AS decimal(6,2)) AS 批次合格率 "
            "FROM %s检验单%s GROUP BY %s ORDER BY 批次 DESC" % (top(a), buyer_clean, ok_e, ok_e, ok_e, NUVO, join(w), buyer_clean))


def _iqc_month(a):
    w = _iqc_where(a)
    ym_expr = "COALESCE(NULLIF(LEFT(%s, 7), N''), CONVERT(varchar(7), 送货日期, 120))" % _clean_crlf("月份")
    ok_e = _ok_expr()
    return ("SELECT %s%s AS 月份, COUNT(*) AS 批次, %s AS 合格批, COUNT(*) - %s AS 不合格批, SUM(ISNULL(数量, 0)) AS 来料数, "
            "SUM(ISNULL(不合格数, 0)) AS 不合格数, SUM(ISNULL(退货批, 0)) AS 退货批, SUM(ISNULL(回用批, 0)) AS 回用批, "
            "SUM(ISNULL(ROHS测试批, 0)) AS ROHS测试批, CAST(100.0 * %s / NULLIF(COUNT(*), 0) AS decimal(6,2)) AS 批次合格率 "
            "FROM %s检验单%s GROUP BY %s ORDER BY 月份 DESC" % (top(a), ym_expr, ok_e, ok_e, ok_e, NUVO, join(w), ym_expr))


def _iqc_rohs(a):
    w = (dates(a, "送货日期") + like(["物料编码", "物料名", "型号规格", "供应商名", "订单号", "不合格内容", "CAST(送货单号 AS varchar(30))"], a.kw)
         + like(["供应商名"], a.supplier) + like(["物料名", "型号规格"], a.model) + eq("物料编码", a.item) + like(["ROHS结论"], a.status))
    return ("SELECT %sid, 送货单号, 送货日期, 物料编码, 物料名, 型号规格, 供应商名, 数量, ROHS结论, 不合格数, 不合格内容, "
            "ROHS保证书, 出单, 回单, 检验人员 FROM %sROHS录入%s ORDER BY 送货日期 DESC, id DESC" % (top(a), NUVO, join(w)))


def _iqc_list(a):
    w = dates(a, "日期") + like(["记录编号", "记录名称", "备注", "检验记录"], a.kw) + like(["记录名称"], a.model)
    return ("SELECT %s序号, 记录编号, 记录名称, 管理部门, 保存期限, 日期, 检验记录 FROM %sIQC记录一览表%s ORDER BY 日期 DESC, 序号 DESC"
            % (top(a), NUVO, join(w)))


def _item_track(a):
    w = (dates(a, "日期") + like(["物料编码", "物料名称", "型号规格", "供应商名称", "检验单号"], a.kw)
         + like(["供应商名称"], a.supplier) + like(["物料名称", "型号规格"], a.model) + eq("物料编码", a.item)
         + like(["判定结果"], a.status))
    return ("SELECT %s日期, 物料编码, 物料名称, 型号规格, 供应商名称, 到货数, 抽检数, 不良数, 判定结果, 入库数, 回用数, 退货数, "
            "报废数, 来料不良, 人为失效, 原因不明, PPM, 质量反馈, 客户投诉, 检验单号, 检验记录 FROM %s数据汇总%s ORDER BY 日期 DESC, ID DESC"
            % (top(a), NUVO, join(w)))


def _reuse_records(a):
    w = (dates(a, "送货日期") + like(["物料编码", "物料名称", "型号规格", "供应商名称", "订单号", "缺陷", "CAST(送货单号 AS varchar(30))"], a.kw)
         + like(["供应商名称"], a.supplier) + like(["物料名称", "型号规格"], a.model) + eq("物料编码", a.item))
    return ("SELECT %sID, 送货日期, 送货单号, 订单号, 物料编码, 物料名称, 型号规格, 供应商名称, 到货数量, 回用数量, 缺陷, 批准, "
            "采购部意见, 技术部意见, 制造部意见, 检验记录 FROM %s回用记录%s ORDER BY 送货日期 DESC, ID DESC"
            % (top(a), NUVO, join(w)))


# ---------------------------------------------------------------- 主库：QA / 过程失效 / 巡检 / 趋势 / 例行试验
def _qa_where(a):
    return (dates(a, "检验日期")
            + like(["检验编号", "整机名称", "型号规格", "物料编码", "订单号", "客户名"], a.kw)
            + like(["整机名称", "型号规格"], a.model) + like(["客户名"], a.supplier) + like(["检验结果"], a.status)
            + like(["检验员", "审核人"], a.dept))


def _qa_records(a):
    return ("SELECT %s序号, 检验编号, 检验日期, 整机名称, 型号规格, 物料编码, 订单号, 客户名, 订单数, 送检数, 抽样数, 合格数, 不合格数, "
            "检验结果, 重缺陷, 轻缺陷, 检验员, 审核人, 检验记录 FROM %sQA检验单%s ORDER BY 检验日期 DESC, 序号 DESC"
            % (top(a), NUVO, join(_qa_where(a))))


def _qa_month(a):
    w = dates(a, "检验日期", 365) + like(["整机名称", "型号规格"], a.model) + like(["客户名"], a.supplier)
    res_clean = _clean_crlf("检验结果")
    return ("SELECT %s%s AS 月份, COUNT(*) AS 检验批, SUM(ISNULL(送检数, 0)) AS 送检数, SUM(ISNULL(抽样数, 0)) AS 抽样数, "
            "SUM(ISNULL(不合格数, 0)) AS 不合格数, SUM(CASE WHEN %s = N'合格' THEN 1 ELSE 0 END) AS 合格批, "
            "SUM(CASE WHEN %s <> N'合格' THEN 1 ELSE 0 END) AS 不合格批, "
            "CAST(100.0 * SUM(CASE WHEN %s = N'合格' THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0) AS decimal(6,2)) AS 批次合格率 "
            "FROM %sQA检验单%s GROUP BY %s ORDER BY 月份 DESC"
            % (top(a), month_of("检验日期"), res_clean, res_clean, res_clean, NUVO, join(w), month_of("检验日期")))


def _pf_where(a):
    return (dates(a, "生产日期")
            + like(["产品型号", "订单号", "序列号", "故障现象", "检验单号", "修理单号", "物料型号"], a.kw)
            + like(["生产工段"], a.line) + like(["产品型号"], a.model) + like(["班组"], a.dept)
            + like(["失效类别"], a.status) + like(["修理结果"], a.type))


def _pf_records(a):
    return ("SELECT %s过程ID, 生产日期, 生产工段, 班组, 产品型号, 订单号, 序列号, 生产数, 合格数, 不合格数, 失效类别, 故障现象, "
            "修理结果, 修理员, 检验员, 复检结果, 复检日期, 检验单号 FROM %s过程失效%s ORDER BY 生产日期 DESC, 过程ID DESC"
            % (top(a), NUVO, join(_pf_where(a))))


def _pf_month(a):
    w = dates(a, "生产日期", 365) + like(["生产工段"], a.line) + like(["产品型号"], a.model)
    return ("SELECT %s%s AS 月份, 生产工段, COUNT(*) AS 记录数, SUM(ISNULL(生产数, 0)) AS 生产数, SUM(ISNULL(不合格数, 0)) AS 不合格数, "
            "CAST(100.0 * SUM(ISNULL(不合格数, 0)) / NULLIF(SUM(ISNULL(生产数, 0)), 0) AS decimal(6,2)) AS 失效率, "
            "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(修理结果, ''))) <> '' THEN 1 ELSE 0 END) AS 有修理记录 "
            "FROM %s过程失效%s GROUP BY %s, 生产工段 ORDER BY 月份 DESC, 生产工段"
            % (top(a), month_of("生产日期"), NUVO, join(w), month_of("生产日期")))


def _pf_cause(a):
    w = dates(a, "生产日期", 365) + like(["生产工段"], a.line) + like(["产品型号"], a.model)
    return ("SELECT %s%s AS 月份, 生产工段, 失效类别, COUNT(*) AS 失效数, SUM(ISNULL(不合格数, 0)) AS 不合格数 "
            "FROM %s过程失效%s GROUP BY %s, 生产工段, 失效类别 ORDER BY 月份 DESC, 失效数 DESC"
            % (top(a), month_of("生产日期"), NUVO, join(w), month_of("生产日期")))


def _repair_records(a):
    w = (dates(a, "日期") + like(["产品型号", "序列号", "故障现象", "修理结果"], a.kw) + like(["生产工段"], a.line)
         + like(["产品型号"], a.model) + like(["班组"], a.dept) + like(["操作类别"], a.type))
    return ("SELECT %s老化id, 日期, 生产工段, 班组, 产品型号, 序列号, 数量, 故障数, 故障现象, 修理结果, 修理人, 检验员, 操作类别 "
            "FROM %s返修记录%s ORDER BY 日期 DESC, 老化id DESC" % (top(a), NUVO, join(w)))


def _patrol_where(a):
    return (dates(a, "巡检日期")
            + like(["巡检项目", "机型1", "机型2", "机型3", "机型4", "异常描述及处理意见", "部门处理意见", "单号名",
                    "CAST(巡检单号 AS varchar(30))"], a.kw)
            + like(["受检部门"], a.dept) + like(["机型1", "机型2", "机型3", "机型4"], a.model)
            + like(["验证结果"], a.status) + like(["巡检员"], a.type))


def _patrol_records(a):
    return ("SELECT %sID, 巡检单号, 单号名, 巡检日期, 受检部门, 巡检员, 巡检项目, 机型1, 机型2, 异常描述及处理意见, 部门处理意见, "
            "验证结果, 验证日期, 链接名 AS 原件文件 FROM %s质量巡检记录%s ORDER BY 巡检日期 DESC, ID DESC"
            % (top(a), NUVO, join(_patrol_where(a))))


def _patrol_summary(a):
    w = dates(a, "巡检日期", 365) + like(["受检部门"], a.dept)
    return ("SELECT %s%s AS 月份, 受检部门, COUNT(*) AS 巡检次数, "
            "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(异常描述及处理意见, ''))) <> '' THEN 1 ELSE 0 END) AS 发现问题次数, "
            "SUM(CASE WHEN LTRIM(RTRIM(ISNULL(验证结果, ''))) <> '' THEN 1 ELSE 0 END) AS 已验证次数 "
            "FROM %s质量巡检记录%s GROUP BY %s, 受检部门 ORDER BY 月份 DESC, 受检部门"
            % (top(a), month_of("巡检日期"), NUVO, join(w), month_of("巡检日期")))


def _num(col):
    """文本里存的百分数 → 数值（不是数字就空；避免 SQL Server ISNUMERIC 误判）"""
    return "CAST(CASE WHEN %s THEN %s ELSE NULL END AS decimal(18,2))" % (_is_safe_num(col), _clean_num_expr(col))


def _quality_trend(a):
    w = []
    if a.month:
        y, m = _ym(a.month)
        w.append("ISNULL(i.月份, q.月份) = '%04d-%02d'" % (y, m))
    if a.year:
        w.append("LEFT(ISNULL(i.月份, q.月份), 4) = '%04d'" % _year(a.year))
    return ("SELECT %sISNULL(i.月份, q.月份) AS 月份, %s AS IQC批次合格率, %s AS IQC标准, %s AS ROHS合格率, %s AS ROHS标准, "
            "%s AS 回用率, %s AS 回用率标准, q.QA合格率, q.QA标准, q.QA全检合格率, q.QA包装抽检合格率 "
            "FROM (SELECT 月份, 批次合格率, IQC标准, ROHS合格率, R标准, 回用率, 回用率标准 FROM %sIQC月份表 WHERE 类型 = N'2') i "
            "FULL JOIN (SELECT 月份, QA合格率, QA标准, QA全检合格率, QA包装抽检合格率 FROM %sIQC月份表 WHERE 类型 = N'3') q "
            "ON q.月份 = i.月份%s ORDER BY 月份 DESC"
            % (top(a), _num("i.批次合格率"), _num("i.IQC标准"), _num("i.ROHS合格率"), _num("i.R标准"), _num("i.回用率"),
               _num("i.回用率标准"), NUVO, NUVO, join(w)))


def _routine_tests(a):
    w = (dates(a, "试验日期") + like(["编号", "型号", "产品序列号", "CAST(最终测评 AS nvarchar(2000))"], a.kw) + like(["型号"], a.model)
         + like(["试验结果"], a.status) + like(["试验人", "审核人"], a.dept))
    return ("SELECT %s编号, 试验日期, 型号, 数量, LTRIM(RTRIM(CAST(产品序列号 AS nvarchar(500)))) AS 产品序列号, 高温, 低温, 振动, 跌落, "
            "试验时间, 试验结果, LTRIM(RTRIM(CAST(最终测评 AS nvarchar(1000)))) AS 最终测评, 试验人, 审核人, "
            "CAST(NULL AS nvarchar(200)) AS 报告文件 FROM %s例行试验%s ORDER BY 试验日期 DESC, id DESC"
            % (top(a), NUVO, join(w)))      # 报告文件 由 qms_query 按服务器 例行试验 文件夹里的实际文件名填


# ---------------------------------------------------------------- 主库：供应商 / 物料 / 文件 / 仪器
def _supplier(a):
    code_c = _clean_crlf("供应商编号")
    name_c = _clean_crlf("供应商名称")
    w = (like([code_c, name_c, "材料", "分管", "主要产品"], a.kw) + like([name_c, code_c], a.supplier)
         + like(["分类等级"], a.type))
    return ("SELECT %sid, %s AS 供应商编号, %s AS 供应商名称, 材料, 分管, 分类等级, 入选时间, 主要产品, 厂家属性, 停用 FROM %s供应商表%s "
            "ORDER BY 停用, %s" % (top(a), code_c, name_c, NUVO, join(w), name_c))


def _item(a):
    name_c = _clean_crlf("供应商名称")
    w = (like(["物料编码", "物料名称", "型号规格", name_c, "机型", "图号"], a.kw) + like([name_c], a.supplier)
         + like(["物料名称", "型号规格", "机型"], a.model) + like(["分类", "类别名称"], a.type) + like(["状态"], a.status))
    if a.item:
        w.append("物料编码 LIKE %s" % esc(a.item + "%"))
    return ("SELECT %s物料编码, 物料名称, 型号规格, %s AS 供应商名称, 分类, 类别名称, 计量单位, 图号, 机型, 状态, 停用 "
            "FROM %s商品表%s ORDER BY 物料编码" % (top(a), name_c, NUVO, join(w)))


def _item_iqc(a):
    w = (dates(a, "送货日期") + like(["物料编码", "物料名", "型号规格", "供应商名", "检验记录"], a.kw)
         + like(["供应商名"], a.supplier) + like(["检验结果"], a.status))
    if a.item:
        w.append("物料编码 LIKE %s" % esc(a.item + "%"))
    return ("SELECT %s检验记录, 送货日期, 送货单号, 订单号, 物料编码, 物料名, 型号规格, 供应商名, 数量, 合格数, 不合格数, "
            "检验结果, RoHS结论, 不合格处理, 检验人员 FROM %s检验单%s ORDER BY 送货日期 DESC, id DESC" % (top(a), NUVO, join(w)))


def _supplier_eval(a):
    w = ym_filter(a, "月份") + like(["供应商名称"], a.supplier) + like(["供应商名称", "综合评定", "质量状况"], a.kw) + like(["综合评定"], a.status)
    return ("SELECT %s月份, 供应商名称, 总批次, 入库批, 不合格批, 来料总数, 合格数, 来料不合格, 物料报废, 质量反馈, 过程退货, 退货批, 回用批, "
            "来料合格率, 使用合格率, 反馈回复率, 质量状况, 交付情况, 服务情况, 综合得分, 综合评定 FROM %s月度统计%s ORDER BY 月份 DESC, 供应商名称"
            % (top(a), NUVO, join(w)))


def _supplier_eval_annual(a):
    w = ym_filter(a, "年份") + like(["供应商名称"], a.supplier) + like(["供应商名称", "综合评定", "质量状况"], a.kw) + like(["综合评定"], a.status)
    return ("SELECT %s年份, 供应商名称, 总批次, 入库批, 不合格批, 来料总数, 合格数, 来料不合格, 物料报废, 质量反馈, 过程退货, 退货批, 回用批, "
            "来料合格率, 使用合格率, 反馈回复率, 质量状况, 交付情况, 服务情况, 综合得分, 综合评定 FROM %s年度统计%s ORDER BY 年份 DESC, 供应商名称"
            % (top(a), NUVO, join(w)))


def _supplier_rating(a):
    w = like(["供应商编号", "供应商名称", "物料名称"], a.kw) + like(["供应商名称"], a.supplier) + like(["综合评定"], a.status)
    return ("SELECT %s供应商编号, 供应商名称, 物料名称, 来料质量, 报废状况, 质量反馈, 到货及时性, 售后服务, 累计评定, 综合评定, 采购部, 质量部, 批准人 "
            "FROM %s综合评定表%s ORDER BY 供应商名称" % (top(a), NUVO, join(w)))


def _doc_list(a):
    w = (dates(a, "发放日期") + like(["文件编号", "文件名称", "分类", "领用部门", "领用人", "拟制", "审核", "批准", "所属"], a.kw)
         + like(["领用部门"], a.dept) + like(["分类"], a.type))
    return ("SELECT %s文件ID, 文件编号, 文件名称, 版本号, 分类, 领用部门, 领用人, 发放日期, 发放编号, 拟制, 审核, 批准, 有效性, 受控, 作废, 收回 "
            "FROM %s文件表%s ORDER BY 发放日期 DESC, 文件ID DESC" % (top(a), NUVO, join(w)))


def _instrument(a):
    w = (like(["仪器编号", "仪器名称", "仪器型号", "使用人", "使用部门", "使用地点", "生产厂家"], a.kw)
         + like(["使用部门"], a.dept) + like(["仪器名称", "仪器型号"], a.model) + like(["状态"], a.status) + like(["类别"], a.type))
    return ("SELECT %s仪器id, 仪器编号, 仪器名称, 仪器型号, 类别, 使用人, 使用部门, 使用地点, 状态, 本次计量, 到期日, 生产厂家, 停用, 报废 "
            "FROM %s仪器表%s ORDER BY 仪器id" % (top(a), NUVO, join(w)))


# ---------------------------------------------------------------- 主库：历史档案（已停写）
def _scrap_where(a):
    return (dates(a, "报废日期") + like(["物料编码", "物料名称", "型号规格", "供应商名称", "缺陷说明", "采购人员"], a.kw)
            + like(["供应商名称"], a.supplier) + like(["物料名称", "型号规格"], a.model) + eq("物料编码", a.item)
            + like(["物料类型"], a.type))


def _scrap_records(a):
    return ("SELECT %s报废ID, 报废日期, 物料编码, 物料名称, 型号规格, 供应商名称, 物料类型, 总报废数, 来料不良, 车间损坏, 原因不明, 缺陷说明, 采购人员 "
            "FROM %s报废表%s ORDER BY 报废日期 DESC, 报废ID DESC" % (top(a), NUVO, join(_scrap_where(a))))


def _scrap_supplier(a):
    w = (dates(a, "报废日期") + like(["供应商名称", "物料名称", "物料编码"], a.kw) + like(["供应商名称"], a.supplier) + eq("物料编码", a.item))
    return ("SELECT %s供应商名称, COUNT(*) AS 记录数, SUM(ISNULL(总报废数, 0)) AS 总报废数, SUM(ISNULL(来料不良, 0)) AS 来料不良, "
            "SUM(ISNULL(车间损坏, 0)) AS 车间损坏, SUM(ISNULL(原因不明, 0)) AS 原因不明 FROM %s报废表%s GROUP BY 供应商名称 ORDER BY 总报废数 DESC"
            % (top(a), NUVO, join(w)))


def _scrap_month(a):
    w = dates(a, "报废日期") + like(["供应商名称"], a.supplier) + eq("物料编码", a.item)
    return ("SELECT %s%s AS 月份, COUNT(*) AS 记录数, SUM(ISNULL(总报废数, 0)) AS 总报废数, SUM(ISNULL(来料不良, 0)) AS 来料不良, "
            "SUM(ISNULL(车间损坏, 0)) AS 车间损坏, SUM(ISNULL(原因不明, 0)) AS 原因不明 FROM %s报废表%s GROUP BY %s ORDER BY 月份 DESC"
            % (top(a), month_of("报废日期"), NUVO, join(w), month_of("报废日期")))


def _feedback_where(a):
    return (dates(a, "反馈日期") + like(["反馈编号", "反馈部门", "反馈人", "整机型号", "物料编码", "物料名称", "型号规格", "供应商", "存在缺陷"], a.kw)
            + like(["反馈部门"], a.dept) + like(["供应商"], a.supplier) + eq("物料编码", a.item)
            + like(["整机型号"], a.model) + like(["类别"], a.type))


def _feedback_records(a):
    return ("SELECT %s信息ID, 反馈编号, 反馈日期, 反馈部门, 反馈人, 整机型号, 物料编码, 物料名称, 型号规格, 供应商, 使用数量, 不良数, "
            "存在缺陷, 分析措施, 改进日期, 论证结果 FROM %s信息表%s ORDER BY 反馈日期 DESC, 信息ID DESC" % (top(a), NUVO, join(_feedback_where(a))))


def _feedback_stats(a):
    w = dates(a, "反馈日期") + like(["反馈部门"], a.dept) + like(["供应商"], a.supplier)
    return ("SELECT %s%s AS 月份, 反馈部门, COUNT(*) AS 反馈数 FROM %s信息表%s GROUP BY %s, 反馈部门 ORDER BY 月份 DESC, 反馈数 DESC"
            % (top(a), month_of("反馈日期"), NUVO, join(w), month_of("反馈日期")))


def _kpi(a):
    w = dates(a, "日期")
    return ("SELECT %sCONVERT(varchar(10), 日期, 120) AS 日期, 来料批, IQC合格批, IQC不合格批, 退货批, 回用批, ROHS测试批, ROHS合格批, "
            "QC检验批, QC合格批, QA检验批, QA合格批, 内部反馈, 外部反馈, 客户投诉, IQC合格率, ROHS合格率, QC合格率, QA合格率 "
            "FROM %s综合指标完成%s ORDER BY 日期 DESC" % (top(a), NUVO, join(w)))


# ---------------------------------------------------------------- 目录
P_DATE = "  --since/--until 日期  --month 月份  --year 年份"
P_KW = "  --kw 关键词"

q("qc_daily", "车间插件过程检验明细", "R_322", "三工段插件各工序每天的检验数量、不良数量、不良率（在用，按生产线/型号/检验单号查）",
  "--line 生产线  --model 型号  --kw 段落/型号/检验单号" + P_DATE, _qc_daily, db="kustom", table=KUST + "QC工序表", date_col="生产日期")
q("qc_month", "车间插件过程检验月度汇总", "R_322", "按月、按生产线汇总插件过程检验的检验数、不良数、合格率（在用）",
  "--line 生产线" + P_DATE, _qc_month, db="kustom")
q("qc_defect", "车间插件工序不良明细", "R_322", "按月、按生产线列出各工序的不良数量（只列有不良的工序）（在用）",
  "--line 生产线" + P_DATE, _qc_defect, db="kustom")
q("qc_schedule", "三工段插件排产看板", "R_322", "三工段插件每条生产线的排产槽位：计划生产型号、计划数、状态、完成数、实际产量（在用，实时）",
  "--line 生产线  --model 计划型号" + P_KW, _qc_schedule, db="kustom")
q("qc_inspectors", "车间检验员名录", "R_322", "各工段检验员的姓名、工种（在用）", "--line 工段" + P_KW, _qc_inspectors, db="kustom")
q("goal_progress", "质量目标完成情况", "R_914", "各部门/生产线质量目标的每月实际达成值，并判断是否达成（在用，默认最近 4 个月）",
  "--dept 部门  --line 生产线  --status 项目  --detail 带未达成原因和改进措施  --month 月份  --year 年份", _goal_progress, db="kustom")
q("goal_annual", "年度质量目标", "R_913", "年初分解到各部门/生产线的质量目标值、计算方法、考核频次", "--dept 部门  --year 年份" + P_KW,
  _goal_annual, db="kustom")

q("iqc_records", "来料检验记录", "R_312", "每批来料的检验结果：送货单、日期、物料、供应商、数量、合格/不合格、检验员（在用，每天在记；不给时间就列最新的）",
  "--kw 物料/供应商/单号/记录编号  --supplier 供应商  --item 物料编码  --model 型号  --status 检验结果  --type 不合格处理" + P_DATE,
  _iqc_records, table=NUVO + "检验单", date_col="送货日期")
q("iqc_reject", "来料不合格记录", "R_312", "来料检验判为不合格（或有不良数）的批次，含不合格内容",
  "同 来料检验记录" + P_DATE, _iqc_reject, table=NUVO + "检验单", date_col="送货日期")
q("iqc_supplier", "供应商到货质量汇总", "R_313", "按供应商汇总来料批次、合格批、不合格批、退货批、回用批、批次合格率",
  "--supplier 供应商  --item 物料编码  --model 型号" + P_KW + P_DATE, _iqc_supplier, table=NUVO + "检验单", date_col="送货日期")
q("iqc_buyer", "来料检验采购员统计", "R_312", "按采购员汇总其所管供应商的来料批次、合格批、不合格批、批次合格率",
  "--dept 采购员" + P_KW + P_DATE, _iqc_buyer, table=NUVO + "检验单", date_col="送货日期")
q("iqc_month", "来料检验月度汇总", "R_312", "按月汇总来料检验批次、合格批、不合格批、来料数、不合格数、退货批、回用批、批次合格率",
  "--supplier 供应商  --item 物料编码" + P_KW + "  --month 月份  --year 年份  --since/--until", _iqc_month, table=NUVO + "检验单", date_col="送货日期")
q("iqc_rohs", "ROHS 检验记录", "R_314", "来料 ROHS 测试记录及结论", "同 来料检验记录" + P_DATE, _iqc_rohs, table=NUVO + "ROHS录入", date_col="送货日期")
q("iqc_list", "IQC 记录清单", "R_312", "质量记录清单里登记的来料检验记录（记录编号、名称、保存期限）", P_KW + P_DATE, _iqc_list,
  table=NUVO + "IQC记录一览表", date_col="日期")
q("iqc_sheet", "来料检验单原文", "R_312", "打开某一份来料检验单的原始内容（抽样方案、每个检验项目的要求和检验情况、检验员、结论）。"
  "--kw 填记录编号（如 261126001.3）直接打开；填物料/供应商/单号等则打开符合条件的最新的那份，并列出其它几份供选择",
  "--kw 记录编号或关键词  --item 物料编码  --supplier 供应商" + P_DATE + "  --out 导出成 Excel", None, table=NUVO + "检验单", date_col="送货日期")
q("item_iqc", "物料来料检验历史", "R_24", "某个物料（按编码前缀）历次来料检验的结果", "--item 物料编码  --supplier 供应商" + P_KW + P_DATE,
  _item_iqc, table=NUVO + "检验单", date_col="送货日期")
q("item_track", "物料批次跟踪", "R_432", "物料每批到货的抽检、不良、判定、入库/回用/退货/报废数、来料 PPM、质量反馈与客户投诉",
  "--item 物料编码  --supplier 供应商  --model 型号" + P_KW + P_DATE + "  --status 判定结果", _item_track, table=NUVO + "数据汇总", date_col="日期")
q("reuse_records", "不合格品回用记录", "R_312", "来料不合格后让步回用的记录：缺陷、各部门意见、批准人",
  "--item 物料编码  --supplier 供应商" + P_KW + P_DATE, _reuse_records, table=NUVO + "回用记录", date_col="送货日期")
q("iqc_templates", "来料检验模板类别", "R_312", "各物料类别（电容、电阻、二极管、铁壳、支架、木箱、纸箱、PCB 板……）的来料检验模板清单：属于哪个物料大类、"
  "有没有建模板、每类有多少种物料；--type 指定物料大类（元器件类、结构件类、外协件类、紧固件类、包装类、印刷类、箱体类、辅料类、关键材料……）",
  "--kw 类别名  --type 物料大类  --out 导出成 Excel", None)
q("iqc_template", "来料检验模板", "R_312", "某个物料类别的来料检验要求：按外观 / 尺寸 / 电性能 / 材质等分类列出每个检验项目和抽样方案。"
  "给物料编码时按该物料的类别调出模板（要看某一批实际检验的结果，请用 来料检验单原文）",
  "--kw 类别名  --item 物料编码  --out 导出成 Excel", None)

q("qa_records", "QA 最终检验记录", "R_33", "整机出货前 QA 抽检的每份检验单：型号、订单、客户、送检/抽样/合格数、缺陷数、检验员、审核人（在用）",
  "--model 型号  --supplier 客户  --status 检验结果  --kw 检验编号/型号/订单号" + P_DATE, _qa_records, table=NUVO + "QA检验单", date_col="检验日期")
q("qa_month", "QA 检验月度汇总", "R_33", "按月汇总 QA 检验批数、送检数、抽样数、不合格数、批次合格率", "--model 型号" + P_DATE, _qa_month,
  table=NUVO + "QA检验单", date_col="检验日期")
q("qa_sheet", "QA 检验单原文", "R_33", "打开某一份 QA 检验单的原始内容（每个机型的检验要求就写在它的 QA 检验单里：每个检验项目及缺陷数、检验员、审核人）；"
  "要看某个机型的检验要求，用 --model 型号 打开该机型最新的一份",
  "--kw 检验编号或关键词  --model 型号" + P_DATE + "  --out 导出成 Excel", None, table=NUVO + "QA检验单", date_col="检验日期")

q("pf_records", "过程失效/修理记录", "R_422", "车间整机生产中发现的失效机：工段、机型、序列号、失效类别、故障现象、修理结果、复检结果（在用）",
  "--line 生产工段  --model 产品型号  --dept 班组  --status 失效类别  --type 修理结果  --kw 型号/订单号/序列号" + P_DATE, _pf_records,
  table=NUVO + "过程失效", date_col="生产日期")
q("pf_month", "过程失效月度汇总", "R_422", "按月、按生产工段汇总失效记录数、生产数、不合格数、失效率", "--line 生产工段  --model 型号" + P_DATE,
  _pf_month, table=NUVO + "过程失效", date_col="生产日期")
q("pf_cause", "过程失效原因统计", "R_422", "按月、按生产工段、按失效类别统计失效数", "--line 生产工段  --model 型号" + P_DATE, _pf_cause,
  table=NUVO + "过程失效", date_col="生产日期")
q("repair_records", "返修记录（历史）", "R_422", "2017 年 3 月以前的整机返修记录（之后不再单独登记，修理情况记在过程失效里）",
  "--line 生产工段  --model 型号" + P_KW + P_DATE, _repair_records, live=False, stopped="2017-03", table=NUVO + "返修记录", date_col="日期")

q("patrol_records", "生产现场巡检记录", "R_4", "现场巡检单：受检部门、巡检项目、异常描述及处理意见、验证结果（在用；原始表格在服务器的 巡检记录 文件夹）",
  "--dept 受检部门  --model 机型  --status 验证结果  --kw 巡检项目/单号" + P_DATE, _patrol_records, table=NUVO + "质量巡检记录", date_col="巡检日期",
  note=r"巡检单的原始表格在服务器的 \\ZLGL\N-质量管理\巡检记录 文件夹，按“原件文件”一列的名字打开。")
q("patrol_summary", "巡检月度汇总", "R_4", "按月、按受检部门汇总巡检次数、发现问题次数、已验证次数", "--dept 受检部门" + P_DATE, _patrol_summary,
  table=NUVO + "质量巡检记录", date_col="巡检日期")

q("quality_trend", "质量月度趋势（IQC/QA 合格率）", "R_55", "每月 IQC 批次合格率、ROHS 合格率、回用率、QA 合格率及对应的目标值",
  "  --month 月份  --year 年份", _quality_trend, table=NUVO + "IQC月份表", date_col=None)
q("routine_tests", "例行试验记录", "R_722", "新品/定期例行试验（高温、低温、振动、跌落）的条件、结果、最终测评、试验人、审核人（在用）",
  "--model 型号  --status 试验结果" + P_KW + P_DATE, _routine_tests, table=NUVO + "例行试验", date_col="试验日期",
  note=r"试验报告的 Word 原件在服务器的 \\ZLGL\N-质量管理\例行试验 文件夹，按“报告文件”一列的名字打开；写着“没有电子原件”的，服务器上没有对应的 Word 文件，只有这里的登记。")

q("supplier", "供应商资料", "R_622", "合格供应商名录：编号、名称、材料分类、分管采购、分类等级、主要产品", "--supplier 名称" + P_KW + "  --type 分类等级",
  _supplier, table=NUVO + "供应商表", date_col=None)
q("item", "物料清单", "R_23", "物料编码、名称、型号规格、供应商、分类", "--item 物料编码  --supplier 供应商" + P_KW + "  --type 分类",
  _item, table=NUVO + "商品表", date_col=None)
q("supplier_eval", "供应商月度评价", "R_623", "每月各供应商的来料批次、合格率、报废、反馈、退货及综合得分、综合评定（按月出，目前统计到 2025 年 12 月）",
  "--supplier 供应商  --month 月份  --year 年份  --status 综合评定" + P_KW, _supplier_eval, table=NUVO + "月度统计", date_col=None)
q("supplier_eval_annual", "供应商年度评价", "R_623", "每年各供应商的来料批次、合格率、报废、反馈及综合得分、综合评定", "--supplier 供应商  --year 年份" + P_KW,
  _supplier_eval_annual, table=NUVO + "年度统计", date_col=None)
q("supplier_rating", "供应商综合评定表（历史）", "R_623", "早年按物料做的供应商年度综合评定（已不再更新）", "--supplier 名称" + P_KW, _supplier_rating,
  live=False, stopped="早期", table=NUVO + "综合评定表", date_col=None)
q("doc_list", "体系文件发放记录", "R_615", "受控文件的编号、名称、版本、发放/领用部门、拟制审核批准", "--dept 领用部门" + P_KW + P_DATE,
  _doc_list, table=NUVO + "文件表", date_col="发放日期")
q("instrument", "仪器台账", "R_733", "仪器名称型号、编号、使用人/部门、状态、计量与到期日", "--dept 使用部门" + P_KW + "  --status 状态  --type 类别",
  _instrument, table=NUVO + "仪器表", date_col=None)

q("scrap_records", "物料报废记录（历史）", "R_412", "2020 年 3 月以前的物料报废记录",
  "--item 物料编码  --supplier 供应商" + P_KW + P_DATE, _scrap_records, live=False, stopped="2020-03", table=NUVO + "报废表", date_col="报废日期")
q("scrap_supplier", "物料报废厂家统计（历史）", "R_412", "按供应商汇总报废数、来料不良、车间损坏（2020 年 3 月以前）",
  "--item 物料编码  --supplier 供应商" + P_KW + P_DATE, _scrap_supplier, live=False, stopped="2020-03", table=NUVO + "报废表", date_col="报废日期")
q("scrap_month", "物料报废月度统计（历史）", "R_412", "按月汇总报废数（2020 年 3 月以前）", "--item 物料编码" + P_DATE, _scrap_month,
  live=False, stopped="2020-03", table=NUVO + "报废表", date_col="报废日期")
q("feedback_records", "质量反馈记录（历史）", "R_52", "2022 年 8 月以前的质量信息反馈及处理", "--dept 反馈部门  --supplier 供应商" + P_KW + P_DATE,
  _feedback_records, live=False, stopped="2022-08", table=NUVO + "信息表", date_col="反馈日期")
q("feedback_stats", "质量反馈统计（历史）", "R_52", "按月、按反馈部门统计反馈数（2022 年 8 月以前）", "--dept 反馈部门" + P_DATE, _feedback_stats,
  live=False, stopped="2022-08", table=NUVO + "信息表", date_col="反馈日期")
q("kpi", "月度质量指标（历史）", "R_55", "2017 年 12 月以前的月度质量指标完成值（IQC/QC/QA 合格率、反馈、投诉）", P_DATE, _kpi,
  live=False, stopped="2017-12", table=NUVO + "综合指标完成", date_col="日期")
q("customer_inspection", "客户验货记录（历史）", "R_811", "客户/验货公司来厂验货的记录", "--model 型号  --status 检验结果" + P_KW + P_DATE,
  _customer_inspection, db="kustom", live=False, stopped="历史", table=KUST + "客检记录", date_col="检验日期")
q("nc_records", "不符合项记录（历史）", "R_812", "体系内审/外审的不符合项及纠正措施", "--dept 受检部门" + P_KW + P_DATE, _nc_records,
  db="kustom", live=False, stopped="历史", table=KUST + "不符合记录", date_col="检查日期")
q("monthly_report", "月度质量报告目录（历史）", "R_58", "月度质量分析报告的归档目录", "  --year 年份" + P_KW, _monthly_report,
  db="kustom", live=False, stopped="历史", table=KUST + "月度质量报告", date_col=None)

GROUPS = [
    ("车间插件检验（在用）", ["qc_daily", "qc_month", "qc_defect", "qc_schedule", "qc_inspectors"]),
    ("质量目标（在用）", ["goal_progress", "goal_annual"]),
    ("来料检验（在用，每天在记）", ["iqc_records", "iqc_reject", "iqc_sheet", "iqc_templates", "iqc_template", "iqc_supplier", "iqc_buyer",
                                "iqc_month", "iqc_rohs", "iqc_list", "item_iqc", "item_track", "reuse_records"]),
    ("QA 最终检验（在用）", ["qa_records", "qa_month", "qa_sheet"]),
    ("过程失效 / 修理", ["pf_records", "pf_month", "pf_cause", "repair_records"]),
    ("生产现场巡检（在用）", ["patrol_records", "patrol_summary"]),
    ("质量趋势 / 例行试验", ["quality_trend", "routine_tests"]),
    ("供应商 / 物料", ["supplier", "item", "supplier_eval", "supplier_eval_annual", "supplier_rating"]),
    ("体系文件 / 仪器", ["doc_list", "instrument"]),
    ("历史档案（已停止登记，仅供追溯）", ["scrap_records", "scrap_supplier", "scrap_month", "feedback_records", "feedback_stats", "kpi",
                                   "customer_inspection", "nc_records", "monthly_report"]),
]


def catalog_text():
    out = ["质量系统可查内容（key → 名称：说明）"]
    for title, keys in GROUPS:
        out.append("")
        out.append("【%s】" % title)
        for k in keys:
            d = QUERIES[k]
            tail = "" if d["live"] else ("［历史数据，止于 %s］" % d["stopped"] if re.search(r"\d", d["stopped"] or "") else "［历史数据，已停止登记］")
            out.append("- %s → %s：%s%s" % (k, d["name"], d["desc"], tail))
            out.append("    参数:%s" % d["params"])
    out.append("")
    out.append("通用：--limit 行数（默认 200，上限 2000）  --out 文件名 导出 Excel/CSV（最多 5 万行）  日期写法 2026-11-26；月份 2026-11")
    return "\n".join(out)
