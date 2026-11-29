import { useTranslation } from "react-i18next";

import type { ChangeRateDayOut } from "../api/types";
import { formatBytes } from "../lib/formatBytes";
import styles from "./ChangeRateModal.module.css";

const WIDTH = 720;
const HEIGHT = 192;
const PAD_LEFT = 56;
const PAD_BOTTOM = 18;

/** Daily bars: changed data (light) behind added data (solid); a small mark
 * under a day with a backup whose changed data isn't counted. */
export function ChangeRateChart({ days }: { days: ChangeRateDayOut[] }) {
  const { t } = useTranslation();
  const max = Math.max(1, ...days.map((d) => Math.max(d.changed_bytes, d.added_bytes)));
  const plotW = WIDTH - PAD_LEFT;
  const plotH = HEIGHT - PAD_BOTTOM;
  const slot = plotW / Math.max(days.length, 1);
  const barW = Math.max(1, slot * 0.7);
  const y = (v: number) => plotH - (v / max) * (plotH - 8);
  const labelEvery = Math.ceil(days.length / 8);

  return (
    <svg
      className={styles.chart}
      viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
      preserveAspectRatio="none"
      role="img"
      aria-label={t("changeRate.chartLabel")}
    >
      {[0, 0.5, 1].map((f) => (
        <g key={f}>
          <line className={styles.gridLine} x1={PAD_LEFT} x2={WIDTH} y1={y(max * f)} y2={y(max * f)} />
          <text className={styles.axisLabel} x={PAD_LEFT - 6} y={y(max * f) + 3} textAnchor="end">
            {formatBytes(Math.round(max * f))}
          </text>
        </g>
      ))}
      {days.map((d, i) => {
        const x = PAD_LEFT + i * slot + (slot - barW) / 2;
        const title = t("changeRate.dayTooltip", {
          day: new Date(`${d.day}T00:00:00Z`).toLocaleDateString(),
          changed: formatBytes(d.changed_bytes),
          added: formatBytes(d.added_bytes),
          count: d.snapshots,
        });
        return (
          <g key={d.day}>
            <title>{title}</title>
            <rect className={styles.barChanged} x={x} width={barW} y={y(d.changed_bytes)} height={plotH - y(d.changed_bytes)} />
            <rect className={styles.barAdded} x={x} width={barW} y={y(d.added_bytes)} height={plotH - y(d.added_bytes)} />
            {d.not_counted > 0 && <rect className={styles.notCounted} x={x} width={barW} y={plotH + 2} height={3} />}
            {i % labelEvery === 0 && (
              <text className={styles.axisLabel} x={x + barW / 2} y={HEIGHT - 2} textAnchor="middle">
                {d.day.slice(5)}
              </text>
            )}
          </g>
        );
      })}
    </svg>
  );
}
