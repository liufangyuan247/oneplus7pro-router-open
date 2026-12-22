package hardware

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strconv"
)

type RuleSettings struct {
	BatteryHigh, BatteryRecover, CPUHigh, CPURecover                                float64
	BatteryDelayMS, CPUDelayMS, RecoveryMS, DrainDelayMS, USBDelayMS, USBRecoveryMS int64
}

func DefaultRules() RuleSettings {
	return RuleSettings{40, 38, 85, 80, 300000, 120000, 180000, 180000, 30000, 60000}
}

type Statistics struct {
	Since                int64    `json:"since"`
	ObservedMS           int64    `json:"observedMs"`
	MissingMS            int64    `json:"missingMs"`
	CPUHotMS             int64    `json:"cpuHotMs"`
	BatteryHotMS         int64    `json:"batteryHotMs"`
	SystemBoots          uint64   `json:"systemBoots"`
	BackendStarts        uint64   `json:"backendStarts"`
	USBReconnects        uint64   `json:"usbReconnects"`
	LongestUptimeSeconds float64  `json:"longestUptimeSeconds"`
	SystemUptimeSeconds  float64  `json:"systemUptimeSeconds"`
	DischargeMAh         float64  `json:"observedDischargeMah"`
	CurrentObservedMS    int64    `json:"currentObservedMs"`
	EquivalentCycles     *float64 `json:"equivalentCycles"`
	CycleMethod          string   `json:"cycleMethod"`
	Coverage             float64  `json:"coverage"`
}
type ruleState struct {
	BadMS, GoodMS int64
	EventID       string
	Checks        int
	LastMono      int64
}

func number(n float64) *float64 { return &n }
func (e *engine) saveStats()    { raw, _ := json.Marshal(e.stats); e.metadata["statistics"] = string(raw) }
func (e *engine) restore(metadata map[string]string, active []Event) {
	e.metadata = metadata
	if e.metadata == nil {
		e.metadata = map[string]string{}
	}
	e.highWaterAt, _ = strconv.ParseInt(metadata["metric_watermark"], 10, 64)
	_ = json.Unmarshal([]byte(metadata["statistics"]), &e.stats)
	_ = json.Unmarshal([]byte(metadata["ufs_baseline"]), &e.baseline)
	for _, event := range active {
		event.DetailState = "interrupted"
		event.DetailComplete = false
		e.events[event.ID] = event
		e.dirtyEvents[event.ID] = true
		if event.RecoveredAt == nil {
			e.rules[event.Rule+"|"+event.Device] = &ruleState{EventID: event.ID}
		}
	}
}
func (e *engine) event(rule, device, kind, severity, title string, at int64, evidence Evidence) string {
	if len(e.events) >= 128 {
		e.dropped++
		return ""
	}
	id := identity(fmt.Sprintf("%s|%s|%d|%d", rule, device, at, len(e.events)))
	episode := ""
	if e.lastEpisode != "" && at <= e.episodeUntil {
		episode = e.lastEpisode
	} else if len(e.post) < 4 {
		episode = id
		e.lastEpisode = id
		e.episodeUntil = at + 300000
		e.post[episode] = e.episodeUntil
		for _, p := range e.ring {
			if p.At >= at-600000 && p.At <= at {
				e.incidents[episode] = append(e.incidents[episode], p)
			}
		}
		points := e.incidents[episode]
		if len(points) < 119 || points[0].At > at-590000 {
			e.episodeMissing[episode] = true
		}
		for i := 1; i < len(points); i++ {
			if points[i].At-points[i-1].At > 15000 {
				e.episodeMissing[episode] = true
			}
		}
	}
	state := "recording"
	if episode == "" {
		state = "limited"
	}
	e.events[id] = Event{ID: id, Rule: rule, Device: device, Kind: kind, Severity: severity, Title: title, FirstAt: at, LastAt: at, Occurrences: 1, Evidence: evidence, EpisodeID: episode, DetailState: state}
	e.dirtyEvents[id] = true
	e.urgent = true
	return id
}
func (e *engine) notice(rule, device, title string, at int64, evidence Evidence) {
	// Coalesce repeated observations during a single uncommitted batch.
	for key, event := range e.events {
		if event.Rule == rule && event.Device == device && at-event.LastAt < 60000 {
			event.LastAt = at
			event.Occurrences++
			e.events[key] = event
			e.dirtyEvents[key] = true
			return
		}
	}
	id := e.event(rule, device, "observation", "info", title, at, evidence)
	if id == "" {
		return
	}
	event := e.events[id]
	event.RecoveredAt = numberTime(at)
	e.events[id] = event
}
func numberTime(n int64) *int64 { return &n }
func (e *engine) condition(p Point, rule, device, title string, known, bad, good bool, delay, recovery, dt int64, severity string, evidence Evidence) {
	key := rule + "|" + device
	state := e.rules[key]
	if state == nil {
		state = &ruleState{}
		e.rules[key] = state
	}
	if !known || dt == 0 {
		state.BadMS = 0
		state.GoodMS = 0
		state.Checks = 0
		return
	}
	if bad {
		state.BadMS += dt
		state.GoodMS = 0
		state.Checks++
		if state.EventID == "" && state.BadMS >= delay {
			kind := "alert"
			if severity == "info" {
				kind = "observation"
			}
			state.EventID = e.event(rule, device, kind, severity, title, p.At, evidence)
		}
		if state.EventID != "" {
			event := e.events[state.EventID]
			event.LastAt = p.At
			event.Evidence = evidence
			lowestIsWorst := rule == "below_guard_drain" || rule == "usb_low_voltage"
			if evidence.ObservedValue != nil && (event.Peak == nil || (!lowestIsWorst && *evidence.ObservedValue > *event.Peak) || (lowestIsWorst && *evidence.ObservedValue < *event.Peak)) {
				event.Peak = number(*evidence.ObservedValue)
			}
			e.events[event.ID] = event
			e.dirtyEvents[event.ID] = true
		}
	} else {
		state.BadMS = 0
		state.Checks = 0
		if good {
			state.GoodMS += dt
		} else {
			state.GoodMS = 0
		}
	}
	if state.EventID != "" && good && state.GoodMS >= recovery {
		event := e.events[state.EventID]
		event.RecoveredAt = numberTime(p.At)
		event.LastAt = p.At
		e.events[event.ID] = event
		e.dirtyEvents[event.ID] = true
		state.EventID = ""
		state.GoodMS = 0
		e.urgent = true
	}
}
func (e *engine) evaluate(p Point, dt int64) {
	r := e.settings
	for _, v := range []struct {
		metric      Metric
		rule, title string
		high, low   float64
		delay       int64
	}{{BatteryTemperature, "battery_hot", "电池持续高温", r.BatteryHigh, r.BatteryRecover, r.BatteryDelayMS}, {CPUTemperature, "cpu_hot", "CPU 持续高温", r.CPUHigh, r.CPURecover, r.CPUDelayMS}} {
		x := p.Values[v.metric]
		e.condition(p, v.rule, "internal", v.title, p.Valid(v.metric), x >= v.high, x < v.low, v.delay, r.RecoveryMS, dt, "warning", Evidence{Source: Metrics[v.metric].Source, ObservedValue: number(x), Threshold: number(v.high)})
	}
	known := p.Valid(BatteryPercent) && p.Valid(BatteryCurrent) && p.Valid(USBPresent) && p.Valid(GuardLow) && p.Valid(GuardHealthy) && p.Valid(GuardEnabled) && p.Valid(ChargingEnabled) && p.Valid(InputSuspended) && p.Valid(ChargePaused)
	usb := p.Values[USBPresent] == 1
	current := p.Values[BatteryCurrent]
	low := p.Values[GuardLow]
	bad := usb && p.Values[GuardEnabled] == 1 && p.Values[GuardHealthy] == 1 && p.Values[ChargingEnabled] == 1 && p.Values[InputSuspended] == 0 && p.Values[ChargePaused] == 0 && p.Values[BatteryPercent] < low && current > 10
	good := !usb || current < -10 || (p.Values[BatteryPercent] >= low && current <= 10)
	recovery := r.RecoveryMS
	if !usb {
		recovery = 0
	}
	e.condition(p, "below_guard_drain", "battery", "低于充电下限，插电后仍在放电", known, bad, good, r.DrainDelayMS, recovery, dt, "warning", Evidence{Source: "sampler:power-and-guard", ObservedValue: number(p.Values[BatteryPercent]), Threshold: number(low), Reason: "observed_net_discharge_cause_unconfirmed"})
	validUSB := p.Valid(USBOnline) && p.Valid(PDVoltage) && p.Valid(USBVoltage) && p.Filtered&(1<<USBVoltage) == 0 && p.Filtered&(1<<USBPower) == 0 && p.Fallback&(1<<PDVoltage) == 0
	fixed5 := p.Values[PDVoltage] >= 4.9 && p.Values[PDVoltage] <= 5.1
	e.condition(p, "usb_low_voltage", "input", "5 V 档实测输入电压持续偏低", validUSB && fixed5, p.Values[USBOnline] == 1 && p.Values[USBVoltage] < 4.6, p.Values[USBVoltage] >= 4.75 || p.Values[USBOnline] == 0, r.USBDelayMS, r.USBRecoveryMS, dt, "warning", Evidence{Source: "sysfs:usb/voltage_now", ObservedValue: number(p.Values[USBVoltage]), Threshold: number(4.6), Reason: "cause_unconfirmed"})
	e.condition(p, "guard_lost", "guard", "充电保护心跳异常", p.Valid(GuardEnabled) && p.Valid(GuardHealthy), p.Values[GuardEnabled] == 1 && p.Values[GuardHealthy] == 0, p.Values[GuardHealthy] == 1 || p.Values[GuardEnabled] == 0, 10000, 0, dt, "warning", Evidence{Source: "battery-guard:heartbeat", Reason: "two_consecutive_checks"})
	// Ten-minute window requires >=80% valid intervals and endpoints near both ends.
	if p.Valid(BatteryPercent) && p.Valid(USBPresent) && usb {
		var first *Point
		var coverage int64
		var previous *Point
		for i := range e.ring {
			v := &e.ring[i]
			if v.At < p.At-600000 {
				continue
			}
			if v.Valid(BatteryPercent) && v.Valid(USBPresent) && v.Values[USBPresent] == 1 {
				if first == nil {
					first = v
				}
				if previous != nil {
					delta := v.MonoMS - previous.MonoMS
					if delta > 0 && delta <= 15000 {
						coverage += delta
					}
				}
				previous = v
			} else {
				previous = nil
			}
		}
		if first != nil && p.At-first.At >= 590000 && coverage >= 480000 && first.Values[BatteryPercent]-p.Values[BatteryPercent] >= 3 {
			e.condition(p, "plugged_drain", "battery", "插电期间观测到电量下降", true, true, false, 0, 180000, dt, "info", Evidence{Source: "sampler:ten-minute-window", PreviousValue: number(first.Values[BatteryPercent]), ObservedValue: number(p.Values[BatteryPercent]), Reason: "load_and_policy_may_contribute"})
		} else {
			e.condition(p, "plugged_drain", "battery", "", p.Valid(BatteryCurrent), false, p.Values[BatteryCurrent] <= 10, 0, 180000, dt, "info", Evidence{Source: "sampler:power", Reason: "net_discharge_ended"})
		}
	} else {
		e.condition(p, "plugged_drain", "battery", "", p.Valid(USBPresent), false, !usb, 0, 0, dt, "info", Evidence{Source: "sysfs:usb/present", Reason: "unplugged"})
	}
}
func (e *engine) observeEvents(o Observation) {
	for _, event := range o.Events {
		if _, err := hex.DecodeString(event.Key); err != nil || len(event.Key) != 32 {
			continue
		}
		switch event.Role {
		case "network", "storage", "internal", "external":
		default:
			continue
		}
		switch event.Kind {
		case "usb_reset":
			e.usbInstability(event.Key, event.Role, o.At, "usb_reset")
		case "io_error":
			e.notice("io_error", event.Key, "只读事件源报告磁盘错误", o.At, Evidence{Role: event.Role, Source: "event-source:io_error"})
		case "thermal_limit":
			e.notice("thermal_limit", event.Key, "只读事件源报告明确热限制", o.At, Evidence{Role: event.Role, Source: "event-source:thermal_limit"})
		}
	}
	if e.stats.Since == 0 {
		e.stats.Since = o.At
	}
	if e.latest.At == 0 {
		e.stats.BackendStarts++
		previous := e.metadata["boot"]
		if previous != "" && o.BootID != "" {
			rule, title := "backend_restart", "管理后台重新启动，原因未知"
			if previous != o.BootID {
				rule = "system_restart"
				title = "系统启动标识变化，关机原因未知"
				e.stats.SystemBoots++
			}
			e.notice(rule, "system", title, o.At, Evidence{Source: "proc:boot_id", Reason: "cause_unknown"})
		}
		if previous == "" && o.BootID != "" {
			e.stats.SystemBoots++
		}
		if e.lastCommit > 0 && o.At-e.lastCommit > 15000 {
			e.stats.MissingMS += o.At - e.lastCommit
			e.notice("recording_gap", "system", "上次提交后存在记录缺口", o.At, Evidence{Source: "history:last_commit", PreviousValue: number(float64(e.lastCommit)), Reason: "cause_unknown"})
		}
	} else if o.BootID != "" && e.latest.BootID != "" && o.BootID != e.latest.BootID {
		e.stats.SystemBoots++
		e.notice("system_restart", "system", "系统启动标识变化", o.At, Evidence{Source: "proc:boot_id", Reason: "cause_unknown"})
	}
	if o.BootID != "" {
		e.metadata["boot"] = o.BootID
	}
	e.stats.SystemUptimeSeconds = o.UptimeSeconds
	if o.UptimeSeconds > e.stats.LongestUptimeSeconds {
		e.stats.LongestUptimeSeconds = o.UptimeSeconds
	}
	if o.USBState == Available {
		current := map[string]USBDevice{}
		for _, d := range o.USB {
			current[d.Key] = d
			if e.usb != nil {
				if _, ok := e.usb[d.Key]; !ok {
					e.stats.USBReconnects++
					e.notice("usb_reconnect", d.Key, "USB 设备重新出现", o.At, Evidence{Role: d.Role, Source: "sysfs:usb-presence"})
				}
			}
		}
		for key, d := range e.usb {
			if _, ok := current[key]; !ok {
				e.notice("usb_disconnect", key, "USB 设备消失", o.At, Evidence{Role: d.Role, Source: "sysfs:usb-presence"})
				loss := e.usbLosses[key]
				kept := []int64{}
				for _, at := range loss {
					if at >= o.At-600000 {
						kept = append(kept, at)
					}
				}
				kept = append(kept, o.At)
				e.usbLosses[key] = kept
				if len(kept) >= 3 {
					e.usbUnstableAlert(key, d.Role, o.At, len(kept))
				}
			}
		}
		e.usb = current
		for key, losses := range e.usbLosses {
			if len(losses) > 0 && o.At-losses[len(losses)-1] >= 600000 {
				state := e.rules["usb_flapping|"+key]
				if state != nil && state.EventID != "" {
					event := e.events[state.EventID]
					event.LastAt = o.At
					event.RecoveredAt = numberTime(o.At)
					e.events[event.ID] = event
					e.dirtyEvents[event.ID] = true
					state.EventID = ""
				}
				delete(e.usbLosses, key)
			}
		}
	}
	for _, d := range o.Disks {
		if d.ErrorState == Available {
			if old, ok := e.ioErrors[d.Key]; ok && d.ErrorCount > old {
				e.notice("io_error", d.Key, "观测到磁盘 I/O 错误计数增长", o.At, Evidence{Role: d.Role, Source: d.Source, ObservedValue: number(float64(d.ErrorCount - old))})
			}
			e.ioErrors[d.Key] = d.ErrorCount
		}
	}
	if o.OOMState == Available && e.latest.OOMState == Available && o.BootID == e.latest.BootID && o.OOMCount > e.latest.OOMCount {
		e.notice("oom", "system", "内核 OOM 计数增长", o.At, Evidence{Source: "proc:vmstat/oom_kill", ObservedValue: number(float64(o.OOMCount - e.latest.OOMCount))})
	}
	if o.UFS != nil {
		for name, f := range o.UFS.Fields {
			if f.Status != Available || f.Code == nil {
				continue
			}
			if e.ufs != nil {
				old := e.ufs.Fields[name]
				if old.Code != nil && *old.Code != *f.Code {
					reason := "grade_increased"
					if *f.Code < *old.Code {
						reason = "grade_regressed_verify_device"
					}
					evidence := Evidence{Source: f.Source, PreviousValue: number(float64(*old.Code)), ObservedValue: number(float64(*f.Code)), Reason: reason}
					if e.knownWrites {
						value := e.hostWrites
						evidence.HostWriteBytes = &value
						evidence.HostWriteAt = e.lastCommit
					}
					e.notice("ufs_change", name, "UFS 档位发生变化", o.At, evidence)
				}
			}
			key := "ufs_health|" + name
			state := e.rules[key]
			if state == nil {
				state = &ruleState{}
				e.rules[key] = state
			}
			if f.Severity == "critical" || f.Severity == "warning" {
				if state.EventID == "" {
					state.EventID = e.event("ufs_health", name, "alert", f.Severity, f.Label, o.At, Evidence{Source: f.Source, ObservedValue: number(float64(*f.Code))})
				}
				if state.EventID == "" {
					continue
				}
				event := e.events[state.EventID]
				event.Severity = f.Severity
				event.Title = f.Label
				event.LastAt = o.At
				event.Evidence.ObservedValue = number(float64(*f.Code))
				e.events[event.ID] = event
				e.dirtyEvents[event.ID] = true
			} else if state.EventID != "" && f.Severity == "ok" {
				event := e.events[state.EventID]
				event.RecoveredAt = numberTime(o.At)
				event.LastAt = o.At
				e.events[event.ID] = event
				e.dirtyEvents[event.ID] = true
				state.EventID = ""
			} // Unknown readings intentionally never close a UFS warning.
		}
	}
	e.saveStats()
}
func (e *engine) usbUnstableAlert(key, role string, at int64, count int) {
	state := e.rules["usb_flapping|"+key]
	if state == nil {
		state = &ruleState{}
		e.rules["usb_flapping|"+key] = state
	}
	if state.EventID == "" {
		state.EventID = e.event("usb_flapping", key, "alert", "warning", "USB 设备 10 分钟内反复断开或重置", at, Evidence{Role: role, Source: "observed:usb-state-or-reset", Threshold: number(3)})
	}
	if state.EventID == "" {
		return
	}
	event := e.events[state.EventID]
	event.LastAt = at
	event.Occurrences = uint64(count)
	event.Peak = number(float64(count))
	e.events[event.ID] = event
	e.dirtyEvents[event.ID] = true
}
func (e *engine) usbInstability(key, role string, at int64, kind string) {
	e.notice(kind, key, "观测到 USB Reset", at, Evidence{Role: role, Source: "event-source:usb_reset"})
	kept := []int64{}
	for _, v := range e.usbLosses[key] {
		if v >= at-600000 {
			kept = append(kept, v)
		}
	}
	kept = append(kept, at)
	e.usbLosses[key] = kept
	if len(kept) >= 3 {
		e.usbUnstableAlert(key, role, at, len(kept))
	}
}
func (e *engine) uptimeMetadata(at int64) {
	e.metadata["last_sample"] = strconv.FormatInt(at, 10)
	e.saveStats()
}
