import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { LinkedAppCard, LinkedAppsSection } from "./linked-app-card";
import type { LinkedApp } from "@/types/linked-app";

const thumbnail = vi.fn();
vi.mock("@/hooks/use-linked-apps", () => ({
  useLinkedAppThumbnail: (...args: unknown[]) => thumbnail(...args),
}));

function app(overrides: Partial<LinkedApp> = {}): LinkedApp {
  return {
    name: "prozessaufnahme",
    title: "Prozessaufnahme",
    description: "Process capture by interview",
    icon: "app",
    url: "https://prozessaufnahme.apps.example.com/start",
    audience: { kind: "organization" },
    thumbnail_url: "https://apps.example.com/thumbnails/prozessaufnahme.jpg",
    has_thumbnail_token: true,
    created_at: "2026-12-15T10:00:00Z",
    updated_at: null,
    ...overrides,
  };
}

beforeEach(() => {
  thumbnail.mockReset();
  thumbnail.mockReturnValue({
    data: { state: "ready", image: "data:image/jpeg;base64,aA==", version_id: '"e1"' },
  });
});

describe("LinkedAppCard", () => {
  it("opens the app in a new tab with no opener and no referrer", () => {
    render(<LinkedAppCard app={app()} />);
    const link = screen.getByRole("link", { name: "Open Prozessaufnahme in a new tab" });
    expect(link).toHaveAttribute("href", "https://prozessaufnahme.apps.example.com/start");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.getByText("prozessaufnahme.apps.example.com")).toBeInTheDocument();
    expect(screen.getByText("Process capture by interview")).toBeInTheDocument();
    expect(screen.getByText("Opens in a new tab")).toBeInTheDocument();
  });

  it("draws the stored screenshot, asked for by the app's name", () => {
    render(<LinkedAppCard app={app({ description: null })} />);
    expect(screen.getByTitle("Prozessaufnahme")).toHaveAttribute(
      "src",
      "data:image/jpeg;base64,aA==",
    );
    expect(thumbnail.mock.calls[0]?.[0]).toBe("prozessaufnahme");
    expect(screen.queryByText("Process capture by interview")).toBeNull();
  });
});

describe("LinkedAppsSection", () => {
  const apps = [app(), app({ name: "briefing-dev", title: "Dev-Briefing", description: null })];

  it("lists the apps under their own heading", () => {
    render(<LinkedAppsSection apps={apps} search="" />);
    const section = screen.getByRole("region", { name: "Hosted apps" });
    expect(within(section).getAllByRole("link")).toHaveLength(2);
  });

  it.each([
    ["DEV-BRIEF", "Open Dev-Briefing in a new tab"],
    ["interview", "Open Prozessaufnahme in a new tab"],
    ["briefing-dev", "Open Dev-Briefing in a new tab"],
  ])("narrows them by the page's search (%s)", (search, shown) => {
    render(<LinkedAppsSection apps={apps} search={search} />);
    expect(screen.getAllByRole("link").map((link) => link.getAttribute("aria-label"))).toEqual([
      shown,
    ]);
  });

  it("draws nothing when no app matches or there are none", () => {
    const { container, rerender } = render(<LinkedAppsSection apps={apps} search="zzz" />);
    expect(container).toBeEmptyDOMElement();
    rerender(<LinkedAppsSection apps={[]} search="" />);
    expect(container).toBeEmptyDOMElement();
  });
});
