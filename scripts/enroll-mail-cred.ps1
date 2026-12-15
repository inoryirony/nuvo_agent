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
    [string]$Account = "",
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
