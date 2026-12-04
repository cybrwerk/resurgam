import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type { PveClusterOut } from "../api/types";
import { renderWithProviders } from "../test/testUtils";
import { TokenAutoExtendPanel } from "./TokenAutoExtendPanel";

vi.mock("../api/resources", () => ({
  pveClustersApi: { checkTokenAutoExtend: vi.fn(), setTokenAutoExtend: vi.fn() },
}));

const { pveClustersApi } = await import("../api/resources");

const CLUSTER = { id: "c1", display_name: "PVE", api_token_auto_extend: false } as unknown as PveClusterOut;

describe("TokenAutoExtendPanel", () => {
  it("shows the setup commands when the token cannot extend itself yet", async () => {
    vi.mocked(pveClustersApi.setTokenAutoExtend).mockRejectedValue(
      new ApiError(422, "token_auto_extend_not_ready", "The token may not read its own entry (HTTP 403).", undefined, {
        setup_commands: ["pveum group add resurgam"],
      }),
    );
    renderWithProviders(<TokenAutoExtendPanel cluster={CLUSTER} queryKey={["pve-clusters"]} />);
    expect(screen.getByText("Off")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(screen.getByText("pveum group add resurgam")).toBeInTheDocument());
    expect(screen.getByText(/may not read its own entry/)).toBeInTheDocument();
    expect(pveClustersApi.setTokenAutoExtend).toHaveBeenCalledWith("c1", true);
  });

  it("shows a failed extension while on and turns off", async () => {
    vi.mocked(pveClustersApi.setTokenAutoExtend).mockResolvedValue({ ...CLUSTER });
    const cluster = {
      ...CLUSTER,
      api_token_auto_extend: true,
      api_token_auto_extend_error: "PVE refused to extend the token",
    } as PveClusterOut;
    renderWithProviders(<TokenAutoExtendPanel cluster={cluster} queryKey={["pve-clusters"]} />);
    expect(screen.getByText("PVE refused to extend the token")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Turn off" }));
    await waitFor(() => expect(pveClustersApi.setTokenAutoExtend).toHaveBeenCalledWith("c1", false));
  });
});
