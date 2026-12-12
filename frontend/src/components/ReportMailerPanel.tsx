import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError } from "../api/client";
import { reportMailerApi } from "../api/resources";
import type { ReportFrequency, ReportMailerSettingsOut, SendReportNowResponse } from "../api/types";
import { useAuth } from "../contexts/AuthContext";
import { splitRecipients } from "./AlertMailerPanel";
import { InlineAlert } from "./InlineAlert";
import { Panel } from "./Panel";
import { StatusBadge } from "./StatusBadge";

const formatTime = (value: string | null) => (value ? new Date(value).toLocaleString() : "—");
const formatDate = (value: string | null) => (value ? new Date(`${value}T00:00:00`).toLocaleDateString() : "—");

const SEND_DAYS = Array.from({ length: 28 }, (_, i) => i + 1);

/** Per-customer report mailer (ADR 0039): the Recovery Evidence PDF of
 * the previous month or quarter, generated, archived and mailed on a set
 * day. Switching it on starts with the next period; "Send now" mails the
 * current one right away. Editable by a platform admin or the customer's
 * own customer admin, same rule as the backend. */
export function ReportMailerPanel({ customerId }: { customerId: string }) {
  const { t } = useTranslation();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const queryKey = ["report-mailer", customerId];
  const query = useQuery({ queryKey, queryFn: () => reportMailerApi.get(customerId) });

  const canEdit =
    user?.assignments.some(
      (a) => a.role === "platform_admin" || (a.role === "customer_admin" && a.scope_id === customerId),
    ) ?? false;

  const [editing, setEditing] = useState(false);
  const [enabled, setEnabled] = useState(false);
  const [recipientsText, setRecipientsText] = useState("");
  const [frequency, setFrequency] = useState<ReportFrequency>("monthly");
  const [sendDay, setSendDay] = useState(1);
  const [framework, setFramework] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [sendResult, setSendResult] = useState<SendReportNowResponse | null>(null);

  const startEditing = (data: ReportMailerSettingsOut) => {
    setEnabled(data.enabled);
    setRecipientsText(data.recipients.join("\n"));
    setFrequency(data.frequency);
    setSendDay(data.send_day);
    setFramework(data.framework);
    setError(null);
    setSaved(false);
    setSendResult(null);
    setEditing(true);
  };

  const errorText = (err: unknown) => (err instanceof ApiError ? err.message : t("common.loadError"));

  const saveMutation = useMutation({
    mutationFn: () =>
      reportMailerApi.update(customerId, {
        enabled,
        recipients: splitRecipients(recipientsText),
        frequency,
        send_day: sendDay,
        framework,
      }),
    onSuccess: (data) => {
      queryClient.setQueryData(queryKey, data);
      queryClient.invalidateQueries({ queryKey: ["notification-settings", customerId] });
      setError(null);
      setEditing(false);
      setSaved(true);
    },
    onError: (err) => setError(errorText(err)),
  });

  const sendMutation = useMutation({
    mutationFn: (recipients: string[] | undefined) => reportMailerApi.sendNow(customerId, recipients),
    onSuccess: (data) => {
      setError(null);
      setSendResult(data);
      queryClient.invalidateQueries({ queryKey: ["recovery-evidence-history", customerId] });
    },
    onError: (err) => {
      setSendResult(null);
      setError(errorText(err));
    },
  });

  const data = query.data;
  const frequencyLabel = (value: ReportFrequency) =>
    value === "quarterly" ? t("reportMailer.frequencyQuarterly") : t("reportMailer.frequencyMonthly");

  return (
    <Panel
      testId="report-mailer"
      title={t("reportMailer.title")}
      actions={
        data &&
        canEdit &&
        !editing && (
          <>
            {data.recipients.length > 0 && (
              <button
                type="button"
                className="button"
                onClick={() => sendMutation.mutate(undefined)}
                disabled={sendMutation.isPending}
              >
                {sendMutation.isPending ? t("reportMailer.sending") : t("reportMailer.sendNow")}
              </button>
            )}
            <button type="button" className="button buttonPrimary" onClick={() => startEditing(data)}>
              {t("common.edit")}
            </button>
          </>
        )
      }
    >
      <p className="panelIntro">{t("reportMailer.intro")}</p>

      {error && <InlineAlert>{error}</InlineAlert>}
      {saved && !editing && <InlineAlert tone="success">{t("reportMailer.saved")}</InlineAlert>}
      {sendResult &&
        (sendResult.sent ? (
          <InlineAlert tone="success">
            {t(sendResult.attached ? "reportMailer.sent" : "reportMailer.sentLinked", {
              recipients: sendResult.recipients.join(", "),
              from: formatDate(sendResult.date_from),
              to: formatDate(sendResult.date_to),
            })}
          </InlineAlert>
        ) : (
          <InlineAlert>{t("reportMailer.sendFailed", { error: sendResult.error ?? "" })}</InlineAlert>
        ))}

      {data && !editing && (
        <>
          {data.enabled && data.last_error && (
            <InlineAlert>{t("reportMailer.lastError", { error: data.last_error })}</InlineAlert>
          )}
          <dl className="detailGrid">
            <dt>{t("common.status")}</dt>
            <dd>
              <StatusBadge
                tone={data.enabled ? (data.last_error ? "danger" : "ok") : "unknown"}
                label={data.enabled ? t("common.statusActive") : t("common.statusDisabled")}
              />
            </dd>
            <dt>{t("reportMailer.recipients")}</dt>
            <dd>{data.recipients.length > 0 ? data.recipients.join(", ") : t("customers.notificationNoEmail")}</dd>
            <dt>{t("reportMailer.schedule")}</dt>
            <dd>
              {t("reportMailer.scheduleValue", { frequency: frequencyLabel(data.frequency), day: data.send_day })}
              {data.framework && ` · ${t("reportMailer.frameworkShort")}`}
            </dd>
            {data.enabled && (
              <>
                <dt>{t("reportMailer.next")}</dt>
                <dd>
                  {t("reportMailer.nextValue", {
                    date: formatDate(data.next_send_on),
                    from: formatDate(data.next_period_from),
                    to: formatDate(data.next_period_to),
                  })}
                </dd>
              </>
            )}
            <dt>{t("reportMailer.lastSent")}</dt>
            <dd>{formatTime(data.last_sent_at)}</dd>
          </dl>
        </>
      )}

      {editing && (
        <>
          <div className="formGrid">
            <div className="field">
              <label className="checkboxField">
                <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />{" "}
                {t("reportMailer.enable")}
              </label>
            </div>
            <div className="field">
              <label className="label" htmlFor={`report-mailer-recipients-${customerId}`}>
                {t("reportMailer.recipients")}
              </label>
              <textarea
                id={`report-mailer-recipients-${customerId}`}
                className="input"
                rows={3}
                value={recipientsText}
                placeholder="it-manager@customer.example"
                onChange={(e) => setRecipientsText(e.target.value)}
              />
              <span className="mutedText">{t("alertMailer.recipientsHint")}</span>
            </div>
            <div className="field">
              <label className="label" htmlFor={`report-mailer-frequency-${customerId}`}>
                {t("reportMailer.frequency")}
              </label>
              <select
                id={`report-mailer-frequency-${customerId}`}
                className="select"
                value={frequency}
                onChange={(e) => setFrequency(e.target.value as ReportFrequency)}
              >
                <option value="monthly">{t("reportMailer.frequencyMonthly")}</option>
                <option value="quarterly">{t("reportMailer.frequencyQuarterly")}</option>
              </select>
            </div>
            <div className="field">
              <label className="label" htmlFor={`report-mailer-day-${customerId}`}>
                {t("reportMailer.sendDay")}
              </label>
              <select
                id={`report-mailer-day-${customerId}`}
                className="select"
                value={sendDay}
                onChange={(e) => setSendDay(Number(e.target.value))}
              >
                {SEND_DAYS.map((day) => (
                  <option key={day} value={day}>
                    {day}
                  </option>
                ))}
              </select>
              <span className="mutedText">{t("reportMailer.sendDayHint")}</span>
            </div>
            <div className="field">
              <label className="checkboxField">
                <input type="checkbox" checked={framework} onChange={(e) => setFramework(e.target.checked)} />{" "}
                {t("reportMailer.framework")}
              </label>
            </div>
          </div>
          <p className="mutedText">{t("reportMailer.firstMailHint")}</p>
          <div className="formActions">
            <button type="button" className="button" onClick={() => setEditing(false)} disabled={saveMutation.isPending}>
              {t("common.cancel")}
            </button>
            <button
              type="button"
              className="button"
              onClick={() => sendMutation.mutate(splitRecipients(recipientsText))}
              disabled={sendMutation.isPending || splitRecipients(recipientsText).length === 0}
            >
              {sendMutation.isPending ? t("reportMailer.sending") : t("reportMailer.sendNow")}
            </button>
            <button
              type="button"
              className="button buttonPrimary"
              onClick={() => saveMutation.mutate()}
              disabled={saveMutation.isPending}
            >
              {t("common.save")}
            </button>
          </div>
        </>
      )}
    </Panel>
  );
}
