import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError } from "../api/client";
import { notificationChannelsApi } from "../api/resources";
import type {
  AlarmMinSeverity,
  ChannelTargetIn,
  NotificationChannelKind,
  NotificationChannelOut,
  TestNotificationChannelResponse,
} from "../api/types";
import { useAuth } from "../contexts/AuthContext";
import { ConfirmActionDialog } from "./ConfirmActionDialog";
import { DataTable, type DataTableColumn } from "./DataTable";
import { InlineAlert } from "./InlineAlert";
import { Modal } from "./Modal";
import { Panel } from "./Panel";
import styles from "./NotificationChannelsPanel.module.css";
import { StatusBadge } from "./StatusBadge";

const KINDS: NotificationChannelKind[] = ["teams", "slack", "ntfy", "gotify", "webhook"];
const formatTime = (value: string | null) => (value ? new Date(value).toLocaleString() : "—");

interface FormState {
  name: string;
  kind: NotificationChannelKind;
  enabled: boolean;
  minSeverity: AlarmMinSeverity;
  notifyResolved: boolean;
  reminderHours: string;
  // Target fields: never loaded from the server (stored encrypted). Left
  // empty while editing = keep the stored target.
  url: string;
  signingSecret: string;
  serverUrl: string;
  topic: string;
  token: string;
}

const EMPTY_FORM: FormState = {
  name: "",
  kind: "teams",
  enabled: true,
  minSeverity: "warning",
  notifyResolved: true,
  reminderHours: "",
  url: "",
  signingSecret: "",
  serverUrl: "",
  topic: "",
  token: "",
};

/** The target fields a kind uses, in the shape the API expects; null when
 * nothing was entered (an edit then keeps the stored target). */
export function targetFromForm(form: FormState): ChannelTargetIn | null {
  const v = (s: string) => (s.trim() === "" ? null : s.trim());
  if (form.kind === "ntfy") {
    if (!v(form.topic) && !v(form.serverUrl) && !v(form.token)) return null;
    return { server_url: v(form.serverUrl), topic: v(form.topic), token: v(form.token) };
  }
  if (form.kind === "gotify") {
    if (!v(form.serverUrl) && !v(form.token)) return null;
    return { server_url: v(form.serverUrl), token: v(form.token) };
  }
  if (!v(form.url) && !v(form.signingSecret)) return null;
  return form.kind === "webhook" ? { url: v(form.url), signing_secret: v(form.signingSecret) } : { url: v(form.url) };
}

/** Chat/webhook channels for one customer's alarms (`customerId`) or, with
 * `customerId` null, platform channels that receive every alarm (ADR
 * 0038). Customer channels are editable by a platform admin or that
 * customer's customer admin -- the latter only to public HTTPS targets,
 * enforced by the backend. */
export function NotificationChannelsPanel({ customerId }: { customerId: string | null }) {
  const { t } = useTranslation();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const queryKey = ["notification-channels", customerId ?? "platform"];
  const query = useQuery({ queryKey, queryFn: () => notificationChannelsApi.list(customerId) });

  const isPlatformAdmin = user?.assignments.some((a) => a.role === "platform_admin") ?? false;
  const canEdit =
    isPlatformAdmin ||
    (customerId !== null &&
      (user?.assignments.some((a) => a.role === "customer_admin" && a.scope_id === customerId) ?? false));

  const [editing, setEditing] = useState<NotificationChannelOut | "new" | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [formError, setFormError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<NotificationChannelOut | null>(null);
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string } | null>(null);

  const errorText = (err: unknown) => (err instanceof ApiError ? err.message : t("common.loadError"));
  const kindLabel = (kind: NotificationChannelKind) => t(`notificationChannels.kind_${kind}`);
  const set = <K extends keyof FormState>(key: K, value: FormState[K]) => setForm((f) => ({ ...f, [key]: value }));

  const openNew = () => {
    setForm(EMPTY_FORM);
    setFormError(null);
    setEditing("new");
  };
  const openEdit = (channel: NotificationChannelOut) => {
    setForm({
      ...EMPTY_FORM,
      name: channel.name,
      kind: channel.kind,
      enabled: channel.enabled,
      minSeverity: channel.min_severity,
      notifyResolved: channel.notify_resolved,
      reminderHours: channel.reminder_hours === null ? "" : String(channel.reminder_hours),
    });
    setFormError(null);
    setEditing(channel);
  };

  const refresh = () => queryClient.invalidateQueries({ queryKey });

  const saveMutation = useMutation({
    mutationFn: () => {
      const target = targetFromForm(form);
      const common = {
        name: form.name.trim(),
        enabled: form.enabled,
        min_severity: form.minSeverity,
        notify_resolved: form.notifyResolved,
        reminder_hours: form.reminderHours.trim() === "" ? null : Number(form.reminderHours),
      };
      if (editing === "new") {
        return notificationChannelsApi.create({
          ...common,
          customer_id: customerId,
          kind: form.kind,
          target: target ?? {},
        });
      }
      return notificationChannelsApi.update((editing as NotificationChannelOut).id, {
        ...common,
        ...(target ? { target } : {}),
      });
    },
    onSuccess: () => {
      setEditing(null);
      setMessage({ tone: "success", text: t("notificationChannels.saved") });
      refresh();
    },
    onError: (err) => setFormError(errorText(err)),
  });

  const showTestResult = (result: TestNotificationChannelResponse) =>
    setMessage(
      result.sent
        ? { tone: "success", text: t("notificationChannels.testSent") }
        : { tone: "danger", text: t("notificationChannels.testFailed", { error: result.error ?? "" }) },
    );

  const testMutation = useMutation({
    mutationFn: ({ id, target }: { id: string; target?: ChannelTargetIn }) =>
      notificationChannelsApi.sendTest(id, target),
    onSuccess: (result) => showTestResult(result),
    onError: (err) => setMessage({ tone: "danger", text: errorText(err) }),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => notificationChannelsApi.remove(id),
    onSuccess: () => {
      setDeleting(null);
      refresh();
    },
    onError: (err) => {
      setDeleting(null);
      setMessage({ tone: "danger", text: errorText(err) });
    },
  });

  const columns: DataTableColumn<NotificationChannelOut>[] = [
    { key: "name", header: t("notificationChannels.name"), render: (c) => c.name, sortValue: (c) => c.name.toLowerCase() },
    { key: "kind", header: t("notificationChannels.kind"), render: (c) => kindLabel(c.kind), sortValue: (c) => c.kind },
    {
      key: "target",
      header: t("notificationChannels.target"),
      render: (c) => (
        <span title={c.url_policy === "public_only" ? t("notificationChannels.publicOnlyHint") : undefined}>
          {c.target_display}
          {c.url_policy === "public_only" && <span className="mutedText"> · {t("notificationChannels.publicOnly")}</span>}
        </span>
      ),
    },
    {
      key: "status",
      header: t("common.status"),
      render: (c) => (
        <StatusBadge
          tone={!c.enabled ? "unknown" : c.last_error || !c.has_target ? "danger" : "ok"}
          label={
            !c.enabled
              ? t("common.statusDisabled")
              : c.last_error || !c.has_target
                ? t("notificationChannels.statusFailing")
                : t("common.statusActive")
          }
        />
      ),
    },
    {
      key: "alarms",
      header: t("notificationChannels.openAlarms"),
      render: (c) =>
        t("notificationChannels.openAlarmsValue", { open: c.open_alarm_count, notified: c.notified_alarm_count }),
    },
    { key: "lastSent", header: t("notificationChannels.lastSent"), render: (c) => formatTime(c.last_sent_at) },
  ];
  if (canEdit) {
    columns.push({
      key: "actions",
      header: "",
      render: (c) => (
        <div className={styles.rowActions}>
          <button
            type="button"
            className="button buttonGhost"
            onClick={() => testMutation.mutate({ id: c.id })}
            disabled={testMutation.isPending || !c.has_target}
          >
            {t("notificationChannels.sendTest")}
          </button>
          <button type="button" className="button buttonGhost" onClick={() => openEdit(c)}>
            {t("common.edit")}
          </button>
          <button type="button" className="button buttonGhost buttonDanger" onClick={() => setDeleting(c)}>
            {t("common.delete")}
          </button>
        </div>
      ),
    });
  }

  const channels = query.data ?? [];
  const failing = channels.filter((c) => c.enabled && c.last_error);
  const isNew = editing === "new";
  const editTarget = targetFromForm(form);
  const formId = customerId ?? "platform";

  return (
    <Panel
      testId={customerId ? "notification-channels" : "platform-notification-channels"}
      title={customerId ? t("notificationChannels.title") : t("notificationChannels.platformTitle")}
      actions={
        canEdit && (
          <button type="button" className="button buttonPrimary" onClick={openNew}>
            {t("notificationChannels.add")}
          </button>
        )
      }
    >
      <p className="panelIntro">
        {customerId ? t("notificationChannels.intro") : t("notificationChannels.platformIntro")}
      </p>
      {query.isError && <InlineAlert>{errorText(query.error)}</InlineAlert>}
      {message && <InlineAlert tone={message.tone === "success" ? "success" : undefined}>{message.text}</InlineAlert>}
      {failing.map((c) => (
        <InlineAlert key={c.id}>{t("notificationChannels.lastError", { name: c.name, error: c.last_error })}</InlineAlert>
      ))}
      {query.data &&
        (channels.length === 0 ? (
          <p className="mutedText">{t("notificationChannels.empty")}</p>
        ) : (
          <DataTable columns={columns} rows={channels} rowKey={(c) => c.id} />
        ))}

      <Modal
        open={editing !== null}
        title={isNew ? t("notificationChannels.addTitle") : t("notificationChannels.editTitle")}
        onClose={() => setEditing(null)}
      >
        {formError && <InlineAlert>{formError}</InlineAlert>}
        <div className="formGrid">
          <div className="field">
            <label className="label" htmlFor={`nc-name-${formId}`}>
              {t("notificationChannels.name")}
            </label>
            <input
              id={`nc-name-${formId}`}
              className="input"
              value={form.name}
              maxLength={100}
              placeholder={t("notificationChannels.namePlaceholder")}
              onChange={(e) => set("name", e.target.value)}
            />
          </div>
          <div className="field">
            <label className="label" htmlFor={`nc-kind-${formId}`}>
              {t("notificationChannels.kind")}
            </label>
            <select
              id={`nc-kind-${formId}`}
              className="select"
              value={form.kind}
              disabled={!isNew}
              onChange={(e) => set("kind", e.target.value as NotificationChannelKind)}
            >
              {KINDS.map((kind) => (
                <option key={kind} value={kind}>
                  {kindLabel(kind)}
                </option>
              ))}
            </select>
            <span className="mutedText">{t(`notificationChannels.kindHint_${form.kind}`)}</span>
          </div>

          {!isNew && <p className="mutedText">{t("notificationChannels.targetKeepHint")}</p>}
          {!isPlatformAdmin && <p className="mutedText">{t("notificationChannels.publicOnlyHint")}</p>}

          {(form.kind === "teams" || form.kind === "slack" || form.kind === "webhook") && (
            <div className="field">
              <label className="label" htmlFor={`nc-url-${formId}`}>
                {t("notificationChannels.url")}
              </label>
              <input
                id={`nc-url-${formId}`}
                className="input"
                type="password"
                autoComplete="off"
                value={form.url}
                placeholder="https://"
                onChange={(e) => set("url", e.target.value)}
              />
              <span className="mutedText">{t("notificationChannels.urlSecretHint")}</span>
            </div>
          )}
          {form.kind === "webhook" && (
            <div className="field">
              <label className="label" htmlFor={`nc-signing-${formId}`}>
                {t("notificationChannels.signingSecret")}
              </label>
              <input
                id={`nc-signing-${formId}`}
                className="input"
                type="password"
                autoComplete="off"
                value={form.signingSecret}
                onChange={(e) => set("signingSecret", e.target.value)}
              />
              <span className="mutedText">{t("notificationChannels.signingSecretHint")}</span>
            </div>
          )}
          {(form.kind === "ntfy" || form.kind === "gotify") && (
            <div className="field">
              <label className="label" htmlFor={`nc-server-${formId}`}>
                {t("notificationChannels.serverUrl")}
              </label>
              <input
                id={`nc-server-${formId}`}
                className="input"
                value={form.serverUrl}
                placeholder={form.kind === "ntfy" ? "https://ntfy.sh" : "https://gotify.example.com"}
                onChange={(e) => set("serverUrl", e.target.value)}
              />
            </div>
          )}
          {form.kind === "ntfy" && (
            <div className="field">
              <label className="label" htmlFor={`nc-topic-${formId}`}>
                {t("notificationChannels.topic")}
              </label>
              <input
                id={`nc-topic-${formId}`}
                className="input"
                type="password"
                autoComplete="off"
                value={form.topic}
                onChange={(e) => set("topic", e.target.value)}
              />
              <span className="mutedText">{t("notificationChannels.topicHint")}</span>
            </div>
          )}
          {(form.kind === "ntfy" || form.kind === "gotify") && (
            <div className="field">
              <label className="label" htmlFor={`nc-token-${formId}`}>
                {form.kind === "ntfy" ? t("notificationChannels.ntfyToken") : t("notificationChannels.gotifyToken")}
              </label>
              <input
                id={`nc-token-${formId}`}
                className="input"
                type="password"
                autoComplete="off"
                value={form.token}
                onChange={(e) => set("token", e.target.value)}
              />
            </div>
          )}

          <div className="field">
            <label className="label" htmlFor={`nc-severity-${formId}`}>
              {t("notificationChannels.minSeverity")}
            </label>
            <select
              id={`nc-severity-${formId}`}
              className="select"
              value={form.minSeverity}
              onChange={(e) => set("minSeverity", e.target.value as AlarmMinSeverity)}
            >
              <option value="warning">{t("alertMailer.severityWarning")}</option>
              <option value="critical">{t("alertMailer.severityCritical")}</option>
            </select>
          </div>
          <div className="field">
            <label className="label" htmlFor={`nc-reminder-${formId}`}>
              {t("alertMailer.reminder")}
            </label>
            <input
              id={`nc-reminder-${formId}`}
              type="number"
              min={1}
              max={720}
              className="input"
              value={form.reminderHours}
              placeholder={t("alertMailer.reminderOff")}
              onChange={(e) => set("reminderHours", e.target.value)}
            />
          </div>
          <div className="field">
            <label className="checkboxField">
              <input
                type="checkbox"
                checked={form.notifyResolved}
                onChange={(e) => set("notifyResolved", e.target.checked)}
              />{" "}
              {t("notificationChannels.notifyResolved")}
            </label>
          </div>
          <div className="field">
            <label className="checkboxField">
              <input type="checkbox" checked={form.enabled} onChange={(e) => set("enabled", e.target.checked)} />{" "}
              {t("notificationChannels.enabled")}
            </label>
          </div>
        </div>
        <div className="formActions">
          <button type="button" className="button" onClick={() => setEditing(null)} disabled={saveMutation.isPending}>
            {t("common.cancel")}
          </button>
          {!isNew && editTarget && (
            <button
              type="button"
              className="button"
              disabled={testMutation.isPending}
              onClick={() =>
                testMutation.mutate(
                  { id: (editing as NotificationChannelOut).id, target: editTarget },
                  { onSuccess: (result) => setFormError(result.sent ? null : result.error) },
                )
              }
            >
              {t("notificationChannels.testEntered")}
            </button>
          )}
          <button
            type="button"
            className="button buttonPrimary"
            onClick={() => saveMutation.mutate()}
            disabled={saveMutation.isPending || form.name.trim() === "" || (isNew && !editTarget)}
          >
            {t("common.save")}
          </button>
        </div>
      </Modal>

      <ConfirmActionDialog
        open={deleting !== null}
        title={t("notificationChannels.deleteTitle")}
        body={t("notificationChannels.deleteBody", { name: deleting?.name ?? "" })}
        confirmLabel={t("common.delete")}
        danger
        onConfirm={() => deleting && deleteMutation.mutate(deleting.id)}
        onCancel={() => setDeleting(null)}
      />
    </Panel>
  );
}
