# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Turn a throwaway Windows CI runner into a WinRM (Windows Remote Management)
# target for tests/integration/test_winrm_roundtrip.py:
#   - an HTTPS listener on 5986 with a fresh self-signed certificate,
#   - a local administrator with a random password, with remote UAC
#     filtering off (LocalAccountTokenFilterPolicy) so its WinRM logons get
#     a full token. An account that is not an administrator gets "Access is
#     denied" with Remote Management Users alone and, with Execute granted in
#     WinRM's RootSDDL, "could not launch a host process" on this image,
#   - the certificate as PEM, so the test checks it like a real CA.
# Writes HEGEMONY_TEST_WINRM_* to $GITHUB_ENV. Only for disposable runners:
# it changes the machine's WinRM configuration.

$ErrorActionPreference = 'Stop'

Enable-PSRemoting -SkipNetworkProfileCheck -Force | Out-Null

$cert = New-SelfSignedCertificate -DnsName 'localhost' -CertStoreLocation 'Cert:\LocalMachine\My' `
    -KeyAlgorithm RSA -KeyLength 2048 -NotAfter (Get-Date).AddDays(2)
Get-ChildItem -Path WSMan:\localhost\Listener |
    Where-Object { $_.Keys -contains 'Transport=HTTPS' } |
    Remove-Item -Recurse -Force
New-Item -Path WSMan:\localhost\Listener -Transport HTTPS -Address * `
    -CertificateThumbPrint $cert.Thumbprint -Force | Out-Null

$caFile = Join-Path $env:RUNNER_TEMP 'winrm-listener.pem'
$body = [Convert]::ToBase64String($cert.RawData, 'InsertLineBreaks')
Set-Content -Path $caFile -Encoding ascii -Value @(
    '-----BEGIN CERTIFICATE-----', $body, '-----END CERTIFICATE-----'
)

$alphabet = [char[]](48..57 + 65..90 + 97..122)
$bytes = [byte[]]::new(32)
[System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
$password = 'Hg1!' + (-join ($bytes | ForEach-Object { $alphabet[$_ % $alphabet.Length] }))
# Masked in the job log before anything can print it.
Write-Output "::add-mask::$password"
$user = 'hegemony-ci'
$secure = ConvertTo-SecureString $password -AsPlainText -Force
New-LocalUser -Name $user -Password $secure -PasswordNeverExpires -AccountNeverExpires | Out-Null
Add-LocalGroupMember -Group 'Administrators' -Member $user
New-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' `
    -Name 'LocalAccountTokenFilterPolicy' -PropertyType DWord -Value 1 -Force | Out-Null

Restart-Service WinRM

# First logon as the new account, timed, with Windows' own client and the
# path the transport uses (a WinRS cmd shell): Windows creates the account's
# profile on its first logon, and a failure here is the setup's, not the
# transport's.
Set-Item -Path WSMan:\localhost\Client\TrustedHosts -Value 'localhost' -Force
$clock = [Diagnostics.Stopwatch]::StartNew()
$out = winrs -r:localhost -u:"$env:COMPUTERNAME\$user" -p:$password hostname 2>&1
Write-Output "winrs hostname took $($clock.Elapsed.TotalSeconds) s (exit $LASTEXITCODE): $out"
if ($LASTEXITCODE -ne 0) { throw "winrs as $user failed" }

Add-Content -Path $env:GITHUB_ENV -Value @(
    'HEGEMONY_TEST_WINRM_HOST=localhost',
    "HEGEMONY_TEST_WINRM_USERNAME=$env:COMPUTERNAME\$user",
    "HEGEMONY_TEST_WINRM_PASSWORD=$password",
    "HEGEMONY_TEST_WINRM_CA_FILE=$caFile"
)
Write-Output "WinRM HTTPS listener ready on 5986 for $env:COMPUTERNAME\$user"
