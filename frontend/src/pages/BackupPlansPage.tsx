import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { type TFunction } from "i18next";
import { useTranslation } from "react-i18next";

import { ApiError } from "../api/client";
import { backupPlansApi, customersApi, protectionPoliciesApi, pveClustersApi } from "../api/resources";
import type {
  BackupPlanIn,
  BackupPlanOut,
  BackupPlanPreviewOut,
  BackupPlanSelectionMode,
  FieldDiffOut,
} from "../api/types";
import { DataTable, type DataTableColumn } from "../components/DataTable";
import { EmptyState } from "../components/EmptyState";
import { InlineAlert } from "../components/InlineAlert";
import { Modal } from "../components/Modal";
import { PageHeader } from "../components/PageHeader";
import { Panel } from "../components/Panel";
import { QueryState } from "../components/QueryState";
import { StatusBadge } from "../components/StatusBadge";
import { useAuth } from "../contexts/AuthContext";
import styles from "./ChangeAnomaliesPage.module.css";

const QUERY_KEY = ["backup-plans"];
const KEEP_RULES = ["last", "hourly", "daily", "weekly", "monthly", "yearly"] as const;
type KeepRule = (typeof KEEP_RULES)[number];

function errorText(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback;
}

function numberList(text: string): number[] {
  return text
    .split(/[\s,;]+/)
    .map((v) => Number(v))
    .filter((v) => Number.isInteger(v) && v > 0);
}

function retentionSummary(plan: BackupPlanIn, t: TFunction): string {
  const parts = KEEP_RULES.filter((r) => plan[`keep_${r}`]).map((r) =>
    t(`backupPlans.keep.${r}`, { count: plan[`keep_${r}`] ?? 0 }),
  );
  return parts.length ? parts.join(", ") : t("backupPlans.keepAll");
}

function selectionSummary(plan: BackupPlanOut, t: TFunction): string {
  switch (plan.selection_mode) {
    case "vmids":
      return t("backupPlans.selection.vmidsSummary", { vmids: plan.vmids.join(", ") });
    case "pool":
      return t("backupPlans.selection.poolSummary", { pool: plan.pool });
    case "tags":
      return t("backupPlans.selection.tagsSummary", { tags: plan.tags.join(", ") });
    default:
      return plan.exclude_vmids.length
        ? t("backupPlans.selection.allExceptSummary", { vmids: plan.exclude_vmids.join(", ") })
        : t("backupPlans.selection.allSummary");
  }
}

function DiffTable({ rows }: { rows: FieldDiffOut[] }) {
  const { t } = useTranslation();
  return (
    <table className="table">
      <thead>
        <tr>
          <th>{t("backupPlans.field")}</th>
          <th>{t("backupPlans.resurgamValue")}</th>
          <th>{t("backupPlans.liveValue")}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((d) => (
          <tr key={d.field}>
            <td>
              <code>{d.field}</code>
            </td>
            <td>{d.expected ?? "—"}</td>
            <td>{d.actual ?? "—"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

const EMPTY: BackupPlanIn = {
  name: "",
  description: null,
  pve_cluster_id: "",
  selection_mode: "vmids",
  vmids: [],
  pool: null,
  tags: [],
  node: null,
  exclude_vmids: [],
  schedule: "02:30",
  storage: "",
  mode: "snapshot",
  notes_template: "{{guestname}}",
  mailnotification: null,
  mailto: null,
  enabled: true,
  keep_last: null,
  keep_hourly: null,
  keep_daily: 7,
  keep_weekly: 4,
  keep_monthly: null,
  keep_yearly: null,
  prune_schedule: "daily",
  protection_policy_id: null,
};

function PlanForm({ plan, onClose }: { plan: BackupPlanOut | null; onClose: () => void }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [form, setForm] = useState<BackupPlanIn>(() => {
    if (!plan) return EMPTY;
    const { ...rest } = plan;
    return Object.fromEntries(Object.keys(EMPTY).map((k) => [k, rest[k as keyof BackupPlanIn]])) as unknown as BackupPlanIn;
  });
  const [customerId, setCustomerId] = useState(plan?.customer_id ?? "");
  const [vmidText, setVmidText] = useState((plan?.vmids ?? []).join(", "));
  const [excludeText, setExcludeText] = useState((plan?.exclude_vmids ?? []).join(", "));
  const [tagText, setTagText] = useState((plan?.tags ?? []).join(", "));
  const [error, setError] = useState<string | null>(null);
  const clusters = useQuery({ queryKey: ["pve-clusters"], queryFn: pveClustersApi.list });
  const customers = useQuery({ queryKey: ["customers"], queryFn: customersApi.list });
  const policies = useQuery({ queryKey: ["protection-policies"], queryFn: protectionPoliciesApi.list });
  const nodes = useQuery({
    queryKey: ["pve-nodes", form.pve_cluster_id],
    queryFn: () => pveClustersApi.nodes(form.pve_cluster_id),
    enabled: !!form.pve_cluster_id,
  });
  const firstNode = nodes.data?.[0]?.node;
  const storages = useQuery({
    queryKey: ["pve-storages", form.pve_cluster_id, firstNode],
    queryFn: () => pveClustersApi.storages(form.pve_cluster_id, firstNode as string),
    enabled: !!form.pve_cluster_id && !!firstNode,
  });
  const set = <K extends keyof BackupPlanIn>(key: K, value: BackupPlanIn[K]) => setForm((f) => ({ ...f, [key]: value }));

  const mutation = useMutation({
    mutationFn: () => {
      const body: BackupPlanIn = {
        ...form,
        vmids: form.selection_mode === "vmids" ? numberList(vmidText) : [],
        exclude_vmids: ["all", "tags"].includes(form.selection_mode) ? numberList(excludeText) : [],
        tags: form.selection_mode === "tags" ? tagText.split(/[\s,;]+/).filter(Boolean) : [],
        pool: form.selection_mode === "pool" ? form.pool : null,
      };
      return plan ? backupPlansApi.update(plan.id, body) : backupPlansApi.create({ ...body, customer_id: customerId });
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      onClose();
    },
    onError: (err) => setError(errorText(err, t("common.loadError"))),
  });

  const pbsStorages = (storages.data ?? []).filter((s) => s.type === "pbs");
  const customerPolicies = (policies.data ?? []).filter((p) => p.customer_id === (plan?.customer_id ?? customerId));
  const invalid = !form.name.trim() || !form.pve_cluster_id || !form.storage || !form.schedule || (!plan && !customerId);

  return (
    <Modal open title={plan ? t("backupPlans.editTitle", { name: plan.name }) : t("backupPlans.createTitle")} onClose={onClose}>
      <p className="panelIntro">{t("backupPlans.formIntro")}</p>
      {error && <InlineAlert>{error}</InlineAlert>}
      <div className="formGrid">
        <div className="field">
          <label className="label" htmlFor="plan-name">{t("backupPlans.name")}</label>
          <input id="plan-name" className="input" value={form.name} onChange={(e) => set("name", e.target.value)} />
        </div>
        {!plan && (
          <div className="field">
            <label className="label" htmlFor="plan-customer">{t("backupPlans.customer")}</label>
            <select id="plan-customer" className="select" value={customerId} onChange={(e) => setCustomerId(e.target.value)}>
              <option value="">—</option>
              {(customers.data ?? []).map((c) => (
                <option key={c.id} value={c.id}>{c.name}</option>
              ))}
            </select>
          </div>
        )}
        <div className="field">
          <label className="label" htmlFor="plan-cluster">{t("backupPlans.cluster")}</label>
          <select
            id="plan-cluster"
            className="select"
            value={form.pve_cluster_id}
            disabled={!!plan?.applied_at}
            onChange={(e) => setForm((f) => ({ ...f, pve_cluster_id: e.target.value, storage: "" }))}
          >
            <option value="">—</option>
            {(clusters.data ?? []).filter((c) => !c.disabled).map((c) => (
              <option key={c.id} value={c.id}>{c.display_name}</option>
            ))}
          </select>
        </div>
        <div className="field">
          <label className="label" htmlFor="plan-storage">{t("backupPlans.storage")}</label>
          <select id="plan-storage" className="select" value={form.storage} onChange={(e) => set("storage", e.target.value)}>
            <option value="">—</option>
            {form.storage && !pbsStorages.some((s) => s.storage === form.storage) && (
              <option value={form.storage}>{form.storage}</option>
            )}
            {pbsStorages.map((s) => (
              <option key={s.storage} value={s.storage}>
                {s.storage} ({s.pbs_datastore}{s.pbs_namespace ? ` / ${s.pbs_namespace}` : ""})
              </option>
            ))}
          </select>
        </div>
        <div className="field">
          <label className="label" htmlFor="plan-selection">{t("backupPlans.selectionLabel")}</label>
          <select
            id="plan-selection"
            className="select"
            value={form.selection_mode}
            onChange={(e) => set("selection_mode", e.target.value as BackupPlanSelectionMode)}
          >
            {(["vmids", "pool", "tags", "all"] as const).map((m) => (
              <option key={m} value={m}>{t(`backupPlans.selection.${m}`)}</option>
            ))}
          </select>
        </div>
        {form.selection_mode === "vmids" && (
          <div className="field">
            <label className="label" htmlFor="plan-vmids">{t("backupPlans.vmids")}</label>
            <input id="plan-vmids" className="input" value={vmidText} placeholder="101, 102" onChange={(e) => setVmidText(e.target.value)} />
          </div>
        )}
        {form.selection_mode === "pool" && (
          <div className="field">
            <label className="label" htmlFor="plan-pool">{t("backupPlans.pool")}</label>
            <input id="plan-pool" className="input" value={form.pool ?? ""} onChange={(e) => set("pool", e.target.value || null)} />
          </div>
        )}
        {form.selection_mode === "tags" && (
          <div className="field">
            <label className="label" htmlFor="plan-tags">{t("backupPlans.tags")}</label>
            <input id="plan-tags" className="input" value={tagText} placeholder="prod, sql" onChange={(e) => setTagText(e.target.value)} />
            <p className="mutedText">{t("backupPlans.tagsHint")}</p>
          </div>
        )}
        {["all", "tags"].includes(form.selection_mode) && (
          <div className="field">
            <label className="label" htmlFor="plan-exclude">{t("backupPlans.exclude")}</label>
            <input id="plan-exclude" className="input" value={excludeText} onChange={(e) => setExcludeText(e.target.value)} />
          </div>
        )}
        <div className="field">
          <label className="label" htmlFor="plan-schedule">{t("backupPlans.schedule")}</label>
          <input id="plan-schedule" className="input" value={form.schedule} onChange={(e) => set("schedule", e.target.value)} />
        </div>
        <div className="field">
          <label className="label" htmlFor="plan-mode">{t("backupPlans.mode")}</label>
          <select id="plan-mode" className="select" value={form.mode} onChange={(e) => set("mode", e.target.value as BackupPlanIn["mode"])}>
            {(["snapshot", "suspend", "stop"] as const).map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </div>
        {KEEP_RULES.map((rule: KeepRule) => (
          <div className="field" key={rule}>
            <label className="label" htmlFor={`plan-keep-${rule}`}>{t(`backupPlans.keepLabel.${rule}`)}</label>
            <input
              id={`plan-keep-${rule}`}
              type="number"
              min={1}
              className="input"
              value={form[`keep_${rule}`] ?? ""}
              onChange={(e) => set(`keep_${rule}`, e.target.value ? Number(e.target.value) : null)}
            />
          </div>
        ))}
        <div className="field">
          <label className="label" htmlFor="plan-prune-schedule">{t("backupPlans.pruneSchedule")}</label>
          <input id="plan-prune-schedule" className="input" value={form.prune_schedule} onChange={(e) => set("prune_schedule", e.target.value)} />
        </div>
        <div className="field">
          <label className="label" htmlFor="plan-policy">{t("backupPlans.policy")}</label>
          <select
            id="plan-policy"
            className="select"
            value={form.protection_policy_id ?? ""}
            onChange={(e) => set("protection_policy_id", e.target.value || null)}
          >
            <option value="">—</option>
            {customerPolicies.map((p) => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        </div>
        <div className="field">
          <label className="label">
            <input type="checkbox" checked={form.enabled} onChange={(e) => set("enabled", e.target.checked)} />{" "}
            {t("backupPlans.enabled")}
          </label>
        </div>
      </div>
      <div className="formActions">
        <button type="button" className="button buttonGhost" onClick={onClose}>{t("common.cancel")}</button>
        <button type="button" className="button buttonPrimary" disabled={invalid || mutation.isPending} onClick={() => mutation.mutate()}>
          {t("common.save")}
        </button>
      </div>
    </Modal>
  );
}

function PreviewDialog({ plan, isAdmin, onClose }: { plan: BackupPlanOut; isAdmin: boolean; onClose: () => void }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);
  const preview = useQuery({ queryKey: ["backup-plan-preview", plan.id], queryFn: () => backupPlansApi.preview(plan.id) });
  const apply = useMutation({
    mutationFn: (p: BackupPlanPreviewOut) => backupPlansApi.apply(plan.id, p.preview_hash),
    onSuccess: () => {
      setDone(true);
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["alarms"] });
      preview.refetch();
    },
    onError: (err) => setError(errorText(err, t("common.loadError"))),
  });
  return (
    <Modal open title={t("backupPlans.previewTitle", { name: plan.name })} onClose={onClose}>
      <QueryState query={preview}>
        {(p) => {
          const removing = p.retention?.removed ?? 0;
          return (
            <>
              {done && <InlineAlert tone="success">{t("backupPlans.applied")}</InlineAlert>}
              {error && <InlineAlert>{error}</InlineAlert>}
              {p.conflicts.map((c) => (
                <InlineAlert key={c}>{c}</InlineAlert>
              ))}
              {p.warnings.map((w) => (
                <InlineAlert key={w} tone="info">{w}</InlineAlert>
              ))}
              <p className="panelIntro">{t("backupPlans.covers", { count: p.covered_vmids.length, vmids: p.covered_vmids.join(", ") })}</p>
              {p.jobs.map((j) => (
                <section key={j.kind}>
                  <h3>
                    {t(`backupPlans.job.${j.kind}`)} <code>{j.remote_id}</code>: {t(`backupPlans.action.${j.action}`)}
                  </h3>
                  {j.changes.length > 0 && <DiffTable rows={j.changes} />}
                </section>
              ))}
              {p.retention && (
                <section>
                  <h3>{t("backupPlans.retentionEffect")}</h3>
                  <p>
                    {t("backupPlans.retentionRemoves", {
                      removed: removing,
                      backups: p.retention.backups,
                      workloads: p.retention.workloads,
                    })}
                  </p>
                  {p.retention.per_workload.filter((w) => w.removed > 0).length > 0 && (
                    <ul className={styles.list}>
                      {p.retention.per_workload.filter((w) => w.removed > 0).slice(0, 10).map((w) => (
                        <li key={w.workload}>
                          {t("backupPlans.retentionWorkload", { workload: w.workload, kept: w.kept, removed: w.removed })}
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              )}
              {isAdmin && p.can_apply && removing > 0 && (
                <label className="label">
                  <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />{" "}
                  {t("backupPlans.confirmRemoval", { count: removing })}
                </label>
              )}
              <div className="formActions">
                <button type="button" className="button buttonGhost" onClick={onClose}>{t("common.close")}</button>
                {isAdmin && (
                  <button
                    type="button"
                    className="button buttonPrimary"
                    disabled={!p.can_apply || apply.isPending || (removing > 0 && !confirmed)}
                    onClick={() => apply.mutate(p)}
                  >
                    {t("backupPlans.apply")}
                  </button>
                )}
              </div>
            </>
          );
        }}
      </QueryState>
    </Modal>
  );
}

function AdoptDialog({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [clusterId, setClusterId] = useState("");
  const [jobId, setJobId] = useState("");
  const [customerId, setCustomerId] = useState("");
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const clusters = useQuery({ queryKey: ["pve-clusters"], queryFn: pveClustersApi.list });
  const customers = useQuery({ queryKey: ["customers"], queryFn: customersApi.list });
  const jobs = useQuery({
    queryKey: ["pve-backup-jobs", clusterId],
    queryFn: () => pveClustersApi.backupJobs(clusterId),
    enabled: !!clusterId,
  });
  const mutation = useMutation({
    mutationFn: () =>
      backupPlansApi.adopt({ pve_cluster_id: clusterId, job_id: jobId, customer_id: customerId, name, protection_policy_id: null }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      onClose();
    },
    onError: (err) => setError(errorText(err, t("common.loadError"))),
  });
  return (
    <Modal open title={t("backupPlans.adoptTitle")} onClose={onClose}>
      <p className="panelIntro">{t("backupPlans.adoptIntro")}</p>
      {error && <InlineAlert>{error}</InlineAlert>}
      <div className="field">
        <label className="label" htmlFor="adopt-cluster">{t("backupPlans.cluster")}</label>
        <select id="adopt-cluster" className="select" value={clusterId} onChange={(e) => setClusterId(e.target.value)}>
          <option value="">—</option>
          {(clusters.data ?? []).filter((c) => !c.disabled).map((c) => (
            <option key={c.id} value={c.id}>{c.display_name}</option>
          ))}
        </select>
      </div>
      <div className="field">
        <label className="label" htmlFor="adopt-job">{t("backupPlans.adoptJob")}</label>
        <select
          id="adopt-job"
          className="select"
          value={jobId}
          onChange={(e) => {
            setJobId(e.target.value);
            const job = jobs.data?.find((j) => j.id === e.target.value);
            if (job && !name) setName(job.comment || job.id);
          }}
        >
          <option value="">—</option>
          {(jobs.data ?? []).map((j) => (
            <option key={j.id} value={j.id}>
              {j.comment ? `${j.comment} (${j.id})` : j.id}
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label className="label" htmlFor="adopt-customer">{t("backupPlans.customer")}</label>
        <select id="adopt-customer" className="select" value={customerId} onChange={(e) => setCustomerId(e.target.value)}>
          <option value="">—</option>
          {(customers.data ?? []).map((c) => (
            <option key={c.id} value={c.id}>{c.name}</option>
          ))}
        </select>
      </div>
      <div className="field">
        <label className="label" htmlFor="adopt-name">{t("backupPlans.name")}</label>
        <input id="adopt-name" className="input" value={name} onChange={(e) => setName(e.target.value)} />
      </div>
      <div className="formActions">
        <button type="button" className="button buttonGhost" onClick={onClose}>{t("common.cancel")}</button>
        <button
          type="button"
          className="button buttonPrimary"
          disabled={!clusterId || !jobId || !customerId || !name.trim() || mutation.isPending}
          onClick={() => mutation.mutate()}
        >
          {t("backupPlans.adopt")}
        </button>
      </div>
    </Modal>
  );
}

/** ADR 0041: RESURGAM-managed backup jobs, with preview/apply and drift. */
export function BackupPlansPage() {
  const { t } = useTranslation();
  const { hasRole } = useAuth();
  const isAdmin = hasRole("platform_admin");
  const queryClient = useQueryClient();
  const query = useQuery({ queryKey: QUERY_KEY, queryFn: backupPlansApi.list });
  const [editing, setEditing] = useState<BackupPlanOut | "new" | null>(null);
  const [previewing, setPreviewing] = useState<BackupPlanOut | null>(null);
  const [adopting, setAdopting] = useState(false);
  const [deleting, setDeleting] = useState<BackupPlanOut | null>(null);
  const [removeJobs, setRemoveJobs] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const drift = useMutation({
    mutationFn: ({ plan, kind, how }: { plan: BackupPlanOut; kind: string; how: "restore" | "adopt" }) =>
      how === "restore" ? backupPlansApi.restoreJob(plan.id, kind) : backupPlansApi.adoptLive(plan.id, kind),
    onSuccess: () => {
      setError(null);
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["alarms"] });
    },
    onError: (err) => setError(errorText(err, t("common.loadError"))),
  });
  const remove = useMutation({
    mutationFn: (plan: BackupPlanOut) => backupPlansApi.remove(plan.id, removeJobs),
    onSuccess: () => {
      setDeleting(null);
      queryClient.invalidateQueries({ queryKey: QUERY_KEY });
    },
    onError: (err) => setError(errorText(err, t("common.loadError"))),
  });

  const columns: DataTableColumn<BackupPlanOut>[] = [
    {
      key: "status",
      header: t("backupPlans.status"),
      render: (p) => (
        <StatusBadge
          tone={p.status === "drift" ? (p.severity === "critical" ? "danger" : "warning") : p.status === "applied" ? "ok" : "info"}
          label={t(`backupPlans.statusValue.${p.status}`)}
        />
      ),
    },
    {
      key: "plan",
      header: t("backupPlans.plan"),
      render: (p) => (
        <>
          <div>{p.name}</div>
          <div className="mutedText">
            {p.customer_name} · {p.pve_cluster_name}
          </div>
        </>
      ),
    },
    {
      key: "what",
      header: t("backupPlans.what"),
      render: (p) => (
        <>
          <div>{selectionSummary(p, t)}</div>
          <div className="mutedText">{t("backupPlans.coveredCount", { count: p.covered_vmids.length })}</div>
        </>
      ),
    },
    {
      key: "when",
      header: t("backupPlans.whenWhere"),
      render: (p) => (
        <>
          <div>
            {p.schedule} → {p.storage}
          </div>
          <div className="mutedText">
            {p.datastore_name}
            {p.namespace ? ` / ${p.namespace}` : ""} · {retentionSummary(p, t)}
          </div>
        </>
      ),
    },
    {
      key: "drift",
      header: t("backupPlans.drift"),
      render: (p) => (
        <ul className={styles.list}>
          {p.check_error && <li className="mutedText">{t("backupPlans.checkFailed", { error: p.check_error })}</li>}
          {p.jobs.filter((j) => j.drift_state).map((j) => (
            <li key={j.kind}>
              <strong>{t(`backupPlans.job.${j.kind}`)}</strong>: {t(`backupPlans.driftState.${j.drift_state}`)}
              {j.drift.length > 0 && <DiffTable rows={j.drift} />}
              {isAdmin && (
                <>
                  <button type="button" className="button buttonGhost" onClick={() => drift.mutate({ plan: p, kind: j.kind, how: "restore" })}>
                    {t("backupPlans.restore")}
                  </button>
                  {j.drift_state !== "missing" && (
                    <button type="button" className="button buttonGhost" onClick={() => drift.mutate({ plan: p, kind: j.kind, how: "adopt" })}>
                      {t("backupPlans.adoptChange")}
                    </button>
                  )}
                </>
              )}
            </li>
          ))}
          {p.status !== "drift" && !p.check_error && <li className="mutedText">—</li>}
        </ul>
      ),
    },
    {
      key: "actions",
      header: t("common.actions"),
      render: (p) => (
        <>
          <button type="button" className="button buttonGhost" onClick={() => setPreviewing(p)}>
            {isAdmin ? t("backupPlans.previewApply") : t("backupPlans.preview")}
          </button>
          {isAdmin && (
            <>
              <button type="button" className="button buttonGhost" onClick={() => setEditing(p)}>{t("common.edit")}</button>
              <button type="button" className="button buttonGhost" onClick={() => { setRemoveJobs(false); setDeleting(p); }}>
                {t("common.delete")}
              </button>
            </>
          )}
        </>
      ),
    },
  ];

  return (
    <div>
      <PageHeader title={t("backupPlans.title")} />
      <p className="panelIntro">{t("backupPlans.intro")}</p>
      {error && <InlineAlert>{error}</InlineAlert>}
      <QueryState query={query}>
        {(plans) => (
          <Panel
            testId="backup-plans-list"
            padded={false}
            actions={
              isAdmin ? (
                <>
                  <button type="button" className="button buttonGhost" onClick={() => setAdopting(true)}>{t("backupPlans.adoptButton")}</button>
                  <button type="button" className="button buttonPrimary" onClick={() => setEditing("new")}>{t("backupPlans.createButton")}</button>
                </>
              ) : undefined
            }
          >
            {plans.length === 0 ? (
              <EmptyState title={t("backupPlans.none")} description={t("backupPlans.noneHint")} />
            ) : (
              <DataTable columns={columns} rows={plans} rowKey={(p) => p.id} />
            )}
          </Panel>
        )}
      </QueryState>
      {editing && <PlanForm plan={editing === "new" ? null : editing} onClose={() => setEditing(null)} />}
      {previewing && <PreviewDialog plan={previewing} isAdmin={isAdmin} onClose={() => setPreviewing(null)} />}
      {adopting && <AdoptDialog onClose={() => setAdopting(false)} />}
      {deleting && (
        <Modal open title={t("backupPlans.deleteTitle", { name: deleting.name })} onClose={() => setDeleting(null)}>
          <p className="panelIntro">{t("backupPlans.deleteIntro")}</p>
          <label className="label">
            <input type="checkbox" checked={removeJobs} onChange={(e) => setRemoveJobs(e.target.checked)} />{" "}
            {t("backupPlans.deleteJobsToo")}
          </label>
          <div className="formActions">
            <button type="button" className="button buttonGhost" onClick={() => setDeleting(null)}>{t("common.cancel")}</button>
            <button type="button" className="button buttonDanger" disabled={remove.isPending} onClick={() => remove.mutate(deleting)}>
              {t("common.delete")}
            </button>
          </div>
        </Modal>
      )}
    </div>
  );
}
