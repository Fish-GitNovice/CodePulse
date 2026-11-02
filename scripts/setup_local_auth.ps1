param(
    [string]$ServiceRoot = (Join-Path $env:USERPROFILE '.codepulse/account/service'),
    [ValidatePattern('^17\.\d+-\d+$')][string]$PgVersion = '17.11-2',
    [ValidateRange(1024,65535)][int]$DatabasePort = 5432,
    [ValidateRange(1024,65535)][int]$AppPort = 8765
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$ServiceRoot = [IO.Path]::GetFullPath($ServiceRoot)
$bootstrapPython = Join-Path $projectRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $bootstrapPython)) { throw 'Create the project Python environment first.' }
$runtimePython = Join-Path $ServiceRoot 'venv/Scripts/python.exe'
$appDirectory = Join-Path $ServiceRoot 'app'
$controller = Join-Path $appDirectory 'local_service.py'
$configuration = Join-Path $ServiceRoot 'service.json'
New-Item -ItemType Directory -Path $ServiceRoot -Force | Out-Null

function Invoke-Checked {
    param([string]$Executable, [string[]]$CommandArgs)
    & $Executable @CommandArgs
    if ($LASTEXITCODE -ne 0) { throw "Local account setup failed: $Executable" }
}

# Stop the owned supervisor before updating its executable files.
if ((Test-Path -LiteralPath $configuration) -and (Test-Path -LiteralPath $controller)) {
    Invoke-Checked $runtimePython @($controller, 'stop', '--root', $ServiceRoot)
}
if (-not (Test-Path -LiteralPath $runtimePython)) {
    Invoke-Checked $bootstrapPython @('-m','venv',(Join-Path $ServiceRoot 'venv'))
}
Invoke-Checked $runtimePython @('-m','pip','install','-r',(Join-Path $projectRoot 'services/auth/requirements.txt'))

$packageVersion = $PgVersion -replace '-\d+$',''
$binaryDirectory = Join-Path $ServiceRoot "postgres-$packageVersion/pgsql/bin"
if (-not (Test-Path -LiteralPath (Join-Path $binaryDirectory 'postgres.exe'))) {
    $download = @'
import hashlib, httpx, json, pathlib, sys, zipfile
root=pathlib.Path(sys.argv[1]).resolve(); version=sys.argv[2]
archive=root/('postgres-'+version+'.zip')
url='https://get.enterprisedb.com/postgresql/postgresql-'+version+'-windows-x64-binaries.zip'
if not archive.exists():
    with httpx.stream('GET',url,trust_env=False,follow_redirects=True,timeout=120) as response:
        response.raise_for_status()
        with archive.with_suffix('.part').open('wb') as target:
            for chunk in response.iter_bytes(1024*1024):target.write(chunk)
    archive.with_suffix('.part').replace(archive)
destination=root/('postgres-'+version.rsplit('-',1)[0])
with zipfile.ZipFile(archive) as source:
    for member in source.infolist():
        if member.filename.startswith(('pgsql/bin/','pgsql/lib/','pgsql/share/')):
            if not (destination/member.filename).resolve().is_relative_to(destination.resolve()):
                raise RuntimeError('Invalid archive member')
            source.extract(member,destination)
record={'version':version,'source':url,'sha256':hashlib.file_digest(archive.open('rb'),'sha256').hexdigest()}
(root/'postgres-package.json').write_text(json.dumps(record,indent=2),encoding='utf8')
'@
    $download | & $runtimePython -X utf8 - $ServiceRoot $PgVersion
    if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL binary download failed.' }
}

New-Item -ItemType Directory -Path $appDirectory -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $projectRoot 'services/auth/auth_service') -Destination $appDirectory -Recurse -Force
Copy-Item -LiteralPath (Join-Path $projectRoot 'src/codepulse/account/web') -Destination $appDirectory -Recurse -Force
foreach ($file in @('manage.py','local_service.py','local_secrets.py','navicat_credentials.ps1','requirements.txt')) {
    Copy-Item -LiteralPath (Join-Path $projectRoot "services/auth/$file") -Destination $appDirectory -Force
}
foreach ($obsolete in @('configure_sms.ps1','sms_diagnostics.py','auth_service/sms.py')) {
    $obsoletePath = Join-Path $appDirectory $obsolete
    if (Test-Path -LiteralPath $obsoletePath -PathType Leaf) { Remove-Item -LiteralPath $obsoletePath }
}
# Windows PowerShell 5 reads script files without a BOM using the legacy code page.
foreach ($scriptName in @('navicat_credentials.ps1')) {
    $connectionScript = Join-Path $appDirectory $scriptName
    $connectionText = [IO.File]::ReadAllText($connectionScript, [Text.Encoding]::UTF8)
    [IO.File]::WriteAllText($connectionScript, $connectionText, (New-Object Text.UTF8Encoding($true)))
}
Invoke-Checked $runtimePython @($controller,'prepare','--root',$ServiceRoot,'--pg-bin',$binaryDirectory,
    '--db-port',[string]$DatabasePort,'--app-port',[string]$AppPort)

# Only retire the old reference service when it owns the selected login port.
$listener = Get-NetTCPConnection -State Listen -LocalPort $AppPort -ErrorAction SilentlyContinue
foreach ($entry in @($listener)) {
    if ($null -eq $entry) { continue }
    $legacy = Get-CimInstance Win32_Process -Filter "ProcessId=$($entry.OwningProcess)"
    if ($legacy.CommandLine -notmatch '\-m\s+codepulse\.account\.server\b' -or
        $legacy.CommandLine -notmatch "--port\s+$AppPort(\s|$)") {
        throw 'The selected login port is used by another application; it was not stopped.'
    }
    $legacyParent = Get-CimInstance Win32_Process -Filter "ProcessId=$($legacy.ParentProcessId)"
    Stop-Process -Id $legacy.ProcessId -ErrorAction SilentlyContinue
    if ($legacyParent.CommandLine -match '\-m\s+codepulse\.account\.server\b') {
        Stop-Process -Id $legacyParent.ProcessId -ErrorAction SilentlyContinue
    }
}
$accountDirectory = Split-Path $ServiceRoot -Parent
$sourceDatabase = Join-Path $accountDirectory 'server/users.sqlite3'
if (Test-Path -LiteralPath $sourceDatabase) {
    Invoke-Checked $runtimePython @($controller,'import','--root',$ServiceRoot,'--source-db',$sourceDatabase)
}
Invoke-Checked $runtimePython @($controller,'start','--root',$ServiceRoot)
Invoke-Checked $runtimePython @($controller,'enable-startup','--root',$ServiceRoot)
$clientConfiguration = Join-Path $accountDirectory 'auth.json'
if (Test-Path -LiteralPath $clientConfiguration) {
    Copy-Item -LiteralPath $clientConfiguration -Destination (Join-Path $ServiceRoot 'backups/auth-before-local-service.json') -Force
}
$clientSettings = @{id='codepulse-desktop'; endpoint="http://127.0.0.1:$AppPort"; prefix='/v2/plugin';
    platform='codepulse-desktop'; auth_type='cli-external-link'; interval=1; timeout=300}
[IO.File]::WriteAllText($clientConfiguration, ($clientSettings | ConvertTo-Json), (New-Object Text.UTF8Encoding($false)))

$shortcutFolder = Join-Path ([Environment]::GetFolderPath('Desktop')) 'CodePulse账号服务'
New-Item -ItemType Directory -Path $shortcutFolder -Force | Out-Null
$oldSmsShortcut = Join-Path $shortcutFolder '配置短信服务.lnk'
if (Test-Path -LiteralPath $oldSmsShortcut -PathType Leaf) { Remove-Item -LiteralPath $oldSmsShortcut }
$shell = New-Object -ComObject WScript.Shell
$runtimePythonw = Join-Path $ServiceRoot 'venv/Scripts/pythonw.exe'
$actions = @{
    '启动账号服务'=@('start',''); '重启账号服务'=@('restart','');
    '查看服务状态'=@('status','--gui'); 'Navicat连接信息'=@('connection-info','--gui');
    '立即备份账号'=@('backup','--gui')
}
foreach ($action in $actions.GetEnumerator()) {
    $shortcut = $shell.CreateShortcut((Join-Path $shortcutFolder ($action.Key+'.lnk')))
    $shortcut.TargetPath = $runtimePythonw
    $shortcut.Arguments = '-X utf8 "'+$controller+'" '+$action.Value[0]+' --root "'+$ServiceRoot+'" '+$action.Value[1]
    $shortcut.WorkingDirectory = $appDirectory
    $shortcut.WindowStyle = 7
    $shortcut.Save()
}
Invoke-Checked $runtimePython @($controller,'status','--root',$ServiceRoot)
Invoke-Checked $bootstrapPython @('-X','utf8',(Join-Path $projectRoot 'scripts/launch_desktop.py'),'--register-url-handler')
Write-Host "Account service installed. Tools: $shortcutFolder"
Write-Host 'Restart CodePulse once to load the updated client login protocol.'
