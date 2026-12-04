import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { ApiError } from "../api/client";
import { pveClustersApi } from "../api/resources";
import type { PveClusterOut, TokenAutoExtendCheckOut } from "../api/types";
import { formatHeartbeat } from "./ConnectionOnboarding";
import { InlineAlert } from "./InlineAlert";
import { Panel } from "./Panel";
import { StatusBadge } from "./StatusBadge";
import styles from "./ConnectionOnboarding.module.css";

function commandsFrom(error: unknown): string[] {
  if (!(error instanceof ApiError)) return [];
  const details = error.details as { setup_commands?: unknown } | undefined;
  return Array.isArray(details?.setup_commands) ? (details.setup_commands as string[]) : [];
}

/** ADR 0037 §5: RESURGAM extends its own PVE API token. Off by default; the
 * check shows what is missing and the pveum commands that set it up. */
export function TokenAutoExtendPanel({
  cluster,
  queryKey,
  className,
}: {
  cluster: PveClusterOut;
  queryKey: readonly unknown[];
  className?: string;
}) {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const [check, setCheck] = useState<TokenAutoExtendCheckOut | null>(null);
  const [error, setError] = useState<{ message: string; commands: string[] } | null>(null);
  const enabled = cluster.api_token_auto_extend === true;

  const checkMutation = useMutation({
    mutationFn: () => pveClustersApi.checkTokenAutoExtend(cluster.id),
    onSuccess: (result) => {
      setError(null);
      setCheck(result);
      queryClient.invalidateQueries({ queryKey });
    },
    onError: (err) => setError({ message: err instanceof ApiError ? err.message : t("common.loadError"), commands: [] }),
  });

  const setMutation = useMutation({
    mutationFn: (next: boolean) => pveClustersApi.setTokenAutoExtend(cluster.id, next),
    onSuccess: () => {
      setError(null);
      setCheck(null);
      queryClient.invalidateQueries({ queryKey });
    },
    onError: (err) =>
      setError({ message: err instanceof ApiError ? err.message : t("common.loadError"), commands: commandsFrom(err) }),
  });

  const commands = error?.commands.length ? error.commands : check && !check.ready ? check.setup_commands : [];
  const lastCheck = formatHeartbeat(cluster.api_token_auto_extend_checked_at, i18n.language);

  return (
    <Panel
      title={t("tokenAutoExtend.title")}
      className={className}
      actions={
        <StatusBadge
          tone={enabled ? (cluster.api_token_auto_extend_error ? "warning" : "ok") : "unknown"}
          label={enabled ? t("tokenAutoExtend.on") : t("tokenAutoExtend.off")}
        />
      }
    >
      <p className="panelIntro">{t("tokenAutoExtend.intro")}</p>
      {enabled && lastCheck && <p className="mutedText">{t("tokenAutoExtend.lastCheck", { time: lastCheck })}</p>}
      {enabled && cluster.api_token_auto_extend_error && (
        <InlineAlert>{cluster.api_token_auto_extend_error}</InlineAlert>
      )}
      {check && (
        <InlineAlert tone={check.ready ? "success" : "info"}>
          {check.message}
          {check.ready && check.max_lifetime_seconds
            ? ` ${t("tokenAutoExtend.maxLifetime", { days: Math.floor(check.max_lifetime_seconds / 86400) })}`
            : ""}
        </InlineAlert>
      )}
      {error && <InlineAlert>{error.message}</InlineAlert>}
      {commands.length > 0 && (
        <>
          <p className="label">{t("tokenAutoExtend.setupCommands")}</p>
          <pre className={styles.commands}>{commands.join("\n")}</pre>
          <p className="mutedText">{t("tokenAutoExtend.setupHint")}</p>
        </>
      )}
      <div className="formActions">
        <button
          type="button"
          className="button"
          onClick={() => checkMutation.mutate()}
          disabled={checkMutation.isPending || setMutation.isPending}
        >
          {t("tokenAutoExtend.check")}
        </button>
        <button
          type="button"
          className="button"
          onClick={() => setMutation.mutate(!enabled)}
          disabled={checkMutation.isPending || setMutation.isPending}
        >
          {enabled ? t("tokenAutoExtend.turnOff") : t("tokenAutoExtend.turnOn")}
        </button>
      </div>
    </Panel>
  );
}
