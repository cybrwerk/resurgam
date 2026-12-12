import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { TFunction } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError } from "../api/client";
import { inventoryApi, yaraApi } from "../api/resources";
import type { BackupSnapshotOut, YaraHitOut, YaraScanOut } from "../api/types";
import { useAuth } from "../contexts/AuthContext";
import { formatBytes } from "../lib/formatBytes";
import { DataTable, type DataTableColumn } from "./DataTable";
import { InlineAlert } from "./InlineAlert";
import { Modal } from "./Modal";
import { QueryState } from "./QueryState";
import { StatusBadge, type StatusTone } from "./StatusBadge";
import styles from "./YaraScan.module.css";

export const YARA_QUERY_KEY = ["yara"];

export function when(value: string | null | undefined): string {
  return value ? new Date(value).toLocaleString() : "—";
}

function count(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : value.toLocaleString();
}

/** One badge for where a scan is and what it found (ADR 0036). */
export function YaraScanBadge({ scan }: { scan: Pick<YaraScanOut, "status" | "verdict" | "open_hits"> }) {
  const { t } = useTranslation();
  if (scan.status === "completed" && scan.verdict) {
    const tone: StatusTone = scan.verdict === "hits" ? "danger" : scan.verdict === "clean" ? "ok" : "warning";
    const label =
      scan.verdict === "hits"
        ? t("yara.verdict.hits", { count: scan.open_hits })
        : t(`yara.verdict.${scan.verdict}`);
    return <StatusBadge tone={tone} label={label} />;
  }
  const tone: StatusTone = scan.status === "failed" ? "danger" : scan.status === "cancelled" ? "unknown" : "info";
  return <StatusBadge tone={tone} label={t(`yara.status.${scan.status}`)} />;
}

export function progressText(scan: YaraScanOut, t: TFunction): string {
  const p = scan.progress ?? {};
  if (scan.status !== "running") return "";
  if (p.phase === "scanning" && p.files_to_scan) {
    return t("yara.progressScanning", { done: count(p.files_done), total: count(p.files_to_scan) });
  }
  const phase = p.phase ?? "starting";
  if (phase === "starting" && scan.runner === "appliance") return t("yara.phase.startingAppliance");
  return t(`yara.phase.${phase}`, { defaultValue: phase });
}

function AcceptHitDialog({ hit, onClose }: { hit: YaraHitOut; onClose: () => void }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const mutation = useMutation({
    mutationFn: () => yaraApi.acceptHit(hit.id, reason.trim()),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: YARA_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["alarms"] });
      onClose();
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : t("common.loadError")),
  });
  return (
    <Modal open title={t("yara.acceptTitle")} onClose={onClose}>
      <p className="panelIntro">{t("yara.acceptIntro", { rule: hit.rule, path: hit.path })}</p>
      {error && <InlineAlert>{error}</InlineAlert>}
      <div className="field">
        <label className="label" htmlFor="yara-reason">
          {t("yara.reason")}
        </label>
        <textarea
          id="yara-reason"
          className="input"
          rows={3}
          value={reason}
          placeholder={t("yara.reasonPlaceholder")}
          onChange={(e) => setReason(e.target.value)}
        />
      </div>
      <div className="formActions">
        <button type="button" className="button buttonGhost" onClick={onClose}>
          {t("common.cancel")}
        </button>
        <button
          type="button"
          className="button buttonPrimary"
          disabled={reason.trim().length < 10 || mutation.isPending}
          onClick={() => mutation.mutate()}
        >
          {t("yara.accept")}
        </button>
      </div>
    </Modal>
  );
}

/** A scan with its counts, volumes and hits; platform admins accept false positives. */
export function YaraScanDetailModal({ scanId, onClose }: { scanId: string; onClose: () => void }) {
  const { t } = useTranslation();
  const { hasRole } = useAuth();
  const isAdmin = hasRole("platform_admin");
  const [accepting, setAccepting] = useState<YaraHitOut | null>(null);
  const query = useQuery({
    queryKey: [...YARA_QUERY_KEY, "scan", scanId],
    queryFn: () => yaraApi.scan(scanId),
    refetchInterval: (q) => (q.state.data && ["queued", "running"].includes(q.state.data.status) ? 10_000 : false),
  });

  const hitColumns: DataTableColumn<YaraHitOut>[] = [
    {
      key: "path",
      header: t("yara.file"),
      render: (h) => (
        <>
          <code className={styles.path}>{h.path}</code>
          {h.unchanged && <div className="mutedText">{t("yara.unchanged")}</div>}
        </>
      ),
    },
    {
      key: "rule",
      header: t("yara.rule"),
      render: (h) => (
        <>
          <div>
            {h.rule} <span className="mutedText">({h.namespace})</span>
          </div>
          {h.description && <div className="mutedText">{h.description}</div>}
          {h.tags.length > 0 && <div className="mutedText">{h.tags.join(", ")}</div>}
        </>
      ),
    },
    {
      key: "state",
      header: t("yara.hitState"),
      render: (h) =>
        h.acceptance ? (
          <div className="mutedText">
            {t("yara.acceptedBy", {
              who: h.acceptance.accepted_by ?? "?",
              when: when(h.acceptance.accepted_at),
              reason: h.acceptance.reason,
            })}
          </div>
        ) : isAdmin ? (
          <button type="button" className="button buttonGhost" onClick={() => setAccepting(h)}>
            {t("yara.acceptButton")}
          </button>
        ) : (
          <StatusBadge tone="danger" label={t("yara.openHit")} />
        ),
    },
  ];

  return (
    <Modal open size="xlarge" title={t("yara.detailTitle")} onClose={onClose}>
      <QueryState query={query}>
        {(scan) => (
          <div className={styles.detail}>
            <div className={styles.summary}>
              <YaraScanBadge scan={scan} />
              <span>
                <strong>{scan.workload_label}</strong> · {t("yara.backupOf", { time: when(scan.snapshot_time) })}
              </span>
              <span className="mutedText">
                {t(`yara.trigger.${scan.trigger}`)}
                {scan.incremental !== null && ` · ${scan.incremental ? t("yara.incremental") : t("yara.full")}`}
              </span>
            </div>
            {scan.status === "running" && <p>{progressText(scan, t)}</p>}
            {scan.error && <InlineAlert>{scan.error}</InlineAlert>}
            {scan.teardown_pending && <InlineAlert>{t("yara.teardownPending")}</InlineAlert>}
            {scan.status === "completed" && (
              <dl className={styles.counts}>
                <dt>{t("yara.filesTotal")}</dt>
                <dd>{count(scan.files_total)}</dd>
                <dt>{t("yara.filesScanned")}</dt>
                <dd>
                  {count(scan.files_scanned)} ({formatBytes(scan.bytes_scanned ?? 0)})
                </dd>
                <dt>{t("yara.filesUnchanged")}</dt>
                <dd>{count(scan.files_unchanged)}</dd>
                <dt>{t("yara.filesTooLarge")}</dt>
                <dd>{count(scan.files_too_large)}</dd>
                <dt>{t("yara.filesErrors")}</dt>
                <dd>{count((scan.files_errors ?? 0) + (scan.files_unscannable ?? 0))}</dd>
                {scan.time_limit_reached && (
                  <>
                    <dt>{t("yara.timeLimit")}</dt>
                    <dd>{t("yara.timeLimitReached")}</dd>
                  </>
                )}
              </dl>
            )}
            {scan.volumes.length > 0 && (
              <>
                <h3 className={styles.heading}>{t("yara.volumes")}</h3>
                <ul className={styles.volumes}>
                  {scan.volumes.map((v, i) => (
                    <li key={`${v.archive}-${v.partition}-${i}`}>
                      {v.mounted ? (
                        <StatusBadge tone="ok" label={t("yara.volumeScanned")} />
                      ) : (
                        <StatusBadge
                          tone={["swap", "no_filesystem"].includes(v.reason ?? "") ? "unknown" : "warning"}
                          label={t(`yara.volumeReason.${v.reason ?? "unsupported"}`, { defaultValue: v.reason ?? "" })}
                        />
                      )}{" "}
                      {v.name ?? [v.archive, v.partition, v.fstype].filter(Boolean).join(" · ")}
                      {v.detail && <span className="mutedText"> — {v.detail}</span>}
                    </li>
                  ))}
                </ul>
              </>
            )}
            {scan.status === "completed" && (
              <>
                <h3 className={styles.heading}>{t("yara.hits")}</h3>
                {scan.hits.length === 0 ? (
                  <p className="mutedText">{t("yara.noHits")}</p>
                ) : (
                  <DataTable columns={hitColumns} rows={scan.hits} rowKey={(h) => h.id} />
                )}
              </>
            )}
            {scan.error_samples.length > 0 && (
              <details>
                <summary>{t("yara.errorSamples")}</summary>
                <pre className={styles.errors}>{scan.error_samples.join("\n")}</pre>
              </details>
            )}
          </div>
        )}
      </QueryState>
      {accepting && <AcceptHitDialog hit={accepting} onClose={() => setAccepting(null)} />}
    </Modal>
  );
}

/** A workload's backups with their scans; start a scan of any of them. */
export function MalwareScanModal({
  groupId,
  workloadLabel,
  onClose,
}: {
  groupId: string;
  workloadLabel: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [full, setFull] = useState(false);
  const [detail, setDetail] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const snapshots = useQuery({ queryKey: ["snapshots", groupId], queryFn: () => inventoryApi.snapshots(groupId) });
  const scans = useQuery({
    queryKey: [...YARA_QUERY_KEY, "scans", groupId],
    queryFn: () => yaraApi.scans(groupId),
    refetchInterval: (q) =>
      q.state.data?.scans.some((s) => ["queued", "running"].includes(s.status)) ? 15_000 : false,
  });
  const start = useMutation({
    mutationFn: (snapshotId: string) => yaraApi.createScan(snapshotId, full),
    onSuccess: () => {
      setError(null);
      queryClient.invalidateQueries({ queryKey: YARA_QUERY_KEY });
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : t("common.loadError")),
  });

  const latestBySnapshot = new Map<string, YaraScanOut>();
  for (const scan of scans.data?.scans ?? []) {
    if (!latestBySnapshot.has(scan.backup_snapshot_id)) latestBySnapshot.set(scan.backup_snapshot_id, scan);
  }
  const rows = [...(snapshots.data ?? [])].sort((a, b) => b.snapshot_time.localeCompare(a.snapshot_time));

  const columns: DataTableColumn<BackupSnapshotOut>[] = [
    { key: "time", header: t("yara.backup"), render: (s) => when(s.snapshot_time) },
    {
      key: "scan",
      header: t("yara.lastScan"),
      render: (s) => {
        const scan = latestBySnapshot.get(s.id);
        if (!scan) return <span className="mutedText">{t("yara.notScanned")}</span>;
        return (
          <button type="button" className={styles.linkButton} onClick={() => setDetail(scan.id)}>
            <YaraScanBadge scan={scan} /> <span className="mutedText">{when(scan.finished_at ?? scan.created_at)}</span>
          </button>
        );
      },
    },
    {
      key: "actions",
      header: t("common.actions"),
      render: (s) => {
        const scan = latestBySnapshot.get(s.id);
        const busy = scan && ["queued", "running"].includes(scan.status);
        return (
          <button
            type="button"
            className="button buttonGhost"
            disabled={Boolean(busy) || start.isPending}
            onClick={() => start.mutate(s.id)}
          >
            {t("yara.scanButton")}
          </button>
        );
      },
    },
  ];

  return (
    <Modal open size="large" title={t("yara.modalTitle", { workload: workloadLabel })} onClose={onClose}>
      <p className="panelIntro">{t("yara.modalIntro")}</p>
      {error && <InlineAlert>{error}</InlineAlert>}
      <label className={styles.checkbox}>
        <input type="checkbox" checked={full} onChange={(e) => setFull(e.target.checked)} /> {t("yara.fullScan")}
      </label>
      <QueryState query={snapshots}>
        {() => <DataTable columns={columns} rows={rows} rowKey={(s) => s.id} />}
      </QueryState>
      {detail && <YaraScanDetailModal scanId={detail} onClose={() => setDetail(null)} />}
    </Modal>
  );
}
