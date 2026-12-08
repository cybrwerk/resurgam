import { useTranslation } from "react-i18next";

import { InlineAlert } from "./InlineAlert";

/** "Remove the previous template after a successful build" (0.3.4 live test:
 * a rebuild used to leave the old template behind on PVE). Only shown when the
 * cluster already has a template of this kind. */
export function ReplacePreviousTemplate({
  previousVmid,
  checked,
  onChange,
  id,
}: {
  previousVmid: number | null;
  checked: boolean;
  onChange: (checked: boolean) => void;
  id: string;
}) {
  const { t } = useTranslation();
  if (previousVmid === null) return null;
  return (
    <div className="field">
      <label className="checkboxField" htmlFor={id}>
        <input id={id} type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} />{" "}
        {t("templateReplace.label", { vmid: previousVmid })}
      </label>
      <p className="mutedText">{t("templateReplace.hint")}</p>
    </div>
  );
}

interface PreviousTemplateResult {
  previous_vmid: number;
  removed: boolean;
  reason: string;
  detail: string | null;
}

/** What happened to the replaced template, from the build job's result. */
export function PreviousTemplateOutcome({ result }: { result: Record<string, unknown> }) {
  const { t } = useTranslation();
  const outcome = result.previous_template as PreviousTemplateResult | undefined;
  if (!outcome) return null;
  if (outcome.removed) {
    return <InlineAlert tone="success">{t("templateReplace.removed", { vmid: outcome.previous_vmid })}</InlineAlert>;
  }
  return (
    <InlineAlert tone="info">
      {t(`templateReplace.kept.${outcome.reason}`, {
        vmid: outcome.previous_vmid,
        detail: outcome.detail ?? "",
        defaultValue: t("templateReplace.kept.failed", { vmid: outcome.previous_vmid, detail: outcome.detail ?? "" }),
      })}
    </InlineAlert>
  );
}
