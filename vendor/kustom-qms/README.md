# `vendor/kustom-qms` — Read-Only Versioned Mirror

This directory is a **read-only versioned mirror** of the host-side QMS write helper scripts deployed at:

- Origin: `D:\work\kustom-qms\`

## Mirrored Files
- `qms_iqc_write.py` — strict supplier-code lookup (fail-closed on ambiguous codes) and unaudited IQC draft (`审核=0`) + `.txt` creator
- `qms_iqc_write_exec.ps1` — PowerShell SQL transaction executor invoked by `qms_iqc_write.py`
- `qms-iqc-pilot.json` — pilot inspector whitelist mapping

## Rules
- **Do NOT edit files here directly.** Make changes in `D:\work\kustom-qms\` and re-sync the mirror alongside verification.
- **Do NOT copy `qms-db.json` or any credentials/secrets** into this directory or git history.
