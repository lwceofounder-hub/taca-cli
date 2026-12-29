#requires -Version 5.1
# TACA says: taca-cli installer for Windows - the PowerShell twin of install.sh.
# TACA says: It fetches the latest source from GitHub, installs it in an isolated
# TACA says: venv and puts the `taca` command on your PATH.
# TACA says:   .\taca-cli.ps1              install (or reinstall over an existing one)
# TACA says:   .\taca-cli.ps1 update       re-fetch the latest code from GitHub
# TACA says:   .\taca-cli.ps1 uninstall    remove everything this script installed
# TACA says: Or run it straight from the web without saving a file first:
# TACA says:   irm https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/taca-cli.ps1 | iex
# TACA says: Custom locations (optional):
# TACA says:   TACA_INSTALL_DIR=...  app directory     (default %LOCALAPPDATA%\taca-cli)
# TACA says:   TACA_BIN_DIR=...      shim location     (default <install dir>\bin)
# TACA says:   TACA_REF=...          branch or tag     (default main)

param(
    # TACA says: positional mode (install|update|uninstall|help); -h is the alias switch
    [Parameter(Position = 0)][string]$Mode = 'install',
    [Alias('h')][switch]$Help,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest
)

$Repo = 'lwceofounder-hub/taca-cli'
$Ref = if ($env:TACA_REF) { $env:TACA_REF } else { 'main' }
$InstallDir = if ($env:TACA_INSTALL_DIR) {
    $env:TACA_INSTALL_DIR
}
elseif ($env:LOCALAPPDATA) {
    Join-Path $env:LOCALAPPDATA 'taca-cli'
}
else {
    Join-Path $HOME '.taca-cli-app'
}
$BinDir = if ($env:TACA_BIN_DIR) { $env:TACA_BIN_DIR } else { Join-Path $InstallDir 'bin' }

function Msg([string]$Text) {
    # TACA says: section header (install.sh's cyan "==>")
    Write-Host '==> ' -ForegroundColor Cyan -NoNewline
    Write-Host $Text
}

function Ok([string]$Text) {
    # TACA says: success line (install.sh's green check)
    Write-Host '[+] ' -ForegroundColor Green -NoNewline
    Write-Host $Text
}

function Warn([string]$Text) {
    # TACA says: warning line (install.sh's yellow "!")
    Write-Host '[!] ' -ForegroundColor Yellow -NoNewline
    Write-Host $Text
}

function Die([string]$Text) {
    # TACA says: fatal error - as a script file that is exit code 1; piped through
    # TACA says: iex a throw stops the install but keeps the user's shell open
    Write-Host "[X] $Text" -ForegroundColor Red
    if ($PSCommandPath) { exit 1 } else { throw $Text }
}

function Test-Cmd([string]$Name) {
    # TACA says: command-exists probe (the `command -v` twin)
    return [bool](Get-Command -Name $Name -ErrorAction SilentlyContinue)
}

function Pick-Python {
    # TACA says: pick a Python >= 3.9 (3.11+ preferred; runtime code is
    # TACA says: 3.9-compatible), mirroring install.sh's pick_python.
    # TACA says: The Store alias `python.exe` is a stub that opens Microsoft Store
    # TACA says: (App Execution Alias) - `where.exe python` finds it but running it
    # TACA says: does nothing, so probe candidates by actually executing them.
    $script:PyExe = $null
    $script:PyPre = @()
    $candidates = @(
        'py',            # TACA says: the official launcher - resolves the newest installed CPython
        'python3',       # TACA says: Git-for-Windows / msys convention
        'python',
        'python3.13', 'python3.12', 'python3.11', 'python3.10', 'python3.9'
    )
    foreach ($c in $candidates) {
        $cmd = Get-Command -Name $c -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            if ($c -eq 'py') {
                # TACA says: force the launcher's Python 3 interpreter
                & $cmd.Path -3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>$null
                if ($LASTEXITCODE -eq 0) {
                    $script:PyExe = $cmd.Path
                    $script:PyPre = @('-3')
                    return $true
                }
                continue
            }
            & $cmd.Path -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>$null
            if ($LASTEXITCODE -eq 0) {
                $script:PyExe = $cmd.Path
                $script:PyPre = @()
                return $true
            }
        }
        catch {
            # TACA says: the Store stub throws/opens a window-less alias - skip it
            continue
        }
    }
    return $false
}

function Invoke-Py {
    # TACA says: run the chosen interpreter with the launcher prefix (py -3) if any
    if ($script:PyPre.Count -gt 0) { & $script:PyExe @script:PyPre @args }
    else { & $script:PyExe @args }
}

function Invoke-Download([string]$Url, [string]$OutFile) {
    # TACA says: curl/wget twin - Windows 10+ ships curl.exe; PS7 has
    # TACA says: Invoke-WebRequest; Windows PowerShell 5.1 needs TLS 1.2 forced.
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & $curl.Source -fsSL $Url -o $OutFile
        if ($LASTEXITCODE -ne 0) { return $false }
        return $true
    }
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing -ErrorAction Stop
        return $true
    }
    catch {
        return $false
    }
}

function Fetch-Source([string]$Dest) {
    # TACA says: fetch latest source - git clone (shallow) when git exists,
    # TACA says: otherwise the codeload tarball (needs tar.exe, present on Win10+)
    Msg "Downloading taca-cli ($Ref) from github.com/$Repo"
    $tmpTar = "$Dest.tar.gz"
    if (Test-Cmd git) {
        git clone --depth 1 --branch $Ref "https://github.com/$Repo.git" $Dest 2>$null
        if ($LASTEXITCODE -ne 0) {
            Die "git clone failed - check your internet connection and that '$Ref' exists on github.com/$Repo"
        }
        # TACA says: the installed app dir must NOT be a git repository - the
        # runtime's /uninstall refuses to delete anything holding .git (it
        # guards dev checkouts), so drop the clone metadata; update re-fetches
        Remove-Item -Force -Recurse "$Dest\.git" -ErrorAction SilentlyContinue
    }
    else {
        if (-not (Test-Cmd tar.exe)) {
            Die "Need git, curl or tar to download taca-cli"
        }
        $tarball = "https://github.com/$Repo/archive/refs/heads/$Ref.tar.gz"
        if (-not (Invoke-Download $tarball $tmpTar)) {
            Die "Download failed"
        }
        New-Item -ItemType Directory -Force -Path $Dest | Out-Null
        tar -xzf $tmpTar -C $Dest --strip-components 1
        if ($LASTEXITCODE -ne 0) { Die "Extract failed (tar)" }
        Remove-Item -Force $tmpTar -ErrorAction SilentlyContinue
    }
    Ok "Source ready"
}

$ProfileMarker = '# >>> taca-cli >>>'

function Test-PathWired([string]$Text, [string]$Dir) {
    # TACA says: is the markered PATH block already present AND pointing at $Dir?
    return ($null -ne $Text) -and
           ($Text.IndexOf($ProfileMarker, [StringComparison]::Ordinal) -ge 0) -and
           ($Text.IndexOf($Dir, [StringComparison]::Ordinal) -ge 0)
}

function Wire-PathBlock {
    # TACA says: install.sh's ensure_path_wired twin for PowerShell profiles.
    # TACA says: Windows-fresh $PATH does NOT carry the per-user bin dir, so wire it
    # TACA says: into the PowerShell profile(s) with a markered block - idempotent,
    # TACA says: removed again by uninstall. Also registers the dir under HKCU
    # TACA says: (User PATH, affects NEW terminals and every shell, PS or cmd).
    param([string[]]$Profiles)
    $wired = $false
    foreach ($p in $Profiles) {
        $text = ''
        if (Test-Path $p) { $text = [IO.File]::ReadAllText($p) }
        if (Test-PathWired $text $BinDir) {
            Ok "PATH already wired for taca ($p)"
            $wired = $true
            continue
        }
        $block = @"

# >>> taca-cli >>>
if (`$env:PATH -notlike '*$BinDir*') { `$env:PATH = "$BinDir;`$env:PATH" }
# <<< taca-cli <<<
"@
        $dir = Split-Path -Parent $p
        if ($dir) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
        [IO.File]::AppendAllText($p, $block)
        Ok "PATH wired into $p"
        $wired = $true
    }
    # TACA says: also persist in the registry so non-PowerShell shells and NEW
    # TACA says: terminals see it even without any profile file
    $userPath = [Environment]::GetEnvironmentVariable('PATH', 'User')
    if ($userPath -notlike "*$BinDir*") {
        [Environment]::SetEnvironmentVariable(
            'PATH', "$BinDir;$userPath", 'User')
        Ok "PATH registered under HKCU (new terminals get it)"
        $wired = $true
    }
    return $wired
}

function Unwire-PathBlock([string[]]$Profiles) {
    # TACA says: strip the markered block from every profile that has it
    foreach ($p in $Profiles) {
        if (-not (Test-Path $p)) { continue }
        $text = [IO.File]::ReadAllText($p)
        if ($text.IndexOf($ProfileMarker, [StringComparison]::Ordinal) -lt 0) { continue }
        $pattern = '(?s)\r?\n?# >>> taca-cli >>>.*?# <<< taca-cli <<<\r?\n?'
        $newText = $text -replace $pattern, ''
        if ($newText.Trim() -eq '') {
            # TACA says: we created this profile file - remove it with the block
            Remove-Item -Force $p
            Ok "Removed $p (created by taca)"
        }
        else {
            [IO.File]::WriteAllText($p, $newText)
            Ok "Removed PATH block from $p"
        }
    }
    # TACA says: drop our dir from the User PATH again
    $userPath = [Environment]::GetEnvironmentVariable('PATH', 'User')
    if ($userPath -and $userPath -like "*$BinDir*") {
        $kept = ($userPath -split ';' | Where-Object {
            $_ -and $_.TrimEnd('\') -ne $BinDir.TrimEnd('\')
        }) -join ';'
        [Environment]::SetEnvironmentVariable('PATH', $kept, 'User')
        Ok "Removed $BinDir from the User PATH"
    }
}

function Write-TacaShim([string]$Path, [string]$Target) {
    # TACA says: the taca.cmd twin of install.sh's `ln -sf venv/bin/taca`.
    # TACA says: A .cmd shim (not a symlink) so cmd, PowerShell, Windows Terminal,
    # TACA says: Run dialog and everything else can call `taca` with zero setup.
    $cmdLines = @(
        '@echo off',
        'rem TACA says: taca-cli launcher shim (generated by taca-cli.ps1 - edits get overwritten on reinstall)',
        "rem TACA says: target: $Target",
        "set `"TACA_SCRIPT=$Target`"",
        ('if defined TACA_SCRIPT if exist "%TACA_SCRIPT%" goto run'),
        'rem TACA says: fallbacks - venv tool dir is Scripts\ on Windows, bin/ elsewhere',
        ('set "TACA_SCRIPT=%~dp0..\.venv\Scripts\taca.exe"'),
        ('if exist "%TACA_SCRIPT%" goto run'),
        ('set "TACA_SCRIPT=%~dp0..\.venv\bin\taca"'),
        ('if exist "%TACA_SCRIPT%" goto run'),
        ('echo [X] taca executable not found - reinstall with taca-cli.ps1'),
        'exit /b 1',
        ':run',
        '"%TACA_SCRIPT%" %*',
        'exit /b %ERRORLEVEL%'
    )
    [IO.File]::WriteAllLines($Path, $cmdLines)
}

function Write-TacaPs1Shim([string]$Path, [string]$Target) {
    # TACA says: native PowerShell shim - same resolution order as the .cmd one
    $ps1Lines = @(
        '# TACA says: taca-cli launcher shim (generated by taca-cli.ps1 - edits get overwritten on reinstall)',
        'param()',
        "`$script = '$Target'",
        'if (-not (Test-Path $script)) {',
        '    $script = "$PSScriptRoot/../.venv/Scripts/taca.exe"',
        '}',
        'if (-not (Test-Path $script)) {',
        '    $script = "$PSScriptRoot/../.venv/bin/taca"',
        '}',
        'if (-not (Test-Path $script)) {',
        "    Write-Host '[X] taca executable not found - reinstall with taca-cli.ps1' -ForegroundColor Red",
        '    exit 1',
        '}',
        "if (`$MyInvocation.InvocationName -ne '.') { & `$script @args; exit `$LASTEXITCODE }",
        "else { `$env:TACA_SCRIPT_RESOLVED = `$script }"
    )
    [IO.File]::WriteAllLines($Path, $ps1Lines)
}

function Install-Taca {
    # TACA says: the install_taca twin - fetch, venv, pip install, shim, PATH
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ("taca-cli-" + [Guid]::NewGuid().ToString('N'))
    try {
        Fetch-Source (Join-Path $tmp 'taca-cli')

        Msg 'Locating a Python 3.9+ interpreter'
        if (-not (Pick-Python)) {
            Die 'Python 3.9+ not found. Install it first (https://www.python.org/downloads/windows/) and re-run.'
        }
        Ok "Using $script:PyExe"

        # TACA says: parity with install.sh's `rm -rf $INSTALL_DIR`. Without it,
        # `update` is a NO-OP on Windows: the old venv survives, pip sees
        # 'taca-cli 0.1.0 already satisfied' and never copies the new code over.
        # Every install/update rebuilds from scratch (a running taca locks the
        # venv, so that is the one state we refuse to fight).
        if (Test-Path $InstallDir) {
            try {
                Remove-Item -Recurse -Force $InstallDir -ErrorAction Stop
                Ok "Cleared the previous install ($InstallDir)"
            }
            catch {
                Die "Could not clear the previous install - a running taca is holding file(s) in $InstallDir. Close every taca session and re-run."
            }
        }

        Msg 'Building virtualenv'
        New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
        Invoke-Py -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { Die "python -m venv failed ($script:PyExe)" }

        # TACA says: drive pip through the venv's python (-m pip), never through the
        # TACA says: pip.exe shim - pip 25+ refuses to modify itself when launched as
        # TACA says: the shim ("ERROR: To modify pip, please run the following command:
        # TACA says: python.exe -m pip install ..."), which aborted the upgrade step.
        $VenvPy = Join-Path $VenvDir "$VenvToolDir\python.exe"
        if (-not (Test-Path $VenvPy)) {
            # TACA says: POSIX venvs (dev-box smoke tests on Mac/Linux) have bin/python, no .exe
            $VenvPyAlt = Join-Path $VenvDir "$VenvToolDir/python"
            if (Test-Path $VenvPyAlt) { $VenvPy = $VenvPyAlt }
            else { Die "venv python not found at $VenvPy - the venv build is broken" }
        }

        & $VenvPy -m pip install --quiet --upgrade pip
        if ($LASTEXITCODE -eq 0) {
            Ok 'pip upgraded'
        }
        else {
            # TACA says: the bundled pip still installs the package fine - carry on
            Warn 'pip self-upgrade failed - continuing with the bundled pip'
        }

        $pipArgs = @('install', '--quiet', '--ignore-requires-python')
        # TACA says: quote-free payload - PS 5.1 strips embedded double quotes when it
        # TACA says: builds a native command line, which turned print("%d.%d" % ...)
        # TACA says: into print(%d.%d % ...) and crashed the probe with a SyntaxError.
        # TACA says: platform.python_version() needs no quotes, commas or % at all.
        $pyVer = [string](Invoke-Py -c 'import platform; print(platform.python_version())' | Select-Object -First 1)
        if (-not $pyVer) {
            Die "could not read the Python version from $script:PyExe"
        }
        if ($pyVer -match '^3\.9') {
            # TACA says: Python < 3.10: transitive deps have dropped 3.9 at runtime;
            # TACA says: constraints/py39.txt pins the last known-good matrix.
            # TACA says: forward slashes join fine on both Windows and POSIX.
            $pipArgs += @('--constraint', (Join-Path (Join-Path $tmp 'taca-cli') 'constraints/py39.txt'))
            Ok 'Python 3.9 detected - using proven dependency matrix (constraints/py39.txt)'
        }
        & $VenvPy -m pip @pipArgs (Join-Path $tmp 'taca-cli')
        if ($LASTEXITCODE -ne 0) { Die 'pip install failed' }
        Ok 'Package installed'
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue

        Msg 'Linking the taca command'
        New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
        $shim = Join-Path $BinDir 'taca.cmd'
        Write-TacaShim $shim $TacaExe
        Write-TacaPs1Shim (Join-Path $BinDir 'taca.ps1') $TacaExe
        Ok "Shimmed $BinDir\taca.cmd (cmd + PowerShell both resolve `taca`)"

        Wire-PathBlock @($ProfilePaths) | Out-Null

        if (-not (Test-Cmd ollama)) {
            Warn 'Ollama not found. taca needs an OpenAI-compatible server:'
            Warn '    https://ollama.com  ->  ollama pull muse-glimmer-1.5:30b-q4_K'
        }
        else {
            Ok "Ollama detected - pull a model if you haven't: ollama pull muse-glimmer-1.5:30b-q4_K"
        }

        # TACA says: report the real installed version through the shim.
        # TACA says: .cmd is only executable on Windows - everywhere else probe the
        # TACA says: venv console script directly (bin/taca, no .exe suffix)
        $version = 'unknown'
        try {
            $probe = if ($IsWindowsPS) { $shim } else { Join-Path $VenvDir "$VenvToolDir\taca" }
            $vOut = & $probe --version 2>$null
            if ($LASTEXITCODE -eq 0 -and $vOut) { $version = [string]($vOut | Select-Object -First 1) }
        } catch { }
        Write-Host ''
        Msg "Installed $version"
        $shimShown = if ($IsWindowsPS) { $shim } else { $shim -replace '\\', '/' }
        Write-Host "    command:   $shimShown"
        Write-Host "    directory: $InstallDir"
        if (-not (Test-Cmd taca)) {
            Warn "This shell can't resolve 'taca' yet."
            Warn 'Open a NEW terminal (the User PATH is registered), or run:'
            Warn "`$env:PATH = `"$BinDir;`$env:PATH`"   <- paste to use taca right now"
            Warn "Until then, the full path works:  `"$shim`""
        }
        Write-Host ''
        Write-Host '  Start:   cd your-project; taca'
        Write-Host '  Try:     taca "fix the failing build in tests/"'
        Write-Host ''
    }
    finally {
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    }
}

function Uninstall-Taca {
    # TACA says: the uninstall_taca twin - remove app dir, shims, PATH wiring.
    # TACA says: ~/.taca (config, saved sessions, launch logs) is intentionally kept.
    Msg 'Uninstalling taca-cli'
    if (Test-Path $InstallDir) {
        Remove-Item -Recurse -Force $InstallDir
        Ok "Removed $InstallDir"
    }
    foreach ($f in @('taca.cmd', 'taca.ps1')) {
        $p = Join-Path $BinDir $f
        if (Test-Path $p) {
            Remove-Item -Force $p
            Ok "Removed $p"
        }
    }
    Unwire-PathBlock @($ProfilePaths)
    if (Test-Path (Join-Path $HOME '.taca')) {
        Warn 'Left your config & saved sessions in ~/.taca (delete manually if you want)'
    }
    Ok 'Done'
}

function Show-Help {
    # TACA says: the install.sh --help text, Windows edition
    Write-Host @'
taca-cli installer (Windows PowerShell)

  .\taca-cli.ps1              install (replaces any previous install)
  .\taca-cli.ps1 update       same as install - re-fetches the latest code
  .\taca-cli.ps1 uninstall    remove the app directory, shims and PATH wiring
  .\taca-cli.ps1 -Help        this help

  One-liner without saving the file:
    irm https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/taca-cli.ps1 | iex

Environment:
  TACA_INSTALL_DIR   app directory     (default %LOCALAPPDATA%\taca-cli)
  TACA_BIN_DIR       shim location     (default <install dir>\bin)
  TACA_REF           branch or tag     (default main)
'@
}

# TACA says: ------------------------- dispatcher -------------------------
# TACA says: venv tool dir: Scripts\ on Windows, bin/ on everything else.
# TACA says: The installer itself runs on both (dev machines included), so pick
# TACA says: the spelling from the running PowerShell platform, not hardcoded.
# TACA says: Windows PowerShell 5.1 has no $IsWindows variable - there, everything
# TACA says: is Windows by definition.
$IsWindowsPS = if ($null -ne (Get-Variable -Name IsWindows -ErrorAction SilentlyContinue)) { $IsWindows } else { $true }
$VenvToolDir = if ($IsWindowsPS) { 'Scripts' } else { 'bin' }
$VenvDir = Join-Path $InstallDir '.venv'
# TACA says: the venv console script - Scripts\taca.exe on Windows, bin/taca elsewhere
$TacaExe = if ($IsWindowsPS) {
    Join-Path $VenvDir 'Scripts\taca.exe'
}
else {
    Join-Path $VenvDir 'bin/taca'
}

# TACA says: PowerShell profile paths - all users, both editions (5.1 + 7+).
# TACA says: Documents is OneDrive-roamed on plenty of machines, so ask the shell
# TACA says: for the real folder; on non-Windows hosts this lands outside the
# TACA says: user's real rc files (this installer is Windows-first, dev-box runs
# TACA says: are only for smoke-testing).
$DocumentsDir = [Environment]::GetFolderPath('MyDocuments')
$ProfilePaths = @(
    (Join-Path $DocumentsDir 'WindowsPowerShell\profile.ps1'),
    (Join-Path $DocumentsDir 'PowerShell\profile.ps1')
)
if (-not $IsWindowsPS) {
    # TACA says: pwsh on macOS/Linux uses <home>/.config/powershell/profile.ps1
    $ProfilePaths = @((Join-Path $HOME '.config/powershell/profile.ps1'))
}

if ($Help -or $Rest) {
    # TACA says: -h/--Help, or any unexpected argument, shows usage instead of guessing
    Show-Help
    if ($Rest) { Warn "Ignoring unrecognized argument(s): $($Rest -join ', ')" }
    return
}

switch ($Mode.ToLower()) {
    'install'   { Install-Taca }
    'update'    { Install-Taca }
    'uninstall' { Uninstall-Taca }
    'help'      { Show-Help }
    '-h'        { Show-Help }
    '--help'    { Show-Help }
    default     { Warn "Unknown option: $Mode (try -Help)"; Show-Help; if ($PSCommandPath) { exit 1 } }
}
