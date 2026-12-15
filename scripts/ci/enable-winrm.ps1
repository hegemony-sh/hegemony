# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Turn a throwaway Windows CI runner into a WinRM (Windows Remote Management)
# target for tests/integration/test_winrm_roundtrip.py:
#   - an HTTPS listener on 5986 with a fresh self-signed certificate,
#   - a local user that is not an administrator, with a random password,
#     allowed to log in ("Remote Management Users") and granted Read and
#     Execute in WinRM's root security descriptor, which opening a remote
#     shell needs (the group alone gets "Access is denied"),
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
Add-LocalGroupMember -Group 'Remote Management Users' -Member $user

# Read and Execute for the user alone, added to the DACL ahead of the SACL.
$sid = (Get-LocalUser -Name $user).SID.Value
$sddl = (Get-Item -Path WSMan:\localhost\Service\RootSDDL).Value
$ace = "(A;;GXGR;;;$sid)"
$at = $sddl.IndexOf(')S:')
$granted = if ($at -ge 0) { $sddl.Insert($at + 1, $ace) } else { $sddl + $ace }
Set-Item -Path WSMan:\localhost\Service\RootSDDL -Value $granted -Force

Restart-Service WinRM

# First logon as the new account, timed, before the tests start: Windows
# creates the account's profile on its first logon, which can take a while on
# a fresh runner. PowerShell remoting first (its endpoint admits Remote
# Management Users), then one command in a WinRS cmd shell, the path the
# transport uses.
$credential = [pscredential]::new("$env:COMPUTERNAME\$user", $secure)
$options = New-PSSessionOption -OpenTimeout 180000 -OperationTimeout 180000
$clock = [Diagnostics.Stopwatch]::StartNew()
$who = Invoke-Command -ComputerName localhost -Credential $credential -SessionOption $options `
    -ScriptBlock { whoami }
Write-Output "PowerShell remoting as $who took $($clock.Elapsed.TotalSeconds) s"

Set-Item -Path WSMan:\localhost\Client\TrustedHosts -Value 'localhost' -Force
$clock.Restart()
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
