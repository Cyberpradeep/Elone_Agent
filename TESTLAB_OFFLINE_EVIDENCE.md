# Test-Lab Offline Evidence — Completion Plan Section 6

**Status:** live-lab acceptance **OPEN** · offline substitute evidence **PASSED**
**Date:** 2026-12-11
**Scope:** B3 real adapters, completion plan section 6 (read-only WinRM JEA and ServiceNow smoke checks)

---

## 1. Why this document exists

Section 6 of the completion plan requires two live smoke checks against the approved
non-production lab. The lab credentials were not available in the working environment,
so the live checks cannot be run yet.

This document records what **can** be proven without the lab, so the remaining risk is
explicit and bounded instead of silent. It is **not** a substitute for live acceptance
and must not be presented as one.

---

## 2. What was validated

### 2.1 JEA session configuration is structurally valid

`deploy/jea/EloneExecEngine.pssc` was validated with the Windows PowerShell cmdlet:

```powershell
Test-PSSessionConfigurationFile -Path .\deploy\jea\EloneExecEngine.pssc
# True
```

The file declares:

| Setting | Value | Effect |
|---|---|---|
| `SchemaVersion` | `2.0.0.0` | supported JEA schema |
| `SessionType` | `RestrictedRemoteServer` | no language mode, no providers, no scripts |
| `RunAsVirtualAccount` | `$true` | temporary local admin, discarded after the session |
| `TranscriptDirectory` | `C:\ProgramData\EloneJEA\Transcripts` | every session is transcribed |
| `RoleDefinitions` | `EloneExecOps` | only the named role capability is visible |

The AD group is intentionally left as `<DOMAIN>\<GROUP>`; deployment must replace it.

### 2.2 Role capability exposes exactly four cmdlets

`deploy/jea/RoleCapabilities/EloneExecOps.psrc` parses as a valid PowerShell data file:

```
Get-Service
Restart-Service
Resolve-DnsName
Clear-DnsClientCache
```

Parameter values are restricted:

- `Get-Service -Name`: `Spooler`, `Dnscache`, `MSSQLSERVER`
- `Restart-Service -Name`: `Spooler`, `MSSQLSERVER`
- `Resolve-DnsName -Name`: regex `^[A-Za-z0-9.-]{1,253}$`
- `Resolve-DnsName -Type`: `A_AAAA`; `-DnsOnly` switch allowed
- no visible functions, aliases, or scripts

### 2.3 Adapter and JEA allowlist cannot drift silently

New test `tests/tools/test_jea_artifacts.py` asserts:

- the adapter source only constructs `PSCommand` values from the four allowlisted cmdlets;
- the tool spec exposes exactly `get_service`, `restart_service`, `nslookup`, `flush_dns`;
- the role capability exposes exactly those four cmdlets;
- the session configuration keeps the restricted/virtual-account/transcript settings;
- no escape hatches (`FunctionDefinitions`, `ScriptsToProcess`, `VisibleFunctions`, `VisibleAliases`, `FullLanguage`) appear.

If someone adds a cmdlet to the adapter without updating the JEA endpoint, this test fails.

### 2.4 Adapter behavior is tested without network or credentials

The real adapters accept injected transports, so their full operation logic runs offline:

| Test file | What it proves | Result |
|---|---|---|
| `tests/tools/test_servicenow_adapter.py` + `test_winrm_jea_adapter.py` | request shape, auth header, allowlist enforcement, output mapping, error classification, timeouts, redaction | **33 passed** |
| `tests/tools/test_jea_artifacts.py` | JEA artifact ↔ adapter ↔ tool spec parity | **6 passed** |
| `tests/tools/test_testlab_preflight.py` | preflight detects missing/invalid settings and never prints secrets | **6 passed** |
| `tests/tools/` excluding the live module | full tool-layer regression | **158 passed** |

### 2.5 Preflight makes the lab run one command

New script `scripts/preflight_testlab.py`:

- checks every required variable;
- validates `https://`, host allowlist membership, port, auth mode, credential kind;
- masks secret values in both text and JSON output;
- prints the two planned read-only calls;
- exits `0` when ready, `2` when not;
- `--template` prints a PowerShell bootstrap block.

Current environment output:

```
Result: NOT READY - 13 problem(s)
```

That is expected: the credentials are not present. The value is that the exact missing
settings are now enumerated instead of discovered one failure at a time.

---

## 3. Commands and results

```powershell
# JEA artifacts (pure Python, runs in CI)
python -m pytest tests/tools/test_jea_artifacts.py -q          # 6 passed

# Preflight logic
python -m pytest tests/tools/test_testlab_preflight.py -q      # 6 passed

# Real adapter logic with injected transports
python -m pytest tests/tools/test_servicenow_adapter.py tests/tools/test_winrm_jea_adapter.py -q   # 33 passed

# Full tool layer, live module excluded
python -m pytest tests/tools -q --ignore=tests/tools/test_testlab_live.py   # 158 passed

# Structural validation of the JEA session configuration
powershell -NoProfile -Command "Test-PSSessionConfigurationFile -Path '.\deploy\jea\EloneExecEngine.pssc'"   # True

# Environment readiness
python scripts/preflight_testlab.py                            # exit 2, 13 missing
```

---

## 4. What this proves

- The JEA endpoint definition is valid, restricted, audited, and uses a virtual account.
- The role capability grants exactly the four cmdlets the adapter needs, with parameter values limited to the pilot scope.
- The adapter cannot silently start using a cmdlet the endpoint does not expose.
- The adapter's request construction, allowlist enforcement, response mapping, and error handling are correct against deterministic fakes.
- The configuration surface fails closed and the bootstrap requirements are documented.

## 5. What this does NOT prove

| Unproven | Why it matters | Where it is covered |
|---|---|---|
| WS-Management / PSRP negotiation over HTTPS with the real JEA endpoint | certificate, Kerberos/Negotiate, session configuration registration, firewall | `tests/tools/test_testlab_live.py::test_live_get_service` |
| Real ServiceNow Table API behavior | instance version, field names, role permissions, rate limits | `tests/tools/test_testlab_live.py::test_live_get_incident` |
| Real HashiCorp Vault AppRole flow | mount path, policy, secret shape, network | preflight + live fixture |
| Live latency / timeouts | lab network conditions | live run output |

These are exactly the residual risks that section 6 was written to retire.

---

## 6. Residual risk and recommended disposition

**Residual risk:** low-to-moderate. The code paths are covered by deterministic adapter
tests; what remains untested is environment integration (TLS, auth, endpoint
registration, Vault policy). The live checks are read-only, so a failure cannot mutate
the lab.

**Recommendation:** treat section 6 as **deferred, not waived**:

- Keep the four checkboxes open.
- Attach this document as substitute evidence.
- Make final sign-off conditional on section 6, with a named owner and a re-entry date.
- Do not describe the adapters as "lab-validated" in any demo or report.

---

## 7. How to close section 6 when credentials arrive

```powershell
# 1. Load the approved settings (do not commit them)
python scripts/preflight_testlab.py --template   # copy, fill in, run

# 2. Confirm readiness
python scripts/preflight_testlab.py             # must print READY

# 3. Run the two read-only checks
python -m pytest tests/tools/test_testlab_live.py -v -s

# 4. Save redacted output
python -m pytest tests/tools/test_testlab_live.py -v -s *> testlab-smoke-$(Get-Date -Format yyyyMMdd).txt
```

Then:

1. Redact hostnames, incident numbers, and any account names from the output.
2. Attach the redacted file to the completion plan.
3. Check the four boxes in section 6.
4. Update the evidence table in section 7 of the plan.

**Re-entry criteria:** `ELONE_ADAPTER_MODE=test_lab`, preflight `READY`, both live tests
`PASSED`, redacted output attached.

---

## 8. Suggested wording for the completion plan

> **6. Run live test-lab smoke checks (B3) — DEFERRED**
>
> The approved lab credentials were not available in the delivery environment. Offline
> substitute evidence is recorded in `TESTLAB_OFFLINE_EVIDENCE.md`: JEA session
> configuration validates, the role capability exposes exactly the four adapter
> cmdlets, adapter logic passes 33 offline tests, and the preflight script enumerates
> every remaining setting. Live WS-Management, ServiceNow, and Vault integration remain
> unproven. Sign-off is conditional on section 6.
