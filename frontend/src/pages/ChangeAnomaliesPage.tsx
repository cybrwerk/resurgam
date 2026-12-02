import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError } from "../api/client";
import { changeAnomaliesApi } from "../api/resources";
import type { ChangeAnomalyOut, ChangeAnomalyThresholds, SuspiciousBackupOut } from "../api/types";
import { ChangeRateModal } from "../components/ChangeRateModal";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { EmptyState } from "../components/EmptyState";
import { InlineAlert } from "../components/InlineAlert";
import { Modal } from "../components/Modal";
import { PageHeader } from "../components/PageHeader";
import { Panel } from "../components/Panel";
import { QueryState } from "../components/QueryState";
import { StatusBadge } from "../components/StatusBadge";
import { MalwareScanModal } from "../components/YaraScan";
import { useAuth } from "../contexts/AuthContext";
import { formatBytes } from "../lib/formatBytes";
import styles from "./ChangeAnomaliesPage.module.css";

const QUERY_KEY = ["change-anomalies"];
const GiB = 1024 ** 3;

function when(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "—";
}

function AcceptDialog({
  anomaly,
  backup,
  onClose,
}: {
  anomaly: ChangeAnomalyOut;
  backup: SuspiciousBackupOut;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const mutation = useMutation({
    mutationFn: () =>
      changeAnomaliesApi.accept({
        backup_group_id: anomaly.backup_group_id,
        snapshot_time: backup.snapshot_time,
        reason: reason.trim(),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["alarms"] });
      queryClient.invalidateQueries({ queryKey: ["change-rate", anomaly.backup_group_id] });
      onClose();
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : t("common.loadError")),
  });
  return (
    <Modal open title={t("changeAnomalies.acceptTitle", { workload: anomaly.workload_label })} onClose={onClose}>
      <p className="panelIntro">
        {t("changeAnomalies.acceptIntro", { time: when(backup.snapshot_time) })}
      </p>
      {error && <InlineAlert>{error}</InlineAlert>}
      <div className="field">
        <label className="label" htmlFor="anomaly-reason">
          {t("changeAnomalies.reason")}
        </label>
        <textarea
          id="anomaly-reason"
          className="input"
          rows={3}
          value={reason}
          placeholder={t("changeAnomalies.reasonPlaceholder")}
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
          {t("changeAnomalies.accept")}
        </button>
      </div>
    </Modal>
  );
}

function ThresholdsPanel({ thresholds }: { thresholds: ChangeAnomalyThresholds }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [factor, setFactor] = useState(String(thresholds.factor));
  const [minGib, setMinGib] = useState(String(thresholds.min_changed_bytes / GiB));
  const [message, setMessage] = useState<string | null>(null);
  const mutation = useMutation({
    mutationFn: () =>
      changeAnomaliesApi.updateThresholds({
        factor: Number(factor),
        min_changed_bytes: Math.round(Number(minGib) * GiB),
      }),
    onSuccess: () => {
      setMessage(null);
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["alarms"] });
    },
    onError: (err) => setMessage(err instanceof ApiError ? err.message : t("common.loadError")),
  });
  const invalid = !(Number(factor) >= 2 && Number(factor) <= 100 && Number(minGib) >= 0.0625);
  return (
    <Panel testId="change-anomalies-thresholds" title={t("changeAnomalies.thresholdsTitle")}>
      <p className="panelIntro">{t("changeAnomalies.thresholdsIntro")}</p>
      {message && <InlineAlert>{message}</InlineAlert>}
      <div className="formGrid">
        <div className="field">
          <label className="label" htmlFor="anomaly-factor">
            {t("changeAnomalies.factor")}
          </label>
          <input
            id="anomaly-factor"
            type="number"
            min={2}
            max={100}
            step={0.5}
            className="input"
            value={factor}
            onChange={(e) => setFactor(e.target.value)}
          />
        </div>
        <div className="field">
          <label className="label" htmlFor="anomaly-min">
            {t("changeAnomalies.minChangedGib")}
          </label>
          <input
            id="anomaly-min"
            type="number"
            min={0.0625}
            step={0.5}
            className="input"
            value={minGib}
            onChange={(e) => setMinGib(e.target.value)}
          />
        </div>
      </div>
      <div className="formActions">
        <button
          type="button"
          className="button buttonPrimary"
          disabled={invalid || mutation.isPending}
          onClick={() => mutation.mutate()}
        >
          {t("common.save")}
        </button>
      </div>
    </Panel>
  );
}

/** ADR 0035: backups that changed far more than usual and/or stopped
 * compressing -- possible ransomware. */
export function ChangeAnomaliesPage() {
  const { t } = useTranslation();
  const { hasRole } = useAuth();
  const isAdmin = hasRole("platform_admin");
  const query = useQuery({ queryKey: QUERY_KEY, queryFn: changeAnomaliesApi.list });
  const [accepting, setAccepting] = useState<{ anomaly: ChangeAnomalyOut; backup: SuspiciousBackupOut } | null>(
    null,
  );
  const [chart, setChart] = useState<ChangeAnomalyOut | null>(null);
  const [malware, setMalware] = useState<ChangeAnomalyOut | null>(null);

  const describe = (b: SuspiciousBackupOut) => {
    const parts: string[] = [];
    if (b.signals.includes("volume")) {
      parts.push(
        b.factor === null
          ? t("changeAnomalies.volumeFromNothing", { changed: formatBytes(b.changed_bytes) })
          : t("changeAnomalies.volume", {
              changed: formatBytes(b.changed_bytes),
              factor: b.factor,
              usual: formatBytes(b.baseline_bytes_per_day),
            }),
      );
    }
    if (b.signals.includes("incompressible")) {
      parts.push(
        t("changeAnomalies.incompressible", {
          ratio: Math.round(b.compression_ratio * 100),
          usual: Math.round(b.baseline_compression_ratio * 100),
        }),
      );
    }
    return parts.join(" · ");
  };

  const columns: DataTableColumn<ChangeAnomalyOut>[] = [
    {
      key: "severity",
      header: t("changeAnomalies.status"),
      render: (a) =>
        a.severity === null ? (
          <StatusBadge tone="info" label={t("changeAnomalies.accepted")} />
        ) : (
          <StatusBadge
            tone={a.severity === "critical" ? "danger" : "warning"}
            label={t(`changeAnomalies.severity.${a.severity}`)}
          />
        ),
    },
    {
      key: "workload",
      header: t("changeRate.workload"),
      render: (a) => (
        <>
          <div>{a.workload_label}</div>
          <div className="mutedText">
            {a.datastore_name}
            {a.customer_name ? ` · ${a.customer_name}` : ""}
          </div>
        </>
      ),
    },
    {
      key: "backups",
      header: t("changeAnomalies.suspiciousBackups"),
      render: (a) => (
        <ul className={styles.list}>
          {a.backups.map((b) => (
            <li key={b.snapshot_time}>
              <strong>{when(b.snapshot_time)}</strong>: {describe(b)}
              {b.acceptance ? (
                <div className="mutedText">
                  {t("changeAnomalies.acceptedBy", {
                    who: b.acceptance.accepted_by ?? "?",
                    when: when(b.acceptance.accepted_at),
                    reason: b.acceptance.reason,
                  })}
                </div>
              ) : (
                isAdmin && (
                  <>
                    {" "}
                    <button
                      type="button"
                      className="button buttonGhost"
                      onClick={() => setAccepting({ anomaly: a, backup: b })}
                    >
                      {t("changeAnomalies.acceptButton")}
                    </button>
                  </>
                )
              )}
            </li>
          ))}
        </ul>
      ),
    },
    {
      key: "lastGood",
      header: t("changeAnomalies.lastGood"),
      render: (a) =>
        a.severity === null ? (
          "—"
        ) : a.last_good_snapshot_time ? (
          <span title={t("changeAnomalies.lastGoodHint")}>{when(a.last_good_snapshot_time)}</span>
        ) : (
          <span className="mutedText">{t("changeAnomalies.noLastGood")}</span>
        ),
    },
    {
      key: "actions",
      header: t("common.actions"),
      render: (a) => (
        <>
          <button type="button" className="button buttonGhost" onClick={() => setChart(a)}>
            {t("changeRate.button")}
          </button>
          {a.backup_type === "vm" && (
            <button
              type="button"
              className="button buttonGhost"
              aria-label={t("yara.openFor", { workload: a.workload_label })}
              onClick={() => setMalware(a)}
            >
              {t("yara.button")}
            </button>
          )}
        </>
      ),
    },
  ];

  return (
    <div>
      <PageHeader title={t("changeAnomalies.title")} />
      <p className="panelIntro">{t("changeAnomalies.intro")}</p>
      <QueryState query={query}>
        {(data) => (
          <>
            <Panel testId="change-anomalies-list" padded={false}>
              {data.anomalies.length === 0 ? (
                <EmptyState title={t("changeAnomalies.none")} description={t("changeAnomalies.noneHint")} />
              ) : (
                <DataTable columns={columns} rows={data.anomalies} rowKey={(a) => a.backup_group_id} />
              )}
            </Panel>
            <p className="mutedText">
              {t("changeAnomalies.thresholdsNote", {
                factor: data.thresholds.factor,
                min: formatBytes(data.thresholds.min_changed_bytes),
              })}
            </p>
            {isAdmin && <ThresholdsPanel key={JSON.stringify(data.thresholds)} thresholds={data.thresholds} />}
          </>
        )}
      </QueryState>
      {accepting && (
        <AcceptDialog anomaly={accepting.anomaly} backup={accepting.backup} onClose={() => setAccepting(null)} />
      )}
      {malware && (
        <MalwareScanModal
          groupId={malware.backup_group_id}
          workloadLabel={malware.workload_label}
          onClose={() => setMalware(null)}
        />
      )}
      {chart && (
        <ChangeRateModal
          groupId={chart.backup_group_id}
          workloadLabel={chart.workload_label}
          onClose={() => setChart(null)}
        />
      )}
    </div>
  );
}
