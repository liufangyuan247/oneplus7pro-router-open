package main

import (
	"oneplus-router-admin/hardware"
	"strings"
)

type hardwarePoint = hardware.Point

const hardwareChargeCounter = hardware.ChargeCounter

func setHardwareCoulomb(p *hardwarePoint, value float64) {
	p.Set(hardware.BatteryCoulombCurrent, value, value, hardware.Available)
}

var hardwareReadInt = hardware.ReadInt

func hardwareAvailable(state hardware.State) bool { return state == hardware.Available }

var powerMetrics = map[string]hardware.Metric{
	"battery/capacity": hardware.BatteryPercent, "battery/temp": hardware.BatteryTemperature,
	"battery/voltage_now": hardware.BatteryVoltage, "battery/current_now": hardware.BatteryCurrent,
	"bms/current_avg": hardware.BatteryAverageCurrent, "battery/charge_counter": hardware.ChargeCounter, "bms/charge_counter": hardware.ChargeCounter,
	"usb/present": hardware.USBPresent, "usb/online": hardware.USBOnline, "usb/voltage_now": hardware.USBVoltage, "usb/input_current_now": hardware.USBCurrent,
	"usb/pd_voltage_max": hardware.PDVoltage, "usb/voltage_max": hardware.PDVoltage, "usb/pd_current_max": hardware.PDCurrent, "usb/current_max": hardware.PDCurrent,
	"battery/charging_enabled": hardware.ChargingEnabled, "battery/input_suspend": hardware.InputSuspended,
}

// Captures the same sysfs reads already used by readPower. A nil target keeps
// the old snapshot contract and introduces no additional hardware accesses.
func capturePowerInt(p *hardwarePoint, path string) int {
	if p == nil {
		return readInt(path)
	}
	raw, state, _ := hardware.ReadInt(path)
	name := strings.TrimPrefix(path, "/sys/class/power_supply/")
	metric, ok := powerMetrics[name]
	if ok {
		if name == "usb/voltage_max" || name == "usb/current_max" || name == "bms/charge_counter" {
			p.Fallback |= 1 << metric
		} else {
			p.Fallback &^= 1 << metric
		}
		value := float64(raw)
		switch metric {
		case hardware.BatteryTemperature:
			value /= 10
		case hardware.BatteryVoltage, hardware.USBVoltage, hardware.PDVoltage:
			value = powerSupplyVoltage(int(raw))
		case hardware.BatteryCurrent, hardware.BatteryAverageCurrent, hardware.ChargeCounter, hardware.USBCurrent, hardware.PDCurrent:
			value /= 1000
		}
		switch metric {
		case hardware.BatteryVoltage, hardware.USBVoltage, hardware.PDVoltage:
			if raw < 0 || (metric == hardware.BatteryVoltage && raw == 0) {
				state = hardware.Invalid
			}
		case hardware.BatteryPercent:
			if raw < 0 || raw > 100 {
				state = hardware.Invalid
			}
		case hardware.USBPresent, hardware.USBOnline, hardware.ChargingEnabled, hardware.InputSuspended:
			if raw != 0 && raw != 1 {
				state = hardware.Invalid
			}
		}
		p.Set(metric, value, float64(raw), state)
	}
	return int(raw)
}
func (s *Server) submitHardwareSample(p *hardwarePoint, cpu float64, cpuValid bool, thermals []ThermalInfo, memory MemoryInfo) {
	if p == nil {
		return
	}
	if cpuValid {
		p.Set(hardware.CPUUsage, cpu, cpu, hardware.Available)
	}
	found := false
	for _, t := range thermals {
		if strings.HasPrefix(t.Type, "cpu") || strings.HasPrefix(t.Type, "cpuss") {
			if !found || t.Temp > p.Values[hardware.CPUTemperature] {
				p.Set(hardware.CPUTemperature, t.Temp, t.Raw, hardware.Available)
				p.CPUSource = t.Name
				found = true
			}
		}
	}
	if memory.Valid && memory.Total > 0 && memory.Available <= memory.Total {
		p.Set(hardware.MemoryAvailable, float64(memory.Available), float64(memory.Available), hardware.Available)
		p.Set(hardware.MemoryUsedPercent, 100*float64(memory.Used)/float64(memory.Total), 100*float64(memory.Used)/float64(memory.Total), hardware.Available)
	}
	if memory.SwapValid {
		p.Set(hardware.SwapUsed, float64(memory.SwapUsed), float64(memory.SwapUsed), hardware.Available)
	}
	for _, t := range thermals {
		metric := hardware.Metric(-1)
		if strings.Contains(t.Type, "gpu") {
			metric = hardware.GPUTemperature
		}
		if strings.Contains(t.Type, "skin") || strings.Contains(t.Type, "xo-therm") {
			metric = hardware.BoardTemperature
		}
		if metric >= 0 && (!p.Valid(metric) || t.Temp > p.Values[metric]) {
			p.Set(metric, t.Temp, t.Raw, hardware.Available)
		}
	}
	s.hardware.Submit(*p)
}
func finishPowerSample(p *hardwarePoint, st BatteryGuardStatus, filtered bool) {
	if p == nil {
		return
	}
	if p.Valid(hardware.USBVoltage) && p.Valid(hardware.USBCurrent) {
		value := p.Values[hardware.USBVoltage] * p.Values[hardware.USBCurrent] / 1000
		p.Set(hardware.USBPower, value, value, hardware.Available)
	}
	if filtered {
		p.Filtered |= 1<<hardware.USBPower | 1<<hardware.USBCurrent
	}
	if st.Observed {
		enabled := 0.0
		if st.ConfiguredEnabled {
			enabled = 1
		}
		healthy := 0.0
		if st.Healthy {
			healthy = 1
		}
		p.Set(hardware.GuardEnabled, enabled, enabled, hardware.Available)
		p.Set(hardware.GuardHealthy, healthy, healthy, hardware.Available)
		if st.Healthy {
			p.Set(hardware.GuardLow, float64(st.Low), float64(st.Low), hardware.Available)
			p.Set(hardware.GuardHigh, float64(st.High), float64(st.High), hardware.Available)
			paused := 0.0
			if st.Paused {
				paused = 1
			}
			p.Set(hardware.ChargePaused, paused, paused, hardware.Available)
		}
	}
}
