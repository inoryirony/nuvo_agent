# print_job.ps1 - Deterministic Windows PDF print submission + raw receipt/error reporting.
# Engine: portable SumatraPDF.exe (no Windows PrintTo shell verb dependency).
# Actions:
#   list                                   -> printers, raw WMI states, ports, HKCU connections, default, engine
#   status -JobId N | -Printer NAME        -> one job or the printer queue
#   print  -Path FILE [-Printer NAME] [-Copies N] [-PrintSettings STR] [-WaitSeconds N] [-AllowOffline]
# Output: one line of UTF-8 JSON on stdout; never hides underlying errors.
param(
  [Parameter(Mandatory = $true)][ValidateSet('print', 'status', 'list')][string]$Action,
  [string]$Path = '',
  [string]$Printer = '',
  [int]$Copies = 1,
  [string]$PrintSettings = '',
  [int]$WaitSeconds = 15,
  [int]$JobId = 0,
  [string]$SumatraPath = '',
  [switch]$AllowOffline
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Out-Json($obj) {
  $obj | ConvertTo-Json -Depth 8 -Compress
}

function Get-DefaultPrinter {
  try {
    $d = Get-CimInstance Win32_Printer -Filter "Default=True" -ErrorAction Stop | Select-Object -First 1
    if ($d) { return [string]$d.Name }
  } catch {}
  return ''
}

function Get-HkcuConnections {
  try {
    return @(Get-ChildItem 'HKCU:\Printers\Connections' -ErrorAction Stop | ForEach-Object {
      $_.PSChildName -replace ',', '\'
    })
  } catch {
    return @()
  }
}

function Get-Jobs([string]$name) {
  try { return @(Get-PrintJob -PrinterName $name -ErrorAction Stop) } catch { return @() }
}

function Resolve-SumatraExe {
  $candidates = @()
  if ($SumatraPath) { $candidates += $SumatraPath }
  if ($env:DWS_PRINT_SUMATRA_EXE) { $candidates += $env:DWS_PRINT_SUMATRA_EXE }
  $scriptDir = Split-Path -Parent $PSCommandPath
  if ($scriptDir) {
    $candidates += (Join-Path (Split-Path -Parent $scriptDir) 'bin\SumatraPDF.exe')
    $candidates += (Join-Path $scriptDir 'SumatraPDF.exe')
  }
  $cmd = Get-Command 'SumatraPDF.exe' -ErrorAction SilentlyContinue
  if ($cmd) { $candidates += $cmd.Source }
  foreach ($c in $candidates) {
    if ($c -and (Test-Path -LiteralPath $c -PathType Leaf)) {
      return [pscustomobject]@{ found = $true; path = (Resolve-Path -LiteralPath $c).Path; searched = $candidates }
    }
  }
  return [pscustomobject]@{ found = $false; path = ''; searched = $candidates }
}

function Get-PrinterSnapshots {
  $def = Get-DefaultPrinter
  $wmiByName = @{}
  try {
    foreach ($w in @(Get-CimInstance Win32_Printer -ErrorAction Stop)) {
      $wmiByName[[string]$w.Name] = $w
    }
  } catch {}
  $items = @()
  foreach ($p in @(Get-Printer)) {
    $w = $wmiByName[[string]$p.Name]
    $items += [pscustomobject]@{
      name                 = [string]$p.Name
      status               = [string]$p.PrinterStatus
      job_count            = [int]$p.JobCount
      work_offline         = if ($null -ne $w) { [bool]$w.WorkOffline } else { [bool]$p.WorkOffline }
      printer_state        = if ($null -ne $w) { [int]$w.PrinterState } else { $null }
      detected_error_state = if ($null -ne $w) { [int]$w.DetectedErrorState } else { $null }
      shared               = [bool]$p.Shared
      network              = if ($null -ne $w) { [bool]$w.Network } else { $false }
      driver               = [string]$p.DriverName
      port                 = [string]$p.PortName
      is_default           = ([string]$p.Name -eq $def)
    }
  }
  return [pscustomobject]@{ default_printer = $def; printers = $items }
}

function Quote-Arg([string]$s) {
  if ($s -eq '') { return '""' }
  if ($s -notmatch '[\s"]') { return $s }
  return '"' + ($s -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}

try {
  if ($Action -eq 'list') {
    $snap = Get-PrinterSnapshots
    $eng = Resolve-SumatraExe
    Out-Json ([pscustomobject]@{
      ok               = $true
      action           = 'list'
      default_printer  = $snap.default_printer
      sumatra_exe      = if ($eng.found) { $eng.path } else { $null }
      hkcu_connections = @(Get-HkcuConnections)
      printers         = $snap.printers
    })
    exit 0
  }

  if ($Action -eq 'status') {
    if ($JobId -gt 0) {
      $job = $null
      $searched = @()
      try {
        if ($Printer) {
          $searched += $Printer
          $job = Get-PrintJob -PrinterName $Printer -ID $JobId -ErrorAction SilentlyContinue | Select-Object -First 1
        } else {
          foreach ($pr in @(Get-Printer)) {
            $searched += [string]$pr.Name
            $hit = Get-PrintJob -PrinterName $pr.Name -ErrorAction SilentlyContinue | Where-Object { [int]$_.Id -eq $JobId } | Select-Object -First 1
            if ($hit) { $job = $hit; break }
          }
        }
      } catch {
        Out-Json ([pscustomobject]@{
          ok               = $false
          action           = 'status'
          error            = 'job_query_failed'
          job_id           = $JobId
          printer          = $Printer
          searched_printers = $searched
          detail           = $_.Exception.Message
        })
        exit 0
      }
      if ($job) {
        Out-Json ([pscustomobject]@{
          ok            = $true
          action        = 'status'
          job_id        = [int]$job.Id
          printer       = [string]$job.PrinterName
          document      = [string]$job.DocumentName
          job_status    = [string]$job.JobStatus
          submitted_at  = [string]$job.SubmittedTime
          pages_total   = [int]$job.TotalPages
          pages_printed = [int]$job.PagesPrinted
        })
      } else {
        Out-Json ([pscustomobject]@{
          ok                = $false
          action            = 'status'
          error             = 'job_not_found'
          job_id            = $JobId
          printer           = $Printer
          searched_printers = $searched
          detail            = 'no active spooler job matched this job_id (either already completed, canceled, or wrong printer)'
        })
      }
      exit 0
    }
    if (-not $Printer) { $Printer = Get-DefaultPrinter }
    if (-not $Printer) {
      $snap = Get-PrinterSnapshots
      Out-Json ([pscustomobject]@{
        ok               = $false
        action           = 'status'
        error            = 'no_default_printer'
        available        = @($snap.printers | ForEach-Object { $_.name })
        hkcu_connections = @(Get-HkcuConnections)
      })
      exit 0
    }
    $p = Get-Printer -Name $Printer -ErrorAction SilentlyContinue
    if (-not $p) {
      $snap = Get-PrinterSnapshots
      Out-Json ([pscustomobject]@{
        ok               = $false
        action           = 'status'
        error            = 'printer_not_found'
        printer          = $Printer
        available        = @($snap.printers | ForEach-Object { $_.name })
        hkcu_connections = @(Get-HkcuConnections)
      })
      exit 0
    }
    $jobs = @()
    foreach ($j in (Get-Jobs $Printer)) {
      $jobs += [pscustomobject]@{
        job_id        = [int]$j.Id
        document      = [string]$j.DocumentName
        job_status    = [string]$j.JobStatus
        submitted_at  = [string]$j.SubmittedTime
        pages_total   = [int]$j.TotalPages
        pages_printed = [int]$j.PagesPrinted
      }
    }
    Out-Json ([pscustomobject]@{
      ok             = $true
      action         = 'status'
      printer        = $Printer
      printer_status = [string]$p.PrinterStatus
      port           = [string]$p.PortName
      driver         = [string]$p.DriverName
      job_count      = [int]$p.JobCount
      jobs           = $jobs
    })
    exit 0
  }

  # ---- print ----
  if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    Out-Json ([pscustomobject]@{
      ok     = $false
      action = 'print'
      error  = 'file_not_found'
      path   = $Path
    })
    exit 0
  }
  $item = Get-Item -LiteralPath $Path
  if ($item.Extension.ToLowerInvariant() -ne '.pdf') {
    Out-Json ([pscustomobject]@{
      ok        = $false
      action    = 'print'
      error     = 'unsupported_type'
      path      = $item.FullName
      extension = $item.Extension
      detail    = 'only .pdf is accepted; lay out images or documents into a print-ready .pdf first'
    })
    exit 0
  }

  $eng = Resolve-SumatraExe
  if (-not $eng.found) {
    Out-Json ([pscustomobject]@{
      ok       = $false
      action   = 'print'
      error    = 'sumatra_missing'
      searched = $eng.searched
      detail   = 'SumatraPDF.exe not found; set DWS_PRINT_SUMATRA_EXE or place SumatraPDF.exe in bin/'
    })
    exit 0
  }

  $snap = Get-PrinterSnapshots
  if (-not $Printer) { $Printer = $snap.default_printer }
  if (-not $Printer) {
    Out-Json ([pscustomobject]@{
      ok               = $false
      action           = 'print'
      error            = 'no_default_printer'
      detail           = 'no printer specified and Windows has no default printer configured in this session'
      available        = @($snap.printers | ForEach-Object { $_.name })
      hkcu_connections = @(Get-HkcuConnections)
    })
    exit 0
  }

  $pObj = $snap.printers | Where-Object { $_.name -eq $Printer } | Select-Object -First 1
  if (-not $pObj) {
    Out-Json ([pscustomobject]@{
      ok               = $false
      action           = 'print'
      error            = 'printer_not_found'
      printer          = $Printer
      available        = @($snap.printers | ForEach-Object { $_.name })
      hkcu_connections = @(Get-HkcuConnections)
    })
    exit 0
  }

  $bad = @('ServerOffline', 'Offline', 'Error', 'Paused', 'NotAvailable')
  $offline = ($bad -contains [string]$pObj.status) -or ([bool]$pObj.work_offline)
  if ($offline -and -not $AllowOffline) {
    Out-Json ([pscustomobject]@{
      ok                   = $false
      action               = 'print'
      error                = 'printer_offline'
      printer              = $Printer
      printer_status       = $pObj.status
      work_offline         = $pObj.work_offline
      printer_state        = $pObj.printer_state
      detected_error_state = $pObj.detected_error_state
      port                 = $pObj.port
      driver               = $pObj.driver
      job_count            = $pObj.job_count
    })
    exit 0
  }

  # Reject interactive virtual Save-As ports explicitly instead of hanging on a hidden modal dialog.
  if ($pObj.port -eq 'PORTPROMPT:' -or $pObj.port -like '*Kingsoft Virtual*') {
    Out-Json ([pscustomobject]@{
      ok             = $false
      action         = 'print'
      error          = 'interactive_virtual_printer'
      printer        = $Printer
      port           = $pObj.port
      driver         = $pObj.driver
      detail         = 'virtual Save-As printer requires an interactive file dialog and cannot run headless'
    })
    exit 0
  }

  $copiesSafe = [Math]::Max(1, [Math]::Min(99, $Copies))
  $settingsParts = @()
  if ($PrintSettings -and $PrintSettings.Trim()) {
    $settingsParts += $PrintSettings.Trim()
  } else {
    $settingsParts += 'fit'
  }
  $joinedSettings = ($settingsParts -join ',')
  if ($copiesSafe -gt 1 -and ($joinedSettings -notmatch '(^|,)\s*\d+x\s*(,|$)')) {
    $joinedSettings = "${copiesSafe}x,$joinedSettings"
  }

  $argList = @('-print-to', $Printer, '-print-settings', $joinedSettings, '-silent', $item.FullName)
  $argString = ($argList | ForEach-Object { Quote-Arg $_ }) -join ' '
  $cmdDisplay = (Quote-Arg $eng.path) + ' ' + $argString

  $before = @(Get-Jobs $Printer | ForEach-Object { [int]$_.Id })

  $psi = [System.Diagnostics.ProcessStartInfo]::new()
  $psi.FileName = $eng.path
  $psi.Arguments = $argString
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true

  $sw = [System.Diagnostics.Stopwatch]::StartNew()
  $proc = [System.Diagnostics.Process]::new()
  $proc.StartInfo = $psi
  [void]$proc.Start()
  $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
  $stderrTask = $proc.StandardError.ReadToEndAsync()

  $waitSec = [Math]::Max(3, [Math]::Min(60, $WaitSeconds))
  $hardDeadline = (Get-Date).AddSeconds($waitSec + 30)
  $observed = @{}
  $timedOut = $false

  # Poll spooler WHILE SumatraPDF is running so fast jobs don't vanish unseen.
  while (-not $proc.HasExited) {
    foreach ($j in (Get-Jobs $Printer)) {
      $jid = [int]$j.Id
      if ($before -notcontains $jid) { $observed[$jid] = $j }
    }
    if ((Get-Date) -ge $hardDeadline) {
      $timedOut = $true
      try { $proc.Kill() } catch {}
      break
    }
    Start-Sleep -Milliseconds 200
  }
  if (-not $timedOut) { $proc.WaitForExit(5000) | Out-Null }
  $sw.Stop()

  $exitCode = if ($timedOut) { -1 } else { [int]$proc.ExitCode }
  $stdout = ''
  $stderr = ''
  try { if ($stdoutTask.Wait(1000)) { $stdout = $stdoutTask.Result } } catch {}
  try { if ($stderrTask.Wait(1000)) { $stderr = $stderrTask.Result } } catch {}

  if ($timedOut) {
    Out-Json ([pscustomobject]@{
      ok          = $false
      action      = 'print'
      error       = 'engine_timeout'
      printer     = $Printer
      port        = $pObj.port
      driver      = $pObj.driver
      command     = $cmdDisplay
      duration_ms = [int]$sw.ElapsedMilliseconds
      stdout      = $stdout.Trim()
      stderr      = $stderr.Trim()
    })
    exit 0
  }

  if ($exitCode -ne 0) {
    Out-Json ([pscustomobject]@{
      ok             = $false
      action         = 'print'
      error          = 'engine_exit_nonzero'
      exit_code      = $exitCode
      printer        = $Printer
      printer_status = $pObj.status
      port           = $pObj.port
      driver         = $pObj.driver
      command        = $cmdDisplay
      duration_ms    = [int]$sw.ElapsedMilliseconds
      stdout         = $stdout.Trim()
      stderr         = $stderr.Trim()
    })
    exit 0
  }

  # Brief post-exit poll if no job was caught during execution.
  $postDeadline = (Get-Date).AddSeconds([Math]::Min($waitSec, 5))
  while ($observed.Count -eq 0 -and (Get-Date) -lt $postDeadline) {
    foreach ($j in (Get-Jobs $Printer)) {
      $jid = [int]$j.Id
      if ($before -notcontains $jid) { $observed[$jid] = $j }
    }
    if ($observed.Count -gt 0) { break }
    Start-Sleep -Milliseconds 250
  }

  if ($observed.Count -eq 0) {
    Out-Json ([pscustomobject]@{
      ok                   = $false
      action               = 'print'
      error                = 'no_job_observed'
      exit_code            = $exitCode
      printer              = $Printer
      printer_status       = $pObj.status
      printer_state        = $pObj.printer_state
      detected_error_state = $pObj.detected_error_state
      port                 = $pObj.port
      driver               = $pObj.driver
      command              = $cmdDisplay
      duration_ms          = [int]$sw.ElapsedMilliseconds
      stdout               = $stdout.Trim()
      stderr               = $stderr.Trim()
      file                 = $item.FullName
      detail               = 'SumatraPDF exited 0 but no new Windows spooler job was observed (either spooled and completed faster than polling, or rejected by driver/spooler)'
    })
    exit 0
  }

  $jobObjs = @($observed.Values | Sort-Object Id)
  $j0 = $jobObjs[0]
  Out-Json ([pscustomobject]@{
    ok             = $true
    action         = 'print'
    receipt        = 'queued'
    exit_code      = $exitCode
    printer        = $Printer
    printer_status = $pObj.status
    port           = $pObj.port
    driver         = $pObj.driver
    command        = $cmdDisplay
    duration_ms    = [int]$sw.ElapsedMilliseconds
    job_id         = [int]$j0.Id
    job_ids        = @($jobObjs | ForEach-Object { [int]$_.Id })
    document       = [string]$j0.DocumentName
    job_status     = [string]$j0.JobStatus
    submitted_at   = [string]$j0.SubmittedTime
    pages_total    = [int]$j0.TotalPages
    copies         = $copiesSafe
    print_settings = $joinedSettings
    file           = $item.FullName
    stdout         = $stdout.Trim()
    stderr         = $stderr.Trim()
  })
  exit 0
} catch {
  Out-Json ([pscustomobject]@{
    ok          = $false
    action      = $Action
    error       = 'powershell_exception'
    exception   = $_.Exception.GetType().FullName
    detail      = $_.Exception.Message
    script_line = $_.InvocationInfo.ScriptLineNumber
    stack       = $_.ScriptStackTrace
  })
  exit 0
}
