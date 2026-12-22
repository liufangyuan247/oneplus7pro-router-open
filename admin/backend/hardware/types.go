// Package hardware observes the appliance without changing hardware or services.
// Samples are passed in by the existing sampler; requests never poll devices.
package hardware

import (
	"math"
	"strconv"
	"time"
)

type State string

const (
	Available        State = "available"
	Unsupported      State = "unsupported"
	PermissionDenied State = "permission_denied"
	Invalid          State = "invalid"
	Stale            State = "stale"
	Unavailable      State = "unavailable"
)

type Reading struct {
	Value     *float64 `json:"value"`
	Raw       string   `json:"raw,omitempty"`
	RawUnit   string   `json:"rawUnit,omitempty"`
	Unit      string   `json:"unit"`
	Status    State    `json:"status"`
	Source    string   `json:"source"`
	SampledAt int64    `json:"sampledAt"`
	Reason    string   `json:"reason,omitempty"`
	Filtered  bool     `json:"filtered,omitempty"`
}

type Range struct {
	Low  int `json:"low"`
	High int `json:"high"`
}

type UFSField struct {
	Reading
	Code        *uint64   `json:"code"`
	Label       string    `json:"label"`
	Severity    string    `json:"severity"`
	Used        *Range    `json:"used"`
	Remaining   *Range    `json:"remaining"`
	Exceeded    bool      `json:"exceeded"`
	LastValid   *UFSField `json:"lastValid,omitempty"`
	FirstSeenAt int64     `json:"firstSeenAt"`
}

type UFSObservation struct {
	At         int64               `json:"at"`
	Controller string              `json:"controller"`
	Fields     map[string]UFSField `json:"fields"`
	Status     string              `json:"status"`
}

type Metric int

const (
	CPUUsage Metric = iota
	CPUTemperature
	MemoryAvailable
	MemoryUsedPercent
	SwapUsed
	BatteryPercent
	BatteryTemperature
	BatteryVoltage
	BatteryCurrent
	BatteryAverageCurrent
	BatteryCoulombCurrent
	ChargeCounter
	USBPresent
	USBOnline
	USBVoltage
	USBCurrent
	USBPower
	PDVoltage
	PDCurrent
	ChargingEnabled
	InputSuspended
	ChargePaused
	GuardLow
	GuardHigh
	GuardEnabled
	GuardHealthy
	GPUTemperature
	BoardTemperature
	MetricCount
)

type MetricDefinition struct {
	ID      string `json:"id"`
	Group   string `json:"group"`
	Unit    string `json:"unit"`
	RawUnit string `json:"rawUnit"`
	Source  string `json:"source"`
}

var Metrics = [MetricCount]MetricDefinition{
	{"cpu_usage", "temperature", "%", "%", "proc:stat"},
	{"cpu_temperature", "temperature", "°C", "kernel-dependent", "sysfs:thermal"},
	{"memory_available", "memory", "bytes", "bytes", "proc:meminfo"},
	{"memory_used_percent", "memory", "%", "%", "proc:meminfo"},
	{"swap_used", "memory", "bytes", "bytes", "proc:meminfo"},
	{"battery_percent", "power", "%", "%", "sysfs:battery/capacity"},
	{"battery_temperature", "temperature", "°C", "0.1°C", "sysfs:battery/temp"},
	{"battery_voltage", "power", "V", "µV", "sysfs:battery/voltage_now"},
	{"battery_current", "power", "mA", "µA", "sysfs:battery/current_now"},
	{"battery_average_current", "power", "mA", "µA", "sysfs:bms/current_avg"},
	{"battery_coulomb_current", "power", "mA", "mA", "derived:charge_counter"},
	{"charge_counter", "power", "mAh", "µAh", "sysfs:battery/charge_counter"},
	{"usb_present", "power", "boolean", "boolean", "sysfs:usb/present"},
	{"usb_online", "power", "boolean", "boolean", "sysfs:usb/online"},
	{"usb_voltage", "power", "V", "µV", "sysfs:usb/voltage_now"},
	{"usb_current", "power", "mA", "µA", "sysfs:usb/input_current_now"},
	{"usb_power", "power", "W", "W", "derived:usb_voltage_current"},
	{"pd_voltage", "power", "V", "µV", "sysfs:usb/pd_voltage_max"},
	{"pd_current", "power", "mA", "µA", "sysfs:usb/pd_current_max"},
	{"charging_enabled", "power", "boolean", "boolean", "sysfs:battery/charging_enabled"},
	{"input_suspended", "power", "boolean", "boolean", "sysfs:battery/input_suspend"},
	{"charge_paused", "power", "boolean", "boolean", "battery-guard:status"},
	{"guard_low", "power", "%", "%", "battery-guard:status"},
	{"guard_high", "power", "%", "%", "battery-guard:status"},
	{"guard_enabled", "power", "boolean", "boolean", "battery-guard:configuration"},
	{"guard_healthy", "stability", "boolean", "boolean", "battery-guard:heartbeat"},
	{"gpu_temperature", "temperature", "°C", "kernel-dependent", "sysfs:thermal/gpu"},
	{"board_temperature", "temperature", "°C", "kernel-dependent", "sysfs:thermal/skin-xo"},
}

// Fixed arrays keep the two-hour ring bounded, avoiding a per-metric map for
// every sample. Zero availability means missing, never a valid zero reading.
type Point struct {
	At           int64                `json:"at"`
	MonoMS       int64                `json:"monoMs"`
	Values       [MetricCount]float64 `json:"values"`
	Raw          [MetricCount]float64 `json:"raw"`
	Availability [MetricCount]uint8   `json:"availability"`
	Filtered     uint64               `json:"filtered"`
	Fallback     uint64               `json:"fallback"`
	CPUSource    string               `json:"cpuSource,omitempty"`
}

var states = [...]State{Unavailable, Available, Unsupported, PermissionDenied, Invalid, Stale}

func (p *Point) Set(metric Metric, value, raw float64, state State) {
	if metric < 0 || metric >= MetricCount {
		return
	}
	if math.IsNaN(value) || math.IsInf(value, 0) || math.IsNaN(raw) || math.IsInf(raw, 0) {
		state = Invalid
		value = 0
		raw = 0
	}
	p.Availability[metric] = 0
	for index, known := range states {
		if known == state {
			p.Availability[metric] = uint8(index)
			break
		}
	}
	p.Values[metric], p.Raw[metric] = value, raw
}

func (p Point) Valid(metric Metric) bool { return p.Availability[metric] == 1 }
func (p Point) Reading(metric Metric) Reading {
	d := Metrics[metric]
	state := Unavailable
	if int(p.Availability[metric]) < len(states) {
		state = states[p.Availability[metric]]
	}
	r := Reading{Unit: d.Unit, RawUnit: d.RawUnit, Source: d.Source, SampledAt: p.At, Status: state, Filtered: p.Filtered&(1<<metric) != 0}
	if p.Fallback&(1<<metric) != 0 {
		switch metric {
		case PDVoltage:
			r.Source = "sysfs:usb/voltage_max"
			r.Reason = "supply_maximum_not_negotiation"
		case PDCurrent:
			r.Source = "sysfs:usb/current_max"
			r.Reason = "supply_maximum_not_negotiation"
		case ChargeCounter:
			r.Source = "sysfs:bms/charge_counter"
		}
	}
	if state == Available {
		v := p.Values[metric]
		r.Value = &v
		r.Raw = strconv.FormatFloat(p.Raw[metric], 'f', -1, 64)
	}
	if metric == CPUTemperature && p.CPUSource != "" {
		r.Source = "sysfs:thermal/" + p.CPUSource
		if p.Raw[metric] > 1000 {
			r.RawUnit = "m°C"
		} else {
			r.RawUnit = "°C"
		}
	}
	if (metric == BatteryVoltage || metric == USBVoltage || metric == PDVoltage) && p.Raw[metric] <= 1000 {
		r.RawUnit = "V"
	}
	if (metric == BatteryVoltage || metric == USBVoltage || metric == PDVoltage) && p.Raw[metric] > 1000 && p.Raw[metric] < 100000 {
		r.RawUnit = "mV"
	}
	return r
}

type DiskCounter struct {
	Key        string `json:"key"`
	Role       string `json:"role"`
	Sectors    uint64 `json:"sectors"`
	SizeBytes  uint64 `json:"sizeBytes"`
	ErrorCount uint64 `json:"errorCount"`
	ErrorState State  `json:"errorState"`
	Source     string `json:"source"`
	Userdata   bool   `json:"userdata"`
}
type USBDevice struct {
	Key  string `json:"key"`
	Role string `json:"role"`
}
type Observation struct {
	At            int64
	BootID        string
	UptimeSeconds float64
	UFS           *UFSObservation
	Disks         []DiskCounter
	DiskState     State
	WriteScope    string
	USB           []USBDevice
	USBState      State
	Capacities    map[string]Reading
	OOMCount      uint64
	OOMState      State
	Capabilities  map[string]State
	Events        []DeviceEvent
}

// Fixed event vocabulary for existing or future read-only event sources.
// Raw kernel messages, addresses and arbitrary evidence are not accepted.
type DeviceEvent struct {
	Kind string
	Key  string
	Role string
}

type Source interface{ Observe(time.Time) Observation }
type Evidence struct {
	Role           string   `json:"role,omitempty"`
	ObservedValue  *float64 `json:"observedValue,omitempty"`
	PreviousValue  *float64 `json:"previousValue,omitempty"`
	Threshold      *float64 `json:"threshold,omitempty"`
	Source         string   `json:"source"`
	Reason         string   `json:"reason,omitempty"`
	HostWriteBytes *uint64  `json:"hostWriteBytes,omitempty"`
	HostWriteAt    int64    `json:"hostWriteAt,omitempty"`
}
type Event struct {
	ID             string   `json:"id"`
	Rule           string   `json:"rule"`
	Device         string   `json:"device"`
	Kind           string   `json:"kind"`
	Severity       string   `json:"severity"`
	Title          string   `json:"title"`
	FirstAt        int64    `json:"firstAt"`
	LastAt         int64    `json:"lastAt"`
	RecoveredAt    *int64   `json:"recoveredAt"`
	Occurrences    uint64   `json:"occurrences"`
	Peak           *float64 `json:"peak"`
	Evidence       Evidence `json:"evidence"`
	EpisodeID      string   `json:"episodeId"`
	DetailComplete bool     `json:"detailComplete"`
	DetailState    string   `json:"detailState"`
}
