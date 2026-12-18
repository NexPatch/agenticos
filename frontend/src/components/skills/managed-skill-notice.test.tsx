import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ManagedSkillNotice } from "./managed-skill-notice";
import type { Skill } from "@/types/providers";

const SOURCE = "NexPatch/skills@v0.10.0";
const ISSUE = "https://github.com/NexPatch/skills/issues/new?title=belege-abgleich";
const TREE = "https://github.com/NexPatch/skills/tree/v0.10.0/agents/belege-abgleich";

function skill(overrides: Partial<Skill> = {}): Skill {
  return {
    id: "s1",
    name: "belege-abgleich",
    description: "Matches bank transactions with their receipts.",
    content: "# Belege",
    category: null,
    version: 3,
    latest_version_id: "v3",
    visibility: "org",
    owner_user_id: null,
    can_edit: false,
    managed_by: SOURCE,
    managed_source_url: TREE,
    managed_issue_url: ISSUE,
    managed: true,
    ...overrides,
  };
}

describe("ManagedSkillNotice", () => {
  it("says where the skill is managed and opens a change proposal there", () => {
    render(<ManagedSkillNotice skill={skill()} />);

    expect(screen.getByText(`Managed in ${SOURCE}`)).toBeInTheDocument();
    const propose = screen.getByRole("link", { name: /Propose a change/ });
    expect(propose).toHaveAttribute("href", ISSUE);
    expect(propose).toHaveAttribute("target", "_blank");
    expect(propose).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.getByRole("link", { name: "View the source" })).toHaveAttribute("href", TREE);
  });

  it("leaves out a link the source did not give", () => {
    render(
      <ManagedSkillNotice skill={skill({ managed_issue_url: null, managed_source_url: null })} />,
    );

    expect(screen.getByText(`Managed in ${SOURCE}`)).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("draws nothing for a skill managed here", () => {
    const { container } = render(
      <ManagedSkillNotice skill={skill({ managed_by: null, managed: false })} />,
    );

    expect(container).toBeEmptyDOMElement();
  });
});
