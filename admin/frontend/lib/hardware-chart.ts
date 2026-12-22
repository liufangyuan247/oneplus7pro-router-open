import type { Bucket } from "../app/hardware-types";

export function trendPath(
  points: Bucket[],
  from: number,
  to: number,
  low: number,
  high: number,
  resolution: number,
  stateSeries = false,
) {
  let previous: Bucket | undefined;
  return points
    .map((p) => {
      const x = 50 + (900 * (p.at - from)) / Math.max(1, to - from);
      const y =
        110 -
        (90 * (p.sum / Math.max(1, p.count) - low)) / Math.max(1, high - low);
      const gap =
        !previous ||
        p.at <= previous.at ||
        p.at - previous.at > resolution * 1500 ||
        (!stateSeries &&
          resolution > 5 &&
          previous.coverageMs < resolution * 800);
      previous = p;
      return gap
        ? `M${x.toFixed(2)},${y.toFixed(2)}`
        : stateSeries
          ? `H${x.toFixed(2)}V${y.toFixed(2)}`
          : `L${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
}
export function nearestPoint(points: Bucket[], at: number) {
  if (!points.length) return undefined;
  let lo = 0,
    hi = points.length - 1;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (points[mid].at < at) lo = mid + 1;
    else hi = mid;
  }
  return lo > 0 &&
    Math.abs(points[lo - 1].at - at) < Math.abs(points[lo].at - at)
    ? points[lo - 1]
    : points[lo];
}
