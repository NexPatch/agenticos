/** Who sees a linked app: the whole organization, one group by name, or its administrators. */
export type LinkedAppAudience =
  { kind: "organization" } | { kind: "group"; group: string } | { kind: "admins" };

/** One of the organization's own web apps, listed beside its pages and opened in a new tab. */
export interface LinkedApp {
  name: string;
  title: string;
  description: string | null;
  icon: string | null;
  url: string;
  audience: LinkedAppAudience;
  thumbnail_url: string | null;
  has_thumbnail_token: boolean;
  created_at: string;
  updated_at: string | null;
}

export interface LinkedAppList {
  items: LinkedApp[];
  total: number;
}

/** The app's screenshot; `version_id` is its ETag, null when there is no image. */
export interface LinkedAppThumbnail {
  version_id: string | null;
  state: "ready" | "unavailable";
  image: string | null;
  retryable?: boolean;
}
