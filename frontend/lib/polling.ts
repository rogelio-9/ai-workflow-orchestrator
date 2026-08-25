import type { Run } from "./queries";
import { isRunning } from "./runs.ts";

/**
 * When to re-ask the server, and how often.
 *
 * Polling is the crude option, chosen because the alternative is a
 * subscription transport the gateway does not have. That makes restraint the
 * whole design: poll only while something can still change, and slow down as a
 * run gets older.
 */

/** Off. Apollo treats a pollInterval of 0 as "do not poll". */
export const NO_POLLING = 0;

export const FAST_MS = 1_000;
export const MEDIUM_MS = 3_000;
export const SLOW_MS = 10_000;

/** After this long, a run is more likely stuck than about to finish. */
const FAST_WINDOW_MS = 20_000;
const MEDIUM_WINDOW_MS = 2 * 60_000;

/**
 * How often to poll for a single run.
 *
 * Backed off by age rather than fixed: most runs finish in seconds, so a
 * one-second poll is right at the start and pure waste ten minutes later. A
 * run that has been going for an hour is almost certainly wedged, and hammering
 * the gateway will not unwedge it.
 */
export function intervalForRun(run: Run, now: number = Date.now()): number {
  if (!isRunning(run)) return NO_POLLING;
  if (!run.startedAt) return FAST_MS;

  const age = now - new Date(run.startedAt).getTime();
  if (age < FAST_WINDOW_MS) return FAST_MS;
  if (age < MEDIUM_WINDOW_MS) return MEDIUM_MS;
  return SLOW_MS;
}

/**
 * How often to poll a page showing several runs.
 *
 * The fastest interval any single run wants. A freshly started run next to an
 * hour-old one should still update every second -- taking the slowest would let
 * one stuck run mask everything else on the page.
 */
export function intervalForRuns(runs: Run[], now: number = Date.now()): number {
  const intervals = runs
    .map((run) => intervalForRun(run, now))
    .filter((interval) => interval !== NO_POLLING);

  return intervals.length === 0 ? NO_POLLING : Math.min(...intervals);
}
