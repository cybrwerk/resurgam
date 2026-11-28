import { useQuery } from "@tanstack/react-query";
import type { TFunction } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { inventoryApi } from "../api/resources";
import type { ChangeRateSnapshotOut } from "../api/types";
import { formatBytes } from "../lib/formatBytes";
import { ChangeRateChart } from "./ChangeRateChart";
import styles from "./ChangeRateModal.module.css";
import { DataTable, type DataTableColumn } from "./DataTable";
import { InlineAlert } from "./InlineAlert";
import { Modal } from "./Modal";
import { QueryState } from "./QueryState";
import { StatusBadge } from "./StatusBadge";

interface ChangeRateModalProps {
  groupId: string;
  workloadLabel: string;
  onClose: () => void;
}

const WINDOWS = [30, 90] as const;

function formatInterval(hours: number, t: TFunction): string {
  if (hours >= 23.5) return t("changeRate.everyDays", { count: Math.round(hours / 24) });
  return t("changeRate.everyHours", { count: Math.max(1, Math.round(hours)) });
}

function perDay(bytes: number | null): string {
  return bytes === null ? "—" : formatBytes(bytes);
}

/** ADR 0034: how much a workload changes per backup and per day, from PBS's
 * own upload statistics. */
export function ChangeRateModal({ groupId, workloadLabel, onClose }: ChangeRateModalProps) {
  const { t } = useTranslation();
  const [days, setDays] = useState<number>(30);
  const query = useQuery({
    queryKey: ["change-rate", groupId, days],
    queryFn: () => inventoryApi.changeRate(groupId, days),
  });

  const columns: DataTableColumn<ChangeRateSnapshotOut>[] = [
    {
      key: "time",
      header: t("changeRate.backup"),
      render: (row) => (
        <>
          {new Date(row.snapshot_time).toLocaleString()}
          {row.anomaly && (
            <>
              {" "}
              <StatusBadge
                tone={row.anomaly_accepted ? "info" : row.anomaly === "critical" ? "danger" : "warning"}
                label={row.anomaly_accepted ? t("changeAnomalies.accepted") : t("changeAnomalies.suspicious")}
              />
            </>
          )}
        </>
      ),
      sortValue: (row) => row.snapshot_time,
    },
    {
      key: "changed",
      header: t("changeRate.changed"),
      render: (row) => {
        if (!row.has_figures) return <span className="mutedText">{t("changeRate.noFigures")}</span>;
        if (row.not_counted_reason)
          return (
            <span title={t(`changeRate.notCounted.${row.not_counted_reason}`)}>
              {formatBytes(row.changed_bytes)}{" "}
              <StatusBadge tone="warning" label={t(`changeRate.notCountedShort.${row.not_counted_reason}`)} />
            </span>
          );
        return formatBytes(row.changed_bytes);
      },
      sortValue: (row) => row.changed_bytes ?? -1,
    },
    {
      key: "added",
      header: t("changeRate.added"),
      render: (row) => (row.has_figures ? formatBytes(row.added_bytes) : "—"),
      sortValue: (row) => row.added_bytes ?? -1,
    },
  ];

  return (
    <Modal open size="large" title={t("changeRate.title", { workload: workloadLabel })} onClose={onClose}>
      <div className={styles.toolbar}>
        {WINDOWS.map((w) => (
          <button
            key={w}
            type="button"
            className={`button ${w === days ? "" : "buttonGhost"}`}
            aria-pressed={w === days}
            onClick={() => setDays(w)}
          >
            {t("changeRate.lastDays", { count: w })}
          </button>
        ))}
      </div>
      <QueryState query={query}>
        {(data) => (
          <>
            {data.is_copy && <InlineAlert tone="info">{t("changeRate.isCopy")}</InlineAlert>}
            {data.summary.backup_interval_hours !== null && (
              <p className="mutedText">
                {t("changeRate.interval", { interval: formatInterval(data.summary.backup_interval_hours, t) })}
              </p>
            )}
            {data.summary.snapshots_with_figures < data.summary.snapshots_in_window && (
              <p className="mutedText">
                {t("changeRate.coverage", {
                  with: data.summary.snapshots_with_figures,
                  total: data.summary.snapshots_in_window,
                })}
              </p>
            )}
            <div className={styles.tiles}>
              <div className={styles.tile} title={t("changeRate.changedHint")}>
                <div className={styles.tileLabel}>{t("changeRate.changedPerDay7")}</div>
                <div className={styles.tileValue}>{perDay(data.summary.changed_bytes_per_day_7d)}</div>
              </div>
              <div className={styles.tile} title={t("changeRate.changedHint")}>
                <div className={styles.tileLabel}>{t("changeRate.changedPerDay30")}</div>
                <div className={styles.tileValue}>{perDay(data.summary.changed_bytes_per_day_30d)}</div>
              </div>
              <div className={styles.tile} title={t("changeRate.addedHint")}>
                <div className={styles.tileLabel}>{t("changeRate.addedPerDay7")}</div>
                <div className={styles.tileValue}>{perDay(data.summary.added_bytes_per_day_7d)}</div>
              </div>
              <div className={styles.tile} title={t("changeRate.addedHint")}>
                <div className={styles.tileLabel}>{t("changeRate.addedPerDay30")}</div>
                <div className={styles.tileValue}>{perDay(data.summary.added_bytes_per_day_30d)}</div>
              </div>
            </div>
            {data.summary.first_figures_at === null ? (
              <p className="mutedText">{t("changeRate.noFiguresYet")}</p>
            ) : (
              <>
                <ChangeRateChart days={data.daily} />
                <div className={styles.legend}>
                  <span>
                    <span className={styles.swatch} style={{ background: "var(--series-a)", opacity: 0.35 }} />
                    {t("changeRate.changed")}
                  </span>
                  <span>
                    <span className={styles.swatch} style={{ background: "var(--series-b)" }} />
                    {t("changeRate.added")}
                  </span>
                  <span>
                    <span className={styles.swatch} style={{ background: "var(--warn)" }} />
                    {t("changeRate.notCountedLegend")}
                  </span>
                </div>
              </>
            )}
            <p className="mutedText">{t("changeRate.explanation")}</p>
            <DataTable
              columns={columns}
              rows={[...data.snapshots].reverse()}
              rowKey={(row) => row.snapshot_time}
            />
          </>
        )}
      </QueryState>
    </Modal>
  );
}
