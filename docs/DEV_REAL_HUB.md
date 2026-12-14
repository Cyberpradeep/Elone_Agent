# Running the engine against the real Hub (dev)

This guide connects the engine on your machine to the real Governance Hub, still using mock
tools. Nothing here runs anything on a real host.

You need two folders side by side:
- the Hub: `C:\Projects\elone-hub` (branch `dev-ingestion`, its own `venv`)
- the engine: `C:\Projects\elone-engine` (its own `venv`)

## 1. Start the Hub (port 8000)

First run only: set up the Hub's `.env` (see the Hub's `project-documentation/12-deployment-guide.md`).
Then create a signing key so the Hub can sign SOPs:

```powershell
cd C:\Projects\elone-hub\backend
..\venv\Scripts\python.exe -m auth.cli gen-signing-key --key-id hub-ed25519-1
```

- Put the printed `ELONE_HUB_ED25519_PRIVATE_KEY` and `ELONE_HUB_ED25519_KEY_ID` in the Hub's `.env`.
- Keep `public_key_hex` and `key_id`: the engine needs them in step 3.
- Never commit the private key.

Start the Hub:

```powershell
cd C:\Projects\elone-hub
.\start.ps1          # runs backend\server.py on http://127.0.0.1:8000
```

## 2. Create the Hub accounts and the engine's agent token

```powershell
cd C:\Projects\elone-hub\backend
..\venv\Scripts\python.exe -m auth.cli create-user --username alice --role process_owner --tenant tn_northwind --clearance L1
..\venv\Scripts\python.exe -m auth.cli create-user --username sam --role security_reviewer --tenant tn_northwind --clearance L3
..\venv\Scripts\python.exe -m auth.cli issue-agent-token --tenant tn_northwind --clearance L1 --agent-id engine-dev --ttl-minutes 480
```

The last command prints JSON with `access_token`. That is the engine's Hub token.
- It expires after the TTL. Issue a new one when the engine starts getting 401 errors.
- The engine has no refresh flow.

## 3. Set the engine `.env`

In `C:\Projects\elone-engine\.env` (copy the names from `.env.example`; never commit `.env`):

```
ELONE_ENV=dev
ELONE_HUB_MODE=real
ELONE_HUB_URL=http://127.0.0.1:8000
ELONE_TENANT_ID=tn_northwind
ELONE_HUB_TOKEN=<access_token from step 2>
ELONE_HUB_PUBLIC_KEY=<public_key_hex from step 1>
ELONE_HUB_KEY_ID=<key_id from step 1>
```

Plain `http://` is accepted only for `127.0.0.1` or `localhost`, and only in dev.
- uat/prod require `https://` and always verify the certificate. Set `ELONE_HUB_CA_BUNDLE` for a private CA, and optionally `ELONE_HUB_CLIENT_CERT` / `ELONE_HUB_CLIENT_KEY` for mTLS.
- In uat/prod the token comes from the vault (`ELONE_HUB_TOKEN_VAULT_PATH`, key `token`); `ELONE_HUB_TOKEN` is refused there.

## 4. Publish one SOP in the Hub

1. Open http://127.0.0.1:8000 and log in as `alice`.
2. Ingest an SOP, review it and publish it (a second reviewer approves as `sam`).
3. If you published SOPs before the signing key existed, sign them:
   `..\venv\Scripts\python.exe -m auth.cli sign-published`.

Get the SOP's id, version and hash with the agent token:

```powershell
$h = @{ Authorization = "Bearer <access_token>" }
Invoke-RestMethod http://127.0.0.1:8000/api/v1/sops -Headers $h
Invoke-RestMethod http://127.0.0.1:8000/api/v1/sops/<SOP_ID>/status -Headers $h
Invoke-RestMethod http://127.0.0.1:8000/api/v1/sops/<SOP_ID> -Headers $h   # body_json.steps lists every step "n"
```

## 5. Add its binding file

The engine runs a Hub step only if it is bound in `bindings/<SOP_ID>/<version>.yaml`. Copy
`bindings/SOP-V1-ALPHA/1.0.0.yaml` and fill in:

- `sop_id`, `sop_version` and `canonical_sha256` from the status call. If the SOP changes later, the engine refuses it until the file is updated and re-approved.
- `process_owner_approver` and `security_reviewer_approver`: two different people, both listed for the tenant in `bindings/APPROVERS.yaml`.
- One entry under `steps` for **every** Hub step `n`. Each entry is one of:

```yaml
  - step: 1                      # bound to a registered tool operation
    tool: winrm_jea
    op: get_service
    params:
      - {param_name: name, source: SOP_CONSTANT, source_key: name, static_value: Spooler}
      - {param_name: target_host, source: TICKET_ENTITY, source_key: hostname}
  - step: 2                      # done by a person: the run stops here with NEEDS_HUMAN
    manual: true
    reason: "Call the user to confirm printing works"
```

- Parameter sources: `TICKET_ENTITY`, `CMDB_LOOKUP`, `SOP_CONSTANT`, `PREVIOUS_STEP_OUTPUT`.
- `shell_exec` may only use `run_readonly` with a fixed `command_template` from the read-only allowlist (`tools/adapters/shell_common.py`).
- Any rule failure refuses the plan with a message naming the problem.
- Changes under `bindings/` need code-owner review (`.github/CODEOWNERS`).
- The shipped `APPROVERS.yaml` holds example names marked `examples_only: true`. It works in dev and is refused in uat/prod.

## 6. Run one issue (mock tools, real Hub)

Start the engine console on its own port (8100, so it does not clash with the Hub on 8000):

```powershell
cd C:\Projects\elone-engine
.\venv\Scripts\python.exe scripts\run_full_console.py --port 8100 --no-llm
```

- The log should say `Hub mode: real (tenant tn_northwind)`.
- Tools stay on mocks: do not pass `--real-shell`.
- The console prints operator tokens at start-up. Use one to start a run, with words from the SOP's title or trigger words in `raw_text`:

```powershell
$t = @{ Authorization = "Bearer <op.1 token from the console output>" }
Invoke-RestMethod -Method Post http://127.0.0.1:8100/api/v1/runs/INC-1001/start -Headers $t `
  -ContentType application/json -Body '{"raw_text": "<text that matches your SOP>"}'
```

Follow the run in the console UI at http://127.0.0.1:8100. Expected results:
- a bound step runs on the mock tool;
- a manual step stops the run with `NEEDS_HUMAN` and names the step;
- a missing or changed binding stops the run before any step, with the reason.

If the Hub is down or answers 401/403/404/409/503, the engine stops and does nothing.
