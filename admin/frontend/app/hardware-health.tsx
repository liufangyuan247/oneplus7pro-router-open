"use client";

import { memo, useEffect, useMemo, useState, type PointerEvent } from "react";
import type {
  EventDetail,
  EventPage,
  HardwareEvent,
  HardwareHistory,
  HardwareSeries,
  HardwareSummary,
  Reading,
  UFSField,
} from "./hardware-types";
import { nearestPoint, trendPath } from "../lib/hardware-chart";
import {
  formatHardwareBytes,
  formatHardwareRange,
  formatHardwareValue,
  hardwareGroupLabels,
  splitHardwareSeries,
} from "../lib/hardware-display";
import styles from "./hardware-health.module.css";

const labels: Record<string, string> = {
  host_writes: "内部 UFS 已观测写入量",
  eol_info: "备用块原码",
  life_time_estimation_a: "寿命估算 A 原码",
  life_time_estimation_b: "寿命估算 B 原码",
  gpu_temperature: "GPU 温度",
  board_temperature: "皮肤 / 主板传感器温度",
  history_busy: "数据库暂忙，稍后自动重试",
  history_open_failed_restart_required:
    "历史打开失败；修复权限或存储后重启后台，原文件保留",
  ok: "未发现已知异常",
  unknown: "数据不完整",
  critical: "严重告警",
  warning: "需要关注",
  disabled: "监控已关闭",
  available: "可用",
  starting: "正在初始化",
  unavailable: "暂无数据",
  unsupported: "设备未提供",
  permission_denied: "读取权限不足",
  invalid: "数据无效",
  stale: "数据过期",
  cpu_usage: "CPU 使用率",
  cpu_temperature: "CPU 最高温度",
  memory_available: "可用内存",
  memory_used_percent: "内存使用率",
  swap_used: "Swap 用量",
  battery_percent: "电量",
  battery_temperature: "电池温度",
  battery_voltage: "电池电压",
  battery_current: "电池电流（正值放电）",
  battery_average_current: "平均电流",
  battery_coulomb_current: "库仑计推算电流",
  charge_counter: "剩余电荷",
  usb_present: "USB 在位",
  usb_online: "USB 在线",
  usb_voltage: "实测输入电压",
  usb_current: "实测输入电流",
  usb_power: "实测输入功率",
  pd_voltage: "协商电压",
  pd_current: "协商电流上限",
  charging_enabled: "已请求充电",
  input_suspended: "输入已暂停",
  charge_paused: "保护暂停充电",
  guard_low: "保护下限",
  guard_high: "保护上限",
  guard_enabled: "已配置保护",
  guard_healthy: "保护心跳",
  full_capacity: "报告满充容量",
  design_capacity: "报告设计容量",
  hardware_cycles: "硬件报告循环数",
  history_corrupt_preserved: "数据库损坏，已保留原文件，请按维护文档恢复",
  newer_schema_preserved: "历史格式较新，已停止写入并保留文件",
  storage_budget_exhausted: "存储接近预算，已暂停写入",
  read_only: "历史目录只读",
  history_unavailable: "历史写入不可用",
  monitor_not_initialized: "监控初始化失败",
  usb_presence: "USB 状态检查",
  usb_resets: "USB Reset 事件",
  kernel_log_stream: "内核日志事件",
  thermal_throttle_evidence: "明确的热限制证据",
  all_internal_ufs_logical_units_userdata_verified:
    "内部 UFS 逻辑单元，userdata 映射已核对",
  internal_ufs_units_userdata_mapping_unconfirmed:
    "内部 UFS 逻辑单元，userdata 映射未核实",
  no_confirmed_ufs_units: "未找到可确认的内部 UFS",
};
const text = (value: string) => labels[value] || value;
const formatDate = (at: number, zone = "Asia/Shanghai") =>
  at > 0
    ? new Date(at).toLocaleString("zh-CN", { timeZone: zone, hour12: false })
    : "尚无记录";
const amount = (value: number | null | undefined) =>
  value == null
    ? "未提供"
    : value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
const bytes = formatHardwareBytes;
const duration = (ms: number) => `${(ms / 3600000).toFixed(1)} 小时`;
function reading(value: Reading | undefined) {
  if (!value || value.value == null || value.status !== "available")
    return text(value?.status || "unavailable");
  if (value.unit === "bytes") return bytes(value.value);
  return `${value.unit === "boolean" ? (value.value === 1 ? "是" : "否") : amount(value.value)} ${value.unit === "boolean" ? "" : value.unit}${value.filtered ? " · 过滤样本" : ""}`;
}

function useResource<T>(
  url: string,
  example: T | undefined,
  interval = 60000,
  scope = url,
) {
  const [resource, setResource] = useState({
    scope,
    data: example,
    error: "",
  });
  useEffect(() => {
    let stopped = false,
      controller: AbortController | undefined,
      timer: ReturnType<typeof setTimeout> | undefined,
      sequence = 0;
    const load = async () => {
      if (stopped || document.hidden) return;
      if (example !== undefined) {
        setResource({ scope, data: example, error: "" });
        return;
      }
      if (!url) return;
      controller?.abort();
      controller = new AbortController();
      const request = ++sequence;
      try {
        const response = await fetch(url, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (!response.ok)
          throw new Error(
            response.status === 401
              ? "登录已过期，请重新登录"
              : response.status === 429
                ? "历史查询繁忙，稍后自动重试"
                : "历史暂不可用，实时监控仍独立运行",
          );
        const value = (await response.json()) as T;
        if (!stopped && request === sequence) {
          setResource({ scope, data: value, error: "" });
        }
      } catch (err) {
        if (
          !stopped &&
          request === sequence &&
          err instanceof Error &&
          err.name !== "AbortError"
        )
          setResource((previous) => ({
            scope,
            data: previous.scope === scope ? previous.data : undefined,
            error: err.message,
          }));
      } finally {
        if (!stopped && request === sequence)
          timer = setTimeout(load, interval);
      }
    };
    const visible = () => {
      if (timer) clearTimeout(timer);
      if (document.hidden) controller?.abort();
      else void load();
    };
    void load();
    document.addEventListener("visibilitychange", visible);
    return () => {
      stopped = true;
      controller?.abort();
      if (timer) clearTimeout(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [url, example, interval, scope]);
  const current = resource.scope === scope;
  const data = current ? resource.data : example;
  const error = current ? resource.error : "";
  return { data, error, loading: Boolean(url) && data === undefined && !error };
}

// Public examples use only the three values explicitly supplied in the task.
export function hardwareExample(mode = "normal"): HardwareSummary {
  const at = Date.UTC(2026, 0, 1, 12);
  const fields: Record<string, UFSField> = {};
  for (const name of [
    "eol_info",
    "life_time_estimation_a",
    "life_time_estimation_b",
  ]) {
    const eol = name === "eol_info";
    const code = mode === "critical" ? (eol ? 3 : 11) : eol ? 1 : 2;
    fields[name] = {
      value: mode === "missing" ? null : code,
      raw: `0x0${code.toString(16)}`,
      unit: "code",
      source: `示例 health_descriptor/${name}`,
      status: mode === "missing" ? "permission_denied" : "available",
      sampledAt: at,
      code: mode === "missing" ? null : code,
      label: eol
        ? mode === "critical"
          ? "备用块严重"
          : "备用块正常"
        : "估计擦写额度",
      severity: mode === "critical" ? "critical" : "ok",
      used: eol || mode === "critical" ? null : { low: 10, high: 20 },
      remaining: eol || mode === "critical" ? null : { low: 80, high: 90 },
      exceeded: !eol && mode === "critical",
    };
  }
  return {
    enabled: true,
    status:
      mode === "missing" ? "unknown" : mode === "critical" ? "critical" : "ok",
    at,
    since: at,
    timezone: "Asia/Shanghai",
    ufs: { at, controller: "示例控制器", status: "ok", fields },
    current: {},
    capacities: null,
    writes: null,
    storage: {
      status: "available",
      lastCommitAt: at,
      bytes: 0,
      budgetBytes: 128 * 1024 * 1024,
      droppedSamples: 0,
    },
    unknownItems: 28 + (mode === "missing" ? 3 : 0),
    activeAlerts: mode === "critical" ? 1 : 0,
    events: [],
    capabilities: {
      usb_resets: "unsupported",
      kernel_log_stream: "unsupported",
    },
    statistics: {
      since: at,
      observedMs: 0,
      missingMs: 0,
      cpuHotMs: 0,
      batteryHotMs: 0,
      systemBoots: 0,
      backendStarts: 0,
      usbReconnects: 0,
      longestUptimeSeconds: 0,
      systemUptimeSeconds: 0,
      observedDischargeMah: 0,
      equivalentCycles: null,
      cycleMethod: "未开始估算",
      coverage: 0,
    },
    backendUptimeSeconds: 0,
    version: "公开示例",
  };
}

export function HardwareOverview({
  demo = false,
  onOpen,
}: {
  demo?: boolean;
  onOpen: () => void;
}) {
  const example = useMemo(() => (demo ? hardwareExample() : undefined), [demo]);
  const { data, error } = useResource<HardwareSummary>(
    "/api/hardware/summary",
    example,
    30000,
  );
  return (
    <button
      type="button"
      className={`${styles.card} ${styles.tile} ${styles.overview}`}
      onClick={onOpen}
      aria-label="打开硬件健康详情"
    >
      <span className={styles.overviewIcon} aria-hidden>HW</span>
      <div className={styles.overviewCopy}>
        <span className={styles.eyebrow}>硬件健康</span>
        <strong className={styles.badge} data-state={data?.status || "unknown"}>
          {data ? text(data.status) : "暂无数据"}
        </strong>
        <small>
          {data?.activeAlerts || 0} 条活动告警 · {data?.unknownItems ?? "—"}{" "}
          项缺测
        </small>
      </div>
      <span className={styles.overviewReading}>
        <small>电池温度</small>
        <b>{reading(data?.current?.battery_temperature)}</b>
      </span>
      <span className={styles.overviewReading}>
        <small>今日写入</small>
        <b>{bytes(data?.writes?.today)}</b>
      </span>
      <span className={styles.overviewLink}>查看详情 <span aria-hidden>→</span></span>
      {error && <span className={styles.overviewError}>{error}</span>}
    </button>
  );
}

function UFS({
  field,
  name,
  baseline,
}: {
  field?: UFSField;
  name: string;
  baseline?: UFSField;
}) {
  const shown = field?.status === "available" ? field : field?.lastValid;
  return (
    <div className={styles.ufs}>
      <h3>{name}</h3>
      <span className={styles.badge} data-state={field?.severity}>
        {field?.status === "available"
          ? field.label
          : text(field?.status || "unavailable")}
      </span>
      {shown?.used && (
        <>
          <p>
            <strong>
              已用 {shown.used.low}%～{shown.used.high}%
            </strong>
            <br />
            约剩余 {shown.remaining?.low}%～{shown.remaining?.high}%
            估计擦写额度
          </p>
          <progress value={shown.used.high} max={100} />
        </>
      )}
      {shown?.exceeded && <p>超过估计擦写寿命，请备份并评估更换。</p>}
      <small>
        原码：{field?.raw || "未提供"} · 最近读取：
        {formatDate(field?.sampledAt || 0)}
        {field?.lastValid &&
          ` · 上次有效：${formatDate(field.lastValid.sampledAt)}`}
      </small>
      <small>
        本档首次观测：{formatDate(shown?.firstSeenAt || 0)} · 监控基线：
        {baseline
          ? `${baseline.raw}，${formatDate(baseline.sampledAt)}`
          : "尚未建立"}
      </small>
      <div className={styles.metricsSource}>{field?.source || "尚无来源"}</div>
    </div>
  );
}
function Readings({
  current,
  ids,
}: {
  current: Record<string, Reading>;
  ids: string[];
}) {
  return (
    <dl className={styles.values}>
      {ids.map((id) => (
        <div style={{ display: "contents" }} key={id}>
          <dt>{text(id)}</dt>
          <dd
            title={`${current[id]?.source || "未提供"}；原值 ${current[id]?.raw ?? "未知"} ${current[id]?.rawUnit || ""}`}
          >
            {reading(current[id])}
          </dd>
        </div>
      ))}
    </dl>
  );
}

const Trend = memo(function Trend({
  series,
  history,
}: {
  series: HardwareSeries;
  history: HardwareHistory;
}) {
  const [at, setAt] = useState<number>();
  const points = series.points;
  const low = points.length ? Math.min(...points.map((p) => p.min)) : 0;
  const high = points.length ? Math.max(...points.map((p) => p.max)) : 1;
  const inspect = (event: PointerEvent<SVGSVGElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    setAt(
      history.from +
        Math.max(
          0,
          Math.min(
            1,
            (((event.clientX - rect.left) / rect.width) * 1000 - 50) / 900,
          ),
        ) *
          (history.to - history.from),
    );
  };
  const path = trendPath(
    points,
    history.from,
    history.to,
    low,
    high,
    history.resolution,
    series.unit === "code",
  );
  const selected =
    at === undefined ? points[points.length - 1] : nearestPoint(points, at);
  return (
    <div className={styles.chart}>
      <header>
        <strong>{text(series.id)}</strong>
        <span>
          {points.length
            ? formatHardwareRange(low, high, series.unit)
            : "无有效读数"}
        </span>
      </header>
      <svg
        viewBox="0 0 1000 140"
        role="img"
        aria-label={`${text(series.id)}趋势；缺测段断线`}
        onPointerMove={inspect}
        onPointerDown={inspect}
      >
        <line x1="50" y1="110" x2="950" y2="110" stroke="#284655" />
        {history.events.map((event) => (
          <line
            key={event.id}
            x1={
              50 +
              (900 * (event.firstAt - history.from)) /
                (history.to - history.from)
            }
            x2={
              50 +
              (900 * (event.firstAt - history.from)) /
                (history.to - history.from)
            }
            y1="16"
            y2="110"
            stroke={event.kind === "alert" ? "#edac75" : "#6f8fb0"}
            strokeDasharray="3 5"
          >
            <title>{event.title}</title>
          </line>
        ))}
        {points.map((p) => (
          <line
            key={p.at}
            x1={
              50 + (900 * (p.at - history.from)) / (history.to - history.from)
            }
            x2={
              50 + (900 * (p.at - history.from)) / (history.to - history.from)
            }
            y1={110 - (90 * (p.min - low)) / Math.max(1, high - low)}
            y2={110 - (90 * (p.max - low)) / Math.max(1, high - low)}
            stroke="#30c7d855"
          />
        ))}
        <path d={series.id === "host_writes" ? "" : path} />
        {series.id === "host_writes" &&
          points.map((p) => (
            <rect
              key={`bar-${p.at}`}
              x={
                50 + (900 * (p.at - history.from)) / (history.to - history.from)
              }
              y={110 - (90 * p.sum) / Math.max(1, high)}
              width={Math.max(
                2,
                Math.min(
                  40,
                  (900 * history.resolution * 1000) /
                    (history.to - history.from) -
                    1,
                ),
              )}
              height={(90 * p.sum) / Math.max(1, high)}
              fill="#30c7d8"
            />
          ))}
        {series.unit === "code" &&
          points.map((p) => (
            <circle
              key={`state-${p.at}`}
              cx={
                50 + (900 * (p.at - history.from)) / (history.to - history.from)
              }
              cy={110 - (90 * (p.last - low)) / Math.max(1, high - low)}
              r="3"
              fill="#30c7d8"
            />
          ))}
      </svg>
      <div className={styles.axis}>
        <span>{formatDate(history.from, history.timezone)}</span>
        <span>{formatDate(history.to, history.timezone)}</span>
      </div>
      <output>
        {selected
          ? series.id === "host_writes"
            ? `${formatDate(selected.at, history.timezone)} · 已观测写入 ${bytes(selected.sum)}`
            : `${formatDate(selected.at, history.timezone)} · 均值 ${formatHardwareValue(selected.sum / Math.max(1, selected.count), series.unit)} · 峰值 ${formatHardwareValue(selected.max, series.unit)} · 有效 ${selected.count} 点 · 覆盖 ${(selected.coverageMs / 1000).toFixed(0)} 秒`
          : "移动鼠标或触摸查看数据"}
      </output>
    </div>
  );
});

function EventContent({
  event,
  onOpen,
}: {
  event: HardwareEvent;
  onOpen: () => void;
}) {
  return (
    <button className={styles.eventButton} onClick={onOpen}>
      <strong className={styles.badge} data-state={event.severity}>
        {event.title}
      </strong>
      <small>
        {formatDate(event.firstAt)} ·{" "}
        {event.recoveredAt
          ? `恢复于 ${formatDate(event.recoveredAt)}`
          : event.kind === "alert"
            ? "持续中 / 等待有效读数确认"
            : "观察记录"}{" "}
        · {event.occurrences} 次
      </small>
    </button>
  );
}
function Incident({ id }: { id: string }) {
  const { data, error } = useResource<EventDetail>(
    `/api/hardware/events/${id}`,
    undefined,
    60000,
  );
  if (error) return <p role="alert">{error}</p>;
  if (!data) return <p>正在读取故障片段…</p>;
  const event = data.event;
  return (
    <section className={`${styles.card} ${styles.details}`}>
      <h3>{event.title}</h3>
      <p>
        首次 {formatDate(event.firstAt)}；最后 {formatDate(event.lastAt)}；
        {event.recoveredAt
          ? `恢复 ${formatDate(event.recoveredAt)}`
          : "尚未确认恢复"}
      </p>
      <p>
        观测值 {amount(event.evidence.observedValue)} · 阈值{" "}
        {amount(event.evidence.threshold)} · 峰值 {amount(event.peak)}
      </p>
      <p>
        同期最近落盘主机写入：{bytes(event.evidence.hostWriteBytes)} ·{" "}
        {formatDate(event.evidence.hostWriteAt || 0)}
      </p>
      <p>
        证据：{event.evidence.source}{" "}
        {event.evidence.role && ` · 设备角色 ${event.evidence.role}`}
        <br />
        原因：{event.evidence.reason || "未知；观测事实不足以判断硬件故障"}
      </p>
      <p>
        故障片段：
        {event.detailComplete
          ? "后段采集完成"
          : event.detailState === "recording"
            ? "仍在记录后段"
            : event.detailState === "interrupted"
              ? "记录中断"
              : event.detailState === "limited"
                ? "事件风暴，已限制详细采集"
                : "明细已过期或不可用，保留事件摘要"}
        。缺测不能解释为断电或死机。
      </p>
      {data.points.length > 0 && (
        <div className={styles.tableWrap}>
          <table>
            <thead>
              <tr>
                <th>时间</th>
                {[5, 6, 8, 12, 13, 14, 16, 21, 22, 23, 25].map((i) => (
                  <th key={i}>{text(data.metrics[i].id)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.points.map((p) => (
                <tr key={p.at}>
                  <td>{formatDate(p.at)}</td>
                  {[5, 6, 8, 12, 13, 14, 16, 21, 22, 23, 25].map((i) => (
                    <td key={i}>
                      {p.availability[i] === 1
                        ? `${amount(p.values[i])} ${data.metrics[i].unit}${p.filtered & (2 ** i) ? "（过滤）" : ""}`
                        : "缺测"}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export const HardwareHealth = memo(function HardwareHealth({
  demo = false,
  section = "summary",
}: {
  demo?: boolean;
  section?: string;
}) {
  const example = useMemo(() => (demo ? hardwareExample() : undefined), [demo]);
  const { data, error } = useResource<HardwareSummary>(
    "/api/hardware/summary",
    example,
    30000,
  );
  const [range, setRange] = useState(86400000);
  const [group, setGroup] = useState("power");
  const [cursor, setCursor] = useState("");
  const [severity, setSeverity] = useState("");
  const [kind, setKind] = useState("");
  const [selected, setSelected] = useState("");
  const historyMinute = Math.floor((data?.at || 0) / 60000);
  const rangeStart = useMemo(() => {
    const to = historyMinute * 60000 + 1;
    return {
      to,
      from: range === 0 ? data?.since || to - 365 * 86400000 : to - range,
    };
  }, [range, data?.since, historyMinute]);
  const historyURL =
    section === "trends" && !demo && data
      ? `/api/hardware/history?group=${group}&from=${rangeStart.from}&to=${rangeStart.to}&resolution=auto`
      : "";
  const {
    data: history,
    error: historyError,
    loading: historyLoading,
  } = useResource<HardwareHistory>(
    historyURL,
    undefined,
    60000,
    `history:${group}:${range}`,
  );
  const eventsURL =
    section === "events" && !demo
      ? `/api/hardware/events?limit=30&cursor=${encodeURIComponent(cursor)}&severity=${severity}&kind=${kind}`
      : "";
  const { data: events, error: eventError } = useResource<EventPage>(
    eventsURL,
    undefined,
  );
  if (!data)
    return (
      <section className={styles.card}>
        <h2>硬件健康</h2>
        <p>{error || "正在读取缓存；首次采集可能尚未完成"}</p>
      </section>
    );
  const current = data.current || {},
    stats = data.statistics,
    writes = data.writes;
  const seriesGroups = splitHardwareSeries(history?.series || [], group);
  return (
    <div className={styles.page}>
      {demo && <p className={styles.demo}>公开示例数据，非实机读数</p>}
      {section === "summary" && <header className={`${styles.card} ${styles.statusPanel}`}>
        <div>
          <p className={styles.eyebrow}>当前硬件状态</p>
          <strong className={styles.headline} data-state={data.status}>
            {text(data.status)}
          </strong>
          <p className={styles.statusDescription}>
            {data.activeAlerts > 0 ? `${data.activeAlerts} 条活动告警` : "暂无活动告警"}
            {data.unknownItems > 0 && ` · ${data.unknownItems} 项缺测`}
          </p>
        </div>
        <div className={styles.sampleTime}>
          <span>最近采样</span>
          <time>{formatDate(data.at, data.timezone)}</time>
        </div>
      </header>}
      {error && (
        <p className={`${styles.note} ${styles.error}`} role="alert">
          {error}
        </p>
      )}
      {data.storage.status !== "available" && (
        <p className={`${styles.note} ${styles.error}`} role="status">
          历史：{text(data.storage.reason || data.storage.status)}
          。原有实时监控和充电保护独立运行。
        </p>
      )}
      {section === "summary" && (
        <>
          <div className={styles.keyMetrics}>
            {[
              { label: "电池电量", value: reading(current.battery_percent), tone: "green" },
              { label: "电池温度", value: reading(current.battery_temperature), tone: "amber" },
              { label: "CPU 最高温度", value: reading(current.cpu_temperature), tone: "cyan" },
              { label: "今日主机写入", value: bytes(writes?.today), tone: "violet" },
            ].map((metric) => (
              <article className={styles.keyMetric} key={metric.label}>
                <span className={styles.metricDot} data-tone={metric.tone} aria-hidden />
                <p>{metric.label}</p>
                <strong>{metric.value}</strong>
              </article>
            ))}
          </div>
          {data.events.length > 0 && (
            <section className={styles.card}>
              <h2>当前告警</h2>
              <div className={styles.eventList}>
                {data.events.map((event) => (
                  <EventContent key={event.id} event={event} onOpen={() => setSelected(event.id)} />
                ))}
              </div>
            </section>
          )}
          <div className={styles.sectionHeading}>
            <h2>硬件详情</h2>
            <span>按需展开查看</span>
          </div>
          <div className={styles.grid}>
            <details className={`${styles.card} ${styles.detailCard}`}>
              <summary><div><p className={styles.eyebrow}>内部存储</p><h2>UFS 存储健康</h2><span>{data.ufs?.fields.eol_info?.label || "尚无健康读数"}</span></div><span className={styles.expandIcon} aria-hidden>＋</span></summary>
              <div className={styles.detailBody}>
              <UFS
                name="备用块"
                field={data.ufs?.fields.eol_info}
                baseline={data.ufsBaseline?.eol_info}
              />
              <UFS
                name="寿命估算 A"
                field={data.ufs?.fields.life_time_estimation_a}
                baseline={data.ufsBaseline?.life_time_estimation_a}
              />
              <UFS
                name="寿命估算 B"
                field={data.ufs?.fields.life_time_estimation_b}
                baseline={data.ufsBaseline?.life_time_estimation_b}
              />
              <p>A、B 独立估算，不平均、不累加，也不能推算还可使用几年。</p>
              <dl className={styles.values}>
                <dt>今日主机写入</dt>
                <dd>{bytes(writes?.today)}</dd>
                <dt>近 7 天观测日均</dt>
                <dd>{bytes(writes?.sevenDayDailyMean)}</dd>
                <dt>近 30 天已观测写入</dt>
                <dd>{bytes(writes?.thirtyDays)}</dd>
                <dt>监控以来有效增量</dt>
                <dd>{bytes(writes?.total)}</dd>
                <dt>跨日缺口未分配</dt>
                <dd>{bytes(writes?.unassigned)}</dd>
              </dl>
              <small>
                {writes ? text(writes.scope) : "尚未建立计数器基线"}
                。主机写入不代表 NAND 内部写入。缺测日不算作零；跨日差值单列。
              </small>
              </div>
            </details>
            <details className={`${styles.card} ${styles.detailCard}`}>
              <summary><div><p className={styles.eyebrow}>电池与输入</p><h2>供电与电池</h2><span>电量 {reading(current.battery_percent)} · USB {reading(current.usb_online)}</span></div><span className={styles.expandIcon} aria-hidden>＋</span></summary>
              <div className={styles.detailBody}>
              <Readings
                current={current}
                ids={[
                  "battery_percent",
                  "battery_temperature",
                  "battery_voltage",
                  "battery_current",
                  "battery_average_current",
                  "battery_coulomb_current",
                  "charge_counter",
                  "usb_present",
                  "usb_online",
                  "usb_voltage",
                  "usb_current",
                  "usb_power",
                  "pd_voltage",
                  "pd_current",
                  "charging_enabled",
                  "input_suspended",
                  "charge_paused",
                  "guard_low",
                  "guard_high",
                  "guard_enabled",
                  "guard_healthy",
                ]}
              />
              <Readings
                current={data.capacities || {}}
                ids={["full_capacity", "design_capacity", "hardware_cycles"]}
              />
              <p>
                电流正值代表放电。过滤读数不用于压降告警；协商上限不等于实测功率。电量稳定不能证明旁路供电。
              </p>
              </div>
            </details>
            <details className={`${styles.card} ${styles.detailCard}`}>
              <summary><div><p className={styles.eyebrow}>运行负载</p><h2>温度与内存</h2><span>CPU {reading(current.cpu_usage)} · 可用内存 {reading(current.memory_available)}</span></div><span className={styles.expandIcon} aria-hidden>＋</span></summary>
              <div className={styles.detailBody}>
              <Readings
                current={current}
                ids={[
                  "cpu_temperature",
                  "gpu_temperature",
                  "board_temperature",
                  "cpu_usage",
                  "memory_available",
                  "memory_used_percent",
                  "swap_used",
                ]}
              />
              <small>
                CPU 温度来源：{current.cpu_temperature?.source || "未提供"}
              </small>
              <p>
                低频率不等于热降频。无明确证据时不生成热降频或硬件寿命结论。
              </p>
              </div>
            </details>
            <details className={`${styles.card} ${styles.detailCard}`}>
              <summary><div><p className={styles.eyebrow}>连接与记录</p><h2>USB 与稳定性</h2><span>历史记录{text(data.storage.status)} · 已丢弃 {data.storage.droppedSamples} 个样本</span></div><span className={styles.expandIcon} aria-hidden>＋</span></summary>
              <div className={styles.detailBody}>
              <dl className={styles.values}>
                {Object.entries(data.capabilities || {}).map(([key, state]) => (
                  <div style={{ display: "contents" }} key={key}>
                    <dt>{text(key)}</dt>
                    <dd>{text(state)}</dd>
                  </div>
                ))}
                <dt>最近成功落盘</dt>
                <dd>{formatDate(data.storage.lastCommitAt, data.timezone)}</dd>
                <dt>存储占用 / 预算</dt>
                <dd>
                  {bytes(data.storage.bytes)} /{" "}
                  {bytes(data.storage.budgetBytes)}
                </dd>
                <dt>丢弃样本</dt>
                <dd>{data.storage.droppedSamples}</dd>
              </dl>
              <p>
                轮询只记录观察到的设备出现和消失。无日志权限时，无法确认短暂
                Reset 或关机原因。
              </p>
              </div>
            </details>
          </div>
          <details className={`${styles.card} ${styles.detailCard}`}>
            <summary><div><p className={styles.eyebrow}>长期观测</p><h2>监控以来</h2><span>覆盖率 {amount((stats?.coverage || 0) * 100)}% · 有效观测 {duration(stats?.observedMs || 0)}</span></div><span className={styles.expandIcon} aria-hidden>＋</span></summary>
            <div className={styles.detailBody}>
            <dl className={styles.values}>
              <dt>统计起点</dt>
              <dd>{formatDate(stats?.since || 0, data.timezone)}</dd>
              <dt>有效观测 / 缺测</dt>
              <dd>
                {duration(stats?.observedMs || 0)} /{" "}
                {duration(stats?.missingMs || 0)}
              </dd>
              <dt>采集覆盖率</dt>
              <dd>{amount((stats?.coverage || 0) * 100)}%</dd>
              <dt>最长已知系统运行</dt>
              <dd>{duration((stats?.longestUptimeSeconds || 0) * 1000)}</dd>
              <dt>系统启动 / 后台启动</dt>
              <dd>
                {stats?.systemBoots || 0} / {stats?.backendStarts || 0}
              </dd>
              <dt>CPU / 电池高温时长</dt>
              <dd>
                {duration(stats?.cpuHotMs || 0)} /{" "}
                {duration(stats?.batteryHotMs || 0)}
              </dd>
              <dt>USB 重新出现</dt>
              <dd>{stats?.usbReconnects || 0}</dd>
              <dt>监控以来等效循环估算</dt>
              <dd>{amount(stats?.equivalentCycles)}</dd>
            </dl>
            <small>
              循环估算依据已观测放电电流积分与报告设计容量，缺口不积分；与硬件循环分列。统计只覆盖开始监控后的可观测时期。
            </small>
            </div>
          </details>
        </>
      )}
      {section === "trends" && (
        <section className={styles.card}>
          <h2>长期趋势</h2>
          <div className={styles.actions}>
            {[
              [7200000, "2 小时"],
              [86400000, "24 小时"],
              [7 * 86400000, "7 天"],
              [30 * 86400000, "30 天"],
              [90 * 86400000, "90 天"],
              [365 * 86400000, "1 年"],
              [0, "全部"],
            ].map(([n, label]) => (
              <button
                key={n}
                aria-pressed={range === n}
                onClick={() => setRange(Number(n))}
              >
                {label}
              </button>
            ))}
            <label>
              显示指标组{" "}
              <select
                value={group}
                onChange={(event) => setGroup(event.target.value)}
              >
                <option value="power">供电与电池</option>
                <option value="temperature">温度</option>
                <option value="memory">内存</option>
                <option value="stability">稳定性</option>
                <option value="storage">存储写入与 UFS 档位</option>
              </select>
            </label>
          </div>
          {historyError && <p role="alert">{historyError}</p>}
          {history && (
            <>
              <small>
                每 {history.resolution} 秒汇总 · {history.timezone} · 竖线标记事件，断线表示缺测
              </small>
              <h3 className={styles.chartGroupTitle}>
                {hardwareGroupLabels[group]} · {seriesGroups.primary.length}{" "}
                个主指标
              </h3>
              {seriesGroups.primary.map((series) => (
                <Trend
                  key={`${group}:${series.id}:${history.from}`}
                  series={series}
                  history={history}
                />
              ))}
              {seriesGroups.context.length > 0 && (
                <details
                  className={styles.contextCharts}
                  aria-label="同期对照指标"
                >
                  <summary>同期对照 · {seriesGroups.context.length} 个指标</summary>
                  {seriesGroups.context.map((series) => (
                    <Trend
                      key={`${group}:${series.id}:${history.from}`}
                      series={series}
                      history={history}
                    />
                  ))}
                </details>
              )}
            </>
          )}
          {!history && (
            <div className={styles.empty}>
              {demo
                ? "示例未提供长历史"
                : historyLoading
                  ? `正在读取“${hardwareGroupLabels[group]}”指标…`
                  : "等待历史数据"}
            </div>
          )}
        </section>
      )}
      {section === "events" && (
        <section className={styles.card}>
          <h2>事件与故障片段</h2>
          <div className={styles.actions}>
            <label>
              严重度{" "}
              <select
                value={severity}
                onChange={(event) => {
                  setSeverity(event.target.value);
                  setCursor("");
                }}
              >
                <option value="">全部</option>
                <option value="critical">严重</option>
                <option value="warning">警告</option>
                <option value="info">观察</option>
              </select>
            </label>
            <label>
              类型{" "}
              <select
                value={kind}
                onChange={(event) => {
                  setKind(event.target.value);
                  setCursor("");
                }}
              >
                <option value="">全部</option>
                <option value="alert">告警</option>
                <option value="observation">观察记录</option>
              </select>
            </label>
            {cursor && <button onClick={() => setCursor("")}>回到最新</button>}
          </div>
          {eventError && <p role="alert">{eventError}</p>}
          <div className={styles.eventList}>
            {events?.events.map((event) => (
              <EventContent
                key={event.id}
                event={event}
                onOpen={() => setSelected(event.id)}
              />
            ))}
          </div>
          {!events?.events.length && (
            <p className={styles.empty}>当前范围暂无事件记录</p>
          )}
          {events?.next && (
            <button
              className={styles.more}
              onClick={() => setCursor(events.next)}
            >
              下一页
            </button>
          )}
          <p>
            记录事实与证据缺口。后台重新启动与手机重启分别记录；没有关机证据时原因保持未知。
          </p>
        </section>
      )}
      {selected && !demo && (
        <div>
          <button className={styles.more} onClick={() => setSelected("")}>
            关闭事件详情
          </button>
          <Incident key={selected} id={selected} />
        </div>
      )}
    </div>
  );
});
