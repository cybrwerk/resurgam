// Simulates PBS's real prune-retention selection algorithm client-side,
// against a backup group's actual snapshot history -- raised directly
// by the user ("a prune simulation on a timeline like synology is doing
// it... Proxmox provides a prune simulator"), so a keep-last/hourly/
// daily/weekly/monthly/yearly policy can be previewed before it's saved
// and actually runs against real backups.
//
// Algorithm: PBS's own `compute_prune_info` / `mark_selections`
// (pbs-datastore/src/prune.rs), the same replay the backend uses for
// deleted-backup detection (ADR 0040). Snapshots are sorted newest-first
// and the rules run one after another: keep-last, hourly, daily, weekly,
// monthly, yearly. Each rule skips every snapshot an earlier rule already
// decided on (kept *or* marked for removal), doesn't count a bucket an
// earlier rule already kept a snapshot in, and keeps the newest snapshot
// of each further bucket until it has N. Protected snapshots always stay.
// A job without any keep option keeps everything (PBS's `keep-all`), so
// an empty retention can't silently look like "prune it all".
// Buckets use the browser's local time; PBS uses the server's.

export type PruneRule = "last" | "hourly" | "daily" | "weekly" | "monthly" | "yearly";
/** Why a snapshot stays: the rule that kept it, `all` (no keep option set) or `protected`. */
export type KeepReason = PruneRule | "all" | "protected";

export interface PruneKeepOptions {
  keepLast?: number | null;
  keepHourly?: number | null;
  keepDaily?: number | null;
  keepWeekly?: number | null;
  keepMonthly?: number | null;
  keepYearly?: number | null;
}

export interface SimulatedSnapshot {
  timestamp: Date;
  kept: boolean;
  /** Empty when pruned; otherwise the one reason it stays. */
  keptByRules: KeepReason[];
}

const pad = (n: number) => String(n).padStart(2, "0");

function hourlyKey(d: Date): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}-${pad(d.getHours())}`;
}
function dailyKey(d: Date): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
function monthlyKey(d: Date): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}`;
}
function yearlyKey(d: Date): string {
  return `${d.getFullYear()}`;
}
/** ISO-8601 week-year + week number (Monday-start weeks, week 1 contains
 * the year's first Thursday) -- the standard definition, matching how
 * PBS's own "weekly" bucket is understood. */
function weeklyKey(d: Date): string {
  const date = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const dayNum = date.getDay() || 7; // Sun=0 -> 7, so Mon=1..Sun=7
  date.setDate(date.getDate() + 4 - dayNum); // Thursday of this ISO week
  const yearStart = new Date(date.getFullYear(), 0, 1);
  const weekNo = Math.ceil(((date.getTime() - yearStart.getTime()) / 86_400_000 + 1) / 7);
  return `${date.getFullYear()}-W${pad(weekNo)}`;
}

const RULES: [PruneRule, keyof PruneKeepOptions, (d: Date, i: number) => string][] = [
  ["last", "keepLast", (_d, i) => `#${i}`],
  ["hourly", "keepHourly", hourlyKey],
  ["daily", "keepDaily", dailyKey],
  ["weekly", "keepWeekly", weeklyKey],
  ["monthly", "keepMonthly", monthlyKey],
  ["yearly", "keepYearly", yearlyKey],
];

export interface PruneInput {
  timestamp: Date;
  protected?: boolean;
}

export function simulatePrune(snapshots: (Date | PruneInput)[], options: PruneKeepOptions): SimulatedSnapshot[] {
  const sorted = snapshots
    .map((s) => (s instanceof Date ? { timestamp: s, protected: false } : { protected: false, ...s }))
    .sort((a, b) => b.timestamp.getTime() - a.timestamp.getTime());
  const active = RULES.filter(([, option]) => (options[option] ?? 0) > 0);
  if (active.length === 0) {
    return sorted.map(({ timestamp }) => ({ timestamp, kept: true, keptByRules: ["all"] }));
  }

  const mark = new Map<number, KeepReason | "remove">();
  for (const [rule, option, keyFn] of active) {
    const keep = options[option] as number;
    const already = new Set<string>();
    sorted.forEach((s, i) => {
      const m = mark.get(i);
      if (m !== undefined && m !== "remove" && m !== "protected") already.add(keyFn(s.timestamp, i));
    });
    const included = new Set<string>();
    for (let i = 0; i < sorted.length; i++) {
      if (mark.has(i)) continue;
      if (sorted[i].protected) {
        mark.set(i, "protected");
        continue;
      }
      const key = keyFn(sorted[i].timestamp, i);
      if (already.has(key)) continue;
      if (included.has(key)) {
        mark.set(i, "remove");
        continue;
      }
      if (included.size >= keep) break;
      included.add(key);
      mark.set(i, rule);
    }
  }

  return sorted.map((s, i) => {
    const m = s.protected ? "protected" : mark.get(i);
    const reason = m === undefined || m === "remove" ? null : m;
    return { timestamp: s.timestamp, kept: reason !== null, keptByRules: reason ? [reason] : [] };
  });
}
