#!/usr/bin/env python3
"""Read-only onboarding and configuration consistency preflight checker.

Covers:
  - permissions.json duplicate IDs, roles without backend accounts, cross-person collisions
  - SSOT drift across permissions.json <-> erp-wecom-map.json <-> qms-wecom-map.json
  - mailboxes.json & coremail-mailboxes.json schema, DPAPI presence, allow_send policy
  - printer-routing.json target integrity & pending_shared_printers
  - Optional --probe-mail (TLS cert/handshake + read-only IMAP list/search when mail_client is available)
  - Optional --probe-printers (Windows Get-Printer + net view for \\\\HOST\\Share printers)

Pure stdlib, 100% read-only, zero secrets printed.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import sync_identity_maps as sim  # noqa: E402

DEFAULT_PILOT_DIR = r"D:\work\erp-pilot"
DEFAULT_ERP_MAP = sim.DEFAULT_ERP_MAP_FILE
DEFAULT_QMS_MAP = sim.DEFAULT_QMS_MAP_FILE

ERP_ROLES = frozenset(
    {
        "erp_reader",
        "erp_stock_draft",
        "erp_stock_out",
        "erp_plan_draft",
        "erp_po_confirm",
        "erp_mrp_compile",
        "erp_cg_plan_draft",
        "erp_write",
    }
)
QMS_ROLES = frozenset(
    {
        "qms_reader",
        "qms_qa_write",
        "qms_tracking_write",
        "qms_process_write",
        "qms_patrol_write",
        "qms_write",
    }
)
KNOWN_SHARED_ADMIN_IDENTITIES = frozenset({"MALL", "MATZ"})
_UNC_PRINTER_RE = re.compile(r"^\\\\([^\\]+)\\.+$")
_HEALTHY_PRINTER_STATUSES = frozenset({"normal", "idle", "printing", "0", "3", "4"})


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off", ""):
            return False
    return default


def _scrub_secret(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for sec in secrets:
        if sec:
            out = out.replace(sec, "***")
    return out[:200]


def _load_json_optional(path: Path) -> tuple[dict[str, Any] | None, str]:
    if not path.is_file():
        return None, f"missing:{path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return None, f"corrupt:{path}:{exc}"
    if not isinstance(raw, dict):
        return None, f"invalid_root:{path}"
    return raw, ""


def _add(findings: list[dict[str, Any]], severity: str, check: str, message: str, **details: Any) -> None:
    item: dict[str, Any] = {"severity": severity, "check": check, "message": message}
    if details:
        item["details"] = details
    findings.append(item)


def _check_identities_and_collisions(perm_data: dict[str, Any], findings: list[dict[str, Any]]) -> None:
    identities = perm_data.get("identities")
    if not isinstance(identities, dict):
        _add(findings, "ERROR", "permissions_schema", "permissions.json missing dict 'identities'")
        return

    id_owners: dict[str, list[str]] = {}
    erp_owners: dict[str, list[str]] = {}
    qms_owners: dict[str, list[str]] = {}

    for pname, pval in sorted(identities.items()):
        if isinstance(pval, list):
            for uid in sim.extract_channel_uids(pval):
                id_owners.setdefault(uid, []).append(str(pname))
            continue
        if not isinstance(pval, dict):
            _add(
                findings,
                "ERROR",
                "permissions_schema",
                f"{pname} identity entry must be dict or legacy list",
                identity=pname,
            )
            continue
        for uid in sim.extract_channel_uids(pval.get("ids")):
            id_owners.setdefault(uid, []).append(str(pname))
        raw_roles = pval.get("roles")
        if raw_roles is not None and not isinstance(raw_roles, list):
            _add(
                findings,
                "ERROR",
                "permissions_schema",
                f"{pname}.roles must be a list",
                identity=pname,
            )
            roles: set[str] = set()
        else:
            roles = {str(r).strip() for r in (raw_roles or []) if isinstance(r, str)}
        raw_accts = pval.get("accounts")
        if raw_accts is not None and not isinstance(raw_accts, dict):
            _add(
                findings,
                "ERROR",
                "permissions_schema",
                f"{pname}.accounts must be a dict",
                identity=pname,
            )
            accts: dict[str, Any] = {}
        else:
            accts = raw_accts if isinstance(raw_accts, dict) else {}

        ep, ep_err = sim.parse_erp_strict(accts.get("erp"), require_dict=True)
        if ep_err:
            _add(
                findings,
                "ERROR",
                "permissions_schema",
                f"{pname}.accounts.erp invalid: {ep_err}",
                identity=pname,
                system="erp",
                error=ep_err,
            )
        qp, qp_err = sim.parse_qms_strict(accts.get("qms"))
        if qp_err:
            _add(
                findings,
                "ERROR",
                "permissions_schema",
                f"{pname}.accounts.qms invalid: {qp_err}",
                identity=pname,
                system="qms",
                error=qp_err,
            )
        mail_acct = str(accts.get("mail") or "").strip()
        coremail_acct = str(accts.get("coremail") or "").strip()

        if (roles & ERP_ROLES) and ep is None and not ep_err:
            _add(
                findings,
                "WARN",
                "role_without_backend_account",
                f"{pname} has ERP role(s) {sorted(roles & ERP_ROLES)} without accounts.erp",
                identity=pname,
                system="erp",
                roles=sorted(roles & ERP_ROLES),
            )
        if (roles & QMS_ROLES) and qp is None and not qp_err:
            _add(
                findings,
                "WARN",
                "role_without_backend_account",
                f"{pname} has QMS role(s) {sorted(roles & QMS_ROLES)} without accounts.qms",
                identity=pname,
                system="qms",
                roles=sorted(roles & QMS_ROLES),
            )
        if "mail_user" in roles and not mail_acct:
            _add(
                findings,
                "WARN",
                "role_without_backend_account",
                f"{pname} has mail_user without accounts.mail",
                identity=pname,
                system="mail",
            )
        if (roles & {"coremail_reader", "coremail_user"}) and not coremail_acct:
            _add(
                findings,
                "WARN",
                "role_without_backend_account",
                f"{pname} has coremail role without accounts.coremail",
                identity=pname,
                system="coremail",
            )

        if ep is not None:
            default_bh, overrides = ep
            for bh in {default_bh.lower(), *(v.lower() for v in overrides.values())}:
                erp_owners.setdefault(bh, []).append(str(pname))
        if qp is not None:
            for db, acct in qp.items():
                qms_owners.setdefault(f"{db}:{acct.lower()}", []).append(str(pname))

    for uid, owners in sorted(id_owners.items()):
        if len(owners) > 1:
            _add(
                findings,
                "ERROR",
                "identity_duplicate_ids",
                f"UID {uid} appears in multiple identities: {owners}",
                uid=uid,
                identities=owners,
            )

    for acct, owners in sorted(erp_owners.items()):
        uniq = sorted(set(owners))
        if len(uniq) > 1:
            sev = "INFO" if set(uniq) <= KNOWN_SHARED_ADMIN_IDENTITIES else "WARN"
            _add(
                findings,
                sev,
                "cross_person_account_collision",
                f"ERP operator '{acct}' shared by {uniq}",
                system="erp",
                account=acct,
                identities=uniq,
            )
    for acct, owners in sorted(qms_owners.items()):
        uniq = sorted(set(owners))
        if len(uniq) > 1:
            sev = "INFO" if set(uniq) <= KNOWN_SHARED_ADMIN_IDENTITIES else "WARN"
            _add(
                findings,
                sev,
                "cross_person_account_collision",
                f"QMS account '{acct}' shared by {uniq}",
                system="qms",
                account=acct,
                identities=uniq,
            )


def _check_mail_config(
    perm_data: dict[str, Any],
    pilot_dir: Path,
    svc_key: str,
    cfg_filename: str,
    findings: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[str]]:
    cfg_path = pilot_dir / cfg_filename
    cfg, err = _load_json_optional(cfg_path)
    identities = perm_data.get("identities") if isinstance(perm_data.get("identities"), dict) else {}
    referenced: dict[str, list[str]] = {}
    for pname, pval in sorted(identities.items()):
        if not isinstance(pval, dict):
            continue
        raw_accts = pval.get("accounts")
        if not isinstance(raw_accts, dict):
            continue
        acct = str(raw_accts.get(svc_key) or "").strip()
        if acct:
            referenced.setdefault(acct, []).append(str(pname))
    if err:
        if referenced:
            _add(findings, "ERROR", "mail_config_sanity", f"{cfg_filename} unavailable ({err}) but referenced by {referenced}")
        else:
            _add(findings, "INFO", "mail_config_sanity", f"{cfg_filename} skipped ({err})")
        return None, []
    assert cfg is not None
    defaults = cfg.get("defaults") if isinstance(cfg.get("defaults"), dict) else {}
    accounts = cfg.get("accounts") if isinstance(cfg.get("accounts"), dict) else {}
    ready_accounts: list[str] = []

    for acct, owners in sorted(referenced.items()):
        entry = accounts.get(acct)
        if not isinstance(entry, dict):
            _add(
                findings,
                "ERROR",
                "mail_config_sanity",
                f"{svc_key} account '{acct}' referenced by {owners} missing from {cfg_filename}",
                service=svc_key,
                account=acct,
                identities=owners,
            )
            continue
        host = str(entry.get("imap_host") or defaults.get("imap_host") or "").strip()
        port = entry.get("imap_port") or defaults.get("imap_port")
        if not host or not port:
            _add(
                findings,
                "ERROR",
                "mail_config_sanity",
                f"{svc_key} account '{acct}' missing imap_host/imap_port",
                service=svc_key,
                account=acct,
            )
            continue
        if svc_key == "coremail":
            allow_send_raw = entry["allow_send"] if "allow_send" in entry else defaults.get("allow_send")
            if _parse_bool(allow_send_raw, default=False):
                _add(
                    findings,
                    "WARN",
                    "mail_config_sanity",
                    f"coremail pilot account '{acct}' has allow_send=true",
                    service=svc_key,
                    account=acct,
                )
        pwd = str(entry.get("password") or "").strip()
        if pwd.startswith("dpapi:"):
            secret_rel = pwd[6:].strip()
            secret_path = pilot_dir / secret_rel
            if not secret_rel or not secret_path.is_file():
                _add(
                    findings,
                    "WARN",
                    "mail_config_sanity",
                    f"pending_dpapi_enrollment: {svc_key}/{acct} ({owners}) missing {secret_path}",
                    service=svc_key,
                    account=acct,
                    identities=owners,
                    reason="pending_dpapi_enrollment",
                )
                continue
        elif pwd:
            _add(
                findings,
                "WARN",
                "mail_config_sanity",
                f"{svc_key}/{acct} uses plaintext 'password' field instead of dpapi:",
                service=svc_key,
                account=acct,
                reason="plaintext_password_field",
            )
        elif str(entry.get("password_file") or "").strip():
            _add(
                findings,
                "WARN",
                "mail_config_sanity",
                f"{svc_key}/{acct} uses 'password_file' instead of dpapi:",
                service=svc_key,
                account=acct,
                reason="password_file_field",
            )
        elif str(entry.get("password_env") or "").strip():
            _add(
                findings,
                "WARN",
                "mail_config_sanity",
                f"{svc_key}/{acct} uses 'password_env' instead of dpapi:",
                service=svc_key,
                account=acct,
                reason="password_env_field",
            )
        ready_accounts.append(acct)

    unreferenced = sorted(k for k in accounts if k not in referenced)
    if unreferenced:
        _add(
            findings,
            "INFO",
            "mail_config_sanity",
            f"{cfg_filename} has {len(unreferenced)} unreferenced account(s)",
            service=svc_key,
            count=len(unreferenced),
            sample=unreferenced[:10],
        )
    return cfg, ready_accounts


def _check_printers(pilot_dir: Path, findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    cfg_path = pilot_dir / "printer-routing.json"
    cfg, err = _load_json_optional(cfg_path)
    if err:
        _add(findings, "WARN", "printer_routing_sanity", f"printer-routing.json unavailable ({err})")
        return None
    assert cfg is not None
    printers = cfg.get("printers")
    if not isinstance(printers, dict):
        _add(findings, "ERROR", "printer_routing_sanity", "printer-routing.json missing dict 'printers'")
        return cfg

    for key in ("default_printer", "fallback_printer"):
        val = str(cfg.get(key) or "").strip()
        if val and val not in printers:
            _add(
                findings,
                "ERROR",
                "printer_routing_sanity",
                f"{key} '{val}' not registered in printers",
                field=key,
                target=val,
            )
    for map_key in ("by_contact_id", "by_role"):
        mapping = cfg.get(map_key)
        if isinstance(mapping, dict):
            for k, v in sorted(mapping.items()):
                target = str((v.get("printer") if isinstance(v, dict) else v) or "").strip()
                if target and target not in printers:
                    _add(
                        findings,
                        "ERROR",
                        "printer_routing_sanity",
                        f"{map_key}[{k!r}] references unregistered printer '{target}'",
                        field=map_key,
                        key=k,
                        target=target,
                    )
    for pname, pmeta in sorted(printers.items()):
        if not isinstance(pmeta, dict):
            continue
        allowed = pmeta.get("allowed_contact_ids")
        if allowed is not None:
            if not isinstance(allowed, list) or not all(
                isinstance(x, str) and x.startswith(("dws:", "wecom:")) for x in allowed
            ):
                _add(
                    findings,
                    "WARN",
                    "printer_routing_sanity",
                    f"printer '{pname}' has malformed allowed_contact_ids",
                    printer=pname,
                )
    pending = cfg.get("pending_shared_printers")
    if isinstance(pending, dict) and pending:
        _add(
            findings,
            "WARN",
            "printer_routing_sanity",
            f"{len(pending)} pending_shared_printers awaiting approval/auth: {sorted(pending)}",
            pending=sorted(pending),
        )
    return cfg


def _tls_probe(host: str, port: int, use_tls: bool, timeout: float = 8.0) -> dict[str, Any]:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            if use_tls:
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
                    cert = tls_sock.getpeercert() or {}
                    sans = [v for k, v in cert.get("subjectAltName", ()) if k == "DNS"]
                    return {"ok": True, "tls": True, "sans": sans[:5]}
            return {"ok": True, "tls": False}
    except Exception as exc:
        return {"ok": False, "tls": use_tls, "error": f"{type(exc).__name__}: {exc}"}


def _probe_mail_live(
    svc_key: str,
    cfg: dict[str, Any],
    cfg_filename: str,
    ready_accounts: list[str],
    pilot_dir: Path,
    findings: list[dict[str, Any]],
) -> None:
    defaults = cfg.get("defaults") if isinstance(cfg.get("defaults"), dict) else {}
    accounts = cfg.get("accounts") if isinstance(cfg.get("accounts"), dict) else {}
    if not ready_accounts:
        _add(findings, "INFO", "probe_mail", f"{svc_key}: no enrolled accounts to probe")
        return

    seen_endpoints: dict[tuple[str, int, bool], dict[str, Any]] = {}
    mail_mod = None
    mail_import_err = ""
    try:
        from workflows.aide import mail_client as _mc  # type: ignore[import-not-found]

        mail_mod = _mc
    except ImportError:
        mail_mod = None
    except Exception as exc:
        mail_mod = None
        mail_import_err = f"{type(exc).__name__}: {str(exc)[:120]}"
        _add(
            findings,
            "WARN",
            "probe_mail_imap",
            f"failed to import workflows.aide.mail_client: {mail_import_err}",
            service=svc_key,
        )

    mailboxes_path = pilot_dir / cfg_filename
    import os as _os

    for acct in ready_accounts:
        entry = accounts[acct]
        host = str(entry.get("imap_host") or defaults.get("imap_host") or "").strip()
        raw_port = entry.get("imap_port") if entry.get("imap_port") is not None else defaults.get("imap_port")
        try:
            port = int(raw_port if raw_port is not None else 993)
        except (TypeError, ValueError):
            _add(
                findings,
                "ERROR",
                "probe_mail_tls",
                f"{svc_key}/{acct} invalid imap_port={raw_port!r}",
                service=svc_key,
                account=acct,
            )
            continue
        sec = str(entry.get("imap_security") or defaults.get("imap_security") or "").strip().lower()
        if sec in ("ssl", "tls", "imaps"):
            use_tls = True
        elif sec in ("starttls", "plain", "none"):
            use_tls = False
        elif "imap_ssl" in entry:
            use_tls = _parse_bool(entry.get("imap_ssl"), default=True)
        elif "imap_ssl" in defaults:
            use_tls = _parse_bool(defaults.get("imap_ssl"), default=True)
        else:
            # Align with mail_client.py default ("ssl").
            use_tls = True
        ep_key = (host, port, use_tls)
        if ep_key not in seen_endpoints:
            res = _tls_probe(host, port, use_tls)
            seen_endpoints[ep_key] = res
            _add(
                findings,
                "INFO" if res["ok"] else "ERROR",
                "probe_mail_tls",
                f"{svc_key} {host}:{port} tls={'ok' if res['ok'] else 'fail'}",
                service=svc_key,
                host=host,
                port=port,
                **res,
            )
        if mail_mod is None or not sys.platform.startswith("win"):
            _add(
                findings,
                "INFO",
                "probe_mail_imap",
                f"{svc_key}/{acct} IMAP login probe skipped (requires Windows + workflows.aide.mail_client)",
                service=svc_key,
                account=acct,
            )
            continue
        secrets: list[str] = []
        pwd_env = str(entry.get("password_env") or defaults.get("password_env") or "").strip()
        if pwd_env and _os.environ.get(pwd_env):
            secrets.append(_os.environ[pwd_env])
        raw_pwd = str(entry.get("password") or "").strip()
        if raw_pwd and not raw_pwd.startswith("dpapi:"):
            secrets.append(raw_pwd)
        try:
            mail_cfg, meta = mail_mod.load_mailbox_entry(mailboxes_path, acct)
            cfg_pwd = getattr(mail_cfg, "password", "")
            if isinstance(cfg_pwd, str) and cfg_pwd:
                secrets.append(cfg_pwd)
            cred_state = str(meta.get("_credential_state") or "")
            if cred_state != "ok":
                _add(
                    findings,
                    "WARN" if cred_state == "missing" else "ERROR",
                    "probe_mail_imap",
                    f"{svc_key}/{acct} credential state={cred_state}",
                    service=svc_key,
                    account=acct,
                    credential_state=cred_state,
                )
                continue
            client = mail_mod.MailClient(mail_cfg)
            conn_res = client.test_connection(check_smtp=False)
            folders_res = client.list_folders()
            try:
                search_res = client.search_messages(folder="INBOX", query="test", limit=1, scan_window=1)
            except TypeError:
                search_res = client.search_messages(folder="INBOX", query="test", limit=1)
            ok = bool(conn_res.get("ok") and folders_res.get("ok") and search_res.get("ok"))
            _add(
                findings,
                "INFO" if ok else "ERROR",
                "probe_mail_imap",
                f"{svc_key}/{acct} IMAP probe {'ok' if ok else 'failed'}",
                service=svc_key,
                account=acct,
                folder_count=len(folders_res.get("folders") or []),
                fallback_filter=search_res.get("fallback_filter"),
                fallback_reason=search_res.get("fallback_reason"),
                skipped_unfetchable_count=search_res.get("skipped_unfetchable_count", 0),
            )
        except Exception as exc:
            _add(
                findings,
                "ERROR",
                "probe_mail_imap",
                f"{svc_key}/{acct} IMAP probe error: {type(exc).__name__}",
                service=svc_key,
                account=acct,
                error=_scrub_secret(str(exc), secrets),
            )


def _probe_printers_live(printer_cfg: dict[str, Any] | None, findings: list[dict[str, Any]]) -> None:
    if sys.platform != "win32":
        _add(findings, "INFO", "probe_printers", "SKIP: printer probe requires Windows")
        return
    if not printer_cfg or not isinstance(printer_cfg.get("printers"), dict):
        return
    installed: dict[str, dict[str, Any]] = {}
    try:
        ps = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Get-Printer | Select-Object Name,PrinterStatus,WorkOffline,ShareName | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        _add(findings, "WARN", "probe_printers", f"Get-Printer invocation failed: {type(exc).__name__}: {exc}")
        ps = None
    if ps is not None:
        if ps.returncode == 0 and ps.stdout.strip():
            try:
                raw = json.loads(ps.stdout.strip())
                rows = raw if isinstance(raw, list) else [raw]
                for r in rows:
                    if isinstance(r, dict) and r.get("Name"):
                        installed[str(r["Name"])] = r
            except ValueError as exc:
                _add(findings, "WARN", "probe_printers", f"Get-Printer JSON parse failed: {exc}")
        else:
            _add(findings, "WARN", "probe_printers", f"Get-Printer failed rc={ps.returncode}")

    checked_hosts: set[str] = set()
    for pname in sorted(printer_cfg["printers"]):
        if pname in installed:
            info = installed[pname]
            offline = bool(info.get("WorkOffline"))
            status_val = info.get("PrinterStatus")
            status_str = str(status_val).strip().lower() if status_val is not None else ""
            bad_status = bool(status_str) and status_str not in _HEALTHY_PRINTER_STATUSES
            _add(
                findings,
                "WARN" if (offline or bad_status) else "INFO",
                "probe_printers",
                f"printer '{pname}' installed status={status_val} offline={offline}",
                printer=pname,
                status=status_val,
                work_offline=offline,
            )
        else:
            _add(
                findings,
                "WARN",
                "probe_printers",
                f"printer '{pname}' not found in local Get-Printer",
                printer=pname,
            )
        m = _UNC_PRINTER_RE.match(pname)
        if m:
            host = m.group(1)
            if host.lower() not in checked_hosts:
                checked_hosts.add(host.lower())
                try:
                    nv = subprocess.run(
                        ["net", "view", f"\\\\{host}"],
                        capture_output=True,
                        timeout=10,
                    )
                    out = (nv.stdout + nv.stderr).decode("gbk", "replace").strip().replace("\r\n", " ")[:180]
                    _add(
                        findings,
                        "INFO" if nv.returncode == 0 else "WARN",
                        "probe_printer_smb",
                        f"net view \\\\{host} rc={nv.returncode}",
                        host=host,
                        rc=nv.returncode,
                        detail=out,
                    )
                except (subprocess.TimeoutExpired, OSError) as exc:
                    _add(
                        findings,
                        "WARN",
                        "probe_printer_smb",
                        f"net view \\\\{host} failed: {type(exc).__name__}: {exc}",
                        host=host,
                    )


def run_preflight(
    *,
    pilot_dir: Path,
    erp_map: Path,
    qms_map: Path,
    probe_mail: bool = False,
    mail_service: str = "all",
    probe_printers: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    perm_path = pilot_dir / "permissions.json"
    perm_data, perm_err = _load_json_optional(perm_path)
    if perm_err:
        _add(findings, "ERROR", "permissions_schema", f"permissions.json unavailable: {perm_err}")
        return _summarize(findings, strict=strict)
    assert perm_data is not None

    _check_identities_and_collisions(perm_data, findings)

    erp_data, erp_err = _load_json_optional(erp_map)
    qms_data, qms_err = _load_json_optional(qms_map)
    if erp_err or qms_err:
        _add(findings, "ERROR", "ssot_map_drift", f"map unreadable: erp={erp_err or 'ok'} qms={qms_err or 'ok'}")
    else:
        assert erp_data is not None and qms_data is not None
        drift = sim.compute_map_drift(perm_data, erp_data, qms_data)
        if not drift["ok"]:
            _add(
                findings,
                "ERROR",
                "ssot_map_drift",
                f"SSOT drift detected: erp={drift['counts']['erp_drifts']} qms={drift['counts']['qms_drifts']} dup={drift['counts']['duplicate_ids']} schema={drift['counts']['schema_errors']}",
                **drift,
            )

    mail_cfgs: dict[str, tuple[dict[str, Any] | None, str, list[str]]] = {}
    if mail_service in ("all", "mail"):
        c, r = _check_mail_config(perm_data, pilot_dir, "mail", "mailboxes.json", findings)
        mail_cfgs["mail"] = (c, "mailboxes.json", r)
    if mail_service in ("all", "coremail"):
        c, r = _check_mail_config(perm_data, pilot_dir, "coremail", "coremail-mailboxes.json", findings)
        mail_cfgs["coremail"] = (c, "coremail-mailboxes.json", r)

    printer_cfg = _check_printers(pilot_dir, findings)

    if probe_mail:
        for svc_key, (cfg, fname, ready) in mail_cfgs.items():
            if cfg is not None:
                _probe_mail_live(svc_key, cfg, fname, ready, pilot_dir, findings)

    if probe_printers:
        _probe_printers_live(printer_cfg, findings)

    return _summarize(findings, strict=strict)


def _summarize(findings: list[dict[str, Any]], *, strict: bool) -> dict[str, Any]:
    errors = sum(1 for f in findings if f["severity"] == "ERROR")
    warns = sum(1 for f in findings if f["severity"] == "WARN")
    infos = sum(1 for f in findings if f["severity"] == "INFO")
    ok = (errors == 0) and (not strict or warns == 0)
    return {
        "ok": ok,
        "strict": strict,
        "summary": {"errors": errors, "warnings": warns, "infos": infos},
        "findings": findings,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Read-only onboarding and config consistency preflight checker.")
    p.add_argument("--pilot-dir", default=DEFAULT_PILOT_DIR)
    p.add_argument("--erp-map", default=DEFAULT_ERP_MAP)
    p.add_argument("--qms-map", default=DEFAULT_QMS_MAP)
    p.add_argument("--probe-mail", action="store_true", help="Probe TLS (and read-only IMAP if available) for enrolled mailboxes.")
    p.add_argument("--mail-service", choices=["all", "mail", "coremail"], default="all")
    p.add_argument("--probe-printers", action="store_true", help="Probe Windows Get-Printer and SMB shares.")
    p.add_argument("--strict", action="store_true", help="Treat WARN findings as failure (exit 1).")
    p.add_argument("--json", action="store_true", help="Print JSON output (default).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = run_preflight(
        pilot_dir=Path(args.pilot_dir),
        erp_map=Path(args.erp_map),
        qms_map=Path(args.qms_map),
        probe_mail=bool(args.probe_mail),
        mail_service=args.mail_service,
        probe_printers=bool(args.probe_printers),
        strict=bool(args.strict),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
