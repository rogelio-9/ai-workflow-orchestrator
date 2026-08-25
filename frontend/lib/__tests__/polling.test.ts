import assert from "node:assert/strict";
import { test } from "node:test";
import {
  FAST_MS,
  MEDIUM_MS,
  NO_POLLING,
  SLOW_MS,
  intervalForRun,
  intervalForRuns,
} from "../polling.ts";
import type { Run } from "../queries.ts";

const NOW = new Date("2026-08-24T10:00:00Z").getTime();

function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "r1",
    status: "RUNNING",
    workflowVersion: 1,
    startedAt: "2026-08-24T10:00:00Z",
    endedAt: null,
    ...overrides,
  };
}

function startedSecondsAgo(seconds: number): Run {
  return run({ startedAt: new Date(NOW - seconds * 1000).toISOString() });
}

test("a finished run is not polled at all", () => {
  // The whole point of stopping: a completed run cannot change, so every
  // further request is pure waste.
  assert.equal(intervalForRun(run({ status: "COMPLETE" }), NOW), NO_POLLING);
  assert.equal(intervalForRun(run({ status: "FAILED" }), NOW), NO_POLLING);
});

test("a pending or running run is polled", () => {
  assert.equal(intervalForRun(run({ status: "PENDING" }), NOW), FAST_MS);
  assert.equal(intervalForRun(run({ status: "RUNNING" }), NOW), FAST_MS);
});

test("polling slows down as a run gets older", () => {
  // Most runs finish in seconds; a one-second poll ten minutes in is waste.
  assert.equal(intervalForRun(startedSecondsAgo(5), NOW), FAST_MS);
  assert.equal(intervalForRun(startedSecondsAgo(60), NOW), MEDIUM_MS);
  assert.equal(intervalForRun(startedSecondsAgo(3600), NOW), SLOW_MS);
});

test("a run with no start time is polled at the fast rate", () => {
  // No basis for backing off, and it was almost certainly created just now.
  assert.equal(intervalForRun(run({ startedAt: null }), NOW), FAST_MS);
});

test("a page with nothing in flight does not poll", () => {
  const finished = [run({ status: "COMPLETE" }), run({ status: "FAILED" })];
  assert.equal(intervalForRuns(finished, NOW), NO_POLLING);
});

test("an empty list does not poll", () => {
  assert.equal(intervalForRuns([], NOW), NO_POLLING);
});

test("a page polls at the rate of its newest in-flight run", () => {
  const runs = [startedSecondsAgo(3600), startedSecondsAgo(2)];
  // Not the slowest: taking that would let one wedged run mask a run that
  // started a second ago and is about to finish.
  assert.equal(intervalForRuns(runs, NOW), FAST_MS);
});

test("finished runs do not drag the interval down", () => {
  const runs = [run({ status: "COMPLETE" }), startedSecondsAgo(60)];
  // COMPLETE contributes NO_POLLING, which is 0 -- a naive Math.min over every
  // run would return 0 and silently disable polling for the live one.
  assert.equal(intervalForRuns(runs, NOW), MEDIUM_MS);
});
