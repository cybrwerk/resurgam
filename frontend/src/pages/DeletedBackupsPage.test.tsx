import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { WhoAmIResponse, WorkloadRemovalsOut } from "../api/types";
import { renderWithProviders } from "../test/testUtils";
import { DeletedBackupsPage } from "./DeletedBackupsPage";

vi.mock("../api/resources", () => ({
  authApi: { whoami: vi.fn() },
  snapshotRemovalsApi: { list: vi.fn(), accept: vi.fn() },
}));

const { authApi, snapshotRemovalsApi } = await import("../api/resources");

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

function workload(overrides: Partial<WorkloadRemovalsOut> = {}): WorkloadRemovalsOut {
  return {
    backup_group_id: "g-1",
    workload_label: "fileserver (101)",
    backup_type: "vm",
    namespace: "tenant-a",
    datastore_id: "ds-1",
    datastore_name: "main",
    customer_id: "c-1",
    customer_name: "Acme",
    workload_removed: false,
    severity: "critical",
    open_count: 1,
    last_acceptance: null,
    removals: [
      {
        snapshot_time: "2026-12-13T03:00:00Z",
        removed_at: "2026-12-13T09:15:00Z",
        kind: "newest",
        size_bytes: 2 * 1024 ** 3,
        accepted: false,
      },
    ],
    ...overrides,
  };
}

afterEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
});

describe("DeletedBackupsPage", () => {
  it("lists a suspicious deletion for any user, without the accept button", async () => {
    loginAs(["viewer"]);
    vi.mocked(snapshotRemovalsApi.list).mockResolvedValue([workload()]);
    renderWithProviders(<DeletedBackupsPage />);

    await waitFor(() => expect(screen.getByText("fileserver (101)")).toBeInTheDocument());
    expect(screen.getByText("Critical")).toBeInTheDocument();
    expect(screen.getByText(/newest backup deleted/)).toBeInTheDocument();
    expect(screen.getByText(/main \/ tenant-a · Acme/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Accept deletion…" })).not.toBeInTheDocument();
  });

  it("lets a platform admin accept one or all open workloads with a reason", async () => {
    loginAs(["platform_admin"]);
    const second = workload({
      backup_group_id: "g-2",
      workload_label: "db (102)",
      severity: "warning",
      workload_removed: true,
      removals: [{ ...workload().removals[0], kind: "group_removed" }],
    });
    vi.mocked(snapshotRemovalsApi.list).mockResolvedValue([workload(), second]);
    vi.mocked(snapshotRemovalsApi.accept).mockResolvedValue([]);
    renderWithProviders(<DeletedBackupsPage />);

    expect(await screen.findByText("PBS no longer has any backup of this workload.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Accept all open (2)…" }));
    const accept = screen.getByRole("button", { name: "Accept" });
    expect(accept).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "Both VMs decommissioned" } });
    fireEvent.click(accept);
    await waitFor(() =>
      expect(snapshotRemovalsApi.accept).toHaveBeenCalledWith({
        backup_group_ids: ["g-1", "g-2"],
        reason: "Both VMs decommissioned",
      }),
    );
  });

  it("shows who accepted and the empty state", async () => {
    loginAs(["viewer"]);
    const accepted = workload({
      severity: null,
      open_count: 0,
      last_acceptance: { reason: "Bad backup removed", accepted_by: "Admin", accepted_at: "2026-12-13T10:00:00Z" },
    });
    vi.mocked(snapshotRemovalsApi.list).mockResolvedValue([accepted]);
    const { unmount } = renderWithProviders(<DeletedBackupsPage />);
    await waitFor(() => expect(screen.getByText(/Accepted by Admin/)).toBeInTheDocument());
    expect(screen.getByText(/Bad backup removed/)).toBeInTheDocument();
    unmount();

    vi.mocked(snapshotRemovalsApi.list).mockResolvedValue([]);
    renderWithProviders(<DeletedBackupsPage />);
    expect(await screen.findByText("No suspicious deletions")).toBeInTheDocument();
  });
});
