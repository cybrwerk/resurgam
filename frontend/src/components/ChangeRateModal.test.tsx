import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { GroupChangeRateOut } from "../api/types";
import { renderWithProviders } from "../test/testUtils";
import { ChangeRateModal } from "./ChangeRateModal";

vi.mock("../api/resources", () => ({
  inventoryApi: { changeRate: vi.fn() },
}));

const { inventoryApi } = await import("../api/resources");
const GiB = 1024 ** 3;

function rate(overrides: Partial<GroupChangeRateOut> = {}): GroupChangeRateOut {
  return {
    backup_group_id: "g1",
    workload_label: "nas (2021)",
    datastore_id: "ds-1",
    is_copy: false,
    days: 30,
    summary: {
      changed_bytes_total: 3 * GiB,
      added_bytes_total: GiB,
      changed_bytes_per_day_7d: 1.7 * GiB,
      added_bytes_per_day_7d: 0.7 * GiB,
      changed_bytes_per_day_30d: 1.6 * GiB,
      added_bytes_per_day_30d: 0.6 * GiB,
      added_bytes_24h: 0.5 * GiB,
      snapshots_in_window: 3,
      snapshots_with_figures: 2,
      first_figures_at: "2026-11-01T03:00:00Z",
      backup_interval_hours: 24,
    },
    daily: [
      { day: "2026-11-26", changed_bytes: 2 * GiB, added_bytes: GiB, snapshots: 1, snapshots_with_figures: 1, not_counted: 0 },
      { day: "2026-11-27", changed_bytes: 0, added_bytes: 0, snapshots: 1, snapshots_with_figures: 1, not_counted: 1 },
      { day: "2026-11-28", changed_bytes: 0, added_bytes: 0, snapshots: 1, snapshots_with_figures: 0, not_counted: 0 },
    ],
    snapshots: [
      { snapshot_time: "2026-11-26T03:00:00Z", has_figures: true, changed_bytes: 2 * GiB, added_bytes: GiB, not_counted_reason: null, covers_hours: 24 },
      { snapshot_time: "2026-11-27T03:00:00Z", has_figures: true, changed_bytes: 30 * GiB, added_bytes: 0.1 * GiB, not_counted_reason: "full_upload", covers_hours: 24 },
      { snapshot_time: "2026-11-28T03:00:00Z", has_figures: false, changed_bytes: null, added_bytes: null, not_counted_reason: null, covers_hours: 24 },
    ],
    ...overrides,
  };
}

describe("ChangeRateModal", () => {
  it("shows the averages, the chart and each backup", async () => {
    vi.mocked(inventoryApi.changeRate).mockResolvedValue(rate());
    renderWithProviders(<ChangeRateModal groupId="g1" workloadLabel="nas (2021)" onClose={() => {}} />);

    await waitFor(() => expect(screen.getByText("1.7 GB")).toBeInTheDocument());
    expect(screen.getByText("Backed up daily. Per-day figures cover the time between backups, so pruned backups don't lower them.")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Changed and added data per day" })).toBeInTheDocument();
    expect(screen.getByText("full upload")).toBeInTheDocument();
    expect(screen.getByText("Not read yet")).toBeInTheDocument();
    expect(screen.getByText(/Figures for 2 of 3 backups/)).toBeInTheDocument();
  });

  it("switches to 90 days and marks a copy", async () => {
    vi.mocked(inventoryApi.changeRate).mockResolvedValue(rate({ is_copy: true }));
    const user = userEvent.setup();
    renderWithProviders(<ChangeRateModal groupId="g1" workloadLabel="nas (2021)" onClose={() => {}} />);

    await waitFor(() => expect(screen.getByText(/This is a copy made by a sync job/)).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Last 90 days" }));
    await waitFor(() => expect(inventoryApi.changeRate).toHaveBeenCalledWith("g1", 90));
  });

  it("says when there are no figures yet", async () => {
    vi.mocked(inventoryApi.changeRate).mockResolvedValue(
      rate({ summary: { ...rate().summary, first_figures_at: null, backup_interval_hours: null } }),
    );
    renderWithProviders(<ChangeRateModal groupId="g1" workloadLabel="nas (2021)" onClose={() => {}} />);

    await waitFor(() => expect(screen.getByText(/No figures yet/)).toBeInTheDocument());
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
});
