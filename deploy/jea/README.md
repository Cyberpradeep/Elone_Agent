# JEA endpoint for the SOP Execution Engine (test lab)

The `winrm_jea` adapter connects to a Just Enough Administration (JEA) endpoint.
The endpoint exposes only the cmdlets and parameter values the pilot SOPs need,
and runs them under a temporary virtual account.

## Files

| File | Purpose |
|---|---|
| `RoleCapabilities/EloneExecOps.psrc` | Which cmdlets and parameter values the engine may use |
| `EloneExecEngine.pssc` | Session configuration: restricted session, virtual account, transcripts, role mapping |

## Install on each test-lab host

1. Enable HTTPS WinRM (port 5986) with a certificate the engine trusts.
2. Copy the role capability into a module folder:
   `C:\Program Files\WindowsPowerShell\Modules\EloneExec\RoleCapabilities\EloneExecOps.psrc`
3. Edit `EloneExecEngine.pssc` and replace `<DOMAIN>\<GROUP>` with the AD group of the engine's service account.
4. Register the endpoint:
   ```powershell
   Register-PSSessionConfiguration -Name <name> -Path .\EloneExecEngine.pssc -Force
   ```
5. Set `WINRM_JEA_CONFIGURATION_NAME=<name>` and add the host to `WINRM_JEA_ALLOWED_HOSTS` on the engine.

## Adding an operation

A new adapter operation needs its cmdlet and allowed parameter values added to
`EloneExecOps.psrc`, re-registration on every host, and a review by Latha.
