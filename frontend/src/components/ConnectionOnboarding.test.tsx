import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { renderWithProviders } from "../test/testUtils";
import {
  TokenExpiryBadge,
  dateInputToIso,
  daysUntil,
  emptyTokenState,
  renewTokenState,
  tokenChanged,
  tokenPayload,
} from "./ConnectionOnboarding";

const inDays = (days: number) => new Date(Date.now() + days * 86_400_000).toISOString();

describe("token expiry in the token form", () => {
  it("sends a hand-made token's expiry on create, nothing when empty", () => {
    const state = { ...emptyTokenState(), tokenId: "u@pve!t", tokenSecret: "s", expiresOn: "2027-03-01" };
    expect(tokenPayload(state, false).token_expires_at).toBe(dateInputToIso("2027-03-01"));
    expect("token_expires_at" in tokenPayload({ ...state, expiresOn: "" }, false)).toBe(false);
  });

  it("an edit sends the date only when it changed or with a new token", () => {
    const stored = emptyTokenState("2027-03-01T22:59:59Z");
    expect(stored.expiresOn).not.toBe("");
    expect(tokenPayload(stored, true)).toEqual({});
    expect(tokenPayload({ ...stored, expiresOn: "", expiresTouched: true }, true)).toEqual({ token_expires_at: null });
    // A new secret with the shown date keeps it explicitly (the backend would otherwise clear it).
    expect(tokenPayload({ ...stored, tokenSecret: "new" }, true).token_expires_at).toBe(dateInputToIso(stored.expiresOn));
    // A new date alone is no new token (no connection re-test).
    expect(tokenChanged({ ...stored, expiresOn: "2027-04-01", expiresTouched: true }, true)).toBe(false);
    expect(tokenChanged({ ...stored, tokenSecret: "new" }, true)).toBe(true);
  });

  it("credentials mode sends the lifetime and, when editing, the delete flag", () => {
    const state = { ...emptyTokenState(), mode: "credentials" as const, username: "root@pam", password: "pw" };
    expect(tokenPayload({ ...state, lifetimeDays: "90" }, false)).toEqual({
      credentials: { username: "root@pam", password: "pw", token_name: "resurgam", token_lifetime_days: 90 },
    });
    expect(tokenPayload(state, false).credentials?.token_lifetime_days).toBeNull();
    expect(tokenPayload({ ...state, deleteReplaced: true }, true).delete_replaced_token).toBe(true);
  });

  it("renewing creates a dated token and deletes the old one", () => {
    const state = renewTokenState(new Date(2026, 11, 3, 12));
    expect(state.mode).toBe("credentials");
    expect(state.tokenName).toBe("resurgam-20261203");
    expect(state.deleteReplaced).toBe(true);
  });

  it("days until", () => {
    expect(daysUntil(null)).toBeNull();
    expect(daysUntil("2026-12-10T00:00:00Z", new Date("2026-12-03T00:00:00Z"))).toBe(7);
  });
});

describe("TokenExpiryBadge", () => {
  it("shows nothing far ahead unless asked to", () => {
    const { container } = renderWithProviders(<TokenExpiryBadge expiresAt={inDays(90)} />);
    expect(container.textContent).toBe("");
  });

  it("warns within 30 days and when expired", () => {
    renderWithProviders(
      <>
        <TokenExpiryBadge expiresAt={inDays(12.5)} />
        <TokenExpiryBadge expiresAt={inDays(-1)} />
        <TokenExpiryBadge expiresAt={null} always />
      </>,
    );
    expect(screen.getByText(/Token expires in 12 days/)).toBeInTheDocument();
    expect(screen.getByText(/Token expired/)).toBeInTheDocument();
    expect(screen.getByText("Never (or not known)")).toBeInTheDocument();
  });
});
