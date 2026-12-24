param([Parameter(Mandatory = $true)][string]$Path)

$ErrorActionPreference = 'Stop'
foreach ($value in @($env:WINDOWS_PFX_BASE64, $env:WINDOWS_PFX_PASSWORD, $env:WINDOWS_TIMESTAMP_URL)) {
    if ([string]::IsNullOrWhiteSpace($value)) { throw 'Windows release signing configuration is incomplete' }
}
$target = (Get-Item -LiteralPath $Path -ErrorAction Stop).FullName
$bytes = [Convert]::FromBase64String($env:WINDOWS_PFX_BASE64)
$cert = $null
try {
    $flags = [System.Security.Cryptography.X509Certificates.X509KeyStorageFlags]::EphemeralKeySet
    $cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($bytes, $env:WINDOWS_PFX_PASSWORD, $flags)
    if (-not $cert.HasPrivateKey) { throw 'The signing certificate has no private key' }
    $signed = Set-AuthenticodeSignature -LiteralPath $target -Certificate $cert -HashAlgorithm SHA256 -TimestampServer $env:WINDOWS_TIMESTAMP_URL
    $checked = Get-AuthenticodeSignature -LiteralPath $target
    if ($signed.Status -ne 'Valid' -or $checked.Status -ne 'Valid' -or
        $checked.SignerCertificate.Thumbprint -ne $cert.Thumbprint -or -not $checked.TimeStamperCertificate) {
        throw 'Signature, timestamp or signer verification failed'
    }
} finally {
    [Array]::Clear($bytes, 0, $bytes.Length)
    if ($null -ne $cert) { $cert.Dispose() }
}
