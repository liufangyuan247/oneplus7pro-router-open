export type Reading = {
  value: number | null;
  raw?: string;
  rawUnit?: string;
  unit: string;
  status: string;
  source: string;
  sampledAt: number;
  reason?: string;
  filtered?: boolean;
};
export type UFSField = Reading & {
  code: number | null;
  label: string;
  severity: string;
  used: { low: number; high: number } | null;
  remaining: { low: number; high: number } | null;
  exceeded: boolean;
  lastValid?: UFSField;
  firstSeenAt?: number;
};
export type HardwareEvent = {
  id: string;
  rule: string;
  device: string;
  kind: string;
  severity: string;
  title: string;
  firstAt: number;
  lastAt: number;
  recoveredAt: number | null;
  occurrences: number;
  peak: number | null;
  episodeId: string;
  detailState: string;
  detailComplete: boolean;
  evidence: {
    source: string;
    role?: string;
    observedValue?: number;
    previousValue?: number;
    threshold?: number;
    reason?: string;
    hostWriteBytes?: number;
    hostWriteAt?: number;
  };
};
export type HardwareSummary = {
  enabled: boolean;
  status: string;
  at: number;
  since: number;
  timezone: string;
  ufs: {
    at: number;
    controller: string;
    status: string;
    fields: Record<string, UFSField>;
  } | null;
  ufsBaseline?: Record<string, UFSField>;
  rules?: Record<string, number>;
  current: Record<string, Reading>;
  capacities: Record<string, Reading> | null;
  writes: {
    today: number | null;
    sevenDayDailyMean: number | null;
    thirtyDays: number | null;
    total: number | null;
    unassigned: number | null;
    scope: string;
    status: string;
    observedDays?: number;
  } | null;
  storage: {
    status: string;
    reason?: string;
    lastCommitAt: number;
    bytes: number;
    budgetBytes: number;
    droppedSamples: number;
  };
  unknownItems: number;
  activeAlerts: number;
  events: HardwareEvent[];
  capabilities: Record<string, string> | null;
  statistics: {
    since: number;
    observedMs: number;
    missingMs: number;
    cpuHotMs: number;
    batteryHotMs: number;
    systemBoots: number;
    backendStarts: number;
    usbReconnects: number;
    longestUptimeSeconds: number;
    systemUptimeSeconds: number;
    observedDischargeMah: number;
    equivalentCycles: number | null;
    cycleMethod: string;
    coverage: number;
  };
  backendUptimeSeconds: number;
  version: string;
};
export type Bucket = {
  at: number;
  resolution: number;
  min: number;
  max: number;
  sum: number;
  count: number;
  coverageMs: number;
  last: number;
  lastAt: number;
};
export type HardwareSeries = {
  id: string;
  group: string;
  unit: string;
  rawUnit: string;
  source: string;
  points: Bucket[];
};
export type HardwareHistory = {
  from: number;
  to: number;
  resolution: number;
  timezone: string;
  series: HardwareSeries[];
  events: HardwareEvent[];
  status: string;
  gaps: string;
};
export type EventPage = { events: HardwareEvent[]; next: string };
export type EventDetail = {
  event: HardwareEvent;
  points: {
    at: number;
    values: number[];
    availability: number[];
    filtered: number;
    cpuSource?: string;
  }[];
  metrics: { id: string; unit: string; source: string }[];
};
