import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError } from "../api/client";
import { snapshotRemovalsApi } from "../api/resources";
import type { WorkloadRemovalsOut } from "../api/types";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { EmptyState } from "../components/EmptyState";
import { InlineAlert } from "../components/InlineAlert";
import { Modal } from "../components/Modal";
import { PageHeader } from "../components/PageHeader";
import { Panel } from "../components/Panel";
import { QueryState } from "../components/QueryState";
import { StatusBadge } from "../components/StatusBadge";
import { useAuth } from "../contexts/AuthContext";
import { formatBytes } from "../lib/formatBytes";
import styles from "./ChangeAnomaliesPage.module.css";

const QUERY_KEY = ["snapshot-removals"];

function when(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "—";
}

function AcceptDialog({ workloads, onClose }: { workloads: WorkloadRemovalsOut[]; onClose: () => void }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const mutation = useMutation({
    mutationFn: () =>
      snapshotRemovalsApi.accept({
        backup_group_ids: workloads.map((w) => w.backup_group_id),
        reason: reason.trim(),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["alarms"] });
      onClose();
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : t("common.loadError")),
  });
  const title =
    workloads.length === 1
      ? t("deletedBackups.acceptTitle", { workload: workloads[0].workload_label })
      : t("deletedBackups.acceptTitleMany", { count: workloads.length });
  return (
    <Modal open title={title} onClose={onClose}>
      <p className="panelIntro">{t("deletedBackups.acceptIntro")}</p>
      {error && <InlineAlert>{error}</InlineAlert>}
      <div className="field">
        <label className="label" htmlFor="removal-reason">
          {t("deletedBackups.reason")}
        </label>
        <textarea
          id="removal-reason"
          className="input"
          rows={3}
          value={reason}
          placeholder={t("deletedBackups.reasonPlaceholder")}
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
          {t("deletedBackups.accept")}
        </button>
      </div>
    </Modal>
  );
}

/** ADR 0040: backups deleted on PBS that prune doesn't explain. */
export function DeletedBackupsPage() {
  const { t } = useTranslation();
  const { hasRole } = useAuth();
  const isAdmin = hasRole("platform_admin");
  const query = useQuery({ queryKey: QUERY_KEY, queryFn: snapshotRemovalsApi.list });
  const [accepting, setAccepting] = useState<WorkloadRemovalsOut[] | null>(null);

  const columns: DataTableColumn<WorkloadRemovalsOut>[] = [
    {
      key: "severity",
      header: t("deletedBackups.status"),
      render: (w) =>
        w.severity === null ? (
          <StatusBadge tone="info" label={t("deletedBackups.accepted")} />
        ) : (
          <StatusBadge
            tone={w.severity === "critical" ? "danger" : "warning"}
            label={t(`deletedBackups.severity.${w.severity}`)}
          />
        ),
    },
    {
      key: "workload",
      header: t("changeRate.workload"),
      render: (w) => (
        <>
          <div>{w.workload_label}</div>
          <div className="mutedText">
            {w.datastore_name}
            {w.namespace ? ` / ${w.namespace}` : ""}
            {w.customer_name ? ` · ${w.customer_name}` : ""}
          </div>
          {w.workload_removed && <div className="mutedText">{t("deletedBackups.workloadGone")}</div>}
        </>
      ),
    },
    {
      key: "removals",
      header: t("deletedBackups.removals"),
      render: (w) => (
        <ul className={styles.list}>
          {w.removals.map((r) => (
            <li key={`${r.snapshot_time}-${r.removed_at}`} className={r.accepted ? "mutedText" : undefined}>
              <strong>{when(r.snapshot_time)}</strong>: {t(`deletedBackups.kind.${r.kind}`)}
              {r.size_bytes !== null ? ` (${formatBytes(r.size_bytes)})` : ""}
              <div className="mutedText">{t("deletedBackups.removedAt", { when: when(r.removed_at) })}</div>
            </li>
          ))}
        </ul>
      ),
    },
    {
      key: "acceptance",
      header: t("deletedBackups.acceptance"),
      render: (w) => (
        <>
          {w.last_acceptance && (
            <div className="mutedText">
              {t("deletedBackups.acceptedBy", {
                who: w.last_acceptance.accepted_by ?? "?",
                when: when(w.last_acceptance.accepted_at),
                reason: w.last_acceptance.reason,
              })}
            </div>
          )}
          {isAdmin && w.open_count > 0 && (
            <button type="button" className="button buttonGhost" onClick={() => setAccepting([w])}>
              {t("deletedBackups.acceptButton")}
            </button>
          )}
        </>
      ),
    },
  ];

  return (
    <div>
      <PageHeader title={t("deletedBackups.title")} />
      <p className="panelIntro">{t("deletedBackups.intro")}</p>
      <QueryState query={query}>
        {(data) => {
          const open = data.filter((w) => w.open_count > 0);
          return (
            <Panel
              testId="deleted-backups-list"
              padded={false}
              actions={
                isAdmin && open.length > 1 ? (
                  <button type="button" className="button buttonGhost" onClick={() => setAccepting(open)}>
                    {t("deletedBackups.acceptAll", { count: open.length })}
                  </button>
                ) : undefined
              }
            >
              {data.length === 0 ? (
                <EmptyState title={t("deletedBackups.none")} description={t("deletedBackups.noneHint")} />
              ) : (
                <DataTable columns={columns} rows={data} rowKey={(w) => w.backup_group_id} />
              )}
            </Panel>
          );
        }}
      </QueryState>
      {accepting && <AcceptDialog workloads={accepting} onClose={() => setAccepting(null)} />}
    </div>
  );
}
