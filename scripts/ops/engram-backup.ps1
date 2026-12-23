# engram-backup.ps1 - consistent snapshot of the engram agent-memory DB (SQLite @ D:\work\engram\data\engram.db)
# Strategy: sqlite3 online backup API through the engram venv python (never cp a hot DB)
#           -> integrity_check + node count -> zip via tar.exe -> <LocalRoot>\yyyy-MM-dd\engram_db_<ts>.zip
#           No rotation here: erp-backup.ps1 prunes the dated dirs, so engram keeps the same N generations.
#           Runs inside erp-backup.ps1 every night; by hand it is harmless (-LocalRoot to test elsewhere).
# ASCII-only source on purpose (no BOM dependency).
param(
  [string]$EngramDb = 'D:\work\engram\data\engram.db',
  [string]$EngramPython = 'D:\work\engram\.venv\Scripts\python.exe',
  [string]$LocalRoot = 'D:\erp-backup',
  [datetime]$Stamp = (Get-Date)
)
$ErrorActionPreference = 'Stop'

# stdin python: copy + verify in one place; one result line on stdout, exit 2 = copy not consistent
$py = @'
import os, sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
if os.path.exists(dst):
    os.remove(dst)
s = sqlite3.connect(src, timeout=30)
d = sqlite3.connect(dst)
s.backup(d)
chk = d.execute('pragma integrity_check').fetchone()[0]
n = d.execute('select count(*) from node').fetchone()[0]
d.close()
s.close()
print('integrity=%s nodes=%d bytes=%d' % (chk, n, os.path.getsize(dst)))
sys.exit(0 if chk == 'ok' else 2)
'@

if(-not (Test-Path $EngramDb)){ throw ('engram db missing: ' + $EngramDb) }
if(-not (Test-Path $EngramPython)){ throw ('python missing: ' + $EngramPython) }
$ts = $Stamp.ToString('yyyyMMddHHmmss')
$dayDir = Join-Path $LocalRoot $Stamp.ToString('yyyy-MM-dd')
$inDir = Join-Path $LocalRoot 'incoming'
foreach($d in @($dayDir,$inDir)){ New-Item -ItemType Directory -Path $d -Force | Out-Null }
$tmpDb = Join-Path $inDir ('engram_' + $ts + '.db')
$zip = Join-Path $dayDir ('engram_db_' + $ts + '.zip')

# PS 5.1 turns native stderr into an ErrorRecord, which would throw under EAP=Stop
try {
  $ErrorActionPreference = 'Continue'
  $out = $py | & $EngramPython -I - $EngramDb $tmpDb 2>&1 | ForEach-Object { "$_" }
  $rc = $LASTEXITCODE
} finally { $ErrorActionPreference = 'Stop' }
if($rc -ne 0){ throw ('snapshot failed rc=' + $rc + ' ' + (@($out) -join ' | ')) }
if(-not (Test-Path $tmpDb)){ throw 'snapshot file missing' }
$info = @($out | Where-Object { $_ -match '^integrity=' })[-1]
if($info -notmatch '^integrity=ok '){ throw ('bad snapshot: ' + $info) }

Push-Location $inDir
try { & "$env:WINDIR\System32\tar.exe" -a -c -f $zip (Split-Path $tmpDb -Leaf) }
finally { Pop-Location }
if($LASTEXITCODE -ne 0){ throw ('tar zip failed rc=' + $LASTEXITCODE) }
Remove-Item $tmpDb -Force
$zipKB = [Math]::Round((Get-Item $zip).Length / 1KB)
Write-Output ('snapshot ok ' + $info + ' zip=' + $zipKB + 'KB')
