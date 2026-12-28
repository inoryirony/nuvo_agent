<#
.SYNOPSIS
    罗孚外部网站登录凭证本地 DPAPI 加密录入工具（供 AI 主机桌面本地运行，严禁经钉钉传输密码）。
.DESCRIPTION
    1. 校验凭证短名与站点 origin（仅允许 https://，归一化小写主机名并去尾斜杠/默认端口，拒绝 userinfo）；
    2. 掩码读取密码（SecureString -> BSTR -> char[] -> UTF-8 bytes，finally 立即清零）；
    3. 先在内存中做 DPAPI Encrypt + Unprotect 全字段区分大小写（-cne）自检，通过后再原子落盘 .dpapi 与 .meta.json；
    4. 异常输出自动脱敏，绝不回显明文密码或原始 JSON 片段。
#>
[CmdletBinding()]
param(
    [string]$Name = "",
    [string]$Origin = "",
    [string]$Username = "",
    [string]$SecretsDir = "D:\work\erp-pilot\secrets",
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {
    # Non-interactive / ISE host without console handle
}

Add-Type -AssemblyName System.Security

function Normalize-WebOrigin {
    param([string]$RawOrigin)
    $s = if ($null -eq $RawOrigin) { "" } else { $RawOrigin.Trim() }
    if ([string]::IsNullOrWhiteSpace($s)) {
        throw "站点地址不能为空，例如 https://app.bom.com"
    }
    if ($s -notmatch '^https://') {
        throw "站点 origin 必须以 https:// 开头（例如 https://app.bom.com）：$s"
    }
    if ($s -match '^https://[^/]*@') {
        throw "站点 origin 不允许包含 @ 或用户名/密码：$s"
    }
    $uri = $null
    if (-not [System.Uri]::TryCreate($s, [System.UriKind]::Absolute, [ref]$uri)) {
        throw "无法解析的站点地址：$s"
    }
    if ($uri.Scheme.ToLowerInvariant() -ne "https") {
        throw "仅允许 https:// 协议：$s"
    }
    if (-not [string]::IsNullOrEmpty($uri.UserInfo)) {
        throw "站点 origin 不允许包含用户名/密码：$s"
    }
    if ([string]::IsNullOrWhiteSpace($uri.Host)) {
        throw "站点 origin 缺少主机名：$s"
    }
    $hostLower = $uri.Host.ToLowerInvariant()
    if ($uri.IsDefaultPort -or $uri.Port -eq 443) {
        return "https://$hostLower"
    }
    return "https://${hostLower}:$($uri.Port)"
}

function Mask-UsernameHint {
    param([string]$User)
    $u = if ($null -eq $User) { "" } else { $User.Trim() }
    if ([string]::IsNullOrEmpty($u)) { return "" }
    $at = $u.IndexOf('@')
    if ($at -gt 0) {
        $local = $u.Substring(0, $at)
        $domain = $u.Substring($at)
        $prefix = if ($local.Length -le 1) { "" } elseif ($local.Length -le 2) { $local.Substring(0, 1) } else { $local.Substring(0, 2) }
        return "${prefix}***${domain}"
    }
    if ($u.Length -le 1) { return "*" }
    if ($u.Length -le 2) { return $u.Substring(0, 1) + "*" }
    return $u.Substring(0, 2) + "***"
}

function Write-BytesAtomically {
    param([string]$TargetPath, [byte[]]$Bytes)
    $parent = Split-Path -Parent $TargetPath
    if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
        [void](New-Item -ItemType Directory -Path $parent -Force)
    }
    $tmpPath = "$TargetPath.tmp.$([Guid]::NewGuid().ToString('N'))"
    try {
        [System.IO.File]::WriteAllBytes($tmpPath, $Bytes)
        if (Test-Path -LiteralPath $TargetPath -PathType Leaf) {
            [System.IO.File]::Replace($tmpPath, $TargetPath, [NullString]::Value, $true)
        } else {
            [System.IO.File]::Move($tmpPath, $TargetPath)
        }
    } finally {
        if (Test-Path -LiteralPath $tmpPath) {
            Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
        }
    }
}

$resolvedSecretsDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($SecretsDir)

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  罗孚外部网站凭证加密录入工具（Windows DPAPI）" -ForegroundColor Cyan
Write-Host "  当前 Windows 账户：$env:USERNAME   目录：$resolvedSecretsDir" -ForegroundColor DarkGray
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "提示：请在与轨道 A 守护进程相同的桌面账户（Session 1）下运行，切勿在钉钉发密码。" -ForegroundColor Yellow

$exitCode = 0
$bstr = [IntPtr]::Zero
$secPw = $null
$pwChars = $null
$plainBytes = $null
$checkPlain = $null
$payloadJson = $null
$plainPw = $null
try {
    if ([string]::IsNullOrWhiteSpace($Name)) {
        $Name = Read-Host "输入凭证短名（仅小写字母/数字/_/-，例如 arena）"
    }
    $cleanName = $Name.Trim().ToLowerInvariant()
    if ($cleanName -notmatch '^[a-z0-9][a-z0-9_-]{0,39}$') {
        throw "凭证短名非法（须匹配 ^[a-z0-9][a-z0-9_-]{0,39}$）：$Name"
    }

    if ([string]::IsNullOrWhiteSpace($Origin)) {
        $Origin = Read-Host "输入允许回填的站点 origin（例如 https://app.bom.com）"
    }
    $normOrigin = Normalize-WebOrigin -RawOrigin $Origin

    if ([string]::IsNullOrWhiteSpace($Username)) {
        $Username = Read-Host "输入登录用户名/邮箱（如 yanghong@hzsamko.com）"
    }
    $cleanUser = $Username.Trim()
    if ([string]::IsNullOrWhiteSpace($cleanUser)) {
        throw "登录用户名不能为空。"
    }

    $secPw = Read-Host -Prompt "输入登录密码（掩码隐藏，不回显）" -AsSecureString
    if ($secPw.Length -le 0) {
        throw "密码不能为空。"
    }
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secPw)
    $pwChars = New-Object char[] $secPw.Length
    [System.Runtime.InteropServices.Marshal]::Copy($bstr, $pwChars, 0, $secPw.Length)
    $plainPw = [string]::new($pwChars)

    $nowIso = (Get-Date).ToString("o")
    $payloadObj = [ordered]@{
        name            = $cleanName
        origin          = $normOrigin
        allowed_origins = @($normOrigin)
        username        = $cleanUser
        password        = $plainPw
        updated_at      = $nowIso
    }
    $payloadJson = $payloadObj | ConvertTo-Json -Compress -Depth 4
    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    $plainBytes = $utf8NoBom.GetBytes($payloadJson)
    $cipherBytes = [System.Security.Cryptography.ProtectedData]::Protect(
        $plainBytes,
        $null,
        [System.Security.Cryptography.DataProtectionScope]::CurrentUser
    )

    # In-memory roundtrip self-check BEFORE writing any files (full case-sensitive check)
    $checkPlain = [System.Security.Cryptography.ProtectedData]::Unprotect(
        $cipherBytes,
        $null,
        [System.Security.Cryptography.DataProtectionScope]::CurrentUser
    )
    try {
        $checkObj = ($utf8NoBom.GetString($checkPlain) | ConvertFrom-Json)
    } catch {
        throw "DPAPI 自检解析失败：$($_.Exception.GetType().Name)"
    }
    $allowedOk = ($null -ne $checkObj.allowed_origins) -and ($checkObj.allowed_origins.Count -eq 1) -and ([string]$checkObj.allowed_origins[0] -ceq $normOrigin)
    if (([string]$checkObj.origin -cne $normOrigin) -or ([string]$checkObj.username -cne $cleanUser) -or ([string]$checkObj.password -cne $plainPw) -or (-not $allowedOk)) {
        throw "DPAPI 内存自检失败：解密字段与录入不一致，未写入磁盘。"
    }

    $dpapiPath = Join-Path $resolvedSecretsDir "web-$cleanName.dpapi"
    $metaPath = Join-Path $resolvedSecretsDir "web-$cleanName.meta.json"
    $metaObj = [ordered]@{
        name            = $cleanName
        origin          = $normOrigin
        allowed_origins = @($normOrigin)
        username_hint   = (Mask-UsernameHint -User $cleanUser)
        updated_at      = $nowIso
    }
    $metaBytes = $utf8NoBom.GetBytes(($metaObj | ConvertTo-Json -Depth 4) + "`n")

    Write-BytesAtomically -TargetPath $metaPath -Bytes $metaBytes
    Write-BytesAtomically -TargetPath $dpapiPath -Bytes $cipherBytes

    Write-Host ""
    Write-Host "[成功] 凭证已通过内存解密自检并加密落盘（无需重启任何服务）：" -ForegroundColor Green
    Write-Host "  凭证短名：$cleanName" -ForegroundColor White
    Write-Host "  绑定域名：$normOrigin" -ForegroundColor White
    Write-Host "  账号提示：$($metaObj.username_hint)" -ForegroundColor White
    Write-Host "  密文文件：$dpapiPath" -ForegroundColor DarkGray
    Write-Host "  元数据文件：$metaPath" -ForegroundColor DarkGray
} catch {
    $exitCode = 1
    $errMsg = [string]$_.Exception.Message
    if (-not [string]::IsNullOrEmpty($plainPw) -and $errMsg.Contains($plainPw)) {
        $errMsg = $errMsg.Replace($plainPw, "[REDACTED]")
    }
    if (-not [string]::IsNullOrEmpty($payloadJson) -and $errMsg.Contains($payloadJson)) {
        $errMsg = "[REDACTED_PAYLOAD_ERROR]"
    }
    Write-Host "[错误] $errMsg" -ForegroundColor Red
} finally {
    if ($null -ne $plainBytes) { [Array]::Clear($plainBytes, 0, $plainBytes.Length) }
    if ($null -ne $checkPlain) { [Array]::Clear($checkPlain, 0, $checkPlain.Length) }
    if ($null -ne $pwChars) { [Array]::Clear($pwChars, 0, $pwChars.Length) }
    if ($bstr -ne [IntPtr]::Zero) {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
        $bstr = [IntPtr]::Zero
    }
    if ($null -ne $secPw) { $secPw.Dispose() }
    $payloadJson = $null
    $plainPw = $null
}

if (-not $NoPause) {
    Write-Host ""
    [void](Read-Host "按回车键退出")
}
exit $exitCode
