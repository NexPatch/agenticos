"use client";

import { useQuery } from "@tanstack/react-query";

import { useTenantId } from "@/hooks/use-organizations";
import { apiClient } from "@/lib/api-client";
import { qk } from "@/lib/query-keys";
import { useAuthStore } from "@/stores";
import type { LinkedApp, LinkedAppList, LinkedAppThumbnail } from "@/types/linked-app";

const NO_APPS: LinkedApp[] = [];

/**
 * The organization's linked apps the caller may see: its own web apps that run
 * elsewhere, shown above the published pages. The server decides who sees which.
 *
 * The organization is the tenant, not the selection: nothing is selected until
 * somebody picks one, and the page's other lists are then served by the
 * fallback organization, which this one has to name in its path.
 */
export function useLinkedApps(enabled: boolean) {
  const org = useTenantId();
  const { data, isLoading, error } = useQuery({
    queryKey: qk.linkedApps.list(org ?? ""),
    queryFn: () => apiClient.get<LinkedAppList>(`/orgs/${org}/linked-apps`),
    enabled: enabled && org !== null,
    staleTime: 60 * 1000,
  });
  return { linkedApps: data?.items ?? NO_APPS, isLoading, error };
}

/** How often a busy answer is asked again, and the first wait between. */
const BUSY_RETRIES = 2;
const BUSY_RETRY_DELAY_MS = 1000;

class ThumbnailBusy extends Error {}

/**
 * A linked app's screenshot, as the server keeps it. The server asks the app's
 * host at most every few minutes, so the console keeps its copy as long.
 */
export function useLinkedAppThumbnail(name: string, enabled: boolean) {
  const org = useTenantId();
  const user = useAuthStore((state) => state.user?.id ?? null);
  return useQuery({
    queryKey: qk.linkedApps.thumbnail(org ?? "", name, user),
    queryFn: async () => {
      const thumbnail = await apiClient.get<LinkedAppThumbnail>(
        `/orgs/${org}/linked-apps/${encodeURIComponent(name)}/thumbnail`,
      );
      if (thumbnail.state === "unavailable" && thumbnail.retryable === true) {
        throw new ThumbnailBusy("LINKED_APP_THUMBNAIL_BUSY");
      }
      return thumbnail;
    },
    enabled: enabled && org !== null,
    staleTime: 5 * 60 * 1000,
    retry: (failures, error) => error instanceof ThumbnailBusy && failures < BUSY_RETRIES,
    retryDelay: (attempt) => BUSY_RETRY_DELAY_MS * 2 ** attempt,
    refetchOnWindowFocus: false,
  });
}
