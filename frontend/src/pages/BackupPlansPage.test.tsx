import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { BackupPlanOut, BackupPlanPreviewOut, WhoAmIResponse } from "../api/types";
import { renderWithProviders } from "../test/testUtils";
import { BackupPlansPage } from "./BackupPlansPage";

vi.mock("../api/resources", () => ({
  authApi: { whoami: vi.fn() },
  backupPlansApi: {
    list: vi.fn(),
    preview: vi.fn(),
    apply: vi.fn(),
    restoreJob: vi.fn(),
    adoptLive: vi.fn(),
    remove: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    adopt: vi.fn(),
  },
  customersApi: { list: vi.fn().mockResolvedValue([]) },
  protectionPoliciesApi: { list: vi.fn().mockResolvedValue([]) },
  pveClustersApi: { list: vi.fn().mockResolvedValue([]), nodes: vi.fn(), storages: vi.fn(), backupJobs: vi.fn() },
}));

const { authApi, backupPlansApi } = await import("../api/resources");

function loginAs(roles: string[]) {
  window.localStorage.setItem("resurgam.token", "fake-token");
  vi.mocked(authApi.whoami).mockResolvedValue({
    user_id: "u-me",
    email: "me@example.com",
    display_name: "Me",
    is_breakglass: false,
    assignments: roles.map((role) => ({ role, scope_type: "global", scope_id: null })),
  } as WhoAmIResponse);
}

function plan(overrides: Partial<BackupPlanOut> = {}): BackupPlanOut {
  return {
    id: "p-1",
    name: "Prod daily",
    description: null,
    customer_id: "c-1",
    customer_name: "Acme",
    pve_cluster_id: "pve-1",
    pve_cluster_name: "pve-cluster",
    selection_mode: "tags",
    vmids: [],
    pool: null,
    tags: ["prod"],
    node: null,
    exclude_vmids: [],
    schedule: "02:30",
    storage: "pbs-main",
    mode: "snapshot",
    notes_template: "{{guestname}}",
    mailnotification: null,
    mailto: null,
    enabled: true,
    keep_last: null,
    keep_hourly: null,
    keep_daily: 7,
    keep_weekly: 4,
    keep_monthly: null,
    keep_yearly: null,
    prune_schedule: "daily",
    protection_policy_id: null,
    datastore_id: "ds-1",
    datastore_name: "main",
    namespace: "tenant-a",
    status: "drift",
    severity: "critical",
    applied_at: "2026-12-14T10:00:00Z",
    checked_at: "2026-12-14T11:00:00Z",
    check_error: null,
    covered_vmids: [101, 102],
    jobs: [
      {
        kind: "vzdump",
        remote_id: "resurgam-plan-abc",
        applied_at: "2026-12-14T10:00:00Z",
        drift_state: "disabled",
        drift: [{ field: "enabled", expected: "1", actual: "0" }],
        drift_since: "2026-12-14T11:00:00Z",
      },
    ],
    ...overrides,
  };
}

const PREVIEW: BackupPlanPreviewOut = {
  preview_hash: "abc123",
  jobs: [
    { kind: "vzdump", remote_id: "resurgam-plan-abc", action: "none", changes: [], drift_state: null },
    {
      kind: "prune",
      remote_id: "resurgam-plan-abc",
      action: "update",
      changes: [{ field: "keep-daily", expected: "3", actual: "7" }],
      drift_state: null,
    },
  ],
  covered_vmids: [101, 102],
  conflicts: [],
  warnings: [],
  retention: { workloads: 2, backups: 20, removed: 8, per_workload: [{ workload: "web (101)", kept: 6, removed: 4 }] },
  can_apply: true,
};

afterEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
});

describe("BackupPlansPage", () => {
  it("shows a plan with its drift, read-only for viewers", async () => {
    loginAs(["viewer"]);
    vi.mocked(backupPlansApi.list).mockResolvedValue([plan()]);
    renderWithProviders(<BackupPlansPage />);

    expect(await screen.findByText("Prod daily")).toBeInTheDocument();
    expect(screen.getAllByText("Drift")).toHaveLength(2); // column header + status badge
    expect(screen.getByText("Tags prod")).toBeInTheDocument();
    expect(screen.getByText(/switched off on PVE\/PBS/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore RESURGAM's version" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "New plan…" })).not.toBeInTheDocument();
  });

  it("restores a drifted job", async () => {
    loginAs(["platform_admin"]);
    vi.mocked(backupPlansApi.list).mockResolvedValue([plan()]);
    vi.mocked(backupPlansApi.restoreJob).mockResolvedValue(plan({ status: "applied", severity: null }));
    renderWithProviders(<BackupPlansPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Restore RESURGAM's version" }));
    await waitFor(() => expect(backupPlansApi.restoreJob).toHaveBeenCalledWith("p-1", "vzdump"));
  });

  it("applies only after confirming the backups the retention deletes", async () => {
    loginAs(["platform_admin"]);
    vi.mocked(backupPlansApi.list).mockResolvedValue([plan({ status: "applied", severity: null, jobs: [] })]);
    vi.mocked(backupPlansApi.preview).mockResolvedValue(PREVIEW);
    vi.mocked(backupPlansApi.apply).mockResolvedValue({ ...PREVIEW, retention: null, can_apply: false });
    renderWithProviders(<BackupPlansPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Preview & apply" }));
    expect(await screen.findByText(/would delete 8 of the 20 backups/)).toBeInTheDocument();
    expect(screen.getByText("web (101): keeps 6, deletes 4")).toBeInTheDocument();
    const apply = screen.getByRole("button", { name: "Apply" });
    expect(apply).toBeDisabled();
    fireEvent.click(screen.getByLabelText(/8 existing backups will be deleted/));
    fireEvent.click(apply);
    await waitFor(() => expect(backupPlansApi.apply).toHaveBeenCalledWith("p-1", "abc123"));
  });
});
