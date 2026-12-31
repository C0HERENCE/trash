# Use the installed SDK. No installer, global tool or additional NuGet source is required.
$ErrorActionPreference = 'Stop'
$project = Join-Path $PSScriptRoot 'Highlights.csproj'
$build = Join-Path $PSScriptRoot '.build'
$dotnet = if (Test-Path -LiteralPath 'E:\dotnet\dotnet.exe') { 'E:\dotnet\dotnet.exe' } else { (Get-Command dotnet).Source }
$settings = @{
    DOTNET_CLI_HOME = Join-Path $build 'cli'
    NUGET_PACKAGES = Join-Path $build 'packages'
    DOTNET_CLI_TELEMETRY_OPTOUT = '1'
    DOTNET_NOLOGO = '1'
    DOTNET_GENERATE_ASPNET_CERTIFICATE = 'false'
    TEMP = Join-Path $build 'temp'
    TMP = Join-Path $build 'temp'
}
$saved = @{}
try {
    foreach ($name in $settings.Keys) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name)
        [Environment]::SetEnvironmentVariable($name, $settings[$name])
    }
    New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null
    & $dotnet publish $project -c Release --output (Join-Path $build 'release') -p:UseSharedCompilation=false
    if ($LASTEXITCODE -ne 0) { throw 'Desktop build failed.' }
} finally {
    foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name, $saved[$name]) }
}
$exe = Join-Path (Split-Path $PSScriptRoot -Parent) 'G4P Highlights.exe'
Copy-Item -LiteralPath (Join-Path $build 'release\G4P Highlights.exe') -Destination $exe -Force
Get-Item -LiteralPath $exe | Select-Object FullName,Length,LastWriteTime
