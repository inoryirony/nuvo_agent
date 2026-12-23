<#
.SYNOPSIS
    罗孚内网邮箱本地 DPAPI 加密凭据录入工具（供宿主机桌面本地运行，严禁经钉钉传输密码）。
.DESCRIPTION
    1. 交互式选择 mailboxes.json 中已登记的邮箱账号（或通过 -Account 指定）；
    2. 掩码输入密码（不回显、不进命令历史、不落明文）；
    3. 先直连内网邮件服务器校验 IMAP + SMTP 登录，通过后以当前 Windows 账户 DPAPI 加密落盘；
    4. 无需重启任何服务，录入完成后钉钉 AI 助手立即生效。
#>
[CmdletBinding()]
param(
    [string]$MailboxesFile = "D:\work\erp-pilot\mailboxes.json",
    [string]$PythonExe = "D:\work\pulsar\.venv\Scripts\python.exe",
    [string]$PulsarDir = "D:\work\pulsar",
    [Alias("AccountKey")]
    [string]$Account = "",
    [string]$BatchFile = "",
    [switch]$KeepBatchFile,
    [switch]$SkipVerify
)

$ErrorActionPreference = "Stop"
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {
    # Non-interactive / ISE host without console handle
}

if (-not (Test-Path -LiteralPath $MailboxesFile -PathType Leaf)) {
    Write-Host "[错误] 未找到邮箱配置文件：$MailboxesFile" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    Write-Host "[错误] 未找到 Python 环境：$PythonExe" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path -LiteralPath $PulsarDir -PathType Container)) {
    Write-Host "[错误] 未找到 Pulsar 目录：$PulsarDir" -ForegroundColor Red
    exit 1
}

$ReservedNames = @("con","prn","aux","nul","com1","com2","com3","com4","com5","com6","com7","com8","com9","lpt1","lpt2","lpt3","lpt4","lpt5","lpt6","lpt7","lpt8","lpt9")

function Test-SafeAccountKey {
    param([string]$Key)
    if ([string]::IsNullOrWhiteSpace($Key)) { return $false }
    if ($Key -eq "." -or $Key -eq "..") { return $false }
    if ($Key -notmatch '^[A-Za-z0-9._-]{1,64}$') { return $false }
    $firstSeg = ($Key.Split('.')[0]).Trim().ToLowerInvariant()
    if ($ReservedNames -contains $firstSeg) { return $false }
    return $true
}

function Quote-Win32Arg {
    param([string]$Arg)
    if ($null -eq $Arg) { return '""' }
    if ($Arg.Length -gt 0 -and $Arg -notmatch '[\s"]') {
        return $Arg
    }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $backslashes = 0
    for ($i = 0; $i -lt $Arg.Length; $i++) {
        $ch = $Arg[$i]
        if ($ch -eq '\') {
            $backslashes++
        } elseif ($ch -eq '"') {
            if ($backslashes -gt 0) {
                [void]$sb.Append('\', $backslashes * 2)
                $backslashes = 0
            }
            [void]$sb.Append('\"')
        } else {
            if ($backslashes -gt 0) {
                [void]$sb.Append('\', $backslashes)
                $backslashes = 0
            }
            [void]$sb.Append($ch)
        }
    }
    if ($backslashes -gt 0) {
        [void]$sb.Append('\', $backslashes * 2)
    }
    [void]$sb.Append('"')
    return $sb.ToString()
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  罗孚内网邮箱加密凭据录入工具（Windows DPAPI）" -ForegroundColor Cyan
Write-Host "  当前 Windows 账户：$env:USERNAME   配置文件：$MailboxesFile" -ForegroundColor DarkGray
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "提示：请务必在与 ToolGateway 相同的桌面账户下执行，否则网关无法解密。" -ForegroundColor Yellow

$baseDir = Split-Path -Parent (Resolve-Path -LiteralPath $MailboxesFile)

function Get-AccountRows {
    $cfg = Get-Content -LiteralPath $MailboxesFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $rows = @()
    if ($null -eq $cfg -or $null -eq $cfg.accounts) {
        return $rows
    }
    $idx = 0
    foreach ($prop in $cfg.accounts.PSObject.Properties) {
        $idx++
        $key = [string]$prop.Name
        $val = $prop.Value
        $pwSpec = if ($null -ne $val.password) { [string]$val.password } else { "" }
        $status = "未配置dpapi"
        if ($pwSpec.Trim().StartsWith("dpapi:")) {
            $rel = $pwSpec.Trim().Substring(6).Trim()
            if ([string]::IsNullOrWhiteSpace($rel)) {
                $status = "路径配置为空"
            } else {
                $full = if ([System.IO.Path]::IsPathRooted($rel)) { $rel } else { Join-Path $baseDir $rel }
                $status = if (Test-Path -LiteralPath $full -PathType Leaf) { "已录入" } else { "待录入" }
            }
        }
        $rows += [PSCustomObject]@{
            Index    = $idx
            Key      = $key
            Username = [string]$val.username
            Name     = [string]$val.from_name
            Status   = $status
        }
    }
    return $rows
}

function Invoke-EnrollOne {
    param([string]$TargetKey, [string]$DisplayLabel)
    if (-not (Test-SafeAccountKey -Key $TargetKey)) {
        Write-Host "[错误] 账号键不合法（仅允许字母/数字/._-，禁止保留名）：$TargetKey" -ForegroundColor Red
        return $false
    }
    Write-Host ""
    Write-Host "正在录入：$DisplayLabel ($TargetKey)" -ForegroundColor Cyan
    $sec = Read-Host "请输入该邮箱密码（屏幕不会显示字符）" -AsSecureString
    $bstr = [IntPtr]::Zero
    $chars = $null
    $pwBytes = $null
    $proc = $null
    try {
        if ($null -eq $sec -or $sec.Length -eq 0) {
            Write-Host "[跳过] 密码为空，未写入。" -ForegroundColor Yellow
            return $false
        }
        $len = $sec.Length
        $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
        $chars = New-Object char[] $len
        [System.Runtime.InteropServices.Marshal]::Copy($bstr, $chars, 0, $len)
        $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
        $pwBytes = $utf8NoBom.GetBytes($chars)

        $argList = @(
            "-X", "utf8",
            "-m", "workflows.aide.mail_client",
            "enroll-dpapi",
            "--mailboxes-file", $MailboxesFile,
            "--account", $TargetKey,
            "--password-stdin"
        )
        if ($SkipVerify) {
            $argList += "--skip-verify"
        }
        $quotedArgs = ($argList | ForEach-Object { Quote-Win32Arg $_ }) -join " "

        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $PythonExe
        $psi.Arguments = $quotedArgs
        $psi.WorkingDirectory = $PulsarDir
        $psi.UseShellExecute = $false
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = $utf8NoBom
        $psi.StandardErrorEncoding = $utf8NoBom
        $psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
        $psi.EnvironmentVariables["PYTHONUTF8"] = "1"

        $proc = [System.Diagnostics.Process]::Start($psi)
        # Drain stderr asynchronously BEFORE reading stdout to avoid 4KB pipe buffer deadlock.
        $stderrTask = $proc.StandardError.ReadToEndAsync()
        try {
            $proc.StandardInput.BaseStream.Write($pwBytes, 0, $pwBytes.Length)
            $nl = [byte[]]@(10)
            $proc.StandardInput.BaseStream.Write($nl, 0, 1)
            $proc.StandardInput.BaseStream.Flush()
        } catch [System.IO.IOException] {
            # Child may have exited early; still drain stdout/stderr to show real error.
        } finally {
            try { $proc.StandardInput.Close() } catch {}
        }

        $stdout = $proc.StandardOutput.ReadToEnd()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        $proc.WaitForExit()

        if ($proc.ExitCode -eq 0) {
            Write-Host "[成功] 登录校验通过，密码已加密落盘（无需重启服务，立即生效）：" -ForegroundColor Green
            Write-Host $stdout
            return $true
        } else {
            Write-Host "[失败] 登录校验或写入未通过（未保存任何密码）：" -ForegroundColor Red
            if ($stdout) { Write-Host $stdout -ForegroundColor Red }
            if ($stderr) { Write-Host $stderr -ForegroundColor DarkRed }
            return $false
        }
    } finally {
        if ($null -ne $pwBytes) { [Array]::Clear($pwBytes, 0, $pwBytes.Length) }
        if ($null -ne $chars) { [Array]::Clear($chars, 0, $chars.Length) }
        if ($bstr -ne [IntPtr]::Zero) { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        if ($null -ne $sec) { $sec.Dispose() }
        if ($null -ne $proc) { $proc.Dispose() }
    }
}

if ($BatchFile) {
    if (-not (Test-Path -LiteralPath $BatchFile -PathType Leaf)) {
        Write-Host "[错误] 未找到批量导入表格：$BatchFile" -ForegroundColor Red
        exit 1
    }
    $resolvedBatch = (Resolve-Path -LiteralPath $BatchFile).Path
    Write-Host ""
    Write-Host "开始批量加密导入（不打印任何明文密码）：$resolvedBatch" -ForegroundColor Cyan

    $pyBatch = @'
import csv, json, os, sys
from pathlib import Path

mailboxes_file = Path(sys.argv[1])
batch_file = Path(sys.argv[2])
skip_verify = sys.argv[3] == "1"
keep_file = sys.argv[4] == "1"
pulsar_dir = sys.argv[5]

sys.path.insert(0, pulsar_dir)
from workflows.aide.mail_client import enroll_dpapi_credential  # noqa: E402

raw_cfg = json.loads(mailboxes_file.read_text(encoding="utf-8"))
accounts = raw_cfg.get("accounts") or {}
by_email = {}
by_key = {}
for k, v in accounts.items():
    if isinstance(v, dict):
        by_key[str(k).strip().lower()] = str(k)
        u = str(v.get("username") or "").strip().lower()
        if u:
            by_email[u] = str(k)

ext = batch_file.suffix.lower()
rows = []
if ext in (".xlsx", ".xlsm"):
    import openpyxl
    wb = openpyxl.load_workbook(batch_file, data_only=True)
    try:
        ws = wb.active
        for r in ws.iter_rows(values_only=True):
            vals = ["" if c is None else str(c) for c in r]
            if any(v.strip() for v in vals):
                rows.append(vals)
    finally:
        wb.close()
elif ext in (".csv", ".tsv", ".txt"):
    raw_bytes = batch_file.read_bytes()
    text = None
    for enc in ("utf-8-sig", "gb18030", "utf-8"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise RuntimeError("无法识别 CSV 编码（仅支持 UTF-8 / GB18030）")
    delim = "\t" if ext == ".tsv" else ","
    for r in csv.reader(text.splitlines(), delimiter=delim):
        vals = [c for c in r]
        if any(v.strip() for v in vals):
            rows.append(vals)
else:
    raise RuntimeError(f"不支持的文件格式：{ext}（请使用 .xlsx 或 .csv）")

if not rows:
    print("[错误] 表格为空，未处理任何账号。")
    sys.exit(1)

EMAIL_HEADERS = {"邮箱", "邮箱账号", "邮件名", "邮件账号", "email", "mail", "username", "account", "账号", "账号键"}
PASS_HEADERS = {"密码", "邮箱密码", "口令", "password", "passwd", "pwd"}

email_col = None
pass_col = None
start_idx = 0
first_norm = [c.strip().lower() for c in rows[0]]
for idx, h in enumerate(first_norm):
    if email_col is None and (h in EMAIL_HEADERS or "邮箱" in h or "邮件" in h or "email" in h):
        email_col = idx
    if pass_col is None and (h in PASS_HEADERS or "密码" in h or "pass" in h):
        pass_col = idx
if email_col is not None and pass_col is not None:
    start_idx = 1
else:
    # Headerless fallback: detect first column containing '@' or known account key
    for sample in rows[:10]:
        for idx, cell in enumerate(sample):
            low = cell.strip().lower()
            if "@" in low or low in by_key:
                email_col = idx
                pass_col = idx + 1
                break
        if email_col is not None:
            break

if email_col is None or pass_col is None:
    print("[错误] 未能在表格中识别出「邮箱账号」与「密码」列，请检查表头或列顺序。")
    sys.exit(1)

ok_count = 0
skip_count = 0
fail_items = []
seen_keys = set()

for lineno, r in enumerate(rows[start_idx:], start=start_idx + 1):
    ident = r[email_col].strip() if email_col < len(r) else ""
    pw = r[pass_col].rstrip("\r\n") if pass_col < len(r) else ""
    if not ident:
        continue
    low = ident.lower()
    acct_key = by_email.get(low) or by_key.get(low)
    if not acct_key:
        fail_items.append((lineno, ident, "未在 mailboxes.json 中登记"))
        print(f"  [跳过/未登记] 第{lineno}行 {ident}: 未在 mailboxes.json 中登记")
        continue
    if pw == "":
        skip_count += 1
        print(f"  [跳过/空密码] 第{lineno}行 {acct_key} ({ident}): 密码为空")
        continue
    if acct_key in seen_keys:
        print(f"  [跳过/重复]   第{lineno}行 {acct_key} ({ident}): 重复出现")
        continue
    seen_keys.add(acct_key)
    try:
        res = enroll_dpapi_credential(
            mailboxes_file=mailboxes_file,
            account_key=acct_key,
            password=pw,
            verify=not skip_verify,
        )
        ok_count += 1
        v_str = "已验通IMAP+SMTP" if res.get("verified") else "跳过验通"
        print(f"  [成功] {acct_key:<14} {res.get('username',''):<24} ({v_str})")
    except Exception as exc:
        msg = str(exc)
        if pw and pw in msg:
            msg = msg.replace(pw, "[REDACTED]")
        fail_items.append((lineno, f"{acct_key} ({ident})", msg))
        print(f"  [失败] 第{lineno}行 {acct_key} ({ident}): {msg}")
    finally:
        pw = ""

print("")
print(f"批量导入完成：成功 {ok_count} 个，跳过空密码 {skip_count} 个，失败 {len(fail_items)} 个。")

if len(fail_items) == 0 and ok_count > 0 and not keep_file:
    try:
        size = batch_file.stat().st_size
        with open(batch_file, "r+b") as fh:
            fh.write(b"\x00" * max(size, 64))
            fh.flush()
            os.fsync(fh.fileno())
        batch_file.unlink()
        print(f"[安全清理] 已覆写并彻底删除临时明文文件：{batch_file}")
    except Exception as exc:
        print(f"[安全警告] 自动删除临时明文文件失败（请立即手动删除）：{batch_file} ({exc})")
elif len(fail_items) > 0:
    print(f"[提醒] 存在 {len(fail_items)} 条失败记录，临时文件暂未删除以便修正重跑；全部完成后请务必手动删除：{batch_file}")
    sys.exit(2)
elif ok_count == 0:
    print("[提醒] 未导入任何账号（可能全部密码为空），临时文件未删除。")
    sys.exit(1)
'@

    $tmpScript = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "nuvo_batch_enroll_$([Guid]::NewGuid().ToString('N')).py")
    try {
        [System.IO.File]::WriteAllText($tmpScript, $pyBatch, [System.Text.UTF8Encoding]::new($false))
        $skipArg = if ($SkipVerify) { "1" } else { "0" }
        $keepArg = if ($KeepBatchFile) { "1" } else { "0" }
        & $PythonExe -X utf8 $tmpScript $MailboxesFile $resolvedBatch $skipArg $keepArg $PulsarDir
        exit $LASTEXITCODE
    } finally {
        if (Test-Path -LiteralPath $tmpScript) {
            Remove-Item -LiteralPath $tmpScript -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($Account) {
    $rows = Get-AccountRows
    $match = $rows | Where-Object { $_.Key -eq $Account } | Select-Object -First 1
    if (-not $match) {
        Write-Host "[错误] mailboxes.json 中不存在账号键：$Account" -ForegroundColor Red
        exit 1
    }
    $ok = Invoke-EnrollOne -TargetKey $match.Key -DisplayLabel "$($match.Name) <$($match.Username)>"
    if ($ok) { exit 0 } else { exit 1 }
}

while ($true) {
    $rows = Get-AccountRows
    if ($rows.Count -eq 0) {
        Write-Host "[提示] mailboxes.json 中暂无任何账号配置。" -ForegroundColor Yellow
        break
    }
    Write-Host ""
    Write-Host "当前已登记邮箱列表：" -ForegroundColor White
    foreach ($r in $rows) {
        $color = if ($r.Status -eq "已录入") { "Green" } else { "Yellow" }
        Write-Host ("  [{0}] {1,-8} {2,-22} {3,-8} [{4}]" -f $r.Index, $r.Key, $r.Username, $r.Name, $r.Status) -ForegroundColor $color
    }
    $choice = Read-Host "`n输入编号或账号键开始录入（输入 q 退出）"
    if ([string]::IsNullOrWhiteSpace($choice) -or $choice.Trim().ToLower() -eq "q") {
        break
    }
    $trimmed = $choice.Trim()
    $selected = $null
    if ($trimmed -match '^\d+$') {
        $num = [int]$trimmed
        $selected = $rows | Where-Object { $_.Index -eq $num } | Select-Object -First 1
    } else {
        $selected = $rows | Where-Object { $_.Key -eq $trimmed } | Select-Object -First 1
    }
    if (-not $selected) {
        Write-Host "[提示] 未匹配到账号：$trimmed" -ForegroundColor Yellow
        continue
    }
    [void](Invoke-EnrollOne -TargetKey $selected.Key -DisplayLabel "$($selected.Name) <$($selected.Username)>")
}

Write-Host "`n已退出录入工具。" -ForegroundColor Cyan
