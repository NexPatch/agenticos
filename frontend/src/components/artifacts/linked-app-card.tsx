"use client";

import { useId, useRef } from "react";
import { ExternalLink } from "lucide-react";
import { useTranslations } from "next-intl";

import { PreviewImage, useSeen } from "@/components/artifacts/artifact-thumbnail";
import { Badge, DocPeek, ResourceCard } from "@/components/ui";
import { useLinkedAppThumbnail } from "@/hooks/use-linked-apps";
import type { LinkedApp } from "@/types/linked-app";

/** The app's screenshot from its host, fetched only once the card is near the viewport. */
function LinkedAppThumbnail({ name, title }: { name: string; title: string }) {
  const box = useRef<HTMLDivElement>(null);
  const seen = useSeen(box);
  const query = useLinkedAppThumbnail(name, seen);
  return <PreviewImage box={box} seen={seen} query={query} title={title} />;
}

/**
 * One of the organization's own web apps: its screenshot on top, its title and
 * address below. The whole card opens the app in a new tab, with no opener and
 * no referrer, since the app is a site of its own with its own sign-in.
 */
export function LinkedAppCard({ app }: { app: LinkedApp }) {
  const t = useTranslations("artifacts");
  return (
    <ResourceCard className="peek-card group overflow-hidden p-0">
      <a
        href={app.url}
        target="_blank"
        rel="noopener noreferrer"
        className="focus-visible:ring-ring absolute inset-0 rounded-2xl outline-none focus-visible:ring-2"
        aria-label={t("linkedOpen", { title: app.title })}
      />
      <DocPeek sheets={0} className="pointer-events-none h-40 w-full" paperClassName="p-0">
        <LinkedAppThumbnail name={app.name} title={app.title} />
      </DocPeek>
      <div className="pointer-events-none relative flex flex-1 flex-col gap-1.5 p-5">
        <span className="text-foreground line-clamp-2 text-base font-semibold break-words">
          {app.title}
        </span>
        {app.description && (
          <span className="text-muted-foreground line-clamp-2 text-sm">{app.description}</span>
        )}
        <span className="mt-auto flex flex-wrap items-center gap-1.5 border-t pt-4">
          <Badge variant="outline" className="gap-1">
            <ExternalLink className="h-3 w-3" aria-hidden />
            {t("linkedNewTab")}
          </Badge>
          <span className="text-muted-foreground min-w-0 truncate font-mono text-xs">
            {new URL(app.url).host}
          </span>
        </span>
      </div>
    </ResourceCard>
  );
}

/** Whether the app matches the page's search, by its title, name or description. */
function matches(app: LinkedApp, search: string): boolean {
  const needle = search.trim().toLowerCase();
  return (
    needle === "" ||
    [app.title, app.name, app.description ?? ""].some((text) => text.toLowerCase().includes(needle))
  );
}

/**
 * The organization's own apps, above its published pages and narrowed by the
 * same search. Draws nothing when none matches, so a page with no linked apps
 * looks as it always did.
 */
export function LinkedAppsSection({ apps, search }: { apps: LinkedApp[]; search: string }) {
  const t = useTranslations("artifacts");
  const heading = useId();
  const shown = apps.filter((app) => matches(app, search));
  if (shown.length === 0) return null;
  return (
    <section aria-labelledby={heading} className="mb-6 space-y-3">
      <h2 id={heading} className="text-muted-foreground text-sm font-semibold">
        {t("linkedTitle")}
      </h2>
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
        {shown.map((app) => (
          <LinkedAppCard key={app.name} app={app} />
        ))}
      </div>
    </section>
  );
}
