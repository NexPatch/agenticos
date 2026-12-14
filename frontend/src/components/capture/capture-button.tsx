"use client";

import { useEffect } from "react";

import { usePublicConfig } from "@/components/public-config/public-config-provider";
import { mountCaptureButton } from "@/lib/capture";
import { useAuthStore } from "@/stores";

/**
 * The NexPatch bug button (`src/lib/capture.ts`), for signed-in people only.
 *
 * Added after hydration, outside React's tree, so the server's markup stays
 * what it was and no inline script needs a nonce.
 */
export function CaptureButton() {
  const { capture } = usePublicConfig();
  const authenticated = useAuthStore((state) => state.isAuthenticated);
  useEffect(() => {
    if (!capture || !authenticated) return;
    return mountCaptureButton(capture);
  }, [capture, authenticated]);
  return null;
}
