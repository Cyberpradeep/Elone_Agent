import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test } from "@playwright/test";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../..");

function mintToken(userId: string, roles: string[], clearance: number): string {
  const pythonBin = process.env.E2E_PYTHON_BIN || "python";
  const script =
    "import json, os, sys; from datetime import timedelta; " +
    "from api.auth import AuthenticatedUser, create_access_token; " +
    "u = AuthenticatedUser(user_id=sys.argv[1], tenant_id='tenant-northwind', roles=json.loads(sys.argv[2]), clearance=int(sys.argv[3])); " +
    "print(create_access_token(u, timedelta(hours=1)))";
  return execFileSync(pythonBin, ["-c", script, userId, JSON.stringify(roles), String(clearance)], {
    cwd: repoRoot,
    env: {
      ...process.env,
      JWT_SECRET_KEY: process.env.E2E_JWT_SECRET || "",
    },
    encoding: "utf8",
  }).trim();
}

async function signIn(page: import("@playwright/test").Page, token: string) {
  await page.locator("#token").fill(token);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("tablist", { name: "Run views" })).toBeVisible();
}

test.describe("SOP Execution Console live E2E", () => {
  test("rejects unpromoted POLICY_BASED mode start with 403", async ({ page }) => {
    const op1Token = mintToken("op.1", ["operator"], 3);
    await page.goto("/");
    await expect(page.getByRole("heading", { name: "SOP Execution Console" })).toBeVisible();
    await signIn(page, op1Token);

    await page.getByLabel("Execution mode").selectOption("POLICY_BASED");
    await page.getByLabel("New issue ID").fill("INC-2061");
    await page.getByLabel("Custom ticket description").fill("Print spooler service stopped on PRN-SRV-01");
    await page.getByRole("button", { name: "Submit Ticket" }).click();

    await expect(page.getByRole("region", { name: "Execution controls" }).getByRole("alert")).toContainText(
      /unqualified for Policy-Based mode/i
    );
  });

  test("executes full dual-operator approval lifecycle, report, audit chain, autonomy, and how-it-works", async ({
    page,
  }) => {
    const op1Token = mintToken("op.1", ["operator"], 3);
    const op2Token = mintToken("op.2", ["operator"], 3);

    await page.goto("/");
    await expect(page.getByRole("heading", { name: "SOP Execution Console" })).toBeVisible();
    await page.locator("#token").fill(op1Token);
    await expect(page.getByRole("status")).toContainText(/Detected account:\s*op\.1/i);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("tablist", { name: "Run views" })).toBeVisible();
    await expect(page.getByLabel("Signed in user")).toContainText("op.1");
    await expect(page.getByLabel("Signed in user")).toContainText("operator");
    await expect(page.getByLabel("Signed in user")).toContainText("L3");

    await page.getByLabel("Execution mode").selectOption("SUPERVISED");
    await page.getByLabel("New issue ID").fill("INC-2060");
    await page.getByLabel("Custom ticket description").fill("Print spooler service stopped on PRN-SRV-01");
    await page.getByRole("button", { name: "Submit Ticket" }).click();

    await expect(page.getByRole("status", { name: "Approval gate banner" })).toContainText(/Waiting for Approval/i, { timeout: 15_000 });
    await page.getByRole("button", { name: "View Execution Plan" }).click();

    const approvalRegion = page.getByRole("region", { name: "Approval window" });
    await expect(approvalRegion).toContainText("PENDING");
    await expect(approvalRegion).toContainText("Requested by: op.1");
    await expect(approvalRegion).toContainText("Approvers: 0/1");
    await expect(approvalRegion).toContainText(/Waiting for peer approval/i);
    await expect(approvalRegion.getByRole("button", { name: "Approve" })).toHaveCount(0);

    // Self-approval by op.1 must still be blocked at the API with 403
    const apprResp = await page.request.get("/api/v1/plans/INC-2060/approvals", {
      headers: { Authorization: `Bearer ${op1Token}` },
    });
    expect(apprResp.ok()).toBeTruthy();
    const apprJson = (await apprResp.json()) as { plan_hash: string };
    const selfApproveResp = await page.request.post("/api/v1/plans/INC-2060/approve", {
      headers: { Authorization: `Bearer ${op1Token}` },
      data: { plan_hash: apprJson.plan_hash },
    });
    expect(selfApproveResp.status()).toBe(403);
    expect(await selfApproveResp.text()).toContain("SELF_APPROVAL_FORBIDDEN");

    // Switch to op.2 and approve -> auto-resumes to COMPLETED
    await page.getByRole("button", { name: "Sign out" }).click();
    await signIn(page, op2Token);
    await expect(page.getByLabel("Signed in user")).toContainText("op.2");

    await page.getByRole("button", { name: /INC-2060/ }).click();
    await page.getByRole("button", { name: "Review & Approve Plan" }).click();
    await page.getByRole("region", { name: "Approval window" }).getByRole("button", { name: "Approve" }).click();

    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible({ timeout: 20_000 });
    await expect(dialog).toContainText("INC-2060: Resolved");
    await dialog.getByRole("button", { name: "Close" }).click();

    await expect(page.getByLabel("Run state").locator('[aria-current="step"]')).toContainText(/completed/i);

    await page.getByRole("tab", { name: "Report" }).click();
    const report = page.getByRole("region", { name: "Report" });
    await expect(report).toContainText("Audit valid");
    await expect(report).toContainText("Evidence complete");

    await page.getByRole("tab", { name: "Audit trail" }).click();
    const audit = page.getByRole("region", { name: "Audit trail" });
    await audit.getByRole("button", { name: "Verify chain" }).click();
    await expect(audit).toContainText("Chain valid:");

    await page.getByRole("tab", { name: "Autonomy" }).click();
    const autonomy = page.getByRole("region", { name: "Autonomy" });
    await expect(autonomy).toContainText("SOP-WIN-014");
    await expect(autonomy).toContainText("1/3");

    await page.getByRole("tab", { name: "How it works" }).click();
    await expect(page.getByRole("region", { name: "How it works" })).toContainText("A1 Intake & Hub Verification");
  });
});
