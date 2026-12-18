"use client";

import { ExternalLink, Lock } from "lucide-react";
import { useTranslations } from "next-intl";

import { Alert, AlertDescription, AlertTitle, Button } from "@/components/ui";
import type { Skill } from "@/types/providers";

/**
 * Says that a managed skill is read-only here and where a change goes instead.
 *
 * Nothing on the page offers an edit for it - the server answers `can_edit: false`
 * to everyone - so without this the page would only look as if editing were
 * missing. Draws nothing for a skill that is not managed.
 */
export function ManagedSkillNotice({ skill }: { skill: Skill }) {
  const t = useTranslations("skills.page.managed");
  if (!skill.managed_by) return null;

  return (
    <Alert variant="info" data-testid="managed-skill-notice">
      <Lock aria-hidden="true" className="size-4" />
      {/* One wrapper after the icon: the Alert indents every sibling of its icon. */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <AlertTitle>{t("title", { source: skill.managed_by })}</AlertTitle>
          <AlertDescription>{t("description")}</AlertDescription>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {skill.managed_source_url && (
            <Button variant="ghost" size="sm" asChild>
              <a href={skill.managed_source_url} target="_blank" rel="noopener noreferrer">
                {t("source")}
              </a>
            </Button>
          )}
          {skill.managed_issue_url && (
            <Button variant="outline" size="sm" asChild>
              <a href={skill.managed_issue_url} target="_blank" rel="noopener noreferrer">
                <ExternalLink className="size-4" aria-hidden />
                {t("propose")}
              </a>
            </Button>
          )}
        </div>
      </div>
    </Alert>
  );
}
