import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { ChangeAnomaliesOut, ChangeAnomalyOut, WhoAmIResponse } from "../api/types";
import { renderWithProviders } from "../test/testUtils";
import { ChangeAnomaliesPage } from "./ChangeAnomaliesPage";

vi.mock("../api/resources", () => ({
  authApi: { whoami: vi.fn() },
  changeAnomaliesApi: { list: vi.fn(), accept: vi.fn(), updateThresholds: vi.fn() },
  inventoryApi: { changeRate: vi.fn() },
}));

const { authApi, changeAnomaliesApi } = await import("../api/resources");
const GiB = 1024 ** 3;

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

function anomaly(overrides: Partial<ChangeAnomalyOut> = {}): ChangeAnomalyOut {
  return {
    backup_group_id: "g-1",
    workload_label: "fileserver (101)",
    backup_type: "vm",
    datastore_id: "ds-1",
    datastore_name: "main",
    customer_id: "c-1",
    customer_name: "Acme",
    severity: "critical",
    open_count: 1,
    first_open_at: "2026-11-28T03:00:00Z",
    last_good_snapshot_time: "2026-11-27T03:00:00Z",
    backups: [
      {
        snapshot_time: "2026-11-28T03:00:00Z",
        severity: "critical",
        signals: ["volume", "incompressible"],
        changed_bytes: 40 * GiB,
        changed_bytes_per_day: 40 * GiB,
        baseline_bytes_per_day: 2 * GiB,
        factor: 20,
        compression_ratio: 0.98,
        baseline_compression_ratio: 0.41,
        acceptance: null,
      },
    ],
    ...overrides,
  };
}

function payload(anomalies: ChangeAnomalyOut[]): ChangeAnomaliesOut {
  return { thresholds: { factor: 5, min_changed_bytes: GiB }, anomalies };
}

afterEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
});

describe("ChangeAnomaliesPage", () => {
  it("lists a suspicious workload with its signals and restore point", async () => {
    loginAs(["viewer"]);
    vi.mocked(changeAnomaliesApi.list).mockResolvedValue(payload([anomaly()]));
    renderWithProviders(<ChangeAnomaliesPage />);

    await waitFor(() => expect(screen.getByText("Possible ransomware")).toBeInTheDocument());
    expect(screen.getByText(/40.0 GB changed, 20× the usual \(2.0 GB\/day\)/)).toBeInTheDocument();
    expect(screen.getByText(/data no longer compresses \(98 %, usually 41 %\)/)).toBeInTheDocument();
    expect(screen.getByText(new Date("2026-11-27T03:00:00Z").toLocaleString())).toBeInTheDocument();
    // Only platform admins accept or change thresholds.
    expect(screen.queryByRole("button", { name: "Accept as normal" })).not.toBeInTheDocument();
    expect(screen.queryByText("Thresholds")).not.toBeInTheDocument();
  });

  it("lets a platform admin accept a backup with a reason", async () => {
    loginAs(["platform_admin"]);
    vi.mocked(changeAnomaliesApi.list).mockResolvedValue(payload([anomaly()]));
    vi.mocked(changeAnomaliesApi.accept).mockResolvedValue(anomaly({ severity: null, open_count: 0 }));
    renderWithProviders(<ChangeAnomaliesPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Accept as normal" }));
    const accept = screen.getByRole("button", { name: "Accept" });
    expect(accept).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "Planned database reload" } });
    fireEvent.click(accept);
    await waitFor(() =>
      expect(changeAnomaliesApi.accept).toHaveBeenCalledWith({
        backup_group_id: "g-1",
        snapshot_time: "2026-11-28T03:00:00Z",
        reason: "Planned database reload",
      }),
    );
  });

  it("saves the thresholds", async () => {
    loginAs(["platform_admin"]);
    vi.mocked(changeAnomaliesApi.list).mockResolvedValue(payload([]));
    vi.mocked(changeAnomaliesApi.updateThresholds).mockResolvedValue({ factor: 8, min_changed_bytes: 2 * GiB });
    renderWithProviders(<ChangeAnomaliesPage />);

    await waitFor(() => expect(screen.getByText("No unusual backups in the last 14 days")).toBeInTheDocument());
    fireEvent.change(screen.getByLabelText("Times the usual change"), { target: { value: "8" } });
    fireEvent.change(screen.getByLabelText("Minimum change (GiB)"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(changeAnomaliesApi.updateThresholds).toHaveBeenCalledWith({ factor: 8, min_changed_bytes: 2 * GiB }),
    );
  });

  it("shows an accepted backup with who accepted it", async () => {
    loginAs(["viewer"]);
    const accepted = anomaly({ severity: null, open_count: 0, first_open_at: null, last_good_snapshot_time: null });
    accepted.backups[0].acceptance = { reason: "Windows feature update", accepted_by: "Admin", accepted_at: "2026-11-28T08:00:00Z" };
    vi.mocked(changeAnomaliesApi.list).mockResolvedValue(payload([accepted]));
    renderWithProviders(<ChangeAnomaliesPage />);

    await waitFor(() => expect(screen.getByText(/Accepted by Admin/)).toBeInTheDocument());
    expect(screen.getByText(/Windows feature update/)).toBeInTheDocument();
  });
});
