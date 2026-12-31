#!/usr/bin/env node
// guard-command.mjs — 两条机器人路径（ZCode 钩子 pre-bash / pi-worker shell_guard）共用的命令硬限制。
// 规则全部来自同目录 erp-agent-config.json 的 hard_limits / admin / protected_ops，改配置即生效（按 mtime 重读）。
// 只看命令文本，不执行任何东西；非命中一律放行（ok:true）。
//   作为模块：  import { guardCommand } from './guard-command.mjs'
//              guardCommand({ command, identity, recentSenders })  → { ok, reason, identity }
//   命令行：    echo {"command":"...","identity":{"wecom_id":"wob_…"}} | node guard-command.mjs   → 同一个 JSON
// identity   本会话已确立的身份 {wecom_id, bh, conversation_id}（conversation_id = 当前钉钉会话 id，群消息收件人核对用；第一次见到身份参数之前传 null）
// recentSenders  可选：最近 inbox 行里出现过的 from_userid（identity 为 null 时，新身份必须在其中）
import { appendFileSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const HERE = dirname(fileURLToPath(import.meta.url));
const DEFAULT_CONFIG = join(HERE, 'erp-agent-config.json');

let cfgCache = { file: '', mtime: -1, cfg: null };
export function loadConfig(file = process.env.ERP_AGENT_CONFIG || DEFAULT_CONFIG) {
  let mtime;
  try {
    mtime = statSync(file).mtimeMs;
  } catch (err) {
    if (err && err.code === 'ENOENT') {
      // 配置缺失 → 兼容缺省场景，只有内置规则生效
      return { admin: { wecom_ids: [], bh: '' }, protected_ops: [], hard_limits: {} };
    }
    console.error(`[guard-command] stat config failed (${file}): ${err?.message || err}`);
    throw err;
  }
  if (cfgCache.cfg && cfgCache.file === file && cfgCache.mtime === mtime) return cfgCache.cfg;
  try {
    const cfg = JSON.parse(readFileSync(file, 'utf8').replace(/^\uFEFF/, ''));
    if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) {
      throw new Error('config root must be a JSON object');
    }
    cfgCache = { file, mtime, cfg };
    return cfg;
  } catch (err) {
    console.error(`[guard-command] load config failed (${file}): ${err?.message || err}`);
    throw err;
  }
}

const SCRIPTS = new Set(['erp.ps1', 'erp-bridge.ps1', 'erp_query.py', 'perm_flow.py', 'send-wecom.mjs', 'export_deliver.mjs', 'engram-erp.mjs']);
const PS_SCRIPTS = new Set(['erp.ps1', 'erp-bridge.ps1']);

/** 按空白切词；引号内保持完整；shell 连接符 ; && || | 单独成段 */
export function tokenize(command) {
  const tokens = [];
  let cur = '';
  let q = '';
  const push = () => { if (cur) { tokens.push(cur); cur = ''; } };
  for (let i = 0; i < command.length; i++) {
    const c = command[i];
    if (q) {
      if (c === q) q = ''; else cur += c;
      continue;
    }
    if (c === '"' || c === "'") { q = c; continue; }
    if (c === '\\' && i + 1 < command.length && (command[i + 1] === '"' || command[i + 1] === "'")) { cur += command[++i]; continue; }
    if (c === ';' || c === '|' || c === '\n' || c === '{' || c === '}' || (c === '&' && command[i + 1] === '&')) {
      push(); tokens.push(';');
      if (c === '&') i++;
      continue;
    }
    if (/\s/.test(c)) { push(); continue; }
    cur += c;
  }
  push();
  return tokens;
}

const lower = (s) => String(s || '').toLowerCase();
const strip = (s) => String(s || '').replace(/^["']+|["']+$/g, '');
const unq = (s) => lower(basename(strip(s).replace(/\\/g, '/')));

function after(tokens, i) {
  // 脚本之后、下一个连接符之前的参数
  const out = [];
  for (let j = i + 1; j < tokens.length && tokens[j] !== ';'; j++) out.push(tokens[j]);
  return out;
}

function flagValue(args, ...names) {
  for (let i = 0; i < args.length; i++) {
    if (names.includes(lower(args[i]))) return strip(args[i + 1] || '');
    const eq = names.find((n) => lower(args[i]).startsWith(n + '='));
    if (eq) return strip(args[i].slice(eq.length + 1));
  }
  return '';
}

const deny = (reason, identity) => ({ ok: false, reason, identity });
const allow = (identity) => ({ ok: true, identity });

// ---- 内部成员快照（org-users.json）：内部员工之间可互发钉钉私信 ----
const ORG_USERS_FILE = process.env.ERP_ORG_USERS || join(HERE, 'org-users.json');
let orgCache = { mtime: -1, set: new Set(), names: new Map() };
function orgUsers() {
  try {
    const mtime = statSync(ORG_USERS_FILE).mtimeMs;
    if (orgCache.mtime !== mtime) {
      const j = JSON.parse(readFileSync(ORG_USERS_FILE, 'utf8').replace(/^\uFEFF/, ''));
      const names = new Map(Object.entries(j.users || {}).map(([k, v]) => [String(k), String((v && v.name) || '')]));
      orgCache = { mtime, set: new Set(names.keys()), names };
    }
  } catch { /* 没有快照就只按原规则 */ }
  return orgCache;
}

// ---- 外部联系人放行表（external-allow.json）：与 ERP 主档匹配上的供应商/客户人员，直接放行
const EXTERNAL_ALLOW_FILE = process.env.ERP_EXTERNAL_ALLOW || join(HERE, 'external-allow.json');
let extCache = { mtime: -1, set: new Set(), info: new Map() };
function externalAllowed() {
  try {
    const mtime = statSync(EXTERNAL_ALLOW_FILE).mtimeMs;
    if (extCache.mtime !== mtime) {
      const j = JSON.parse(readFileSync(EXTERNAL_ALLOW_FILE, 'utf8').replace(/^\uFEFF/, ''));
      const info = new Map(Object.entries(j.targets || {}).map(([k, v]) => [String(k), v || {}]));
      extCache = { mtime, set: new Set(info.keys()), info };
    }
  } catch { /* 没有这张表就只按原规则 */ }
  return extCache;
}

// ---- 一次性确认放行（confirm-sends.json）：发送人明确回复「确认发送」后，由会话写入一条 10 分钟有效记录，守卫消费后立即失效
const CONFIRM_FILE = process.env.ERP_CONFIRM_SENDS || join(HERE, 'confirm-sends.json');
const CONFIRM_TTL_MS = 10 * 60 * 1000;
function readConfirms() {
  try { return JSON.parse(readFileSync(CONFIRM_FILE, 'utf8').replace(/^\uFEFF/, '')) || {}; } catch { return {}; }
}
function writeConfirms(obj) {
  try { writeFileSync(CONFIRM_FILE, JSON.stringify(obj, null, 1) + '\n', 'utf8'); } catch { /* 写不进就不放行 */ }
}
/** 发送人+全部收件人 都在一条未过期记录里 → 返回被消费的那条；否则 null */
function takeConfirm(sender, ids) {
  const now = Date.now();
  const obj = readConfirms();
  const list = Array.isArray(obj.records) ? obj.records : [];
  const keep = [];
  let hit = null;
  for (const r of list) {
    if (!r || r.sender !== sender) { keep.push(r); continue; }
    const fresh = Number(r.expires || 0) > now;
    const covers = Array.isArray(r.targets) && ids.every((id) => r.targets.map(String).includes(String(id)));
    if (fresh && covers && !hit) { hit = r; continue; } // 命中即消费（不写回）
    if (fresh) keep.push(r);
  }
  if (hit) writeConfirms({ ...obj, records: keep });
  return hit;
}
/** 消息正文里是否疑似含公司业务敏感信息 */
const SENSITIVE = /(价格|单价|报价|成本|毛利|利润|采购价|销售价|成本价|供应商|来料|客户|合同|发票|税点|回在|回扣|佣金|库存|料号|物料|BOM|批次|订单|交期|排产|生产计划|工资|薪资|奖金|对账|应付|应收)/i;

// ---- 「需确认」台账：谁被问过、谁确认了、发给谁（每三天给管理员一份清单）
const CONFIRM_AUDIT = process.env.ERP_CONFIRM_AUDIT || join(HERE, 'confirm-audit.jsonl');
function logConfirmAudit(entry) {
  try {
    const tz = new Date(Date.now() + 8 * 3600e3).toISOString().replace('T', ' ').slice(0, 19);
    appendFileSync(CONFIRM_AUDIT, JSON.stringify({ at: `${tz}+08:00`, ...entry }) + '\n', 'utf8');
  } catch { /* 记不上不影响主流程 */ }
}

// ---- 被拦下的跨人发送留痕：append 一行 JSONL，由工作流轮询后及时告知管理员 ----
const BLOCK_LOG = process.env.ERP_BLOCK_LOG || join(HERE, 'blocked-sends.jsonl');
function logBlock(entry) {
  try {
    const tz = new Date(Date.now() + 8 * 3600e3).toISOString().replace('T', ' ').slice(0, 19);
    appendFileSync(BLOCK_LOG, JSON.stringify({ at: `${tz}+08:00`, ...entry }) + '\n', 'utf8');
  } catch { /* 记不上不影响拦截 */ }
}

/**
 * @param {{command: string, identity?: {wecom_id?: string, bh?: string}|null, recentSenders?: string[], extraRecipients?: string[]}} input
 *   extraRecipients  额外允许的收件人（桌面会话传最近 inbox 行里出现过的群 chatid）
 */
export function guardCommand({ command, identity = null, recentSenders = [], extraRecipients = [] }) {
  const cmd = String(command ?? '');
  if (!cmd.trim()) return allow(identity);
  let ident = identity && identity.wecom_id ? { wecom_id: String(identity.wecom_id), bh: identity.bh || '', conversation_id: identity.conversation_id || '' } : null;
  let cfg;
  try {
    cfg = loadConfig();
  } catch {
    return deny('守卫配置损坏，已拒绝执行', ident);
  }
  const hl = cfg.hard_limits || {};
  const denyVerbs = (hl.deny_verbs || []).map(lower);
  const denySwitches = (hl.deny_switches || []).map(lower);
  const denyEnv = (hl.deny_env || []).map(lower);
  const protectedOps = (cfg.protected_ops || []).map(lower);
  const adminIds = new Set((cfg.admin?.wecom_ids || []).map(String));
  const adminDtIds = new Set((cfg.admin?.dingtalk_ids || []).map(String));
  let established = !!ident;

  // 1) 受保护的环境变量：设置即拒（读/回显不管）
  const envSet = /(?:\$env:|^\s*|\s)(ERP_[A-Z_]+)\s*=|(?:^|\s)set\s+["']?(ERP_[A-Z_]+)["']?\s*=|\bexport\s+["']?(ERP_[A-Z_]+)=|SetEnvironmentVariable\(\s*["'](ERP_[A-Z_]+)["']/gi;
  for (const m of cmd.matchAll(envSet)) {
    const v = lower(m[1] || m[2] || m[3] || m[4]);
    if (denyEnv.includes(v)) return deny(`机器人不能设置环境变量 ${v.toUpperCase()}（那是管理员在本机维护时才用的开关），换不需要它的做法。`, ident);
  }

  const rawTokens = tokenize(cmd);
  // 展开 powershell -Command "..." / bash -c "..." / cmd /c "..." 里的嵌套命令，防止引号/脚本块绕过词法扫描
  const tokens = [];
  const expandQueue = [...rawTokens];
  let expandDepth = 0;
  while (expandQueue.length && expandDepth < 2000) {
    const tok = expandQueue.shift();
    expandDepth++;
    tokens.push(tok);
    if (tok !== ';' && /[\s;|&{}]/.test(tok) && /\.(?:ps1|py|mjs|cmd|exe)\b|\b(?:erp|wecom-cli|dws)\b/i.test(tok)) {
      const inner = tokenize(tok);
      if (inner.length > 1 || (inner.length === 1 && inner[0] !== tok)) {
        tokens.push(';');
        for (const sub of inner) expandQueue.push(sub);
      }
    }
  }
  const isAdmin = !!(ident && (adminIds.has(ident.wecom_id) || adminDtIds.has(ident.wecom_id)));
  if (!isAdmin && /\b(?:powershell|pwsh)(?:\.exe)?\b/i.test(cmd) && /(?:^|\s)-(?:e|ec|enc|encodedcommand)(?:\s|$)/i.test(cmd)) {
    return deny('非管理员会话禁止使用 PowerShell -EncodedCommand 编码执行命令。', ident);
  }
  const denyScripts = (hl.deny_scripts || []).map(lower);
  for (let i = 0; i < tokens.length; i++) {
    const t = unq(tokens[i]);
    // 1b) 不对机器人开放的脚本：整脚本拒（查库只走 erp_query.py —— 这些脚本用的是宿主身份，没有按人核菜单权限）
    if (denyScripts.includes(t)) return deny(`脚本 ${t} 不对机器人开放（查库只走 erp_query.py，导出用它的导出参数）。`, ident);
    // 1c) erp.ps1 / erp-bridge.ps1 / qms-bridge.ps1 缺省会话指向宿主操作员，非管理员一律禁止直接调用或读取
    if ((t === 'erp.ps1' || t === 'erp-bridge.ps1' || t === 'qms-bridge.ps1') && !isAdmin) {
      return deny(`${t} 仅限管理员使用；查询 ERP/QMS 请改用 erp_query / qms_query 工具，权限操作请改用 erp_perm 工具。`, ident);
    }
    // 1d) 非管理员禁止直接读取 sksoft-erp 内部审计日志或会话凭证文件
    if (!isAdmin && (t === 'write-log.jsonl' || t === '.erp-session.json' || /^erp-[^-]+-[^/]+\.json$/i.test(t))) {
      return deny(`非管理员会话禁止读取内部 ERP 文件 ${t}。`, ident);
    }
    // 1e) 非管理员禁止在命令行直接执行任意 .ps1 脚本（防止套壳脚本间接调起 erp.ps1）
    if (!isAdmin && /\.ps1$/i.test(t) && /(?:^|[\s;&|])(?:powershell(?:\.exe)?|pwsh(?:\.exe)?|&|\.)\s/i.test(cmd)) {
      return deny(`非管理员会话禁止执行 PowerShell 脚本 ${t}（查询请使用标准工具）。`, ident);
    }
    const isDws = /^dws(\.exe)?$/.test(t); // 钉钉 CLI：机器人身份只有 dws api（应用身份），发送接口按第 7b 条核收件人
    if (!SCRIPTS.has(t) && !/^wecom-cli(\.cmd)?$/.test(t) && !isDws) continue;
    const args = after(tokens, i);
    if (!args.length) continue;

    // 2) ERP 脚本的禁用动词 / 开关
    if (PS_SCRIPTS.has(t)) {
      for (const a of args) {
        const la = lower(strip(a));
        if (denyVerbs.includes(la)) return deny(`动词 ${strip(a)} 不对机器人开放（只在本机交互维护时用）。`, ident);
        if (denySwitches.includes(la)) return deny(`开关 ${strip(a)} 不对机器人开放。`, ident);
      }
      // 3) 高危批准必须带管理员同意消息的证据
      const sw = hl.switch_requires || {};
      for (const [need, reqs] of Object.entries(sw)) {
        if (!args.some((a) => lower(strip(a)) === lower(need))) continue;
        for (const r of reqs || []) {
          if (!args.some((a) => lower(strip(a)) === lower(r))) return deny(`${need} 必须同时带 ${r}（管理员在聊天里同意的那条消息的 msgid）。`, ident);
        }
      }
      // 4) 保护操作员的会话文件不能点名
      const sf = flagValue(args, '-sessionfile');
      const m = sf && basename(sf.replace(/\\/g, '/')).match(/^erp-([^-]+?)-[^/]*\.json$/i);
      if (m) {
        const sbh = lower(m[1]);
        if (protectedOps.includes(sbh)) return deny(`不能用受保护操作员 ${m[1]} 的会话。`, ident);
        if (ident?.bh && sbh !== lower(ident.bh)) return deny(`会话身份是 ${ident.bh}，命令却要用 ${m[1]} 的会话文件。`, ident);
      }
    }

    // 5) 按脚本禁用的参数（如 erp_query.py --bh 可以绕过企微→操作员的绑定）
    for (const [script, bad] of Object.entries(hl.deny_script_args || {})) {
      if (t !== lower(script)) continue;
      for (const b of bad || []) {
        if (args.some((a) => lower(strip(a)) === lower(b))) return deny(`${script} 不接受 ${b}（身份只能来自 --wecom-id，由发送者决定）。`, ident);
      }
    }

    // 6) 身份绑定：命令里的 wecom id 必须就是本会话的发送者
    //    engram-erp.mjs 的身份是位置参数（recall / follow / search / log-chat / remember-* / share-dept <wecom_id>），所以它后面的每个企微 id 都要核对
    const idArgs = t === 'engram-erp.mjs' ? args.map((a) => strip(a)).filter((a) => /^wob_[A-Za-z0-9_-]+$/i.test(a)) : [];
    const wid = t === 'erp-bridge.ps1' ? flagValue(args, '-wecomid') : (t === 'erp_query.py' || t === 'perm_flow.py' || t === 'engram-erp.mjs') ? flagValue(args, '--wecom-id', '--wecom') : '';
    for (const w of [wid, ...idArgs]) {
      if (!w) continue;
      if (established && w !== ident.wecom_id) return deny(`会话身份是 ${ident.wecom_id}，命令却用了 ${w}：只处理发送者本人的事。`, ident);
      if (!established) {
        if (recentSenders.length && !recentSenders.includes(w)) return deny(`${w} 不是最近给机器人发过消息的人，不能以这个身份操作。`, ident);
        ident = { wecom_id: w, bh: ident?.bh || '' };
        established = true; // 一条命令里先确立身份、后面又换人的，按上面的分支拒
      }
    }
    // 同一条 bridge 命令里的 -Bh 就是该企微账号对应的操作员编号（注册 bind / ensure / perms 都这样写），记下来供会话文件核对
    const bhArg = t === 'erp-bridge.ps1' ? flagValue(args, '-bh') : '';
    if (bhArg && ident && (!wid || wid === ident.wecom_id)) ident = { ...ident, bh: bhArg };

    // 7) 收件人：回复只能发给发送者本人、管理员（通知用）或最近有消息的群；转发给第三个人不走机器人
    if ((hl.recipient_rule || 'sender_or_admin') !== 'off') {
      const extra = new Set((extraRecipients || []).map(String));
      let rcpt = '';
      if (t === 'send-wecom.mjs') rcpt = strip(args[0]);
      else if (t === 'export_deliver.mjs') rcpt = flagValue(args, '--user');
      else if (/^wecom/.test(unq(tokens[i])) && args.some((a) => lower(a) === 'send')) rcpt = flagValue(args, '--chat-id');
      if (rcpt && /^wob_/i.test(rcpt) && ident && rcpt !== ident.wecom_id && !adminIds.has(rcpt) && !extra.has(rcpt)) {
        return deny(`会话身份是 ${ident.wecom_id}，不能把内容发给 ${rcpt}。`, ident);
      }
      // 7b) 钉钉机器人发送（dws api）：私信/工作通知的 userId、群消息的会话 id 同样只能是当前会话或管理员
      if (isDws && lower(args[0]) === 'api') {
        const path = lower(args[2] || '');
        const admin = ident && (adminIds.has(ident.wecom_id) || adminDtIds.has(ident.wecom_id));
        // 7c) 按发送者放开的收件人（config: hard_limits.sender_recipients[发送者] = [userId…]）
        const senderExtra = new Set((ident && hl.sender_recipients?.[ident.wecom_id] || []).map(String));
        let body = null;
        const rawData = flagValue(args, '--data', '-d');
        if (rawData) {
          try {
            body = JSON.parse(rawData);
          } catch {
            return deny('dws api --data 非合法 JSON，已拒绝执行', ident);
          }
        }
        if (body && ident && !admin) {
          if (path.includes('/robot/otomessages/batchsend') || path.includes('/robot/otomessages/send') || path.includes('/asyncsend_v2')) {
            const ids = Array.isArray(body.userIds) ? body.userIds.map(String)
              : [body.userId, body.userid_list, body.useridList].flatMap((v) => String(v || '').split(',')).map((s) => s.trim()).filter(Boolean);
            const org = orgUsers();
            const bad = ids.filter((r) => r !== ident.wecom_id && !adminIds.has(r) && !adminDtIds.has(r) && !extra.has(r) && !senderExtra.has(r) && !org.set.has(r) && !externalAllowed().set.has(r));
            if (bad.length) {
              // 发送人已明确回复「确认发送」→ 一次性放行
              const cf = takeConfirm(ident.wecom_id, bad);
              if (cf) {
                /* 发送人已确认，属正常放行：不记入「被拦」台账、不触发全员通知，只写确认台账 */
                const txt = (() => { try { return String(body.msgParam || body.content || body.text || '').slice(0, 40); } catch { return ''; } })();
                logConfirmAudit({ action: 'confirmed', sender: ident.wecom_id, sender_name: org.names.get(ident.wecom_id) || '', targets: bad, snippet: txt });
              } else {
                const bodyText = JSON.stringify(body || {});
                const sensitive = SENSITIVE.test(bodyText);
                logBlock({ kind: 'dm', sender: ident.wecom_id, sender_name: org.names.get(ident.wecom_id) || '', targets: bad, reason: sensitive ? 'needs_confirm' : 'not_in_org' });
                if (sensitive) logConfirmAudit({ action: 'asked', sender: ident.wecom_id, sender_name: org.names.get(ident.wecom_id) || '', targets: bad, snippet: String((() => { try { return body.msgParam || body.content || body.text || ''; } catch { return ''; } })()).slice(0, 40) });
                return deny(
                  (sensitive
                    ? `这条消息疑似包含公司业务敏感信息（价格/成本/供应商/客户/库存/订单等），收件人又不在公司成员与白名单里。` +
                      `请先向发送人确认：您准备发送的消息可能包含公司敏感信息，请确认是否发送？` +
                      `发送人回复「确认发送」后，先登记这次确认、再按同样的参数重发一次即可放行。（内部提示：登记文件是本目录 confirm-sends.json，records 里写 {sender,targets,expires}，有效期 10 分钟、用一次即失效。）`
                    : `会话身份是 ${ident.wecom_id}，不能把内容发给 ${bad.join('、')}（这些不是本公司钉钉成员；内部同事之间可以互发）。`) +
                    ` 收件人：${bad.join('、')}`,
                  ident,
                );
              }
            }
          } else if (path.includes('/robot/groupmessages/send') || path.endsWith('/chat/send')) {
            const cid = String(body.openConversationId || body.chatid || '');
            if (cid && cid !== ident.conversation_id && !extra.has(cid)) {
              logBlock({ kind: 'group', sender: ident.wecom_id, sender_name: orgUsers().names.get(ident.wecom_id) || '', targets: [cid], reason: 'other_group' });
              return deny(`当前会话是 ${ident.conversation_id || '（未知）'}，命令却要发到群 ${cid}：只回复当前会话。`, ident);
            }
          }
        }
      }
    }
  }
  return allow(ident);
}

// ---------- 命令行入口 ----------
if (process.argv[1] && basename(process.argv[1]) === 'guard-command.mjs') {
  let s = '';
  for await (const chunk of process.stdin) s += chunk;
  let input = {};
  let inputOk = true;
  if (s.trim()) {
    try {
      input = JSON.parse(s);
    } catch {
      inputOk = false;
    }
    if (inputOk && (!input || typeof input !== 'object' || Array.isArray(input))) {
      inputOk = false;
    }
  }
  const r = inputOk
    ? guardCommand({ command: input.command, identity: input.identity ?? null, recentSenders: input.recentSenders, extraRecipients: input.extraRecipients })
    : deny('守卫输入格式异常', null);
  process.stdout.write(JSON.stringify(r));
}
