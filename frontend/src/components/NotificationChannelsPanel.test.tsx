import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { NotificationChannelOut, WhoAmIResponse } from "../api/types";
import { renderWithProviders } from "../test/testUtils";
import { NotificationChannelsPanel, targetFromForm } from "./NotificationChannelsPanel";

vi.mock("../api/resources", () => ({
  authApi: { whoami: vi.fn() },
  customersApi: { list: vi.fn() },
  notificationChannelsApi: { list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), sendTest: vi.fn() },
}));

const { authApi, customersApi, notificationChannelsApi } = await import("../api/resources");

function channel(overrides: Partial<NotificationChannelOut> = {}): NotificationChannelOut {
  return {
    id: "ch-1",
    customer_id: "cust-1",
    customer_name: "Acme",
    name: "Ops Slack",
    kind: "slack",
    enabled: true,
    target_display: "https://hooks.slack.com",
    has_target: true,
    url_policy: "any",
    min_severity: "warning",
    notify_resolved: true,
    reminder_hours: null,
    open_alarm_count: 3,
    notified_alarm_count: 1,
    last_attempt_at: null,
    last_sent_at: null,
    last_error: null,
    created_at: "2026-12-11T10:00:00Z",
    ...overrides,
  };
}

function loginAs(assignments: WhoAmIResponse["assignments"]) {
  window.localStorage.setItem("resurgam.token", "fake-token");
  vi.mocked(authApi.whoami).mockResolvedValue({
    user_id: "u1",
    email: "a@example.com",
    display_name: "A",
    is_breakglass: false,
    assignments,
  });
  vi.mocked(customersApi.list).mockResolvedValue([]);
}

const EMPTY = {
  name: "x",
  kind: "slack" as const,
  enabled: true,
  minSeverity: "warning" as const,
  notifyResolved: true,
  reminderHours: "",
  url: "",
  signingSecret: "",
  serverUrl: "",
  topic: "",
  token: "",
};

describe("targetFromForm", () => {
  it("returns only the fields a kind uses, or null when nothing was entered", () => {
    expect(targetFromForm(EMPTY)).toBeNull();
    expect(targetFromForm({ ...EMPTY, url: " https://h/x ", topic: "ignored" })).toEqual({ url: "https://h/x" });
    expect(targetFromForm({ ...EMPTY, kind: "webhook", url: "https://h/x", signingSecret: "s" })).toEqual({
      url: "https://h/x",
      signing_secret: "s",
    });
    expect(targetFromForm({ ...EMPTY, kind: "ntfy", topic: "backups" })).toEqual({
      server_url: null,
      topic: "backups",
      token: null,
    });
  });
});

describe("NotificationChannelsPanel", () => {
  beforeEach(() => {
    window.localStorage.clear();
    for (const fn of Object.values(notificationChannelsApi)) vi.mocked(fn).mockReset();
  });

  it("lists channels with status, target and the last error", async () => {
    loginAs([{ role: "platform_admin", scope_type: "global", scope_id: null }]);
    vi.mocked(notificationChannelsApi.list).mockResolvedValue([
      channel(),
      channel({ id: "ch-2", name: "Pager", kind: "ntfy", target_display: "https://ntfy.sh", last_error: "HTTP 403" }),
    ]);
    renderWithProviders(<NotificationChannelsPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("notification-channels"));
    await waitFor(() => expect(panel.getByText("Ops Slack")).toBeInTheDocument());
    expect(notificationChannelsApi.list).toHaveBeenCalledWith("cust-1");
    expect(panel.getByText("https://hooks.slack.com")).toBeInTheDocument();
    expect(panel.getAllByText("3 open, 1 sent")).toHaveLength(2);
    expect(panel.getByText(/Pager: last delivery failed: HTTP 403/)).toBeInTheDocument();
    expect(panel.getByText("Failing")).toBeInTheDocument();
  });

  it("creates a Teams channel for the customer", async () => {
    loginAs([{ role: "customer_admin", scope_type: "customer", scope_id: "cust-1" }]);
    vi.mocked(notificationChannelsApi.list).mockResolvedValue([]);
    vi.mocked(notificationChannelsApi.create).mockResolvedValue(channel({ kind: "teams" }));
    const user = userEvent.setup();
    renderWithProviders(<NotificationChannelsPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("notification-channels"));
    await user.click(await panel.findByRole("button", { name: "Add channel" }));
    expect(screen.getByText(/can only reach public HTTPS addresses/)).toBeInTheDocument();
    await user.type(screen.getByLabelText("Name"), "Ops Teams");
    await user.type(screen.getByLabelText("Webhook URL"), "https://x.logic.azure.com/workflows/abc");
    await user.selectOptions(screen.getByLabelText("Alarms to send"), "critical");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(notificationChannelsApi.create).toHaveBeenCalledWith({
        customer_id: "cust-1",
        name: "Ops Teams",
        kind: "teams",
        target: { url: "https://x.logic.azure.com/workflows/abc" },
        enabled: true,
        min_severity: "critical",
        notify_resolved: true,
        reminder_hours: null,
      }),
    );
  });

  it("keeps the stored target when editing without entering one", async () => {
    loginAs([{ role: "platform_admin", scope_type: "global", scope_id: null }]);
    vi.mocked(notificationChannelsApi.list).mockResolvedValue([channel()]);
    vi.mocked(notificationChannelsApi.update).mockResolvedValue(channel({ name: "Renamed" }));
    const user = userEvent.setup();
    renderWithProviders(<NotificationChannelsPanel customerId={null} />);

    const panel = within(await screen.findByTestId("platform-notification-channels"));
    expect(notificationChannelsApi.list).toHaveBeenCalledWith(null);
    await user.click(await panel.findByRole("button", { name: "Edit" }));
    const name = screen.getByLabelText("Name");
    await user.clear(name);
    await user.type(name, "Renamed");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(notificationChannelsApi.update).toHaveBeenCalled());
    const [, body] = vi.mocked(notificationChannelsApi.update).mock.calls[0];
    expect(body).not.toHaveProperty("target");
    expect(body).toMatchObject({ name: "Renamed" });
  });

  it("sends a test and shows the result", async () => {
    loginAs([{ role: "platform_admin", scope_type: "global", scope_id: null }]);
    vi.mocked(notificationChannelsApi.list).mockResolvedValue([channel()]);
    vi.mocked(notificationChannelsApi.sendTest).mockResolvedValue({ sent: false, error: "HTTP 404: no_service" });
    const user = userEvent.setup();
    renderWithProviders(<NotificationChannelsPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("notification-channels"));
    await user.click(await panel.findByRole("button", { name: "Send test" }));
    expect(await panel.findByText(/could not be delivered: HTTP 404: no_service/)).toBeInTheDocument();
  });

  it("is read-only for a viewer", async () => {
    loginAs([{ role: "viewer", scope_type: "customer", scope_id: "cust-1" }]);
    vi.mocked(notificationChannelsApi.list).mockResolvedValue([channel()]);
    renderWithProviders(<NotificationChannelsPanel customerId="cust-1" />);

    const panel = within(await screen.findByTestId("notification-channels"));
    await waitFor(() => expect(panel.getByText("Ops Slack")).toBeInTheDocument());
    expect(panel.queryByRole("button", { name: "Add channel" })).not.toBeInTheDocument();
    expect(panel.queryByRole("button", { name: "Send test" })).not.toBeInTheDocument();
  });
});
