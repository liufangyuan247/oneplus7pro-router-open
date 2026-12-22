package hardware

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"math"
)

func ReadRules(path string) (RuleSettings, error) {
	rules := DefaultRules()
	raw, err := boundedRead(path, 4096)
	if errors.Is(err, fs.ErrNotExist) {
		return rules, nil
	}
	if err != nil {
		return rules, err
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err = decoder.Decode(&rules); err != nil {
		return rules, err
	}
	if err = decoder.Decode(new(any)); err != io.EOF {
		return rules, errors.New("invalid_rules_trailing_data")
	}
	return rules, ValidateRules(rules)
}
func ValidateRules(r RuleSettings) error {
	for _, v := range []float64{r.BatteryHigh, r.BatteryRecover, r.CPUHigh, r.CPURecover} {
		if math.IsNaN(v) || math.IsInf(v, 0) || v < 20 || v > 120 {
			return errors.New("invalid_temperature_threshold")
		}
	}
	if r.BatteryRecover >= r.BatteryHigh || r.CPURecover >= r.CPUHigh {
		return errors.New("invalid_recovery_threshold")
	}
	for _, v := range []int64{r.BatteryDelayMS, r.CPUDelayMS, r.RecoveryMS, r.DrainDelayMS, r.USBDelayMS, r.USBRecoveryMS} {
		if v < 5000 || v > 3600000 {
			return errors.New("invalid_rule_duration")
		}
	}
	return nil
}
