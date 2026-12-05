<#
.SYNOPSIS
  Creates (or updates) the VyomQuant Growth OS on AWS and deploys the current code. No Terraform needed.

.DESCRIPTION
  Idempotent: safe to run again for every update. It finds existing resources by name/tag and only
  creates what is missing. Uses the AWS CLI v2 only.

  Creates: private encrypted S3 bucket (releases + backups), SSM SecureString secrets, least-privilege
  IAM role, HTTPS-only security group (no SSH), Graviton EC2 (Ubuntu 24.04 ARM, encrypted disk, IMDSv2),
  Elastic IP, optional Route53 records and budget alert. Deploys over SSM Run Command.

.EXAMPLE
  .\infra\powershell\Deploy-GrowthOS.ps1                    # first run creates settings.json, then run again
  .\infra\powershell\Deploy-GrowthOS.ps1 -WhatIf            # show what would be created, change nothing
  .\infra\powershell\Deploy-GrowthOS.ps1 -ImportWorkflows   # also re-import n8n workflows
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$SettingsFile = (Join-Path $PSScriptRoot 'settings.json'),
    [switch]$ImportWorkflows,
    [switch]$SkipVerify
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0

# The AWS CLI is a Python program. On a console whose code page is not UTF-8 (cp1252 is the
# Windows default), printing non-ASCII output dies with "'charmap' codec can't encode characters".
# Docker build logs returned by `ssm get-command-invocation` contain such characters, so a
# perfectly successful deploy would otherwise fail at the point of displaying its own output.
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$Work = Join-Path ([IO.Path]::GetTempPath()) ('vqdeploy-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $Work -WhatIf:$false | Out-Null
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# ------------------------------------------------------------------ helpers

function Write-Step([string]$m) { Write-Host "`n==> $m" -ForegroundColor Cyan }
function Write-Ok([string]$m) { Write-Host "    $m" -ForegroundColor Green }
function Write-Note([string]$m) { Write-Host "    $m" -ForegroundColor Yellow }

function Invoke-Aws {
    <# Runs aws.exe with an argument array. Returns parsed JSON (or text), throws on failure unless -AllowFail. #>
    param([string[]]$Arguments, [switch]$AllowFail, [switch]$Text)
    $all = @($Arguments) + @('--region', $script:Region, '--no-cli-pager')
    $all += @('--output', $(if ($Text) { 'text' } else { 'json' }))
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'   # Windows PowerShell 5.1 turns native stderr into terminating errors under 'Stop'
    try { $out = & aws @all 2>&1; $code = $LASTEXITCODE } finally { $ErrorActionPreference = $prev }
    $stdout = ($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }) -join "`n"
    $stderr = ($out | Where-Object { $_ -is [System.Management.Automation.ErrorRecord] }) -join "`n"
    if ($code -ne 0) {
        if ($AllowFail) { return $null }
        throw "aws $($Arguments[0..1] -join ' ') failed ($code): $stderr"
    }
    if ($Text) { return $stdout.Trim() }
    if ([string]::IsNullOrWhiteSpace($stdout)) { return $null }
    return $stdout | ConvertFrom-Json
}

function Write-JsonFile([string]$Name, $Object) {
    <# AWS CLI reads JSON from files: avoids PowerShell's native-argument quoting bugs. UTF-8 without BOM. #>
    $path = Join-Path $script:Work $Name
    [IO.File]::WriteAllText($path, (ConvertTo-Json -InputObject $Object -Depth 20), $script:Utf8NoBom)  # -InputObject keeps 1-item arrays as arrays
    return 'file://' + ($path -replace '\\', '/')
}

function New-RandomSecret([int]$Length = 40) {
    $chars = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'.ToCharArray()
    $bytes = New-Object byte[] $Length
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
}

function Get-HttpCheck([string]$Url) {
    <# Returns the status code and Location header without following redirects. Status 0 means the
       request never got a response (DNS, TCP or certificate-validation failure). #>
    try {
        $r = Invoke-WebRequest -Uri $Url -Method Get -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 20
        return [pscustomobject]@{ Status = [int]$r.StatusCode; Location = [string]$r.Headers['Location'] }
    } catch {
        $resp = $_.Exception.Response
        if ($null -ne $resp) {
            $loc = ''
            try { $loc = [string]$resp.Headers['Location'] } catch { }
            return [pscustomobject]@{ Status = [int]$resp.StatusCode; Location = $loc }
        }
        return [pscustomobject]@{ Status = 0; Location = '' }
    }
}

function Get-TlsCertificate([string]$HostName) {
    <# Reads the served certificate so we can report issuer and expiry. Chain trust is proven
       separately: the HTTP checks above use Invoke-WebRequest, which validates the chain. #>
    try {
        $tcp = New-Object Net.Sockets.TcpClient
        $tcp.Connect($HostName, 443)
        $ssl = New-Object Net.Security.SslStream($tcp.GetStream(), $false, ([Net.Security.RemoteCertificateValidationCallback] { $true }))
        try {
            $ssl.AuthenticateAsClient($HostName)
            $c = New-Object Security.Cryptography.X509Certificates.X509Certificate2($ssl.RemoteCertificate)
            return [pscustomobject]@{
                Subject = $c.Subject; Issuer = $c.Issuer; NotAfter = $c.NotAfter
                DaysLeft = [int]([math]::Floor(($c.NotAfter - (Get-Date)).TotalDays))
                InDate = ($c.NotBefore -le (Get-Date) -and $c.NotAfter -gt (Get-Date))
            }
        } finally { $ssl.Dispose(); $tcp.Close() }
    } catch { return $null }
}

function New-ReleaseZip([string]$Source, [string]$Destination) {
    <#
      Builds the release zip with forward-slash paths and LF line endings for text files, so it works on
      Linux even when the repo was checked out on Windows (CRLF) or zipped by Windows PowerShell 5.1.
    #>
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $excludeDirs = @('.git', 'backups', '.pytest_cache', '__pycache__', '.terraform', '.build', 'node_modules')
    $excludeFiles = @('.env', 'settings.json', 'terraform.tfvars', 'terraform.tfstate', 'terraform.tfstate.backup')
    $textExt = @('.sh', '.py', '.yml', '.yaml', '.sql', '.md', '.json', '.txt', '.tftpl', '.tf', '.example', '.toml', '.cfg', '.ini', '.html', '')
    if (Test-Path $Destination) { Remove-Item $Destination -Force -WhatIf:$false }
    $zip = [IO.Compression.ZipFile]::Open($Destination, [IO.Compression.ZipArchiveMode]::Create)
    try {
        $files = Get-ChildItem -Path $Source -Recurse -File -Force | Where-Object {
            $rel = $_.FullName.Substring($Source.Length).TrimStart('\', '/')
            $parts = $rel -split '[\\/]'
            -not ($parts | Where-Object { $excludeDirs -contains $_ }) -and -not ($excludeFiles -contains $_.Name)
        }
        foreach ($f in $files) {
            $rel = 'vq-growth/' + ($f.FullName.Substring($Source.Length).TrimStart('\', '/') -replace '\\', '/')
            $entry = $zip.CreateEntry($rel, [IO.Compression.CompressionLevel]::Optimal)
            $bytes = [IO.File]::ReadAllBytes($f.FullName)
            if ($textExt -contains $f.Extension.ToLower() -or $f.Name -in @('Caddyfile', 'Dockerfile')) {
                $txt = [Text.Encoding]::UTF8.GetString($bytes) -replace "`r`n", "`n"
                if ($txt.Length -gt 0 -and [int]$txt[0] -eq 0xFEFF) { $txt = $txt.Substring(1) }
                $bytes = $script:Utf8NoBom.GetBytes($txt)
            }
            $s = $entry.Open(); try { $s.Write($bytes, 0, $bytes.Length) } finally { $s.Dispose() }
        }
    } finally { $zip.Dispose() }
    return @($files).Count
}

# ------------------------------------------------------------------ settings

if (-not (Test-Path $SettingsFile)) {
    Copy-Item (Join-Path $PSScriptRoot 'settings.example.json') $SettingsFile -WhatIf:$false
    Write-Note "Created $SettingsFile. Fill it in (domains, city, email), then run this script again."
    return
}
$S = Get-Content $SettingsFile -Raw | ConvertFrom-Json
foreach ($req in 'Region', 'Project', 'GrowthDomain', 'N8nDomain', 'AdminUser', 'CompanyLegalName', 'CompanyJurisdictionCity') {
    if ([string]::IsNullOrWhiteSpace([string]$S.$req) -or [string]$S.$req -like '*example*' -or [string]$S.$req -like 'Your *' -or [string]$S.$req -like '*yourcompany*') {
        throw "settings.json: '$req' is not set."
    }
}
$script:Region = $S.Region
$script:Work = $Work
$Project = $S.Project
$SsmPath = "/$Project"
$Tag = "Key=Project,Value=$Project"
$InstanceId = $null; $Sg = $null; $NewInstance = $false; $ReleaseKey = $null

try {
    # -------------------------------------------------------------- 1. preflight
    Write-Step 'Preflight'
    if (-not (Get-Command aws -ErrorAction SilentlyContinue)) { throw 'AWS CLI v2 not found. Install: https://aws.amazon.com/cli/' }
    $me = Invoke-Aws @('sts', 'get-caller-identity')
    $Account = $me.Account
    Write-Ok "Account $Account, region $Region, identity $($me.Arn)"

    # -------------------------------------------------------------- 2. S3 bucket
    Write-Step 'S3 bucket (releases + backups)'
    $Bucket = (Invoke-Aws @('ssm', 'get-parameter', '--name', "$SsmPath/BACKUP_BUCKET", '--query', 'Parameter.Value') -AllowFail -Text)
    if (-not $Bucket) {
        $Bucket = "$Project-$($Account.Substring($Account.Length - 6))-" + (New-RandomSecret 6).ToLower()
        if ($PSCmdlet.ShouldProcess($Bucket, 'create S3 bucket')) {
            $cbArgs = @('s3api', 'create-bucket', '--bucket', $Bucket)
            if ($Region -ne 'us-east-1') { $cbArgs += @('--create-bucket-configuration', "LocationConstraint=$Region") }
            Invoke-Aws $cbArgs | Out-Null
            Invoke-Aws @('s3api', 'put-public-access-block', '--bucket', $Bucket, '--public-access-block-configuration',
                'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true') | Out-Null
            Invoke-Aws @('s3api', 'put-bucket-encryption', '--bucket', $Bucket, '--server-side-encryption-configuration',
                (Write-JsonFile 'enc.json' @{ Rules = @(@{ ApplyServerSideEncryptionByDefault = @{ SSEAlgorithm = 'AES256' } }) })) | Out-Null
            Invoke-Aws @('s3api', 'put-bucket-versioning', '--bucket', $Bucket, '--versioning-configuration', 'Status=Enabled') | Out-Null
            Invoke-Aws @('s3api', 'put-bucket-lifecycle-configuration', '--bucket', $Bucket, '--lifecycle-configuration',
                (Write-JsonFile 'lc.json' @{ Rules = @(@{
                            ID = 'expire-backups'; Status = 'Enabled'; Filter = @{ Prefix = 'backups/' }
                            Expiration = @{ Days = [int]$S.BackupRetentionDays }
                            NoncurrentVersionExpiration = @{ NoncurrentDays = 7 }
                        }) })) | Out-Null
            Invoke-Aws @('s3api', 'put-bucket-tagging', '--bucket', $Bucket, '--tagging',
                (Write-JsonFile 'tags.json' @{ TagSet = @(@{ Key = 'Project'; Value = $Project }) })) | Out-Null
            Write-Ok "Created $Bucket"
        }
    } else { Write-Ok "Exists: $Bucket" }

    # -------------------------------------------------------------- 2b. Elastic IP (reserved first so 'auto' domains can use it)
    Write-Step 'Elastic IP'
    $eip = Invoke-Aws @('ec2', 'describe-addresses', '--filters', "Name=tag:Project,Values=$Project", '--query', 'Addresses[0]')
    if ($null -eq $eip -and $PSCmdlet.ShouldProcess($Project, 'allocate Elastic IP')) {
        $eip = Invoke-Aws @('ec2', 'allocate-address', '--domain', 'vpc', '--tag-specifications', "ResourceType=elastic-ip,Tags=[{Key=Project,Value=$Project}]")
        Write-Ok "Reserved $($eip.PublicIp)"
    } elseif ($eip) { Write-Ok "Exists: $($eip.PublicIp)" }
    $PublicIp = if ($eip) { $eip.PublicIp } else { '0.0.0.0' }
    $AutoDomains = ($S.GrowthDomain -eq 'auto' -or $S.N8nDomain -eq 'auto')
    $ipDash = $PublicIp -replace '\.', '-'
    $GrowthDomain = if ($S.GrowthDomain -eq 'auto') { "growth.$ipDash.sslip.io" } else { $S.GrowthDomain }
    $N8nDomain = if ($S.N8nDomain -eq 'auto') { "n8n.$ipDash.sslip.io" } else { $S.N8nDomain }
    if ($AutoDomains) { Write-Ok "No custom domain: using $GrowthDomain and $N8nDomain (free sslip.io names that point at this IP)" }

    # -------------------------------------------------------------- 3. SSM parameters
    Write-Step 'Secrets and config (SSM Parameter Store)'
    foreach ($name in 'POSTGRES_PASSWORD', 'GROWTH_API_KEY', 'GROWTH_SECRET', 'ADMIN_PASSWORD', 'PRODUCT_WEBHOOK_SECRET') {
        $exists = Invoke-Aws @('ssm', 'get-parameter', '--name', "$SsmPath/$name", '--query', 'Parameter.Name') -AllowFail -Text
        if (-not $exists -and $PSCmdlet.ShouldProcess("$SsmPath/$name", 'create generated SecureString')) {
            Invoke-Aws @('ssm', 'put-parameter', '--cli-input-json', (Write-JsonFile "p-$name.json" @{
                        Name = "$SsmPath/$name"; Type = 'SecureString'; Value = (New-RandomSecret 40); Tags = @(@{ Key = 'Project'; Value = $Project })
                    })) | Out-Null
            Remove-Item (Join-Path $Work "p-$name.json") -WhatIf:$false
            Write-Ok "Generated $name"
        } elseif ($exists) { Write-Ok "Exists: $name (kept)" }
    }
    $config = [ordered]@{
        GROWTH_DOMAIN = $GrowthDomain; N8N_DOMAIN = $N8nDomain; GROWTH_PUBLIC_URL = "https://$($GrowthDomain)"
        APP_URL = $S.AppUrl; ADMIN_USER = ([string]$S.AdminUser).ToLower(); ADMIN_NAME = $(if ($S.PSObject.Properties['OwnerName'] -and $S.OwnerName) { $S.OwnerName } else { 'Owner' }); COMPANY_LEGAL_NAME = $S.CompanyLegalName
        COMPANY_JURISDICTION_CITY = $S.CompanyJurisdictionCity; GROWTH_API_URL = 'http://growth-api:8080'; BACKUP_BUCKET = $Bucket
    }
    if ($PSCmdlet.ShouldProcess($SsmPath, 'write config parameters')) {
        foreach ($k in $config.Keys) {
            Invoke-Aws @('ssm', 'put-parameter', '--cli-input-json', (Write-JsonFile "c-$k.json" @{
                        Name = "$SsmPath/$k"; Type = 'String'; Value = [string]$config[$k]; Overwrite = $true
                    })) | Out-Null
        }
        Write-Ok "Config written ($($config.Count) values)"
    }
    $missing = @()
    foreach ($k in 'XAI_API_KEY', 'SMTP_HOST', 'SMTP_USER', 'SMTP_PASSWORD', 'SMTP_FROM') {
        if (-not (Invoke-Aws @('ssm', 'get-parameter', '--name', "$SsmPath/$k", '--query', 'Parameter.Name') -AllowFail -Text)) { $missing += $k }
    }
    if ($missing) { Write-Note "Not set yet: $($missing -join ', '). Run .\infra\powershell\Set-GrowthSecrets.ps1 (deploy continues; those features stay off)." }

    # -------------------------------------------------------------- 4. IAM
    Write-Step 'IAM role (least privilege)'
    $Role = "$Project-ec2"
    if (-not (Invoke-Aws @('iam', 'get-role', '--role-name', $Role) -AllowFail)) {
        if ($PSCmdlet.ShouldProcess($Role, 'create IAM role')) {
            Invoke-Aws @('iam', 'create-role', '--role-name', $Role, '--tags', $Tag, '--assume-role-policy-document',
                (Write-JsonFile 'trust.json' @{ Version = '2012-10-17'; Statement = @(@{ Effect = 'Allow'; Principal = @{ Service = 'ec2.amazonaws.com' }; Action = 'sts:AssumeRole' }) })) | Out-Null
            Write-Ok "Created role $Role"
        }
    } else { Write-Ok "Exists: $Role" }
    if ($PSCmdlet.ShouldProcess($Role, 'attach policies')) {
        Invoke-Aws @('iam', 'attach-role-policy', '--role-name', $Role, '--policy-arn', 'arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore') | Out-Null
        Invoke-Aws @('iam', 'put-role-policy', '--role-name', $Role, '--policy-name', "$Project-access", '--policy-document',
            (Write-JsonFile 'policy.json' @{ Version = '2012-10-17'; Statement = @(
                        @{ Sid = 'ReadOwnParameters'; Effect = 'Allow'; Action = @('ssm:GetParametersByPath', 'ssm:GetParameters', 'ssm:GetParameter')
                            Resource = "arn:aws:ssm:${Region}:${Account}:parameter$SsmPath*" },
                        @{ Sid = 'ReadReleases'; Effect = 'Allow'; Action = @('s3:GetObject'); Resource = "arn:aws:s3:::$Bucket/releases/*" },
                        @{ Sid = 'WriteBackups'; Effect = 'Allow'; Action = @('s3:PutObject'); Resource = "arn:aws:s3:::$Bucket/backups/*" },
                        @{ Sid = 'ListBackupsForSync'; Effect = 'Allow'; Action = @('s3:ListBucket'); Resource = "arn:aws:s3:::$Bucket"
                            Condition = @{ StringLike = @{ 's3:prefix' = @('backups/*', 'backups/') } } }
                    ) })) | Out-Null
        if (-not (Invoke-Aws @('iam', 'get-instance-profile', '--instance-profile-name', $Role) -AllowFail)) {
            Invoke-Aws @('iam', 'create-instance-profile', '--instance-profile-name', $Role) | Out-Null
            Invoke-Aws @('iam', 'add-role-to-instance-profile', '--instance-profile-name', $Role, '--role-name', $Role) | Out-Null
            Write-Ok 'Created instance profile (waiting 15s for IAM propagation)'
            Start-Sleep -Seconds 15
        }
    }

    # -------------------------------------------------------------- 5. network
    Write-Step 'Security group (80/443 only, no SSH)'
    $Vpc = Invoke-Aws @('ec2', 'describe-vpcs', '--filters', 'Name=isDefault,Values=true', '--query', 'Vpcs[0].VpcId') -Text
    if (-not $Vpc -or $Vpc -eq 'None') { throw "No default VPC in $Region. Create one: aws ec2 create-default-vpc" }
    $SgName = "$Project-sg"
    $Sg = Invoke-Aws @('ec2', 'describe-security-groups', '--filters', "Name=group-name,Values=$SgName", "Name=vpc-id,Values=$Vpc",
        '--query', 'SecurityGroups[0].GroupId') -Text
    if (-not $Sg -or $Sg -eq 'None') {
        if ($PSCmdlet.ShouldProcess($SgName, 'create security group')) {
            $Sg = Invoke-Aws @('ec2', 'create-security-group', '--group-name', $SgName, '--vpc-id', $Vpc,
                '--description', 'HTTPS for growth-api and n8n. No SSH (use SSM).', '--query', 'GroupId') -Text
            foreach ($port in 80, 443) {
                Invoke-Aws @('ec2', 'authorize-security-group-ingress', '--group-id', $Sg, '--protocol', 'tcp', '--port', "$port", '--cidr', '0.0.0.0/0') -AllowFail | Out-Null
            }
            Invoke-Aws @('ec2', 'create-tags', '--resources', $Sg, '--tags', $Tag) | Out-Null
            Write-Ok "Created $Sg"
        }
    } else { Write-Ok "Exists: $Sg" }

    # -------------------------------------------------------------- 6. release
    Write-Step 'Building release'
    $zipPath = Join-Path $Work 'app.zip'
    $count = New-ReleaseZip -Source $RepoRoot -Destination $zipPath
    $hash = (Get-FileHash $zipPath -Algorithm SHA256).Hash.Substring(0, 16).ToLower()
    $ReleaseKey = "releases/app-$hash.zip"
    if ($WhatIfPreference) { Write-Ok "$count files packaged (not uploaded: WhatIf)" }
    if ($PSCmdlet.ShouldProcess("s3://$Bucket/$ReleaseKey", 'upload release')) {
        Invoke-Aws @('s3', 'cp', $zipPath, "s3://$Bucket/$ReleaseKey", '--only-show-errors') -Text | Out-Null
        Write-Ok "$count files -> s3://$Bucket/$ReleaseKey"
    }

    # -------------------------------------------------------------- 7. instance
    Write-Step 'EC2 instance'
    $inst = Invoke-Aws @('ec2', 'describe-instances', '--filters', "Name=tag:Name,Values=$Project",
        'Name=instance-state-name,Values=pending,running,stopping,stopped', '--query', 'Reservations[0].Instances[0]')
    if ($null -eq $inst) {
        $ami = Invoke-Aws @('ssm', 'get-parameter', '--name', '/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id',
            '--query', 'Parameter.Value') -Text
        $userData = (Get-Content (Join-Path $RepoRoot 'infra/aws/user_data.sh.tftpl') -Raw) -replace "`r`n", "`n"
        $userData = $userData.Replace('${region}', $Region).Replace('${ssm_path}', $SsmPath).Replace('${bucket}', $Bucket).Replace('${release_key}', $ReleaseKey)
        $udPath = Join-Path $Work 'user_data.sh'
        [IO.File]::WriteAllText($udPath, $userData, $Utf8NoBom)
        if ($PSCmdlet.ShouldProcess("$($S.InstanceType) $ami", 'launch EC2 instance')) {
            $InstanceId = $null
            for ($i = 1; $i -le 8 -and -not $InstanceId; $i++) {
                try {
                    $InstanceId = Invoke-Aws @('ec2', 'run-instances', '--image-id', $ami, '--instance-type', $S.InstanceType,
                        '--security-group-ids', $Sg, '--iam-instance-profile', "Name=$Role",
                        '--metadata-options', 'HttpTokens=required,HttpEndpoint=enabled',
                        '--block-device-mappings', (Write-JsonFile 'bdm.json' @(@{ DeviceName = '/dev/sda1'; Ebs = @{ VolumeSize = [int]$S.DiskGb; VolumeType = 'gp3'; Encrypted = $true; DeleteOnTermination = $true } })),
                        '--user-data', ('file://' + ($udPath -replace '\\', '/')),
                        '--tag-specifications', "ResourceType=instance,Tags=[{Key=Name,Value=$Project},{Key=Project,Value=$Project}]",
                        "ResourceType=volume,Tags=[{Key=Project,Value=$Project}]",
                        '--query', 'Instances[0].InstanceId') -Text
                } catch {
                    if ($_.Exception.Message -match 'instance profile|iamInstanceProfile' -and $i -lt 8) { Write-Note 'IAM profile not visible yet, retrying in 10s'; Start-Sleep 10 }
                    else { throw }
                }
            }
            $NewInstance = $true
            Write-Ok "Launched $InstanceId (first boot installs Docker and deploys, about 5-10 min)"
            Invoke-Aws @('ec2', 'wait', 'instance-running', '--instance-ids', $InstanceId) -Text | Out-Null
        }
    } else {
        $InstanceId = $inst.InstanceId
        Write-Ok "Exists: $InstanceId ($($inst.State.Name))"
        if ($inst.State.Name -eq 'stopped' -and $PSCmdlet.ShouldProcess($InstanceId, 'start instance')) {
            Invoke-Aws @('ec2', 'start-instances', '--instance-ids', $InstanceId) | Out-Null
            Invoke-Aws @('ec2', 'wait', 'instance-running', '--instance-ids', $InstanceId) -Text | Out-Null
        }
    }

    # -------------------------------------------------------------- 8. attach Elastic IP
    Write-Step 'Attach Elastic IP'
    if ($eip -and $InstanceId -and $eip.PSObject.Properties['InstanceId'] -and $eip.InstanceId -eq $InstanceId) {
        Write-Ok "Attached: $PublicIp"
    } elseif ($eip -and $InstanceId -and $PSCmdlet.ShouldProcess($PublicIp, 'associate with instance')) {
        Invoke-Aws @('ec2', 'associate-address', '--allocation-id', $eip.AllocationId, '--instance-id', $InstanceId) | Out-Null
        Write-Ok "Attached: $PublicIp"
    }

    # -------------------------------------------------------------- 9. DNS
    Write-Step 'DNS'
    if ($AutoDomains) {
        Write-Ok 'sslip.io names need no DNS setup.'
    } elseif ($S.Route53ZoneId) {
        if ($PSCmdlet.ShouldProcess($S.Route53ZoneId, 'UPSERT A records')) {
            $changes = foreach ($d in $GrowthDomain, $N8nDomain) {
                @{ Action = 'UPSERT'; ResourceRecordSet = @{ Name = $d; Type = 'A'; TTL = 300; ResourceRecords = @(@{ Value = $PublicIp }) } }
            }
            Invoke-Aws @('route53', 'change-resource-record-sets', '--hosted-zone-id', $S.Route53ZoneId, '--change-batch',
                (Write-JsonFile 'dns.json' @{ Comment = 'VyomQuant Growth OS'; Changes = @($changes) })) | Out-Null
            Write-Ok "$($GrowthDomain), $($N8nDomain) -> $PublicIp"
        }
    } else {
        Write-Note "Create these A records at your DNS provider:  $($GrowthDomain) -> $PublicIp   and   $($N8nDomain) -> $PublicIp"
    }

    # -------------------------------------------------------------- 10. budget
    if ($S.AlertEmail) {
        Write-Step 'Budget alert'
        if (-not (Invoke-Aws @('budgets', 'describe-budget', '--account-id', $Account, '--budget-name', "$Project-monthly") -AllowFail)) {
            if ($PSCmdlet.ShouldProcess("$Project-monthly", 'create budget')) {
                Invoke-Aws @('budgets', 'create-budget', '--account-id', $Account,
                    '--budget', (Write-JsonFile 'budget.json' @{
                            BudgetName = "$Project-monthly"; BudgetType = 'COST'; TimeUnit = 'MONTHLY'
                            BudgetLimit = @{ Amount = [string]$S.MonthlyBudgetUsd; Unit = 'USD' }
                            CostFilters = @{ TagKeyValue = @("user:Project`$$Project") }
                        }),
                    '--notifications-with-subscribers', (Write-JsonFile 'notif.json' @(@{
                                Notification = @{ NotificationType = 'FORECASTED'; ComparisonOperator = 'GREATER_THAN'; Threshold = 80; ThresholdType = 'PERCENTAGE' }
                                Subscribers = @(@{ SubscriptionType = 'EMAIL'; Address = $S.AlertEmail })
                            }))) | Out-Null
                Write-Ok "Alert to $($S.AlertEmail) at 80% of `$$($S.MonthlyBudgetUsd). Activate the 'Project' cost allocation tag in Billing."
            }
        } else { Write-Ok 'Exists' }
    }

    if ($WhatIfPreference) { Write-Note 'WhatIf: stopping before deploy.'; return }

    # -------------------------------------------------------------- 11. deploy
    Write-Step 'Waiting for the instance to connect to SSM'
    $online = $false
    for ($i = 0; $i -lt 60 -and -not $online; $i++) {
        $ping = Invoke-Aws @('ssm', 'describe-instance-information', '--filters', "Key=InstanceIds,Values=$InstanceId",
            '--query', 'InstanceInformationList[0].PingStatus') -Text -AllowFail
        if ($ping -eq 'Online') { $online = $true } else { Start-Sleep 10 }
    }
    if (-not $online) { throw 'Instance never came online in SSM. Check the IAM role and that the instance has internet access.' }
    Write-Ok 'Online'

    # WHICH SSM DOCUMENT, AND WHY IT DIFFERS BETWEEN THESE TWO BRANCHES.
    #
    # A deploy no longer assembles shell here and send it as `commands`. It invokes the registered
    # `VyomQuantGrowthDeploy` document, which holds those steps plus the pre-deploy backup gate.
    # The reason is the IAM grant, not tidiness: `ssm:SendCommand` can be scoped to one document,
    # so the credential that deploys can be allowed to run *the deploy* and nothing else. Scoped
    # to `AWS-RunShellScript` instead, the same grant is arbitrary shell on the production host.
    # See infra/aws/deploy-access-proposal.md (Option B) and the document itself.
    #
    # First boot is the exception and stays on AWS-RunShellScript. Reading a bootstrap log means
    # arbitrary commands, which the deploy document deliberately cannot express. That path runs
    # once, at provisioning, by whoever created the instance -- so it needs the broader Option A
    # rights and a routine deploy does not.
    if ($NewInstance) {
        Write-Step 'First boot: waiting for bootstrap to finish (Docker install + first deploy)'
        $DocumentName = 'AWS-RunShellScript'
        $SendParameters = Write-JsonFile 'cmd.json' @{
            commands         = @('cloud-init status --wait >/dev/null 2>&1 || true',
                                 'tail -25 /var/log/vq-bootstrap.log',
                                 'grep -q "DEPLOY OK" /var/log/vq-bootstrap.log')
            executionTimeout = @('1800')
        }
    } else {
        Write-Step "Deploying $ReleaseKey via VyomQuantGrowthDeploy"
        $DocumentName = 'VyomQuantGrowthDeploy'
        # Every value is a document parameter with an allowedPattern, so none of them can carry
        # shell. --import-workflows is passed as the literal flag because the document enumerates
        # it: the only accepted values are that exact string and the empty string.
        $SendParameters = Write-JsonFile 'cmd.json' @{
            releaseKey      = @($ReleaseKey)
            bucket          = @($Bucket)
            region          = @($Region)
            ssmPath         = @($SsmPath)
            importWorkflows = @(if ($ImportWorkflows) { '--import-workflows' } else { '' })
        }
    }
    $CommandId = Invoke-Aws @('ssm', 'send-command', '--instance-ids', $InstanceId, '--document-name', $DocumentName,
        '--timeout-seconds', '1800', '--comment', 'VyomQuant Growth OS deploy',
        '--parameters', $SendParameters,
        '--query', 'Command.CommandId') -Text
    $status = 'Pending'
    for ($i = 0; $i -lt 200; $i++) {
        Start-Sleep 10
        $status = Invoke-Aws @('ssm', 'get-command-invocation', '--command-id', $CommandId, '--instance-id', $InstanceId, '--query', 'Status') -Text -AllowFail
        if ($status -in 'Success', 'Failed', 'Cancelled', 'TimedOut') { break }
        Write-Host '.' -NoNewline
    }
    Write-Host ''
    $inv = Invoke-Aws @('ssm', 'get-command-invocation', '--command-id', $CommandId, '--instance-id', $InstanceId)
    ($inv.StandardOutputContent -split "`n" | Select-Object -Last 25) | ForEach-Object { Write-Host "    $_" }
    if ($status -ne 'Success') {
        if ($inv.StandardErrorContent) { Write-Host $inv.StandardErrorContent -ForegroundColor Red }
        throw "Deploy finished with status: $status"
    }
    Write-Ok 'Deploy succeeded'

    # -------------------------------------------------------------- 12. verify
    if (-not $SkipVerify) {
        Write-Step 'Verifying (needs DNS to point at the instance)'
        $resolved = $false
        for ($i = 0; $i -lt 30 -and -not $resolved; $i++) {
            try { $resolved = ([Net.Dns]::GetHostAddresses($GrowthDomain) | ForEach-Object IPAddressToString) -contains $PublicIp } catch { }
            if (-not $resolved) { Start-Sleep 20 }
        }
        if (-not $resolved) {
            Write-Note "DNS for $($GrowthDomain) does not point to $PublicIp yet. Re-run later with -SkipVerify:`$false, or check it manually."
        } else {
            Start-Sleep 20  # first certificate issue
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls11
            # Signed-out GETs to admin pages redirect to /login (see require_role in growth_api/app/auth.py,
            # pinned by test_auth_required and test_dashboard_empty_and_with_data). They are not 401.
            $checks = @(
                @{ Url = "https://$($GrowthDomain)/health"; Expect = 200 }
                @{ Url = "https://$($GrowthDomain)/login"; Expect = 200 }
                @{ Url = "https://$($GrowthDomain)/join"; Expect = 200 }
                @{ Url = "https://$($GrowthDomain)/admin"; Expect = 303; LocationStartsWith = '/login' }
                @{ Url = "https://$($N8nDomain)/"; Expect = 200 }
            )
            $allOk = $true
            foreach ($c in $checks) {
                $r = Get-HttpCheck $c.Url
                $ok = $r.Status -eq $c.Expect
                $note = "expected $($c.Expect)"
                if ($ok -and $c.ContainsKey('LocationStartsWith')) {
                    $ok = $r.Location.StartsWith($c.LocationStartsWith)
                    $note += " -> $($c.LocationStartsWith)"
                    if (-not $ok) { $note += " (got Location '$($r.Location)')" }
                }
                if (-not $ok) { $allOk = $false }
                Write-Host ("    {0,-3} {1,-46} ({2})" -f $r.Status, $c.Url, $note) -ForegroundColor $(if ($ok) { 'Green' } else { 'Red' })
            }
            foreach ($h in $GrowthDomain, $N8nDomain) {
                $cert = Get-TlsCertificate $h
                if ($null -eq $cert) {
                    $allOk = $false
                    Write-Host ("    TLS {0,-50} no certificate served yet" -f $h) -ForegroundColor Red
                } else {
                    $issuer = ($cert.Issuer -split ',' | Where-Object { $_ -match 'O=|CN=' } | Select-Object -First 1).Trim()
                    if (-not $cert.InDate) { $allOk = $false }
                    Write-Host ("    TLS {0,-50} {1}, expires {2} ({3} days left)" -f $h, $issuer, $cert.NotAfter.ToString('yyyy-MM-dd'), $cert.DaysLeft) `
                        -ForegroundColor $(if ($cert.InDate) { 'Green' } else { 'Red' })
                }
            }
            if (-not $allOk) { Write-Note 'If you see 0 or TLS errors, the certificate may still be issuing; wait a minute and re-run.' }
        }
    }

    Write-Step 'Done'
    Write-Host @"
    Sign in   : https://$($GrowthDomain)/login   (owner: $($S.AdminUser))
    Owner password (your terminal only; change it after first sign-in at /account):
        aws ssm get-parameter --name $SsmPath/ADMIN_PASSWORD --with-decryption --query Parameter.Value --output text --region $Region
    n8n       : https://$($N8nDomain)   (create the owner account; workflows are imported but inactive)
    Team      : https://$($GrowthDomain)/admin/team   (invite teammates, pick a role, send each their link)
    Creators  : https://$($GrowthDomain)/join
    Shell     : aws ssm start-session --target $InstanceId --region $Region
"@
} finally {
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue -WhatIf:$false
}
