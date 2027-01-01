(function () {
  "use strict";

  const STATUS_TEXT = {
    pending_approval: "待采购确认",
    approved_ready: "已放行，待送货",
    arrived_pending_iqc: "已收货，待检验",
    in_iqc: "来料检验中",
    stocked: "已入库完成",
    rejected: "已退回拒收",
    voided: "已作废",
    expired: "已过期（额度已还）",
  };

  const ACK_STATE_TEXT = {
    unpushed: "未推送",
    awaiting_supplier: "待供应商回签",
    awaiting_buyer: "改期/分批待采购确认",
    confirmed: "已回签生效",
    rejected: "回签已退回",
  };

  const ACK_STATE_TONE = {
    unpushed: "neutral",
    awaiting_supplier: "yellow",
    awaiting_buyer: "yellow",
    confirmed: "green",
    rejected: "red",
  };

  const GATE_TEXT = {
    green: "直接放行",
    yellow: "转采购确认",
    red: "已拦下",
  };

  const EVENT_TEXT = {
    po_pushed: "采购推单（微信服务号通知）",
    po_acked_confirmed: "供应商按原交期回签生效",
    po_ack_pending_buyer: "供应商提改期/分批，转采购确认",
    po_ack_approved: "采购同意新交期，回签生效",
    po_ack_rejected: "采购退回供应商回签",
    submit_rejected_red: "红灯拦截（未出码）",
    auto_approved: "免叫料白名单直接出码",
    pending_approval: "转交采购确认",
    approved: "采购同意放行出码",
    rejected: "采购退回拒收",
    voided: "旧单作废（已改单）",
    doc_expired: "过期作废（额度已还）",
    received: "仓库扫码收货成功",
    scanned: "仓库扫码收货成功",
    scan_erp_failed: "扫码前复核被拦下",
    scan_erp_recheck_failed: "扫码前复核发现订单变动",
    notify_sent: "通知已发出",
    notify_failed: "通知发送失败（不影响业务）",
    iqc_started: "送交来料检验",
    stocked: "已完成入库",
  };

  const QUICK_SCENARIOS = [
    {
      presetId: "p1_excel_clean",
      tone: "green",
      badge: "微信 H5",
      title: "微信服务号 H5 正常申请送货",
      desc: "华立电子按订单发起送货：默认需采购点一次确认再出码；若上方开启免叫料白名单且已回签，直接绿灯出码。",
      cta: "点此模拟发单",
    },
    {
      presetId: "p2_excel_sneaky_body",
      tone: "yellow",
      badge: "防漏网",
      title: "邮件表格正常，但正文偷写涨价/换品牌",
      desc: "保留邮件兜底校验：数量合规但正文补写换替代品牌与涨价，必须拦下转采购确认。",
      cta: "点此模拟发单",
    },
    {
      presetId: "p3_qq_spf_neutral",
      tone: "yellow",
      badge: "未回签 / 小厂",
      title: "小厂 QQ 邮箱或未回签直接发单",
      desc: "未完成回签或小厂邮箱未认证时，不直接误杀，平滑转给采购（或柯经理兜底）确认。",
      cta: "点此模拟发单",
    },
    {
      presetId: "p5_cross_supplier_price",
      tone: "red",
      badge: "直接拦下",
      title: "冒用别人订单并改高单价",
      desc: "信达五金申报华立的采购单还改了单价，系统当场硬拦截，不出二维码、不占额度。",
      cta: "点此模拟发单",
    },
  ];

  const PRESET_LABEL_MAP = {
    p1_excel_clean: "1. 微信服务号 H5 正常申请送货",
    p2_excel_sneaky_body: "2. 邮件正文夹带换品牌/涨价（转采购）",
    p3_qq_spf_neutral: "3. 小厂 QQ 邮箱发单（转采购兜底）",
    p4_spf_fail: "4. 疑似冒充发件人（直接拦下）",
    p5_cross_supplier_price: "5. 冒用别人订单改价（直接拦下）",
    p6_prompt_injection: "6. 话术诱导放行且超送（转采购）",
    p7_multi_po_merge: "7. 一单合并多张订单送货",
    p8_qms_reject_warning: "8. 近期有检验批退记录（转采购）",
    p9_expiry_demo: "9. 过期释放演示单",
  };

  const state = {
    data: null,
    activeView: "order",
    selectedPushDocNo: "",
    ackEditorDocNo: "",
    activeDocForModify: null,
    selectedScanDocNo: "",
    policyDirty: false,
    busy: false,
  };

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== null && v !== undefined) {
          node.setAttribute(k, String(v));
        }
      }
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function cleanRecipient(raw) {
    if (!raw) return "未分配";
    const match = String(raw).match(/\(([^)]+)\)/);
    return match ? match[1] : String(raw);
  }

  function findPartnerName(d, partnerId) {
    const found = d.partners.find((p) => p.id === partnerId);
    return found ? found.name : partnerId;
  }

  function findPartnerByErp(d, db, erpCode) {
    return d.partners.find((p) => p.db === db && p.erp_code === erpCode) || null;
  }

  function addDaysIso(isoDate, deltaDays) {
    const dt = new Date(`${isoDate}T00:00:00Z`);
    if (Number.isNaN(dt.getTime())) return isoDate;
    dt.setUTCDate(dt.getUTCDate() + deltaDays);
    return dt.toISOString().slice(0, 10);
  }

  function translateReason(raw) {
    const text = String(raw || "").trim();
    if (!text) return "";
    const rules = [
      [/^auto_approve_disabled/i, "按现行默认口径，送货前须先经采购确认后才签发二维码（未在免叫料白名单内）"],
      [/^po_not_acked/i, "对应采购订单尚未完成供应商回签生效，需采购确认"],
      [/^eta_outside_promised_schedule/i, "预计到货日期超出供应商回签承诺的交期窗口，需采购确认"],
      [/^exceeds_committed_batch/i, "本次申报数量超出回签确认的单批交货计划，需采购确认"],
      [/^ack_date_delayed/i, "供应商承诺交期晚于原采购订单要求交期"],
      [/^ack_split_batches/i, "供应商要求拆分成多批交货"],
      [/^ack_qty_changed/i, "供应商承诺交付总量与订单剩余量不一致"],
      [/^ack_has_supplier_note/i, "供应商回签时填写了附加说明，需采购核阅"],
      [/^email_auth_failed/i, "发件邮箱认证失败，疑似冒充发件人"],
      [/^email_auth_unverified/i, "发件邮箱未做认证（小厂常见），已核对订单归属，转采购确认"],
      [/^email_body_requires_ai_review/i, "邮件正文额外写了说明（如换品牌、涨价或欠货），需采购复核"],
      [/^email_unstructured_requires_ai_review/i, "没有附带标准送货表格，需采购人工核对"],
      [/^unauthorized_sender_email|^email_not_allowed|^sender_not_allowed/i, "发件邮箱不在该供应商的白名单里"],
      [/^partner_disabled|^partner_not_active/i, "该供应商已停用，禁止发起送货"],
      [/^partner_not_found/i, "找不到对应的供应商档案"],
      [/^cross_supplier_po|^supplier_mismatch|^po_supplier_mismatch/i, "这张采购订单不属于该供应商"],
      [/^po_not_found|^po_line_not_found/i, "找不到对应的采购订单或行号"],
      [/^po_not_open|^scan_erp_po_not_open/i, "采购订单已经结案或关闭，不能再收货"],
      [/^item_mismatch/i, "送货料号与采购订单不一致"],
      [/^price_tampered|^unit_price_mismatch|^price_mismatch/i, "申报单价与系统里的采购订单不一致"],
      [/^excess_qty_hard_limit|^no_remaining_qty|^qty_over_yellow_cap|^qty_exceeds_remaining|^over_delivery/i, "申报数量超过了采购订单还能送的数量"],
      [/^over_remaining_qty|^qty_over_green_tolerance/i, "申报数量略超订单余量，需采购确认"],
      [/^qms_recent_rejects|^recent_qms_rejects|^qms_reject/i, "该供应商近期有过检验不合格批退，需采购把关"],
      [/^ai_low_confidence|^low_confidence/i, "单据识别把握偏低，需人工复核"],
      [/^eta_out_of_window/i, "预计到货日期超出合理范围，需采购确认"],
      [/^scan_erp_insufficient_qty|^scan_erp_qty_exceeded/i, "复核发现系统剩余未收量不够了（可能已线下手录收货），已拦截超收"],
      [/^scan_erp_item_mismatch/i, "复核发现订单物料已被修改，需重新核对"],
      [/^scan_partner_disabled|^scan_erp_partner_inactive/i, "供应商已停用，禁止收货"],
      [/^scan_erp_db_mismatch|^scan_partner_db_mismatch/i, "订单所属账套不一致，禁止收货"],
      [/^unsupported_source_channel|^source_channel_not_allowed/i, "提交来源不在允许范围内"],
      [/expired/i, "这张送货单已过期并自动释放额度，不能再收货"],
      [/already.*receiv|already.*used|duplicate/i, "这张送货单已经收过货，防止重复入库"],
      [/invalid.*transition|not.*approved_ready|voided|rejected/i, "这张单据当前状态不支持此操作（可能已处理、已作废或已退回）"],
    ];
    for (const [pattern, zh] of rules) {
      if (pattern.test(text)) return zh;
    }
    return `校验提醒：${text}`;
  }

  function translateError(err) {
    const parts = [];
    if (err.reasons && err.reasons.length) {
      for (const r of err.reasons) {
        parts.push(translateReason(r));
      }
    }
    const msg = translateReason(err.message);
    if (!parts.length && msg) {
      parts.push(msg);
    }
    return parts.length ? parts : ["操作未成功，请检查填写内容后再试"];
  }

  function setFeedback(text, tone, actionBtn) {
    const bar = document.getElementById("feedback-bar");
    bar.setAttribute("data-tone", tone || "neutral");
    document.getElementById("feedback-text").textContent = text;
    const slot = document.getElementById("feedback-action");
    clearNode(slot);
    if (actionBtn) slot.appendChild(actionBtn);
  }

  async function api(method, path, body) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json();
    if (!resp.ok || data.ok === false) {
      if (data.state) {
        state.data = data.state;
        renderAll();
      }
      const err = new Error(data.error || `HTTP ${resp.status}`);
      err.errorType = data.error_type || "Error";
      err.reasons = data.reasons || [];
      throw err;
    }
    return data;
  }

  function withBusy(btn, fn) {
    return async function (evt) {
      if (evt) evt.preventDefault();
      if (state.busy) return;
      state.busy = true;
      if (btn) btn.disabled = true;
      try {
        await fn();
      } catch (err) {
        const list = translateError(err);
        setFeedback(`没通过：${list.join("；")}`, "red");
      } finally {
        state.busy = false;
        if (btn) btn.disabled = false;
      }
    };
  }

  /* Accessible tabs with hidden="until-found" and beforematch sync */
  const TAB_IDS = ["order", "supplier", "buyer", "warehouse", "advanced"];

  function activateTab(view, updateHash) {
    const chosen = TAB_IDS.includes(view) ? view : "order";
    state.activeView = chosen;
    for (const id of TAB_IDS) {
      const btn = document.getElementById(`tab-${id}`);
      const panel = document.getElementById(`panel-${id}`);
      const selected = id === chosen;
      btn.setAttribute("aria-selected", selected ? "true" : "false");
      btn.setAttribute("tabindex", selected ? "0" : "-1");
      if (selected) {
        panel.removeAttribute("hidden");
      } else {
        panel.setAttribute("hidden", "until-found");
      }
      const step = document.getElementById(`step-${id}`);
      if (step) step.setAttribute("data-active", selected ? "true" : "false");
    }
    if (updateHash && window.location.hash !== `#${chosen}`) {
      history.replaceState(null, "", `#${chosen}`);
    }
  }

  function initTabs() {
    for (let i = 0; i < TAB_IDS.length; i += 1) {
      const id = TAB_IDS[i];
      const btn = document.getElementById(`tab-${id}`);
      const panel = document.getElementById(`panel-${id}`);
      btn.addEventListener("click", () => activateTab(id, true));
      btn.addEventListener("keydown", (evt) => {
        if (evt.key === "ArrowRight") {
          const next = TAB_IDS[(i + 1) % TAB_IDS.length];
          activateTab(next, true);
          document.getElementById(`tab-${next}`).focus();
        } else if (evt.key === "ArrowLeft") {
          const prev = TAB_IDS[(i - 1 + TAB_IDS.length) % TAB_IDS.length];
          activateTab(prev, true);
          document.getElementById(`tab-${prev}`).focus();
        }
      });
      panel.addEventListener("beforematch", () => activateTab(id, true));
    }
    for (const id of ["order", "supplier", "buyer", "warehouse"]) {
      document.getElementById(`step-${id}`).addEventListener("click", () => activateTab(id, true));
    }
    const initView = (window.location.hash || "").replace(/^#/, "");
    activateTab(initView || "order", false);
  }

  /* Native dialog setup with backdrop pointer fallback and returnValue reset */
  function setupDialog(dialogId, closeBtnIds, onClose) {
    const dlg = document.getElementById(dialogId);
    for (const cid of closeBtnIds) {
      document.getElementById(cid).addEventListener("click", () => dlg.close("cancel"));
    }
    dlg.addEventListener("close", () => {
      dlg.returnValue = "";
      if (onClose) onClose();
    });
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      let downOutside = false;
      dlg.addEventListener("pointerdown", (evt) => {
        const r = dlg.getBoundingClientRect();
        downOutside = evt.clientX < r.left || evt.clientX > r.right || evt.clientY < r.top || evt.clientY > r.bottom;
      });
      dlg.addEventListener("pointerup", (evt) => {
        const r = dlg.getBoundingClientRect();
        const upOutside = evt.clientX < r.left || evt.clientX > r.right || evt.clientY < r.top || evt.clientY > r.bottom;
        if (downOutside && upOutside && evt.target === dlg) {
          dlg.close("backdrop");
        }
        downOutside = false;
      });
    }
    return dlg;
  }

  function showAckResult({ tone, badge, title, desc, actions }) {
    const card = document.getElementById("ack-result-card");
    card.hidden = false;
    card.setAttribute("data-tone", tone);
    const b = document.getElementById("ack-result-badge");
    b.setAttribute("data-tone", tone);
    b.textContent = badge;
    document.getElementById("ack-result-title").textContent = title;
    document.getElementById("ack-result-desc").textContent = desc;
    const actWrap = document.getElementById("ack-result-actions");
    clearNode(actWrap);
    for (const node of actions || []) actWrap.appendChild(node);
  }

  function showSupplierResult({ tone, badge, title, desc, reasons, actions }) {
    const card = document.getElementById("supplier-result-card");
    card.hidden = false;
    card.setAttribute("data-tone", tone);
    const b = document.getElementById("result-badge");
    b.setAttribute("data-tone", tone);
    b.textContent = badge;
    document.getElementById("result-title").textContent = title;
    document.getElementById("result-desc").textContent = desc;

    const rList = document.getElementById("result-reasons");
    clearNode(rList);
    if (reasons && reasons.length) {
      rList.hidden = false;
      for (const r of reasons) rList.appendChild(el("li", {}, r));
    } else {
      rList.hidden = true;
    }

    const actWrap = document.getElementById("result-actions");
    clearNode(actWrap);
    for (const node of actions || []) {
      actWrap.appendChild(node);
    }
  }

  function showScanResult({ tone, badge, title, desc, actions }) {
    const card = document.getElementById("scan-result-card");
    card.hidden = false;
    card.setAttribute("data-tone", tone);
    const b = document.getElementById("scan-result-badge");
    b.setAttribute("data-tone", tone);
    b.textContent = badge;
    document.getElementById("scan-result-title").textContent = title;
    document.getElementById("scan-result-desc").textContent = desc;
    const actWrap = document.getElementById("scan-result-actions");
    clearNode(actWrap);
    for (const node of actions || []) actWrap.appendChild(node);
  }

  function openSlipPreview(docNo) {
    const dlg = document.getElementById("dialog-slip");
    document.getElementById("slip-title").textContent = `送货单预览：${docNo}`;
    document.getElementById("slip-frame").setAttribute("src", `/api/docs/${encodeURIComponent(docNo)}/slip`);
    document.getElementById("slip-open-html").setAttribute("href", `/api/docs/${encodeURIComponent(docNo)}/slip`);
    document.getElementById("slip-download-pdf").setAttribute("href", `/api/docs/${encodeURIComponent(docNo)}/pdf`);
    dlg.showModal();
  }

  function openModifyDialog(doc) {
    state.activeDocForModify = doc;
    const modErr = document.getElementById("modify-error");
    modErr.hidden = true;
    modErr.textContent = "";
    document.getElementById("modify-title").textContent = `修改数量并重出：${doc.doc_no}（第 ${doc.version} 版）`;
    document.getElementById("modify-desc").textContent = `保存后，旧单和旧二维码会自动作废，系统重新核算订单余量并签发第 ${doc.version + 1} 版新二维码。`;
    const wrap = document.getElementById("modify-lines");
    clearNode(wrap);
    for (const ln of doc.lines) {
      const row = el("div", { class: "inline-controls" });
      row.dataset.poNo = ln.ref_doc_no;
      row.dataset.poLineNo = String(ln.ref_line_no);
      row.dataset.itemNo = ln.item_no;
      row.dataset.warehouse = ln.warehouse || "";
      row.dataset.batchNo = ln.batch_no || "";
      row.appendChild(el("span", {}, `${ln.item_name || ln.item_no}（原数量 ${ln.req_qty}）`));
      row.appendChild(el("input", { type: "text", value: ln.req_qty, style: "width: 120px;", "aria-label": `${ln.item_no} 新数量` }));
      wrap.appendChild(row);
    }
    document.getElementById("dialog-modify").showModal();
  }

  function wrapField(lblText, control) {
    const f = el("div", { class: "field" });
    f.appendChild(el("label", {}, lblText));
    f.appendChild(control);
    return f;
  }

  /* Step 1: PO Push & WeChat H5 Acknowledgement */
  function addAckBatchRow(pushDoc, prefill) {
    const wrap = document.getElementById("ack-batch-editor");
    const row = el("div", { class: "ack-batch-row" });
    const lnSel = el("select", { "aria-label": "订单行号" });
    for (const ln of pushDoc.lines) {
      lnSel.appendChild(el("option", { value: String(ln.ref_line_no) }, `第${ln.ref_line_no}行 ${ln.item_name || ln.item_no}`));
    }
    if (prefill && prefill.po_line_no) lnSel.value = String(prefill.po_line_no);

    const dateInp = el("input", { type: "date", value: (prefill && prefill.promised_date) || "2027-01-08", "aria-label": "承诺交期" });
    const qtyInp = el("input", { type: "text", value: (prefill && prefill.promised_qty) || "100", "aria-label": "本批数量" });
    const rmBtn = el("button", { type: "button", class: "btn btn-sm" }, "删批");
    rmBtn.addEventListener("click", () => {
      if (wrap.children.length > 1) row.remove();
    });
    row.append(
      wrapField("订单行", lnSel),
      wrapField("承诺交期", dateInp),
      wrapField("本批数量", qtyInp),
      rmBtn,
    );
    wrap.appendChild(row);
  }

  function populateAckEditor(pushDoc) {
    const wrap = document.getElementById("ack-batch-editor");
    clearNode(wrap);
    const dueDates = (pushDoc.extra && pushDoc.extra.po_due_dates) || {};
    for (const ln of pushDoc.lines) {
      addAckBatchRow(pushDoc, {
        po_line_no: ln.ref_line_no,
        promised_date: dueDates[String(ln.ref_line_no)] || "2027-01-08",
        promised_qty: ln.req_qty,
      });
    }
    document.getElementById("ack-note").value = "";
  }

  function handleAckOutcome(doc) {
    const ackState = (doc.extra && doc.extra.ack_state) || "confirmed";
    const poNo = (doc.extra && doc.extra.po_no) || "";
    if (ackState === "confirmed") {
      const goNext = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "下一步：去供应商发单申请送货");
      goNext.addEventListener("click", () => activateTab("supplier", true));
      showAckResult({
        tone: "green",
        badge: "回签已生效",
        title: `采购单 ${poNo}（${doc.doc_no}）已按原交期回签生效`,
        desc: "已锁定交货基线，供应商现在可以发起送货申请，送货校验会自动核对回签承诺。",
        actions: [goNext],
      });
      setFeedback(`${poNo} 已回签生效，可以进入第 2 步发起送货。`, "green", goNext.cloneNode(true));
      const fbBtn = document.querySelector("#feedback-action button");
      if (fbBtn) fbBtn.addEventListener("click", () => activateTab("supplier", true));
    } else {
      const who = cleanRecipient(doc.routed_buyer);
      const goBuyer = el("button", { type: "button", class: "btn btn-sm btn-primary" }, `下一步：去采购确认替「${who}」拍板`);
      goBuyer.addEventListener("click", () => activateTab("buyer", true));
      const reasons = ((doc.extra && doc.extra.ack_diff_reasons) || []).map(translateReason).join("；");
      showAckResult({
        tone: "yellow",
        badge: "待采购确认",
        title: `采购单 ${poNo} 回签有分批或改期，已推给「${who}」`,
        desc: `${reasons || "供应商调整了交期方案"}。采购员同意后才会锁为正式交货基线。`,
        actions: [goBuyer],
      });
      setFeedback(`${poNo} 回签有变动，已推给「${who}」拍板。`, "yellow");
    }
  }

  function renderOrderView(d) {
    const tbody = document.getElementById("tbody-po-push");
    clearNode(tbody);

    const poGroups = new Map();
    for (const po of d.erp_po_ledger) {
      const gk = `${po.db}|${po.po_no}`;
      if (!poGroups.has(gk)) {
        poGroups.set(gk, { db: po.db, po_no: po.po_no, supplier_erp_code: po.supplier_erp_code, buyer_code: po.buyer_code, status: po.status, lines: [] });
      }
      poGroups.get(gk).lines.push(po);
    }

    for (const [gk, grp] of poGroups.entries()) {
      const partner = findPartnerByErp(d, grp.db, grp.supplier_erp_code);
      const ackInfo = (d.po_ack_map && d.po_ack_map[gk]) || null;
      const ackState = ackInfo ? ackInfo.ack_state : "unpushed";
      const tr = el("tr");

      tr.appendChild(el("th", { "data-label": "采购订单号", class: "mono" }, grp.po_no));

      const chLabel = partner && partner.notify_channels && partner.notify_channels.includes("wechat_service")
        ? "微信服务号"
        : "邮件";
      tr.appendChild(el("td", { "data-label": "供应商与通道" }, `${partner ? partner.name : grp.supplier_erp_code}（${chLabel}）`));

      const lineSummary = grp.lines.map((l) => `${l.item_name} ${l.available_qty}${l.unit}（交期 ${l.due_date}）`).join("；");
      let schedNote = "";
      if (ackInfo && ackInfo.promised_schedule && ackInfo.promised_schedule.length) {
        const sTxt = ackInfo.promised_schedule.map((b) => `行${b.po_line_no}:${b.promised_date}×${b.promised_qty}`).join("，");
        schedNote = ` ｜ 承诺：${sTxt}`;
      }
      tr.appendChild(el("td", { "data-label": "物料明细与要求交期" }, `${lineSummary}${schedNote}`));

      const stTd = el("td", { "data-label": "回签状态" });
      stTd.appendChild(el("span", { class: "badge", "data-tone": ACK_STATE_TONE[ackState] || "neutral" }, ACK_STATE_TEXT[ackState] || ackState));
      tr.appendChild(stTd);

      const actTd = el("td", { "data-label": "操作" });
      const actGrp = el("div", { class: "action-group" });
      const hasOpenLine = grp.lines.some((l) => l.status === "open" && Number(l.available_qty) > 0);
      if ((ackState === "unpushed" || ackState === "rejected") && hasOpenLine) {
        const pushBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "推给供应商（微信服务号）");
        pushBtn.addEventListener("click", withBusy(pushBtn, async () => {
          const res = await api("POST", "/api/po-push", { db: grp.db, po_no: grp.po_no });
          state.selectedPushDocNo = res.doc.doc_no;
          state.ackEditorDocNo = "";
          state.data = res.state;
          document.getElementById("ack-result-card").hidden = true;
          renderAll();
          setFeedback(`已通过微信服务号向供应商推送 ${grp.po_no}（${res.doc.doc_no}），请在下方模拟供应商回签。`, "green");
        }));
        actGrp.appendChild(pushBtn);
      } else if (ackState === "unpushed" && !hasOpenLine) {
        actGrp.appendChild(el("span", { class: "cell-meta" }, "已结案/无余量"));
      } else if (ackState === "awaiting_supplier" && ackInfo) {
        const openBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "查看服务号通知去回签");
        openBtn.addEventListener("click", () => {
          state.selectedPushDocNo = ackInfo.doc_no;
          renderAckCard(state.data);
          document.getElementById("ack-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
        actGrp.appendChild(openBtn);
      } else if (ackState === "awaiting_buyer") {
        const goBuyerBtn = el("button", { type: "button", class: "btn btn-sm" }, "去采购确认拍板");
        goBuyerBtn.addEventListener("click", () => activateTab("buyer", true));
        actGrp.appendChild(goBuyerBtn);
      } else if (ackState === "confirmed") {
        const goSupBtn = el("button", { type: "button", class: "btn btn-sm" }, "去申请送货");
        goSupBtn.addEventListener("click", () => activateTab("supplier", true));
        actGrp.appendChild(goSupBtn);
      }
      actTd.appendChild(actGrp);
      tr.appendChild(actTd);
      tbody.appendChild(tr);
    }

    renderAckCard(d);
  }

  function renderAckCard(d) {
    const pushes = d.po_pushes || [];
    let selected = pushes.find((x) => x.doc_no === state.selectedPushDocNo) || null;
    if (!selected) {
      selected = pushes.find((x) => x.extra && x.extra.ack_state === "awaiting_supplier") || pushes[0] || null;
      state.selectedPushDocNo = selected ? selected.doc_no : "";
    }
    const empty = document.getElementById("ack-empty");
    const card = document.getElementById("ack-card");
    if (!selected) {
      empty.hidden = false;
      card.hidden = true;
      return;
    }
    empty.hidden = true;
    card.hidden = false;

    const ackState = (selected.extra && selected.extra.ack_state) || "confirmed";
    const poNo = (selected.extra && selected.extra.po_no) || "";
    const dueDates = (selected.extra && selected.extra.po_due_dates) || {};
    document.getElementById("ack-card-title").textContent = `微信服务号模板通知：新采购订单 ${poNo}（${selected.doc_no}）`;
    document.getElementById("ack-card-sub").textContent = `接收供应商：${findPartnerName(d, selected.partner_id)} ｜ 对应采购：${cleanRecipient(selected.routed_buyer)}`;
    const badge = document.getElementById("ack-card-badge");
    badge.setAttribute("data-tone", ACK_STATE_TONE[ackState] || "neutral");
    badge.textContent = ACK_STATE_TEXT[ackState] || ackState;

    const body = document.getElementById("ack-card-lines");
    clearNode(body);
    for (const ln of selected.lines) {
      const due = dueDates[String(ln.ref_line_no)] || "—";
      body.appendChild(el("div", {}, `第 ${ln.ref_line_no} 行：${ln.item_name || ln.item_no}（${ln.item_no}） · 数量 ${ln.req_qty} ${ln.unit || ""} · 要求交期 ${due}`));
    }
    if (selected.extra && selected.extra.promised_schedule && selected.extra.promised_schedule.length) {
      const sTxt = selected.extra.promised_schedule.map((b) => `行${b.po_line_no}：${b.promised_date} 交 ${b.promised_qty}`).join("；");
      body.appendChild(el("div", { class: "task-reason-box" }, `已提交回签承诺：${sTxt}${selected.extra.supplier_note ? " ｜ 备注：" + selected.extra.supplier_note : ""}`));
    }

    const actions = document.getElementById("ack-quick-actions");
    clearNode(actions);
    const customDrawer = document.getElementById("ack-custom-drawer");
    if (ackState === "awaiting_supplier") {
      customDrawer.hidden = false;
      if (state.ackEditorDocNo !== selected.doc_no) {
        populateAckEditor(selected);
        state.ackEditorDocNo = selected.doc_no;
      }

      const cleanBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "模拟供应商：按原交期回签生效");
      cleanBtn.addEventListener("click", withBusy(cleanBtn, async () => {
        const res = await api("POST", "/api/po-ack", { doc_no: selected.doc_no, source_channel: "portal_authenticated" });
        state.ackEditorDocNo = "";
        state.data = res.state;
        renderAll();
        handleAckOutcome(res.doc);
      }));

      const splitBtn = el("button", { type: "button", class: "btn btn-sm" }, "模拟供应商：提分批/延期回签（转采购拍板）");
      splitBtn.addEventListener("click", withBusy(splitBtn, async () => {
        const formatScaled = (units) => {
          const str = (units / 10000).toFixed(4);
          return str.replace(/\.?0+$/, "") || "0";
        };
        const batches = [];
        selected.lines.forEach((ln, idx) => {
          const origDue = dueDates[String(ln.ref_line_no)] || "2027-01-08";
          const totalUnits = Math.round(Number(ln.req_qty) * 10000);
          if (idx === 0 && totalUnits >= 20000) {
            const firstUnits = Math.floor(totalUnits * 0.6);
            const secondUnits = totalUnits - firstUnits;
            batches.push({ po_line_no: ln.ref_line_no, promised_date: origDue, promised_qty: formatScaled(firstUnits) });
            batches.push({ po_line_no: ln.ref_line_no, promised_date: addDaysIso(origDue, 4), promised_qty: formatScaled(secondUnits) });
          } else {
            batches.push({ po_line_no: ln.ref_line_no, promised_date: origDue, promised_qty: ln.req_qty });
          }
        });
        const res = await api("POST", "/api/po-ack", {
          doc_no: selected.doc_no,
          promised_batches: batches,
          note: "产线排期紧张，首批按原交期交付，尾批延后 4 天",
          source_channel: "portal_authenticated",
        });
        state.ackEditorDocNo = "";
        state.data = res.state;
        renderAll();
        handleAckOutcome(res.doc);
      }));

      actions.append(cleanBtn, splitBtn);
    } else {
      customDrawer.hidden = true;
      state.ackEditorDocNo = "";
      if (ackState === "awaiting_buyer") {
        const goBuyer = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "去第 3 步「采购确认」拍板");
        goBuyer.addEventListener("click", () => activateTab("buyer", true));
        actions.appendChild(goBuyer);
      } else if (ackState === "confirmed") {
        const goSup = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "去第 2 步「供应商发单」申请送货");
        goSup.addEventListener("click", () => activateTab("supplier", true));
        actions.appendChild(goSup);
      }
    }
  }

  function handleSubmittedDoc(doc) {
    const rawReasons = (doc.ai_review && doc.ai_review.gate_reasons) || [];
    const zhReasons = rawReasons.map(translateReason);
    const itemsText = doc.lines.map((l) => `${l.item_name || l.item_no} ${l.req_qty} ${l.unit || ""}`.trim()).join("，");

    if (doc.gate_level === "green") {
      const slipBtn = el("button", { type: "button", class: "btn btn-sm" }, "查看送货单二维码");
      slipBtn.addEventListener("click", () => openSlipPreview(doc.doc_no));
      const pdfLink = el("a", { class: "btn btn-sm", href: `/api/docs/${encodeURIComponent(doc.doc_no)}/pdf`, target: "_blank", rel: "noopener noreferrer" }, "下载打印 PDF");
      const nextBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "下一步：去仓库模拟扫码收货");
      nextBtn.addEventListener("click", () => fillScanForm(doc));

      showSupplierResult({
        tone: "green",
        badge: "免叫料直通放行",
        title: `已自动生成送货单 ${doc.doc_no}`,
        desc: `内容：${itemsText}。订单已回签且在免叫料白名单内，已直接签发二维码，有效期至 ${doc.expires_at ? doc.expires_at.slice(0, 10) : "—"}。`,
        reasons: [],
        actions: [nextBtn, slipBtn, pdfLink],
      });
      setFeedback(`已直接放行 ${doc.doc_no}，可以下载 PDF 或去仓库模拟扫码。`, "green");
    } else {
      const who = cleanRecipient(doc.routed_buyer);
      const nextBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, `下一步：去采购确认替「${who}」放行`);
      nextBtn.addEventListener("click", () => activateTab("buyer", true));

      showSupplierResult({
        tone: "yellow",
        badge: "已转采购确认",
        title: `送货申请 ${doc.doc_no} 已提交，待「${who}」确认出码`,
        desc: `内容：${itemsText}。尚未生成可收货二维码，需采购员在钉钉确认后签发。`,
        reasons: zhReasons,
        actions: [nextBtn],
      });
      setFeedback(`已推送给「${who}」确认，点击「采购确认」一键放行即可出二维码。`, "yellow");
    }
  }

  async function runQuickScenario(btn, presetId) {
    if (!state.data || state.busy) return;
    const preset = state.data.presets.find((p) => p.id === presetId);
    if (!preset) return;
    state.busy = true;
    btn.disabled = true;
    try {
      const res = await api("POST", "/api/submit", preset.payload);
      state.data = res.state;
      renderAll();
      handleSubmittedDoc(res.doc);
    } catch (err) {
      const zhReasons = translateError(err);
      showSupplierResult({
        tone: "red",
        badge: "直接拦下",
        title: "这张送货单被挡在门外，没有生成二维码",
        desc: "没有占用采购订单的可送额度，也没有打扰采购员和仓库。",
        reasons: zhReasons,
        actions: [],
      });
      setFeedback(`已直接拦下：${zhReasons.join("；")}`, "red");
    } finally {
      state.busy = false;
      btn.disabled = false;
    }
  }

  function addDraftLineRow(prefill) {
    const wrap = document.getElementById("draft-lines");
    const row = el("div", { class: "line-row" });
    const poList = (state.data && state.data.erp_po_ledger) || [];

    const poSel = el("select", { "aria-label": "采购订单" });
    const uniquePos = [...new Set(poList.map((p) => p.po_no))];
    for (const pn of uniquePos) {
      poSel.appendChild(el("option", { value: pn }, pn));
    }
    if (prefill && prefill.po_no) poSel.value = prefill.po_no;

    const lineNoInp = el("input", { type: "number", min: "1", value: (prefill && prefill.po_line_no) || 1, "aria-label": "行号" });
    const itemInp = el("input", { type: "text", value: (prefill && prefill.item_no) || "C0402-10UF", autocorrect: "off", autocapitalize: "none", spellcheck: "false", "aria-label": "料号" });
    const qtyInp = el("input", { type: "text", value: (prefill && prefill.req_qty) || "100", autocorrect: "off", autocapitalize: "none", spellcheck: "false", "aria-label": "数量" });
    const priceInp = el("input", { type: "text", value: (prefill && prefill.claimed_unit_price) || "", placeholder: "留空不改价", autocorrect: "off", autocapitalize: "none", spellcheck: "false", "aria-label": "申报单价" });
    const batchInp = el("input", { type: "text", value: (prefill && prefill.batch_no) || "", placeholder: "可选批号", autocorrect: "off", autocapitalize: "none", spellcheck: "false", "aria-label": "批号" });
    const rmBtn = el("button", { type: "button", class: "btn btn-sm" }, "删行");
    rmBtn.addEventListener("click", () => {
      if (wrap.children.length > 1) row.remove();
    });

    row.append(
      wrapField("采购单号", poSel),
      wrapField("行号", lineNoInp),
      wrapField("料号", itemInp),
      wrapField("送货数量", qtyInp),
      wrapField("报价核对", priceInp),
      wrapField("批次号", batchInp),
      rmBtn,
    );
    wrap.appendChild(row);
  }

  function applyPresetToForm(preset) {
    const p = preset.payload;
    document.getElementById("f-partner").value = p.partner_id;
    document.getElementById("f-email").value = p.sender_email || "";
    document.getElementById("f-auth").value = p.email_auth_status || "missing";
    document.getElementById("f-eta").value = p.eta_date || "2027-01-08";
    document.getElementById("f-ai-mode").value = p.ai_mode || "none";
    document.getElementById("f-channel").value = p.source_channel || "portal_authenticated";
    document.getElementById("f-template").checked = Boolean(p.structured_template_verified);
    document.getElementById("f-thread").checked = Boolean(p.in_reply_to_po_thread);
    document.getElementById("f-body").value = p.email_body_raw || "";

    const linesWrap = document.getElementById("draft-lines");
    clearNode(linesWrap);
    for (const ln of p.lines || []) {
      addDraftLineRow(ln);
    }
    setFeedback(`已填入「${PRESET_LABEL_MAP[preset.id] || preset.title}」，可直接修改后点「提交这张送货单」。`, "neutral");
  }

  function renderTopAndProgress(d) {
    const deliveryDocs = d.docs.filter((x) => x.doc_type === "delivery_note");
    const poPushes = d.po_pushes || [];
    const confirmedAckCnt = poPushes.filter((x) => x.extra && x.extra.ack_state === "confirmed").length;
    const awaitingSupplierCnt = poPushes.filter((x) => x.extra && x.extra.ack_state === "awaiting_supplier").length;
    const awaitingBuyerAckCnt = poPushes.filter((x) => x.extra && x.extra.ack_state === "awaiting_buyer").length;
    const pendingDeliveryCnt = deliveryDocs.filter((x) => x.status === "pending_approval").length;
    const totalBuyerPending = awaitingBuyerAckCnt + pendingDeliveryCnt;
    const readyCnt = deliveryDocs.filter((x) => x.status === "approved_ready").length;
    const receivedCnt = deliveryDocs.filter((x) => ["arrived_pending_iqc", "in_iqc", "stocked"].includes(x.status)).length;

    document.getElementById("kpi-orders").textContent = `已回签 ${confirmedAckCnt} · 待签 ${awaitingSupplierCnt}`;
    document.getElementById("kpi-docs").textContent = `共发出 ${deliveryDocs.length} 单`;
    document.getElementById("kpi-pending").textContent = totalBuyerPending ? `待确认 ${totalBuyerPending} 单` : "暂无待办";
    document.getElementById("kpi-ready").textContent = `待收 ${readyCnt} · 已收 ${receivedCnt}`;

    const orderBadge = document.getElementById("tab-order-count");
    orderBadge.textContent = String(awaitingSupplierCnt);
    orderBadge.hidden = awaitingSupplierCnt === 0;

    const buyerBadge = document.getElementById("tab-buyer-count");
    buyerBadge.textContent = String(totalBuyerPending);
    buyerBadge.hidden = totalBuyerPending === 0;

    const whBadge = document.getElementById("tab-wh-count");
    whBadge.textContent = String(readyCnt);
    whBadge.hidden = readyCnt === 0;

    document.getElementById("clock-readout").textContent = `演示日期：${d.now_utc.slice(0, 10)}`;
    const allOk = d.erp_po_ledger.every((p) => p.invariant_ok);
    document.getElementById("invariant-summary").textContent = `数量账目检查：${allOk ? "全部正常（已收 + 送货中 未超过订单数）" : "发现异常，请核查"}`;
    document.getElementById("isolation-summary").textContent = "演示环境与罗孚正式 ERP、钉钉机器人完全隔离，放心点击不会写正式账。";
  }

  function renderSupplierControls(d) {
    const directIds = (d.policy && d.policy.direct_approve_partner_ids) || [];
    const hualiDirect = directIds.includes("sup_huali");
    const wlBar = document.getElementById("whitelist-banner");
    wlBar.setAttribute("data-direct", hualiDirect ? "true" : "false");
    document.getElementById("whitelist-status-text").textContent = hualiDirect
      ? "免叫料白名单已开启（华立电子）：已回签且无异常的送货申请直接出二维码，其他供应商仍需采购确认。"
      : "当前默认规则：发货前须经采购员一键确认后才签发二维码（点右侧可为华立电子切换免叫料白名单对比）。";
    document.getElementById("btn-toggle-huali-whitelist").textContent = hualiDirect
      ? "关闭华立免叫料白名单（恢复需采购确认）"
      : "为华立电子开启免叫料白名单";

    const quickWrap = document.getElementById("quick-scenarios");
    if (!quickWrap.children.length) {
      for (const sc of QUICK_SCENARIOS) {
        const b = el("button", { type: "button", class: "scenario-btn", "data-tone": sc.tone });
        const top = el("div", { class: "scenario-top" });
        top.appendChild(el("span", { class: "scenario-title" }, sc.title));
        top.appendChild(el("span", { class: "badge", "data-tone": sc.tone }, sc.badge));
        b.appendChild(top);
        b.appendChild(el("span", { class: "scenario-desc" }, sc.desc));
        b.appendChild(el("span", { class: "scenario-cta" }, sc.cta));
        b.addEventListener("click", () => runQuickScenario(b, sc.presetId));
        quickWrap.appendChild(b);
      }
    }

    const presetWrap = document.getElementById("preset-list");
    if (!presetWrap.children.length) {
      for (const preset of d.presets) {
        const b = el("button", { type: "button", class: "preset-btn" });
        b.appendChild(el("span", { class: "preset-title" }, PRESET_LABEL_MAP[preset.id] || preset.title));
        b.addEventListener("click", () => applyPresetToForm(preset));
        presetWrap.appendChild(b);
      }
    }

    const partnerSel = document.getElementById("f-partner");
    const prevPartner = partnerSel.value;
    const desiredIds = d.partners.map((s) => s.id).join("|");
    if (partnerSel.dataset.partnerIds !== desiredIds) {
      clearNode(partnerSel);
      for (const sup of d.partners) {
        const suffix = sup.status === "disabled" ? "（已停用）" : "";
        partnerSel.appendChild(el("option", { value: sup.id }, `${sup.name}${suffix}`));
      }
      partnerSel.dataset.partnerIds = desiredIds;
      if (prevPartner && d.partners.some((s) => s.id === prevPartner)) {
        partnerSel.value = prevPartner;
      } else {
        partnerSel.value = "sup_huali";
        document.getElementById("f-email").value = "ship@huali-demo.example";
      }
    }
    if (!document.getElementById("draft-lines").children.length) {
      applyPresetToForm(d.presets[0]);
    }
  }

  function renderPoTable(d) {
    const tbody = document.getElementById("tbody-po-supplier");
    clearNode(tbody);
    const mSel = document.getElementById("m-po");
    const prevVal = mSel.value;
    clearNode(mSel);

    for (const po of d.erp_po_ledger) {
      const tr = el("tr");
      tr.appendChild(el("th", { "data-label": "采购单 / 行号", class: "mono" }, `${po.po_no} #${po.po_line_no}`));
      tr.appendChild(el("td", { "data-label": "供应商" }, po.supplier_erp_code));
      tr.appendChild(el("td", { "data-label": "物料名称" }, `${po.item_name}（${po.item_no}）`));
      tr.appendChild(el("td", { "data-label": "负责采购" }, po.buyer_code || "未指定"));
      const ackTd = el("td", { "data-label": "回签状态" });
      const ackSt = po.ack_state || "unpushed";
      ackTd.appendChild(el("span", { class: "badge", "data-tone": ACK_STATE_TONE[ackSt] || "neutral" }, ACK_STATE_TEXT[ackSt] || ackSt));
      tr.appendChild(ackTd);
      tr.appendChild(el("td", { "data-label": "订单总数", class: "num" }, po.order_qty));
      tr.appendChild(el("td", { "data-label": "已收货", class: "num" }, po.received_qty));
      tr.appendChild(el("td", { "data-label": "送货中", class: "num" }, po.reserved_qty));
      tr.appendChild(el("td", { "data-label": "还能送", class: "num" }, po.available_qty));
      const stCell = el("td", { "data-label": "状态" });
      stCell.appendChild(el("span", { class: "badge", "data-tone": po.status === "open" ? "green" : "red" }, po.status === "open" ? "可送货" : "已结案"));
      tr.appendChild(stCell);
      tbody.appendChild(tr);

      const optVal = `${po.db}|${po.po_no}|${po.po_line_no}`;
      const statusLabel = po.status === "open" ? "可收货" : "已结案";
      mSel.appendChild(el("option", { value: optVal }, `${po.po_no} #${po.po_line_no} ${po.item_name}（${statusLabel}）`));
    }
    if (prevVal) mSel.value = prevVal;

    const uniquePos = [...new Set(d.erp_po_ledger.map((p) => p.po_no))];
    const draftSelects = document.querySelectorAll("#draft-lines select");
    for (const sel of draftSelects) {
      const existingVals = new Set([...sel.options].map((o) => o.value));
      for (const pn of uniquePos) {
        if (!existingVals.has(pn)) {
          sel.appendChild(el("option", { value: pn }, pn));
        }
      }
    }
  }

  function renderBuyerView(d) {
    const queue = document.getElementById("buyer-queue");
    clearNode(queue);
    const pendingAcks = (d.po_pushes || []).filter((x) => x.status === "pending_approval" && x.extra && x.extra.ack_state === "awaiting_buyer");
    const pendingDeliveries = d.docs.filter((x) => x.doc_type === "delivery_note" && x.status === "pending_approval");

    if (!pendingAcks.length && !pendingDeliveries.length) {
      queue.appendChild(el("div", { class: "empty-hint" }, "目前没有待确认事项。可去第 1 步提分批/延期回签，或去第 2 步发起送货申请。"));
    } else {
      for (const ackDoc of pendingAcks) {
        const row = el("div", { class: "task-row" });
        const head = el("div", { class: "task-row-head" });
        const poNo = (ackDoc.extra && ackDoc.extra.po_no) || "";
        head.appendChild(el("span", { class: "task-title" }, `[订单回签拍板] ${ackDoc.doc_no}（${poNo}） · ${findPartnerName(d, ackDoc.partner_id)}`));
        head.appendChild(el("span", { class: "badge", "data-tone": "yellow" }, `推送给：${cleanRecipient(ackDoc.routed_buyer)}`));
        row.appendChild(head);

        const sched = ((ackDoc.extra && ackDoc.extra.promised_schedule) || [])
          .map((b) => `第${b.po_line_no}行：${b.promised_date} 交 ${b.promised_qty}`)
          .join("；");
        row.appendChild(el("div", { class: "task-meta" }, `供应商承诺分批/交期：${sched}`));
        const diffReasons = ((ackDoc.extra && ackDoc.extra.ack_diff_reasons) || []).map(translateReason);
        const note = (ackDoc.extra && ackDoc.extra.supplier_note) || "";
        row.appendChild(el("div", { class: "task-reason-box" }, `变动点：${diffReasons.join("；")}${note ? " ｜ 备注：" + note : ""}`));

        const acts = el("div", { class: "action-group" });
        const okBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "同意按新交期生效");
        okBtn.addEventListener("click", withBusy(okBtn, async () => {
          const res = await api("POST", "/api/decide", { doc_no: ackDoc.doc_no, decision: "approve", reason: "采购同意分批与承诺交期" });
          state.data = res.state;
          renderAll();
          const goSup = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "去供应商发单");
          goSup.addEventListener("click", () => activateTab("supplier", true));
          setFeedback(`已同意 ${poNo} 新交期方案，回签基线已锁定生效。`, "green", goSup);
        }));
        const rejBtn = el("button", { type: "button", class: "btn btn-sm btn-danger" }, "退回重签");
        rejBtn.addEventListener("click", withBusy(rejBtn, async () => {
          const res = await api("POST", "/api/decide", { doc_no: ackDoc.doc_no, decision: "reject", reason: "交期不满足排产要求，请重新协商" });
          state.data = res.state;
          renderAll();
          setFeedback(`已退回 ${poNo} 回签方案，可回第 1 步重新推单。`, "yellow");
        }));
        acts.append(okBtn, rejBtn);
        row.appendChild(acts);
        queue.appendChild(row);
      }

      for (const doc of pendingDeliveries) {
        const row = el("div", { class: "task-row" });
        const head = el("div", { class: "task-row-head" });
        const srcTag = doc.source_channel === "portal_authenticated" ? "微信 H5" : "邮件";
        head.appendChild(el("span", { class: "task-title" }, `[发货申请 · ${srcTag}] ${doc.doc_no} · ${findPartnerName(d, doc.partner_id)}`));
        head.appendChild(el("span", { class: "badge", "data-tone": "yellow" }, `推送给：${cleanRecipient(doc.routed_buyer)}`));
        row.appendChild(head);

        const items = doc.lines.map((l) => `${l.item_name || l.item_no} ${l.req_qty} ${l.unit || ""}`.trim()).join("；");
        row.appendChild(el("div", { class: "task-meta" }, `送货内容：${items}`));

        const rawReasons = (doc.ai_review && doc.ai_review.gate_reasons) || [];
        if (rawReasons.length) {
          row.appendChild(el("div", { class: "task-reason-box" }, `待确认原因：${rawReasons.map(translateReason).join("；")}`));
        }

        const acts = el("div", { class: "action-group" });
        const appBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "同意放行出码");
        appBtn.addEventListener("click", withBusy(appBtn, async () => {
          const res = await api("POST", "/api/decide", { doc_no: doc.doc_no, decision: "approve", reason: "采购复核同意" });
          state.data = res.state;
          renderAll();
          const goWh = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "去仓库模拟扫码");
          goWh.addEventListener("click", () => fillScanForm(res.doc));
          setFeedback(`已放行 ${res.doc.doc_no}，二维码已生效。`, "green", goWh);
        }));
        const modBtn = el("button", { type: "button", class: "btn btn-sm" }, "改数量重出");
        modBtn.addEventListener("click", () => openModifyDialog(doc));
        const rejBtn = el("button", { type: "button", class: "btn btn-sm btn-danger" }, "退回拒收");
        rejBtn.addEventListener("click", withBusy(rejBtn, async () => {
          const res = await api("POST", "/api/decide", { doc_no: doc.doc_no, decision: "reject", reason: "采购退回" });
          state.data = res.state;
          renderAll();
          setFeedback(`已退回 ${res.doc.doc_no}，占用的订单数量已经还回去了。`, "yellow");
        }));
        acts.append(appBtn, modBtn, rejBtn);
        row.appendChild(acts);
        queue.appendChild(row);
      }
    }

    const tbody = document.getElementById("tbody-docs");
    clearNode(tbody);
    if (!d.docs.length) {
      const tr = el("tr");
      tr.appendChild(el("td", { colspan: "5" }, "还没有任何单据，先去第 1 步推单或第 2 步发单试试吧。"));
      tbody.appendChild(tr);
      return;
    }

    for (const doc of d.docs) {
      const isPush = doc.doc_type === "po_push";
      const tr = el("tr");
      tr.appendChild(el("th", { "data-label": "单号与类型", class: "mono" }, `${doc.doc_no}${isPush ? "（订单回签）" : " v" + doc.version}`));

      const stCell = el("td", { "data-label": "状态" });
      if (isPush) {
        const ackSt = (doc.extra && doc.extra.ack_state) || "confirmed";
        stCell.appendChild(el("span", { class: "badge", "data-tone": ACK_STATE_TONE[ackSt] || "neutral" }, ACK_STATE_TEXT[ackSt] || ackSt));
      } else {
        const tone = ["expired", "voided", "rejected"].includes(doc.status) ? "red" : doc.gate_level;
        stCell.appendChild(el("span", { class: "badge", "data-tone": tone }, `${GATE_TEXT[doc.gate_level] || doc.gate_level} · ${STATUS_TEXT[doc.status] || doc.status}`));
      }
      tr.appendChild(stCell);

      tr.appendChild(el("td", { "data-label": "通知给谁" }, cleanRecipient(doc.routed_buyer)));

      const det = doc.lines.map((l) => `${l.item_name || l.item_no}×${l.req_qty}`).join("，");
      let extraTxt = "";
      if (isPush) {
        const diffs = ((doc.extra && doc.extra.ack_diff_reasons) || []).map(translateReason);
        extraTxt = diffs.length ? ` ｜ ${diffs.join("；")}` : "";
      } else {
        const rawReasons = (doc.ai_review && doc.ai_review.gate_reasons) || [];
        const reasonTxt = rawReasons.length ? ` ｜ ${rawReasons.map(translateReason).join("；")}` : "";
        const expTxt = doc.expires_at ? ` ｜ 有效期至 ${doc.expires_at.slice(0, 10)}` : "";
        extraTxt = `${reasonTxt}${expTxt}`;
      }
      tr.appendChild(el("td", { "data-label": "明细与原因" }, `${det}${extraTxt}`));

      const actCell = el("td", { "data-label": "操作" });
      const grp = el("div", { class: "action-group" });
      if (!isPush) {
        const slipBtn = el("button", { type: "button", class: "btn btn-sm" }, "二维码/PDF");
        slipBtn.addEventListener("click", () => openSlipPreview(doc.doc_no));
        grp.appendChild(slipBtn);
        if (doc.status === "arrived_pending_iqc") {
          const iqcBtn = el("button", { type: "button", class: "btn btn-sm" }, "送来料检验");
          iqcBtn.addEventListener("click", withBusy(iqcBtn, async () => {
            const res = await api("POST", "/api/advance-iqc", { doc_no: doc.doc_no });
            state.data = res.state;
            renderAll();
            setFeedback(`${res.doc.doc_no} 已转入来料检验中。`, "green");
          }));
          grp.appendChild(iqcBtn);
        } else if (doc.status === "in_iqc") {
          const stkBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "标记已入库");
          stkBtn.addEventListener("click", withBusy(stkBtn, async () => {
            const res = await api("POST", "/api/mark-stocked", { doc_no: doc.doc_no });
            state.data = res.state;
            renderAll();
            setFeedback(`${res.doc.doc_no} 已完成入库。`, "green");
          }));
          grp.appendChild(stkBtn);
        }
      } else {
        const viewBtn = el("button", { type: "button", class: "btn btn-sm" }, "看回签详情");
        viewBtn.addEventListener("click", () => {
          state.selectedPushDocNo = doc.doc_no;
          activateTab("order", true);
          renderAckCard(state.data);
        });
        grp.appendChild(viewBtn);
      }
      actCell.appendChild(grp);
      tr.appendChild(actCell);
      tbody.appendChild(tr);
    }
  }

  function fillScanForm(doc) {
    state.selectedScanDocNo = doc.doc_no;
    document.getElementById("scan-empty").hidden = true;
    document.getElementById("scan-form").hidden = false;
    document.getElementById("scan-result-card").hidden = true;

    const sum = document.getElementById("scan-doc-summary");
    clearNode(sum);
    sum.appendChild(el("strong", {}, `${doc.doc_no}（第 ${doc.version} 版） · ${STATUS_TEXT[doc.status] || doc.status}`));
    sum.appendChild(el("span", {}, `供应商：${state.data ? findPartnerName(state.data, doc.partner_id) : doc.partner_id}`));
    sum.appendChild(el("span", {}, `来源：${doc.source_channel === "portal_authenticated" ? "微信服务号 H5" : "邮件"} ｜ 有效期至：${doc.expires_at ? doc.expires_at.slice(0, 10) : "—"}`));

    document.getElementById("s-qr").value = doc.qr_token || "";
    const wrap = document.getElementById("scan-lines-container");
    clearNode(wrap);
    for (const ln of doc.lines) {
      const row = el("div", { class: "scan-line-row" });
      row.dataset.lineNo = String(ln.line_no);
      const info = el("div", { class: "field" });
      info.appendChild(el("label", {}, `第 ${ln.line_no} 行物料`));
      info.appendChild(el("span", {}, `${ln.item_name || ln.item_no}（应收 ${ln.req_qty}）`));

      const qtyField = wrapField("实收数量", el("input", { type: "text", value: ln.req_qty, "aria-label": `第${ln.line_no}行实收数量` }));
      const reasonField = wrapField("少收/差异说明", el("input", { type: "text", placeholder: "正常留空", "aria-label": `第${ln.line_no}行差异说明` }));
      row.append(info, qtyField, reasonField);
      wrap.appendChild(row);
    }
    activateTab("warehouse", true);
    setFeedback(`已扫到 ${doc.doc_no}，请核对实收数量后点「确认收货并登记入账草稿」。`, "neutral");
  }

  function renderWarehouseView(d) {
    const queue = document.getElementById("warehouse-queue");
    clearNode(queue);
    const docs = d.docs.filter(
      (x) => x.doc_type === "delivery_note" && ["approved_ready", "arrived_pending_iqc", "in_iqc", "stocked", "expired"].includes(x.status),
    );
    if (!docs.length) {
      queue.appendChild(el("div", { class: "empty-hint" }, "目前没有已放行的送货单。先在「供应商发单」提交并经「采购确认」放行（或开启免叫料白名单），即可拿到二维码送货单。"));
    } else {
      for (const doc of docs) {
        const row = el("div", { class: "task-row" });
        const head = el("div", { class: "task-row-head" });
        head.appendChild(el("span", { class: "task-title" }, `${doc.doc_no} · ${findPartnerName(d, doc.partner_id)}`));
        const tone = doc.status === "expired" ? "red" : "green";
        head.appendChild(el("span", { class: "badge", "data-tone": tone }, STATUS_TEXT[doc.status] || doc.status));
        row.appendChild(head);

        const items = doc.lines.map((l) => `${l.item_name || l.item_no}×${l.req_qty}`).join("，");
        row.appendChild(el("div", { class: "task-meta" }, `${items} ｜ 有效期至 ${doc.expires_at ? doc.expires_at.slice(0, 10) : "—"}`));

        const acts = el("div", { class: "action-group" });
        if (doc.status === "approved_ready" && doc.qr_token) {
          const btn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "模拟扫这张码");
          btn.addEventListener("click", () => fillScanForm(doc));
          acts.appendChild(btn);
        } else if (doc.qr_token) {
          const btn = el("button", { type: "button", class: "btn btn-sm" }, "再扫一次（测拦截）");
          btn.addEventListener("click", () => fillScanForm(doc));
          acts.appendChild(btn);
        }
        const slipBtn = el("button", { type: "button", class: "btn btn-sm" }, "查看送货单");
        slipBtn.addEventListener("click", () => openSlipPreview(doc.doc_no));
        acts.appendChild(slipBtn);
        row.appendChild(acts);
        queue.appendChild(row);
      }
    }

    const rList = document.getElementById("receipt-list");
    clearNode(rList);
    if (!d.receipts.length) {
      rList.appendChild(el("div", { class: "empty-hint" }, "还没有收货记录。"));
    } else {
      for (const r of d.receipts) {
        const sum = r.lines.map((l) => `第${l.line_no}行 实收 ${l.actual_qty}（仓库 ${l.warehouse}${l.location ? " / 货位 " + l.location : ""}）`).join("，");
        rList.appendChild(el("div", { class: "log-item", "data-kind": "received" }, `收货单 ${r.receipt_no} · 入库草稿 ${r.stock_draft_no}（来自 ${r.doc_no}）：${sum}`));
      }
    }
  }

  function renderAdvancedView(d) {
    const p = d.policy;
    if (!state.policyDirty) {
      document.getElementById("p-gtol").value = p.green_tolerance_pct;
      document.getElementById("p-ymax").value = p.yellow_max_over_pct;
      document.getElementById("p-conf").value = p.min_green_confidence;
      document.getElementById("p-exp").value = String(p.approved_expiry_days);
      document.getElementById("p-wh").value = p.default_warehouse;
      document.getElementById("p-qms").value = String(p.max_recent_qms_rejects);
      document.getElementById("p-auto-approve").checked = Boolean(p.auto_approve_green);
      document.getElementById("p-require-ack").checked = Boolean(p.require_po_ack_for_green);
      document.getElementById("p-auth").checked = Boolean(p.require_email_auth_for_green);
      document.getElementById("p-recheck").checked = Boolean(p.recheck_erp_before_scan);

      const wlWrap = document.getElementById("p-whitelist-wrap");
      clearNode(wlWrap);
      const directSet = new Set(p.direct_approve_partner_ids || []);
      for (const sup of d.partners.filter((s) => s.status === "active")) {
        const row = el("div", { class: "checkbox-row" });
        const cb = el("input", { type: "checkbox", id: `wl-${sup.id}`, value: sup.id });
        cb.checked = directSet.has(sup.id);
        cb.addEventListener("change", () => { state.policyDirty = true; });
        row.append(cb, el("label", { for: `wl-${sup.id}` }, sup.name));
        wlWrap.appendChild(row);
      }
    }
    const mapText = p.buyer_route_map.map((x) => `${x.erp_code} -> ${cleanRecipient(x.recipient)}`).join("；");
    document.getElementById("routing-summary").textContent = `异常提醒推送规则：${mapText}；找不到或涉及多位采购时兜底推给「${cleanRecipient(p.fallback_buyer_recipient)}」。通知故障模拟：${d.notifier_fail_enabled ? "已开启（收货仍正常完成）" : "关闭"}。`;

    const evList = document.getElementById("event-list");
    clearNode(evList);
    if (!d.events.length) {
      evList.appendChild(el("div", { class: "empty-hint" }, "暂无操作记录。"));
    } else {
      for (const ev of d.events) {
        const label = EVENT_TEXT[ev.event_type] || ev.event_type;
        evList.appendChild(el("div", { class: "log-item", "data-kind": ev.event_type }, `[${ev.created_at.slice(0, 10)} ${ev.created_at.slice(11, 16)}] ${ev.doc_no} · ${label}`));
      }
    }

    const nList = document.getElementById("notif-list");
    clearNode(nList);
    if (!d.notifications.length) {
      nList.appendChild(el("div", { class: "empty-hint" }, "暂无通知记录。"));
    } else {
      for (const n of d.notifications) {
        const ch = n.channel === "wechat_service" ? "微信服务号" : n.channel === "dingtalk" ? "钉钉" : "邮件";
        nList.appendChild(el("div", { class: "log-item" }, `[${ch}] 发给「${cleanRecipient(n.recipient)}」：${n.subject}`));
      }
    }
  }

  function renderAll() {
    if (!state.data) return;
    renderTopAndProgress(state.data);
    renderOrderView(state.data);
    renderSupplierControls(state.data);
    renderPoTable(state.data);
    renderBuyerView(state.data);
    renderWarehouseView(state.data);
    renderAdvancedView(state.data);
  }

  function bindEvents() {
    setupDialog("dialog-modify", ["btn-close-modify", "btn-cancel-modify"]);
    setupDialog("dialog-slip", ["btn-close-slip"], () => {
      document.getElementById("slip-frame").setAttribute("src", "about:blank");
    });

    for (const pid of ["p-gtol", "p-ymax", "p-conf", "p-exp", "p-wh", "p-qms", "p-auto-approve", "p-require-ack", "p-auth", "p-recheck"]) {
      document.getElementById(pid).addEventListener("input", () => { state.policyDirty = true; });
      document.getElementById(pid).addEventListener("change", () => { state.policyDirty = true; });
    }

    document.getElementById("btn-add-ack-batch").addEventListener("click", () => {
      const pushes = (state.data && state.data.po_pushes) || [];
      const cur = pushes.find((x) => x.doc_no === state.selectedPushDocNo);
      if (cur && cur.lines.length) {
        const firstLn = cur.lines[0].ref_line_no;
        const dueDates = (cur.extra && cur.extra.po_due_dates) || {};
        const baseDue = dueDates[String(firstLn)] || "2027-01-08";
        addAckBatchRow(cur, { po_line_no: firstLn, promised_date: addDaysIso(baseDue, 4), promised_qty: "100" });
      }
    });

    document.getElementById("ack-custom-form").addEventListener("submit", withBusy(document.getElementById("btn-ack-custom-submit"), async () => {
      const docNo = state.selectedPushDocNo;
      if (!docNo) return;
      const rows = [...document.getElementById("ack-batch-editor").children];
      const promisedBatches = rows.map((r) => {
        const ctrls = r.querySelectorAll("select, input");
        return {
          po_line_no: Number(ctrls[0].value),
          promised_date: ctrls[1].value,
          promised_qty: ctrls[2].value.trim(),
        };
      });
      const res = await api("POST", "/api/po-ack", {
        doc_no: docNo,
        promised_batches: promisedBatches,
        note: document.getElementById("ack-note").value.trim(),
        source_channel: "portal_authenticated",
      });
      state.ackEditorDocNo = "";
      state.data = res.state;
      renderAll();
      handleAckOutcome(res.doc);
    }));

    document.getElementById("btn-toggle-huali-whitelist").addEventListener("click", withBusy(document.getElementById("btn-toggle-huali-whitelist"), async () => {
      const res = await api("POST", "/api/toggle-direct-whitelist", { partner_id: "sup_huali" });
      state.policyDirty = false;
      state.data = res.state;
      renderAll();
      setFeedback(
        res.enabled
          ? "已将「华立电子」加入免叫料直通白名单：已回签且合规的送货申请将直接出二维码。"
          : "已移出免叫料白名单：恢复为默认需采购确认后再签发二维码。",
        res.enabled ? "green" : "neutral",
      );
    }));

    document.getElementById("btn-add-line").addEventListener("click", () => addDraftLineRow(null));
    document.getElementById("btn-fill-clean").addEventListener("click", () => {
      if (state.data) applyPresetToForm(state.data.presets[0]);
    });

    function showImportFeedback(text, tone) {
      const box = document.getElementById("import-feedback");
      box.hidden = false;
      box.setAttribute("data-tone", tone || "neutral");
      box.textContent = text;
    }

    function readFileAsBase64(file) {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => {
          const result = String(reader.result || "");
          const comma = result.indexOf(",");
          resolve(comma >= 0 ? result.slice(comma + 1) : result);
        };
        reader.onerror = () => reject(new Error("读取本地文件失败"));
        reader.readAsDataURL(file);
      });
    }

    function applyParsedPayloadToForm(payload) {
      document.getElementById("custom-intake-drawer").open = true;
      if (payload.partner_id) {
        document.getElementById("f-partner").value = payload.partner_id;
      }
      document.getElementById("f-email").value = payload.sender_email || "";
      document.getElementById("f-auth").value = payload.email_auth_status || "missing";
      document.getElementById("f-eta").value = payload.eta_date || "2027-01-08";
      document.getElementById("f-ai-mode").value = payload.ai_mode || "none";
      document.getElementById("f-channel").value = payload.source_channel || "email";
      document.getElementById("f-template").checked = Boolean(payload.structured_template_verified);
      document.getElementById("f-thread").checked = Boolean(payload.in_reply_to_po_thread);
      document.getElementById("f-body").value = payload.email_body_raw || "";

      const linesWrap = document.getElementById("draft-lines");
      clearNode(linesWrap);
      const list = payload.lines && payload.lines.length ? payload.lines : [{}];
      for (const ln of list) {
        addDraftLineRow(ln);
      }
    }

    document.getElementById("btn-import-po").addEventListener("click", withBusy(document.getElementById("btn-import-po"), async () => {
      const fileInput = document.getElementById("imp-po-file");
      const rawText = document.getElementById("imp-po-text").value;
      const body = { db: "newnuvo", raw_text: rawText };
      if (fileInput.files && fileInput.files[0]) {
        const f = fileInput.files[0];
        body.filename = f.name;
        body.content_b64 = await readFileAsBase64(f);
      }
      const res = await api("POST", "/api/import/po", body);
      state.data = res.state;
      renderAll();
      fileInput.value = "";
      document.getElementById("imp-po-text").value = "";
      const warnText = res.warnings && res.warnings.length ? `（跳过提醒：${res.warnings.slice(0, 2).join("；")}）` : "";
      const msg = `已导入 ${res.imported_pos} 行采购订单，新增 ${res.imported_partners} 家供应商${warnText}。可回第 1 步推单回签，或直接在本页试跑送货。`;
      showImportFeedback(msg, "green");
      setFeedback(msg, "green");
    }));

    async function runDeliveryImport(mode, btn) {
      if (state.busy) return;
      state.busy = true;
      btn.disabled = true;
      try {
        const fileInput = document.getElementById("imp-del-file");
        const rawText = document.getElementById("imp-del-text").value;
        const body = { mode, raw_text: rawText };
        if (fileInput.files && fileInput.files[0]) {
          const f = fileInput.files[0];
          body.filename = f.name;
          body.content_b64 = await readFileAsBase64(f);
        }
        const res = await api("POST", "/api/import/delivery", body);
        state.data = res.state;
        renderAll();
        const warnText = res.warnings && res.warnings.length ? ` 提示：${res.warnings.join("；")}` : "";
        if (mode === "submit" && res.doc) {
          fileInput.value = "";
          document.getElementById("imp-del-text").value = "";
          showImportFeedback(`${res.summary}，已进入校验流程。${warnText}`, "green");
          handleSubmittedDoc(res.doc);
        } else {
          applyParsedPayloadToForm(res.parsed_payload);
          showImportFeedback(`${res.summary}，已填入下方自定义表单，请核对后提交。${warnText}`, res.can_submit ? "yellow" : "neutral");
          setFeedback(`${res.summary}，已填入下方表单供核对。`, "neutral");
        }
      } catch (err) {
        const zhReasons = translateError(err);
        showImportFeedback(`导入未通过：${zhReasons.join("；")}`, "red");
        if (err.errorType === "GateRejectedError") {
          showSupplierResult({
            tone: "red",
            badge: "直接拦下",
            title: "导入的送货单被拦下，没有生成二维码",
            desc: "没有占用采购订单的可送额度，也没有打扰采购员和仓库。",
            reasons: zhReasons,
            actions: [],
          });
        }
        setFeedback(`导入未通过：${zhReasons.join("；")}`, "red");
      } finally {
        state.busy = false;
        btn.disabled = false;
      }
    }

    document.getElementById("btn-import-del-submit").addEventListener("click", (evt) => {
      evt.preventDefault();
      runDeliveryImport("submit", document.getElementById("btn-import-del-submit"));
    });
    document.getElementById("btn-import-del-preview").addEventListener("click", (evt) => {
      evt.preventDefault();
      runDeliveryImport("preview", document.getElementById("btn-import-del-preview"));
    });

    document.getElementById("submit-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (state.busy) return;
      const submitForm = document.getElementById("submit-form");
      if (!submitForm.reportValidity()) return;
      const btn = document.getElementById("btn-submit-draft");
      state.busy = true;
      btn.disabled = true;
      try {
        const lineRows = [...document.getElementById("draft-lines").children];
        const lines = lineRows.map((r) => {
          const inputs = r.querySelectorAll("select, input");
          return {
            po_no: inputs[0].value,
            po_line_no: Number(inputs[1].value || 1),
            item_no: inputs[2].value.trim(),
            req_qty: inputs[3].value.trim(),
            claimed_unit_price: inputs[4].value.trim(),
            batch_no: inputs[5].value.trim(),
          };
        });
        const partnerId = document.getElementById("f-partner").value;
        const partnerObj = state.data && state.data.partners.find((x) => x.id === partnerId);
        const res = await api("POST", "/api/submit", {
          db: (partnerObj && partnerObj.db) || "newnuvo",
          partner_id: partnerId,
          sender_email: document.getElementById("f-email").value.trim(),
          email_auth_status: document.getElementById("f-auth").value,
          eta_date: document.getElementById("f-eta").value,
          ai_mode: document.getElementById("f-ai-mode").value,
          source_channel: document.getElementById("f-channel").value,
          structured_template_verified: document.getElementById("f-template").checked,
          in_reply_to_po_thread: document.getElementById("f-thread").checked,
          email_body_raw: document.getElementById("f-body").value,
          lines,
        });
        state.data = res.state;
        renderAll();
        handleSubmittedDoc(res.doc);
      } catch (err) {
        const zhReasons = translateError(err);
        showSupplierResult({
          tone: "red",
          badge: "直接拦下",
          title: "这张送货单被挡在门外，没有生成二维码",
          desc: "没有占用采购订单的可送额度，也没有打扰采购员和仓库。",
          reasons: zhReasons,
          actions: [],
        });
        setFeedback(`已直接拦下：${zhReasons.join("；")}`, "red");
      } finally {
        state.busy = false;
        btn.disabled = false;
      }
    });

    document.getElementById("policy-form").addEventListener("submit", withBusy(document.getElementById("btn-policy-save"), async () => {
      const checkedWl = [...document.querySelectorAll("#p-whitelist-wrap input[type='checkbox']:checked")].map((x) => x.value);
      const res = await api("POST", "/api/policy", {
        green_tolerance_pct: document.getElementById("p-gtol").value,
        yellow_max_over_pct: document.getElementById("p-ymax").value,
        min_green_confidence: document.getElementById("p-conf").value,
        approved_expiry_days: Number(document.getElementById("p-exp").value || 7),
        default_warehouse: document.getElementById("p-wh").value.trim() || "01",
        max_recent_qms_rejects: Number(document.getElementById("p-qms").value || 0),
        auto_approve_green: document.getElementById("p-auto-approve").checked,
        require_po_ack_for_green: document.getElementById("p-require-ack").checked,
        direct_approve_partner_ids: checkedWl,
        require_email_auth_for_green: document.getElementById("p-auth").checked,
        recheck_erp_before_scan: document.getElementById("p-recheck").checked,
      });
      state.policyDirty = false;
      state.data = res.state;
      renderAll();
      setFeedback("审核与白名单设置已保存，立即生效。", "green");
    }));

    document.getElementById("btn-toggle-notifier").addEventListener("click", withBusy(null, async () => {
      const res = await api("POST", "/api/toggle-notifier-fault", {});
      state.data = res.state;
      renderAll();
      setFeedback(`通知发送故障模拟已${res.state.notifier_fail_enabled ? "开启" : "关闭"}。`, "yellow");
    }));

    document.getElementById("btn-clock-plus8").addEventListener("click", withBusy(null, async () => {
      const res = await api("POST", "/api/clock-advance", { days: 8 });
      state.data = res.state;
      renderAll();
      setFeedback("演示日期已往后拨了 8 天，现在可以点「清理过期送货单」看额度自动释放。", "yellow");
    }));

    document.getElementById("btn-expire-stale").addEventListener("click", withBusy(null, async () => {
      const res = await api("POST", "/api/expire-stale", {});
      state.data = res.state;
      renderAll();
      const cnt = res.expired_doc_nos.length;
      setFeedback(cnt ? `已自动过期 ${cnt} 张超时送货单，占用的订单数量已全部还回。` : "当前没有已过期的送货单。", cnt ? "green" : "neutral");
    }));

    document.getElementById("btn-reset").addEventListener("click", withBusy(document.getElementById("btn-reset"), async () => {
      const res = await api("POST", "/api/reset", {});
      state.policyDirty = false;
      state.selectedPushDocNo = "";
      state.ackEditorDocNo = "";
      state.selectedScanDocNo = "";
      state.data = res.state;
      clearNode(document.getElementById("draft-lines"));
      clearNode(document.getElementById("scan-lines-container"));
      document.getElementById("ack-result-card").hidden = true;
      document.getElementById("supplier-result-card").hidden = true;
      document.getElementById("scan-result-card").hidden = true;
      document.getElementById("scan-form").hidden = true;
      document.getElementById("scan-empty").hidden = false;
      document.getElementById("s-qr").value = "";
      document.getElementById("s-wh").value = "";
      document.getElementById("s-loc").value = "";
      renderAll();
      activateTab("order", true);
      setFeedback("已恢复到干净状态，可以从第 1 步重新演示。", "neutral");
    }));

    function mutateSelectedPo(patch, msg) {
      return withBusy(null, async () => {
        const [db, poNo, poLine] = document.getElementById("m-po").value.split("|");
        const res = await api("POST", "/api/erp-mutate", Object.assign({ db, po_no: poNo, po_line_no: Number(poLine) }, patch));
        state.data = res.state;
        renderAll();
        setFeedback(`${poNo} 第${poLine}行 ${msg}`, "yellow");
      });
    }

    document.getElementById("btn-erp-manual-recv").addEventListener("click", mutateSelectedPo({ add_received_qty: "800" }, "已模拟线下手动收货 +800，现在去仓库扫码会实时拦下超收。"));
    document.getElementById("btn-erp-close").addEventListener("click", mutateSelectedPo({ status: "closed" }, "已模拟采购把这张订单结案，现在去仓库扫码会实时拦下。"));
    document.getElementById("btn-erp-reopen").addEventListener("click", mutateSelectedPo({ status: "open" }, "已恢复为可收货状态。"));

    document.getElementById("modify-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (state.busy) return;
      const doc = state.activeDocForModify;
      if (!doc) return;
      const modErr = document.getElementById("modify-error");
      modErr.hidden = true;
      modErr.textContent = "";
      state.busy = true;
      try {
        const rows = [...document.getElementById("modify-lines").children];
        const revisedLines = rows.map((r) => ({
          po_no: r.dataset.poNo,
          po_line_no: Number(r.dataset.poLineNo),
          item_no: r.dataset.itemNo,
          req_qty: r.querySelector("input").value.trim(),
          warehouse: r.dataset.warehouse,
          batch_no: r.dataset.batchNo,
        }));
        const res = await api("POST", "/api/decide", {
          doc_no: doc.doc_no,
          decision: "modify_approve",
          reason: document.getElementById("mod-reason").value.trim() || "改单放行",
          revised_lines: revisedLines,
        });
        document.getElementById("dialog-modify").close("submit");
        state.data = res.state;
        renderAll();
        const goWh = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "去仓库模拟扫码");
        goWh.addEventListener("click", () => fillScanForm(res.doc));
        setFeedback(`已作废旧单，生成新送货单 ${res.doc.doc_no}（第 ${res.doc.version} 版）。`, "green", goWh);
      } catch (err) {
        modErr.textContent = translateError(err).join("；");
        modErr.hidden = false;
      } finally {
        state.busy = false;
      }
    });

    document.getElementById("scan-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (state.busy) return;
      const btn = document.getElementById("btn-scan-submit");
      state.busy = true;
      btn.disabled = true;
      try {
        const qr = document.getElementById("s-qr").value.trim();
        const wh = document.getElementById("s-wh").value.trim();
        const loc = document.getElementById("s-loc").value.trim();
        const rows = [...document.getElementById("scan-lines-container").children];
        const lines = rows.map((r) => {
          const inps = r.querySelectorAll("input");
          return {
            line_no: Number(r.dataset.lineNo),
            actual_qty: inps[0].value.trim(),
            diff_reason: inps[1].value.trim(),
            warehouse: wh,
            location: loc,
          };
        });
        const res = await api("POST", "/api/scan", { qr_token: qr, lines });
        state.data = res.state;
        renderAll();
        const ref = res.doc.erp_ref || {};
        const iqcBtn = el("button", { type: "button", class: "btn btn-sm btn-primary" }, "送去来料检验");
        iqcBtn.addEventListener("click", withBusy(iqcBtn, async () => {
          const r2 = await api("POST", "/api/advance-iqc", { doc_no: res.doc.doc_no });
          state.data = r2.state;
          renderAll();
          setFeedback(`${r2.doc.doc_no} 已转入来料检验中。`, "green");
        }));
        const rescanBtn = el("button", { type: "button", class: "btn btn-sm" }, "再扫一次（测防重收）");
        rescanBtn.addEventListener("click", () => fillScanForm(res.doc));
        showScanResult({
          tone: "green",
          badge: "收货成功",
          title: `已生成收货单 ${ref.receipt_no || ""} 和入库草稿 ${ref.stock_draft_no || ""}`,
          desc: `送货单 ${res.doc.doc_no} 已核对通过，当前状态：已收货，待检验。`,
          actions: [iqcBtn, rescanBtn],
        });
        setFeedback(`收货成功，已登记收货单 ${ref.receipt_no || ""}。`, "green");
      } catch (err) {
        const list = translateError(err);
        showScanResult({
          tone: "red",
          badge: "收货被拦下",
          title: "这张送货单没有入账",
          desc: list.join("；"),
          actions: [],
        });
        setFeedback(`收货被拦下：${list.join("；")}`, "red");
      } finally {
        state.busy = false;
        btn.disabled = false;
      }
    });
  }

  async function boot() {
    initTabs();
    bindEvents();
    const d = await api("GET", "/api/state");
    state.data = d;
    renderAll();
  }

  boot().catch((err) => setFeedback(`加载失败：${err.message}`, "red"));
})();
