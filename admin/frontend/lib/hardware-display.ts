import type { HardwareSeries } from "../app/hardware-types";

const number = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const byteUnits = ["B", "KB", "MB", "GB", "TB", "PB"];

// Display decimal byte units. Chart geometry and API/persisted values stay in bytes.
function byteScale(reference: number) {
  let index = 0;
  while (Math.abs(reference) >= 1000 && index < byteUnits.length - 1) {
    reference /= 1000;
    index++;
  }
  return { divisor: 1000 ** index, unit: byteUnits[index] };
}

export function formatHardwareBytes(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return "未提供";
  const { divisor, unit } = byteScale(value);
  return `${number.format(value / divisor)} ${unit}`;
}

export function formatHardwareValue(value: number, unit: string) {
  if (!Number.isFinite(value)) return "未提供";
  return unit === "bytes"
    ? formatHardwareBytes(value)
    : `${number.format(value)} ${unit}`.trim();
}

export function formatHardwareRange(low: number, high: number, unit: string) {
  if (!Number.isFinite(low) || !Number.isFinite(high)) return "未提供";
  if (unit !== "bytes")
    return `${number.format(low)}～${number.format(high)} ${unit}`.trim();
  if (low !== 0 && high !== 0 && byteScale(low).unit !== byteScale(high).unit)
    return `${formatHardwareBytes(low)}～${formatHardwareBytes(high)}`;
  const scale = byteScale(Math.max(Math.abs(low), Math.abs(high)));
  return `${number.format(low / scale.divisor)}～${number.format(high / scale.divisor)} ${scale.unit}`;
}

export const hardwareGroupLabels: Record<string, string> = {
  power: "供电与电池",
  temperature: "温度",
  memory: "内存",
  stability: "稳定性",
  storage: "存储写入与 UFS 档位",
};

// Keep correlated CPU measurements, but make their role explicit instead of
// putting the same CPU charts first in both the power and temperature groups.
export function splitHardwareSeries(series: HardwareSeries[], group: string) {
  const isContext = (id: string) =>
    (group === "power" && (id === "cpu_usage" || id === "cpu_temperature")) ||
    (group === "temperature" && id === "cpu_usage");
  return {
    primary: series.filter((item) => !isContext(item.id)),
    context: series.filter((item) => isContext(item.id)),
  };
}
