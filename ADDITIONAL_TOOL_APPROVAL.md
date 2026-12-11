# Additional Tool Approval Record

**Record ID:** APPROVAL-2026-12-11-TOOLS-01
**Release:** SOP Execution Engine pilot (branch `dev-execution`)
**Date recorded:** 2026-12-11

## Decision

| Field | Value |
|---|---|
| Approver | Project owner (the requesting user in the delivery session) |
| Basis | Explicit confirmation in the delivery session that all four additional registered tools are approved for this release |
| Scope | Registration and use of `shell_exec`, `solandra`, `email`, and `external_tool` in the SOP Execution Engine |
| Conditions | Each use still requires the normal signed-SOP binding, policy/risk evaluation, discovery, approval, audit, and verification controls. This approval does not grant production credentials or replace the live test-lab checks. |
| Revocation | Withdraw the tool from `ALL_TOOL_SPECS` and the signed SOP bindings before the next release if this approval is withdrawn. |

## Tool status in this release

| Tool | Registered spec | Real adapter | Current execution path | Approved for this release |
|---|---|---|---|---|
| `shell_exec` | `tools/registry/specs.py` (`SHELL_EXEC`) | `tools/adapters/real/shell_exec.py` | Real AST-allowlisted local shell, or mock in tests | Yes |
| `solandra` | `tools/registry/specs.py` (`SOLANDRA`) | None | Mock adapter (`tools/adapters/mock/adapters.py`) | Yes, mock-backed only |
| `email` | `tools/registry/specs.py` (`EMAIL`) | None | Mock adapter (`tools/adapters/mock/adapters.py`) | Yes, mock-backed only |
| `external_tool` | `tools/registry/specs.py` (`EXTERNAL_TOOL`) | None | Mock adapter (`tools/adapters/mock/adapters.py`) | Yes, mock-backed only |

## Disclosure

Only `shell_exec` has a real adapter in this release. `solandra`, `email`, and `external_tool` are registered and exercised through mock adapters. Their approval covers registration and pilot wiring, not a claim that live third-party integrations have been delivered or tested. The real WinRM JEA and ServiceNow adapters are separate tools and remain subject to the deferred live test-lab checks in section 6 of [`CHEZHIAN_COMPLETION_PLAN.md`](./CHEZHIAN_COMPLETION_PLAN.md).

## Evidence

- Section 1 of [`CHEZHIAN_COMPLETION_PLAN.md`](./CHEZHIAN_COMPLETION_PLAN.md): user confirmed the four tools are approved.
- [`tools/registry/specs.py`](./tools/registry/specs.py): registered tool and operation definitions.
- [`tools/adapters/mock/__init__.py`](./tools/adapters/mock/__init__.py): mock registry used by the console and tests.
- [`tools/adapters/real/shell_exec.py`](./tools/adapters/real/shell_exec.py): the only real adapter among the four.
