param(
    [ValidateSet("check", "status", "push")]
    [string]$Action = "push",
    [string]$ConfigPath = "D:\work\lan-share\drive-backup.json",
    [switch]$DryRun,
    [string[]]$Target = @()
)

$ErrorActionPreference = "Stop"
$py = "D:\work\pulsar\.venv\Scripts\python.exe"
$pulsarRoot = "D:\work\pulsar"

$env:PYTHONPATH = $pulsarRoot
$argsList = @("-X", "utf8", "-m", "workflows.aide.channels.dws.drive", $Action, "--config", $ConfigPath)
if ($Action -eq "push" -and $DryRun) {
    $argsList += "--dry-run"
}
foreach ($t in $Target) {
    if ($t -and $t.Trim()) {
        $argsList += @("--target", $t.Trim())
    }
}

& $py @argsList
exit $LASTEXITCODE
