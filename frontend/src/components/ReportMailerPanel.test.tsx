import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ReportMailerSettingsOut, WhoAmIResponse } from "../api/types";
import { renderWithProviders } from "../test/testUtils";
import { ReportMailerPanel } from "./ReportMailerPanel";

vi.mock("../api/resources", () => ({
  authApi: { whoami: vi.fn() },
  customersApi: { list: vi.fn() },
  reportMailerApi: { get: vi.fn(), update: vi.fn(), sendNow: vi.fn() },
}));

const { authApi, customersApi, reportMailerApi } = await import("../api/resources");

function settings(overrides: Partial<ReportMailerSettingsOut> = {}): ReportMailerSettingsOut {
  return {
    enabled: false, recipients: [], frequency: "monthly", send_day: 1, framework: false,
    next_period_from: null, next_period_to: null, next_send_on: null, last_period_to: null,
    last_attempt_at: null, last_sent_at: null, last_error: null, last_report_id: null,
    ...overrides,
  };
}

function loginAs(assignments: WhoAmIResponse["assignments"]) {
  window.localStorage.setItem("resurgam.token", "fake-token");
  vi.mocked(authApi.whoami).mockResolvedValue({
    user_id: "u1", email: "a@example.com", display_name: "A", is_breakglass: false, assignments,
  });
  vi.mocked(customersApi.list).mockResolvedValue([]);
}

describe("ReportMailerPanel", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.mocked(reportMailerApi.get).mockReset();
    vi.mocked(reportMailerApi.update).mockReset();
    vi.mocked(reportMailerApi.sendNow).mockReset();
  });

  it("shows schedule, next report and the last delivery error", async () => {
    loginAs([{ role: "platform_admin", scope_type: "global", scope_id: null }]);
    vi.mocked(reportMailerApi.get).mockResolvedValue(
      settings({
        enabled: true, recipients: ["it@acme.example"], frequency: "quarterly", send_day: 5, framework: true,
        next_period_from: "2026-10-01", next_period_to: "2026-12-31", next_send_on: "2027-01-05",
        last_error: "SMTP down.",
      }),
    );
    renderWithProviders(<ReportMailerPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("report-mailer"));
    await waitFor(() => expect(panel.getByText("it@acme.example")).toBeInTheDocument());
    expect(panel.getByText(/Quarterly \(previous quarter\), on day 5 · with control references/)).toBeInTheDocument();
    expect(panel.getByText(/Last delivery failed: SMTP down/)).toBeInTheDocument();
    expect(panel.getByText("Next report")).toBeInTheDocument();
  });

  it("saves the edited schedule", async () => {
    loginAs([{ role: "customer_admin", scope_type: "customer", scope_id: "cust-1" }]);
    vi.mocked(reportMailerApi.get).mockResolvedValue(settings());
    vi.mocked(reportMailerApi.update).mockResolvedValue(settings({ enabled: true, recipients: ["a@x.ch"] }));
    const user = userEvent.setup();
    renderWithProviders(<ReportMailerPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("report-mailer"));
    await user.click(await panel.findByRole("button", { name: "Edit" }));
    await user.click(panel.getByLabelText("Mail the report on schedule"));
    await user.type(panel.getByLabelText("Recipients"), "a@x.ch");
    await user.selectOptions(panel.getByLabelText("Report period"), "quarterly");
    await user.selectOptions(panel.getByLabelText("Send on day of month"), "3");
    await user.click(panel.getByLabelText(/Include ISO 27001/));
    await user.click(panel.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(reportMailerApi.update).toHaveBeenCalledWith("cust-1", {
        enabled: true, recipients: ["a@x.ch"], frequency: "quarterly", send_day: 3, framework: true,
      }),
    );
    expect(await panel.findByText("Report mailer settings saved.")).toBeInTheDocument();
  });

  it("sends the report now and reports a delivery failure", async () => {
    loginAs([{ role: "platform_admin", scope_type: "global", scope_id: null }]);
    vi.mocked(reportMailerApi.get).mockResolvedValue(settings({ recipients: ["it@acme.example"] }));
    vi.mocked(reportMailerApi.sendNow).mockResolvedValue({
      sent: false, recipients: ["it@acme.example"], date_from: "2026-11-01", date_to: "2026-11-30",
      report_id: "r1", attached: true, error: "Mail is not configured.",
    });
    const user = userEvent.setup();
    renderWithProviders(<ReportMailerPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("report-mailer"));
    await user.click(await panel.findByRole("button", { name: "Send now" }));
    expect(reportMailerApi.sendNow).toHaveBeenCalledWith("cust-1", undefined);
    expect(await panel.findByText(/generated and archived, but could not be sent: Mail is not configured/)).toBeInTheDocument();
  });

  it("is read-only for a viewer", async () => {
    loginAs([{ role: "viewer", scope_type: "customer", scope_id: "cust-1" }]);
    vi.mocked(reportMailerApi.get).mockResolvedValue(settings({ recipients: ["it@acme.example"] }));
    renderWithProviders(<ReportMailerPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("report-mailer"));
    await waitFor(() => expect(panel.getByText("it@acme.example")).toBeInTheDocument());
    expect(panel.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
    expect(panel.queryByRole("button", { name: "Send now" })).not.toBeInTheDocument();
  });
});
