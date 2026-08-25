"use client";

/**
 * Says the page is refreshing itself.
 *
 * Without it a polling page and a stale one look identical, and the honest
 * reading of an unchanging screen is "this is out of date" -- which is the
 * assumption polling exists to remove.
 */
export function LiveIndicator({ intervalMs }: { intervalMs: number }) {
  if (intervalMs <= 0) return null;
  return (
    <span className="live" title={`Refreshing every ${intervalMs / 1000}s`}>
      <span className="live-dot" />
      live
    </span>
  );
}
