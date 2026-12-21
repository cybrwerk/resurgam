import { describe, expect, it } from "vitest";

import { simulatePrune } from "./pruneSimulation";

function d(iso: string): Date {
  return new Date(iso);
}

// Local-time (not UTC) date/datetime keys, matching how the production
// algorithm reads dates -- `.toISOString()` converts to UTC first, which
// silently shifts the calendar day near local midnight and would make
// these assertions timezone-dependent for the wrong reason.
function localDate(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}
function localDateTime(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${localDate(date)}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

describe("simulatePrune", () => {
  it("keeps everything when no keep option is set -- PBS's keep-all", () => {
    const snapshots = [d("2026-01-01T00:00:00"), d("2026-01-02T00:00:00")];
    const result = simulatePrune(snapshots, { keepDaily: null, keepLast: 0 });
    expect(result.map((r) => [r.kept, r.keptByRules])).toEqual([
      [true, ["all"]],
      [true, ["all"]],
    ]);
  });

  it("keep-last keeps exactly the N most recent snapshots, oldest excess pruned", () => {
    const snapshots = [
      d("2026-01-01T00:00:00"), d("2026-01-02T00:00:00"), d("2026-01-03T00:00:00"), d("2026-01-04T00:00:00"),
    ];
    const result = simulatePrune(snapshots, { keepLast: 2 });
    // Result is sorted newest-first.
    expect(result.map((r) => [localDate(r.timestamp), r.kept])).toEqual([
      ["2026-01-04", true],
      ["2026-01-03", true],
      ["2026-01-02", false],
      ["2026-01-01", false],
    ]);
  });

  it("keep-daily keeps only the newest snapshot per day, for the N most recent days", () => {
    const snapshots = [
      d("2026-01-05T08:00:00"), d("2026-01-05T20:00:00"), // same day, only the later one should survive
      d("2026-01-04T12:00:00"),
      d("2026-01-03T12:00:00"), // this day should be pruned if keepDaily=2
    ];
    const result = simulatePrune(snapshots, { keepDaily: 2 });
    const kept = result.filter((r) => r.kept).map((r) => localDateTime(r.timestamp));
    expect(kept).toEqual([localDateTime(d("2026-01-05T20:00:00")), localDateTime(d("2026-01-04T12:00:00"))]);
  });

  it("a snapshot is kept by the first rule that selects it, as PBS reports it", () => {
    const snapshots = [d("2026-01-05T20:00:00")];
    const result = simulatePrune(snapshots, { keepLast: 1, keepDaily: 1, keepWeekly: 1 });
    expect(result[0].kept).toBe(true);
    expect(result[0].keptByRules).toEqual(["last"]);
  });

  it("rules run in sequence: a bucket kept by an earlier rule doesn't count again", () => {
    // keep-last 1 keeps 05 20:00. keep-daily 2 then skips day 05 (already kept)
    // and keeps days 04 and 03 -- PBS keeps 3 here, a union of the rules only 2.
    const snapshots = [
      d("2026-01-05T20:00:00"), d("2026-01-05T08:00:00"), d("2026-01-04T12:00:00"), d("2026-01-03T12:00:00"),
    ];
    const result = simulatePrune(snapshots, { keepLast: 1, keepDaily: 2 });
    expect(result.map((r) => [localDateTime(r.timestamp), r.keptByRules])).toEqual([
      [localDateTime(d("2026-01-05T20:00:00")), ["last"]],
      [localDateTime(d("2026-01-05T08:00:00")), []],
      [localDateTime(d("2026-01-04T12:00:00")), ["daily"]],
      [localDateTime(d("2026-01-03T12:00:00")), ["daily"]],
    ]);
  });

  it("a snapshot an earlier rule marked for removal stays removed for later rules", () => {
    // keep-hourly 1: 10:30 keeps hour 10, 10:10 (same hour) is marked for removal.
    // keep-daily 2: day 05 is already kept, 10:10 is skipped, day 04 is kept.
    const snapshots = [d("2026-01-05T10:30:00"), d("2026-01-05T10:10:00"), d("2026-01-04T09:00:00")];
    const result = simulatePrune(snapshots, { keepHourly: 1, keepDaily: 2 });
    expect(result.map((r) => r.keptByRules)).toEqual([["hourly"], [], ["daily"]]);
  });

  it("protected snapshots always stay and don't use up a rule's count", () => {
    const result = simulatePrune(
      [
        { timestamp: d("2026-01-03T00:00:00") },
        { timestamp: d("2026-01-02T00:00:00"), protected: true },
        { timestamp: d("2026-01-01T00:00:00") },
      ],
      { keepLast: 2 },
    );
    expect(result.map((r) => r.keptByRules)).toEqual([["last"], ["protected"], ["last"]]);
  });

  it("keep-weekly keeps the newest snapshot per ISO week, for the N most recent weeks", () => {
    // 2026-01-05 is a Monday, 2026-01-11 is the following Sunday (same ISO week);
    // 2026-01-12 is a Monday, starting the next ISO week.
    const snapshots = [d("2026-01-05T00:00:00"), d("2026-01-11T00:00:00"), d("2026-01-12T00:00:00")];
    const result = simulatePrune(snapshots, { keepWeekly: 1 });
    const kept = result.filter((r) => r.kept).map((r) => localDate(r.timestamp));
    // Only the most recent ISO week (containing 2026-01-12) survives, and
    // only its newest snapshot.
    expect(kept).toEqual(["2026-01-12"]);
  });

  it("a snapshot rejected by every rule is pruned", () => {
    const snapshots = [d("2026-01-01T00:00:00"), d("2026-06-01T00:00:00")];
    const result = simulatePrune(snapshots, { keepLast: 1 });
    const jan = result.find((r) => localDate(r.timestamp).startsWith("2026-01"))!;
    expect(jan.kept).toBe(false);
    expect(jan.keptByRules).toEqual([]);
  });

  it("returns results sorted newest-first regardless of input order", () => {
    const snapshots = [d("2026-01-01T00:00:00"), d("2026-03-01T00:00:00"), d("2026-02-01T00:00:00")];
    const result = simulatePrune(snapshots, {});
    expect(result.map((r) => localDate(r.timestamp).slice(0, 7))).toEqual(["2026-03", "2026-02", "2026-01"]);
  });
});
