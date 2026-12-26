# Security audit, December 2026

Scope: the Growth OS app (code and dependencies), the Lightsail web host, the media worker, the
Postiz host, and AWS account `273709947018`. Each check was run against the live systems. No
setting was changed during the audit itself.

## Already sound (verified)

| Area | Finding |
|---|---|
| Passwords | scrypt with a per-user salt |
| Login | failed attempts throttled (15-minute window); audit log |
| Session cookie | `HttpOnly`, `Secure` over https, `SameSite=Lax` (blocks most cross-site form forgery) |
| SQL | every flagged f-string checked: whitelisted sort orders and field names, constants, or env; user values always `%s` parameters |
| API key | compared in constant time |
| Webhooks | https only; hosts resolving to private, loopback or link-local addresses refused (SSRF) |
| RSS | feeds with `DOCTYPE`/`ENTITY` rejected before parsing (XXE, billion laughs) |
| Social tokens | encrypted at rest (Fernet), never rendered |
| Web host | Postgres bound only to the private address and reachable only from the VPC; n8n, listmonk and Uptime Kuma bound to localhost; only the Growth OS site is proxied |
| SSH (web host) | keys only, no passwords; fail2ban on sshd; automatic security updates enabled |
| Postiz host | only 80/443 reachable; registration disabled; databases not exposed |
| EC2 metadata | IMDSv2 required on the worker and Postiz instances |
| S3 | every bucket blocks public access and is encrypted |
| Root account | MFA on, no access keys |

## Fixed in code (this change)

- **Security headers on every response** (`main.SECURITY_HEADERS`):
  - `X-Frame-Options: DENY` and CSP `frame-ancestors 'none'` (clickjacking);
  - `nosniff`, a strict referrer policy, a permissions policy, and COOP;
  - a CSP that allows scripts, styles and connections only from this site;
  - HSTS for a year over https.

  Routes that set their own value keep it.
- **Caddy:** no `Server` banner. On the Postiz host: HSTS, nosniff, `SAMEORIGIN` framing and the referrer policy.

## Applied on 2026-12-26 (approved)

- **Media worker:** removed the security group's internet-open 80/443 rules (`sg-033c1b891765c8654`, attached only to the worker). It now has no inbound rules. Verified afterwards: the worker still reaches the database and its heartbeat is fresh.
- **Lightsail web host:** port 22 is now limited to the `lightsail-connect` range (browser SSH). 80/443 are unchanged, and 5432 still allows the VPC only. Verified afterwards: `/health` 200, `/login` 200, SSM commands still work.
- **CloudTrail:** trail `vyomquant-account-trail`, multi-region with global service events and log-file validation (tampering is detectable). It writes to `vyomquant-cloudtrail-273709947018`: private, encrypted, versioned, https only, writable by this trail alone, logs kept 365 days.
- **GuardDuty:** enabled in ap-south-1 and us-east-1, publishing findings every 15 minutes. Covers CloudTrail, DNS, VPC flow logs, S3 data events and EBS malware scanning. Findings appear in the GuardDuty console; email alerting is not set up yet.
- **Dependencies:** FastAPI 0.115 → 0.168 (Starlette 0.46.2 → 1.11), which closes all 14 Starlette advisories. Approved, although `growth_api/requirements.txt` is normally on the do-not-modify list.

## Still needs your approval (production or account-wide changes)

| # | Risk | Change |
|---|---|---|
| 4b | GuardDuty findings alert nobody | An EventBridge rule sending medium and high findings to an SNS email topic (needs the address to notify) |
| 5 | No **account-level S3 public-access block** | Turn it on (every bucket already blocks; this stops a future mistake) |
| 6 | **EBS default encryption off** | Turn it on in both regions (affects new volumes only) |
| 8 | Two IAM users with **AdministratorAccess and long-lived keys, no MFA**: `vq-deployer` (last used 5 Dec) and `vyomquant-migration` (8 Dec) | Deactivate `vyomquant-migration` if the migration is finished; scope `vq-deployer` down, or move it to a role. Add MFA to people's users |
| 9 | `github-actions` has two active keys. Deploys use the keyless OIDC role, but one key was used 15 Dec for CloudFront | Find which pipeline uses the CloudFront key, move it to OIDC, then delete both keys |
| 10 | Both container images **run as root** | Add a non-root user to the Dockerfiles, after a staging test of file permissions |

**Outside this platform** (other projects in the account, not changed): four `launch-wizard` and
`unity` security groups with SSH open to the world, and one us-east-1 instance with IMDSv1
allowed (`AeroraADP24-IsaacSim-Worker`).
