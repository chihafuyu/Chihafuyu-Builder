<#
.SYNOPSIS
    Generates a Java Keystore (.keystore) file and outputs its Base64 string representation.

.DESCRIPTION
    This script prompts the user interactively for an alias, password, and individual
    Distinguished Name (DNAME) components. It utilizes the Java 'keytool' utility to
    generate a new high-security Keystore (RSA 4096-bit, 100 years validity), and then
    converts the generated file into a Base64 encoded string for use in CI/CD pipelines
    (e.g., GitHub Actions Secrets). The Base64 string is displayed on the console and
    saved to a text file.

.NOTES
    Requires Java (JDK) to be installed and 'keytool' to be available in the system PATH.
#>

[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '', Justification='Interactive script requires console formatting')]
[CmdletBinding()]
param()

try {
    Clear-Host
}
catch {
    # No interactive console (redirected output); nothing to clear.
    Write-Verbose "Clear-Host unavailable in the current host; continuing."
}

Write-Host "=========================================" -ForegroundColor Cyan
Write-Host "       CUSTOM KEYSTORE GENERATOR         " -ForegroundColor Yellow
Write-Host "=========================================" -ForegroundColor Cyan
Write-Host ""

if (-not (Get-Command "keytool" -ErrorAction SilentlyContinue)) {
    Write-Error "The 'keytool' command was not found. Please ensure Java (JDK) is installed and added to your system PATH."
    exit 1
}

$aliasName = Read-Host "1. Enter the Keystore alias (e.g., myalias) [Default: myalias]"
if ([string]::IsNullOrWhiteSpace($aliasName)) {
    $aliasName = "myalias"
}
if ($aliasName -notmatch '^[A-Za-z0-9._-]+$') {
    Write-Error "The alias can only contain letters, numbers, dots, underscores, and hyphens."
    exit 1
}

function ConvertFrom-SecureStringPlain {
    param(
        [Parameter(Mandatory = $true)][SecureString]$SecureString
    )
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecureString)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
    }
}

# Prompt without echoing, and confirm, so a typo cannot silently create
# a keystore whose password the user does not actually know.
$password = $null
while ($true) {
    $secureCandidate = Read-Host "2. Enter the Keystore password (minimum 6 characters)" -AsSecureString
    $candidate = ConvertFrom-SecureStringPlain -SecureString $secureCandidate
    $secureCandidate = $null
    if ($candidate.Length -lt 6) {
        Write-Host "   Error: The password must be at least 6 characters long." -ForegroundColor Red
        $candidate = $null
        continue
    }
    $secureConfirm = Read-Host "   Confirm the Keystore password" -AsSecureString
    $candidateConfirm = ConvertFrom-SecureStringPlain -SecureString $secureConfirm
    $secureConfirm = $null
    if ($candidate -cne $candidateConfirm) {
        Write-Host "   Error: Passwords do not match. Please try again." -ForegroundColor Red
        $candidate = $null
        $candidateConfirm = $null
        continue
    }
    $candidateConfirm = $null
    $password = $candidate
    $candidate = $null
    break
}

# Reject characters that break keytool's DNAME parsing (commas, quotes, etc.)
function Assert-DnField {
    param(
        [Parameter(Mandatory = $true)] [string]$FieldName,
        [Parameter(Mandatory = $true)] [string]$Value
    )
    if ($Value -match '[,+=\\"<>;\r\n]') {
        Write-Error "The '$FieldName' field contains unsupported characters ( , + = \ `" < > ; )."
        exit 1
    }
}

Write-Host "`n3. Enter Distinguished Name (DNAME) Information:" -ForegroundColor White

$cn = Read-Host "   a. First and Last Name (CN) [Default: Android Debug]"
if ([string]::IsNullOrWhiteSpace($cn)) { $cn = "Android Debug" }

$ou = Read-Host "   b. Organizational Unit (OU) [Default: Patcher]"
if ([string]::IsNullOrWhiteSpace($ou)) { $ou = "Patcher" }

$o = Read-Host "   c. Organization Name (O) [Default: Android]"
if ([string]::IsNullOrWhiteSpace($o)) { $o = "Android" }

$l = Read-Host "   d. City or Locality (L) [Default: Unknown]"
if ([string]::IsNullOrWhiteSpace($l)) { $l = "Unknown" }

$s = Read-Host "   e. State or Province (S) [Default: Unknown]"
if ([string]::IsNullOrWhiteSpace($s)) { $s = "Unknown" }

$c = Read-Host "   f. Two-Letter Country Code (C) (e.g., US) [Default: US]"
if ([string]::IsNullOrWhiteSpace($c)) { $c = "US" }

if ($c -notmatch '^[A-Za-z]{2}$') {
    Write-Error "The country code must contain exactly two letters (e.g., US, ID, UK)."
    exit 1
}

Assert-DnField -FieldName 'CN' -Value $cn
Assert-DnField -FieldName 'OU' -Value $ou
Assert-DnField -FieldName 'O' -Value $o
Assert-DnField -FieldName 'L' -Value $l
Assert-DnField -FieldName 'S' -Value $s

$dname = "CN=$cn, OU=$ou, O=$o, L=$l, S=$s, C=$c"

$keystoreFile = "custom_keystore.keystore"
$base64File = "custom_keystore_base64.txt"

# Refuse to overwrite, matching generate_keystore.sh: destroying an
# existing keystore before the new one is verified could lose the only
# copy of a signing key that installed apps depend on.
$existingFiles = @($keystoreFile, $base64File) | Where-Object { Test-Path $_ }
if ($existingFiles.Count -gt 0) {
    Write-Error "Output file(s) already exist: $($existingFiles -join ', '). Refusing to overwrite to prevent accidental key loss. Move or delete them manually first."
    exit 1
}

Write-Host "`n[INFO] Generating the new Keystore file..." -ForegroundColor Yellow

# Secure transaction via a temp directory, as in the shell version: the
# password goes through a file instead of the process command line, and
# nothing is published until generation, verification, and the Base64
# round-trip have all succeeded.
$workDir = Join-Path ([System.IO.Path]::GetTempPath()) ("chihafuyu-keystore-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $workDir | Out-Null
$tmpKeystore = Join-Path $workDir "temp.keystore"
$tmpBase64 = Join-Path $workDir "temp.txt"
$passFile = Join-Path $workDir "pass.txt"

try {
    [System.IO.File]::WriteAllText($passFile, $password)
    $password = $null

    $keytoolArgs = @(
        "-genkeypair",
        "-keystore", $tmpKeystore,
        "-storetype", "PKCS12",
        "-alias", $aliasName,
        "-keyalg", "RSA",
        "-keysize", "4096",
        "-validity", "36500",
        "-storepass:file", $passFile,
        "-keypass:file", $passFile,
        "-dname", $dname
    )

    & keytool $keytoolArgs | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Error "keytool exited with code $LASTEXITCODE. The Keystore was not generated."
        exit 1
    }

    & keytool -list -keystore $tmpKeystore -storepass:file $passFile -alias $aliasName 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Generated Keystore failed integrity verification."
        exit 1
    }

    $fileBytes = [System.IO.File]::ReadAllBytes($tmpKeystore)
    $base64String = [System.Convert]::ToBase64String($fileBytes)
    [System.IO.File]::WriteAllText($tmpBase64, $base64String)

    $roundTripPath = Join-Path $workDir "roundtrip.keystore"
    [System.IO.File]::WriteAllBytes(
        $roundTripPath,
        [System.Convert]::FromBase64String($base64String)
    )
    $origHash = (Get-FileHash -Algorithm SHA256 -Path $tmpKeystore).Hash
    $roundTripHash = (Get-FileHash -Algorithm SHA256 -Path $roundTripPath).Hash
    if ($origHash -ne $roundTripHash) {
        Write-Error "Base64 round-trip verification failed. File corruption detected."
        exit 1
    }

    $publishedKeystore = $false
    try {
        Move-Item -LiteralPath $tmpKeystore -Destination $keystoreFile
        $publishedKeystore = $true
        Move-Item -LiteralPath $tmpBase64 -Destination $base64File
    }
    catch {
        if ($publishedKeystore) {
            Remove-Item $keystoreFile -Force -ErrorAction SilentlyContinue
        }
        Write-Error "Failed to publish generated files: $_"
        exit 1
    }

    Write-Host "`n=========================================" -ForegroundColor Cyan
    Write-Host " SUCCESS! COPY THE BASE64 TEXT BELOW:" -ForegroundColor Green
    Write-Host "=========================================" -ForegroundColor Cyan
    Write-Host $base64String -ForegroundColor White
    Write-Host "`n[INFO] Please store '$keystoreFile' in a safe location." -ForegroundColor Yellow
    Write-Host "[INFO] The Base64 string has also been saved to '$base64File'." -ForegroundColor Green
}
catch {
    Write-Error "Failed to generate, verify, or publish the Keystore: $_"
    exit 1
}
finally {
    $password = $null
    if (Test-Path $workDir) {
        Remove-Item $workDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "`nPress Enter to exit..." -ForegroundColor Gray
try {
    if (-not [Console]::IsInputRedirected) {
        $null = $Host.UI.RawUI.ReadKey("NoEcho,IncludeKeyDown")
    }
}
catch {
    Write-Host ""
}
