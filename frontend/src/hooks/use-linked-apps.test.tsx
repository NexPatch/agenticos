import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useLinkedApps, useLinkedAppThumbnail } from "./use-linked-apps";
import { apiClient } from "@/lib/api-client";
import { useAuthStore } from "@/stores";

vi.mock("@/lib/api-client", () => ({ apiClient: { get: vi.fn() } }));
let tenant: string | null = "org-1";
vi.mock("@/hooks/use-organizations", () => ({ useTenantId: () => tenant }));

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const APP = {
  name: "prozessaufnahme",
  title: "Prozessaufnahme",
  description: null,
  icon: null,
  url: "https://prozessaufnahme.apps.example.com/",
  audience: { kind: "organization" },
  thumbnail_url: null,
  has_thumbnail_token: false,
  created_at: "2026-12-15T10:00:00Z",
  updated_at: null,
};

beforeEach(() => {
  vi.mocked(apiClient.get).mockReset();
  tenant = "org-1";
  useAuthStore.setState({ user: { id: "u1" } } as never);
});
afterEach(() => {
  tenant = null;
});

describe("useLinkedApps", () => {
  it("reads the tenant's linked apps", async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ items: [APP], total: 1 });
    const { result } = renderHook(() => useLinkedApps(true), { wrapper });
    await waitFor(() => expect(result.current.linkedApps).toEqual([APP]));
    expect(apiClient.get).toHaveBeenCalledWith("/orgs/org-1/linked-apps");
  });

  it("asks nothing without permission or an organization, and answers none", () => {
    const denied = renderHook(() => useLinkedApps(false), { wrapper });
    tenant = null;
    const orphan = renderHook(() => useLinkedApps(true), { wrapper });
    expect(denied.result.current.linkedApps).toEqual([]);
    expect(orphan.result.current.linkedApps).toEqual([]);
    expect(apiClient.get).not.toHaveBeenCalled();
  });
});

describe("useLinkedAppThumbnail", () => {
  it("reads the stored screenshot only once the card is seen", async () => {
    const ready = { version_id: '"e1"', state: "ready", image: "data:image/jpeg;base64,aA==" };
    vi.mocked(apiClient.get).mockResolvedValue(ready);
    const { result, rerender } = renderHook(
      ({ seen }) => useLinkedAppThumbnail("prozessaufnahme", seen),
      { initialProps: { seen: false }, wrapper },
    );
    expect(apiClient.get).not.toHaveBeenCalled();
    rerender({ seen: true });
    await waitFor(() => expect(result.current.data).toEqual(ready));
    expect(apiClient.get).toHaveBeenCalledWith("/orgs/org-1/linked-apps/prozessaufnahme/thumbnail");
  });

  it("settles on a screenshot that does not exist without asking again", async () => {
    const none = { version_id: null, state: "unavailable", image: null, retryable: false };
    vi.mocked(apiClient.get).mockResolvedValue(none);
    const { result } = renderHook(() => useLinkedAppThumbnail("app", true), { wrapper });
    await waitFor(() => expect(result.current.data).toEqual(none));
    expect(apiClient.get).toHaveBeenCalledTimes(1);
  });

  it("asks a busy host twice more, waiting longer each time, then gives up", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(apiClient.get).mockResolvedValue({
        version_id: null,
        state: "unavailable",
        image: null,
        retryable: true,
      });
      const { result } = renderHook(() => useLinkedAppThumbnail("app", true), { wrapper });
      await act(async () => vi.advanceTimersByTimeAsync(10_000));
      expect(apiClient.get).toHaveBeenCalledTimes(3);
      expect(result.current.isError).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not retry a refusal", async () => {
    vi.mocked(apiClient.get).mockRejectedValue(new Error("not found"));
    const { result } = renderHook(() => useLinkedAppThumbnail("app", true), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(apiClient.get).toHaveBeenCalledTimes(1);
  });
});
