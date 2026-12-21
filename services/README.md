# NuVo Host Services & Operational Assets (`nuvo_agent`)

This directory consolidates NuVo factory-specific standalone services, scripts, prompts, skills, and sanitized config templates that previously lived only on the Windows host (`D:\work\...`).

> **Zero-disruption migration**: Host runtime directories (`D:\work\erp-platform`, `D:\work\kustom-qms`, `D:\work\lan-share`, `D:\work\sksoft-erp`, `D:\work\ickey`, `D:\work\erp-pilot`) continue running in place while we gradually point host launchers and scheduled tasks at `D:\work\nuvo_agent`.

## Layout

| Path | Origin on host | Scope |
| --- | --- | --- |
| `services/erp_platform/` | `D:\work\erp-platform` | SMT PDA web server (`tools/smt-pda/`), ERP pipe ops (`integration/sksoft/smt_ops.py`), SQLite store (`integration/smt_store.py`), SMT Pulsar workflows (`workflows/smt/`) |
| `services/kustom_qms/` | `D:\work\kustom-qms` | QMS read-only CLI (`qmsquery/qms_query.py`) and hardened IQC 155-line + SQL writer (`qms_iqc_write.py`, `qms_iqc_write_exec.ps1`) |
| `services/lan_share/` | `D:\work\lan-share` | Controlled factory SMB/LAN share browser, search, and export (`lan_share.py`) |
| `services/sksoft_erp/` | `D:\work\sksoft-erp` | Core PowerShell ERP CLI, named-pipe daemon, bridge, and workflow helpers (`erp.ps1`, `erp-daemon.ps1`, `erp-bridge.ps1`, `erp-query.ps1`, `erp-workflow.ps1`, `erp-export.ps1`) |
| `services/ickey/` | `D:\work\ickey` | Read-only Ickey (云汉芯城) electronic part & BOM quote query (`ickey_query.py`) |
| `skills/` | `D:\work\erp-pilot\agent-home\skills` + `D:\work\ickey\SKILL.md` | 11 on-demand Pi `SKILL.md` playbooks |
| `prompts/host/` | `D:\work\erp-pilot\prompts` | Sanitized NuVo DingTalk / WeCom / QMS / ERP host prompt modules |
| `scripts/ops/` | `D:\work\erp-pilot\*.ps1/.py` | Host stack launcher, Tailscale Funnel meeting tunnel, robot receiver launcher, Engram Dream helper, ERP/QMS refresh scripts |
| `config/*.example.json` | `D:\work\erp-state\`, `D:\work\lan-share\`, `D:\work\kustom-qms\`, `D:\work\erp-pilot\` | Sanitized config templates (real UIDs, tokens, shares, and runtime DBs stay on the host and are never committed) |
