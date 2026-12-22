package hardware

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const fixtureTime = int64(1767268800000)

func powerPoint(seconds int64, percent, current, low float64) Point {
	p := Point{At: fixtureTime + seconds*1000, MonoMS: seconds * 1000}
	for m, v := range map[Metric]float64{BatteryPercent: percent, BatteryCurrent: current, GuardLow: low, GuardHigh: 35, GuardEnabled: 1, GuardHealthy: 1, ChargingEnabled: 1, InputSuspended: 0, ChargePaused: 0, USBPresent: 1, USBOnline: 1, USBVoltage: 5, PDVoltage: 5, BatteryTemperature: 29, CPUTemperature: 35} {
		p.Set(m, v, v, Available)
	}
	return p
}
func matching(e *engine, rule string) []Event {
	result := []Event{}
	for _, event := range e.events {
		if event.Rule == rule {
			result = append(result, event)
		}
	}
	return result
}
func TestT04PolicyBandAndFilteredDipAreNotPowerFaults(t *testing.T) {
	e := newEngine(time.UTC)
	for sec := int64(0); sec <= 620; sec += 5 {
		percent := 35.0
		if sec > 300 {
			percent = 31
		}
		p := powerPoint(sec, percent, 200, 25)
		p.Set(ChargePaused, 1, 1, Available)
		if sec == 400 {
			p.Set(USBVoltage, 4.2, 4200, Available)
			p.Filtered = 1 << USBPower
		}
		e.point(p)
	}
	if len(matching(e, "below_guard_drain")) != 0 || len(matching(e, "usb_low_voltage")) != 0 {
		t.Fatal("policy or filtered sample misclassified")
	}
	p := powerPoint(625, 31, 0, 25)
	p.Set(USBVoltage, 0, 0, Unsupported)
	if p.Reading(USBVoltage).Value != nil {
		t.Fatal("missing voltage rendered zero")
	}
	if !p.Valid(BatteryCurrent) || *p.Reading(BatteryCurrent).Value != 0 {
		t.Fatal("valid zero current lost")
	}
}
func TestT05SingleDrainIncidentRecoveryAndActualLowerLimit(t *testing.T) {
	e := newEngine(time.UTC)
	for sec := int64(0); sec <= 200; sec += 5 {
		e.point(powerPoint(sec, 23, 200, 25))
	}
	events := matching(e, "below_guard_drain")
	if len(events) != 1 || events[0].RecoveredAt != nil || events[0].Peak == nil {
		t.Fatalf("no unique live event: %+v", events)
	}
	if len(e.incidents[events[0].EpisodeID]) == 0 {
		t.Fatal("pre-trigger detail missing")
	}
	for sec := int64(205); sec <= 400; sec += 5 {
		e.point(powerPoint(sec, 24, -300, 25))
	}
	events = matching(e, "below_guard_drain")
	if len(events) != 1 || events[0].RecoveredAt == nil {
		t.Fatal("no single recovery")
	}
	second := newEngine(time.UTC)
	for sec := int64(0); sec <= 200; sec += 5 {
		second.point(powerPoint(sec, 23, 200, 20))
	}
	if len(matching(second, "below_guard_drain")) != 0 {
		t.Fatal("hardcoded lower threshold")
	}
}
func TestT05MissingSamplesCannotRecoverOrCompleteAnInterval(t *testing.T) {
	e := newEngine(time.UTC)
	for sec := int64(0); sec <= 200; sec += 5 {
		e.point(powerPoint(sec, 23, 200, 25))
	}
	for sec := int64(205); sec <= 500; sec += 5 {
		p := powerPoint(sec, 23, -300, 25)
		p.Set(BatteryCurrent, 0, 0, Unavailable)
		e.point(p)
	}
	if matching(e, "below_guard_drain")[0].RecoveredAt != nil {
		t.Fatal("unknown cleared alert")
	}
	delayed := newEngine(time.UTC)
	delayed.point(powerPoint(0, 23, 200, 25))
	delayed.point(powerPoint(180, 23, 200, 25))
	if len(matching(delayed, "below_guard_drain")) != 0 {
		t.Fatal("gap advanced timer")
	}
}
func TestT06RestartsLastCommitAndInterruptedIncident(t *testing.T) {
	s, _ := fixtureStore(t)
	ctx := context.Background()
	e := newEngine(time.UTC)
	e.observation(Observation{At: fixtureTime, BootID: "boot-a", UptimeSeconds: 100})
	for sec := int64(0); sec <= 200; sec += 5 {
		e.point(powerPoint(sec, 23, 200, 25))
	}
	if _, err := s.Commit(ctx, e.batch(fixtureTime+200000)); err != nil {
		t.Fatal(err)
	}
	metadata, _ := s.AllMetadata(ctx)
	active, _ := s.ActiveEvents(ctx)
	e2 := newEngine(time.UTC)
	e2.restore(metadata, active)
	e2.lastCommit = fixtureTime + 200000
	e2.observation(Observation{At: fixtureTime + 300000, BootID: "boot-a", UptimeSeconds: 400})
	if len(matching(e2, "backend_restart")) != 1 || len(matching(e2, "system_restart")) != 0 {
		t.Fatal("backend restart confused with system restart")
	}
	events := matching(e2, "below_guard_drain")
	if len(events) != 1 || events[0].DetailState != "interrupted" {
		t.Fatal("open event not restored")
	}
	e2.observation(Observation{At: fixtureTime + 400000, BootID: "boot-b", UptimeSeconds: 10})
	if len(matching(e2, "system_restart")) != 1 {
		t.Fatal("boot change lost")
	}
	if e2.stats.MissingMS != 100000 {
		t.Fatal("gap missing", e2.stats.MissingMS)
	}
}
func TestT07WeightedBucketsPeaksBoundaryCoverageAndClockRollback(t *testing.T) {
	e := newEngine(time.UTC)
	base := fixtureTime / 60000 * 60000
	for i, v := range []float64{10, 20, 90} {
		p := Point{At: base + 55000 + int64(i)*5000, MonoMS: int64(i+1) * 5000}
		p.Set(CPUTemperature, v, v, Available)
		e.point(p)
	}
	old := e.buckets[bucketKey{CPUTemperature, 60, base}]
	current := e.buckets[bucketKey{CPUTemperature, 60, base + 60000}]
	if old.CoverageMS != 5000 || current.CoverageMS != 5000 || current.Max != 90 || current.Sum/float64(current.Count) != 55 {
		t.Fatalf("wrong rollup: %+v %+v", old, current)
	}
	hour := e.buckets[bucketKey{CPUTemperature, 3600, bucketStart(base, 3600, time.UTC)}]
	if hour.Count != 3 || hour.Sum != 120 || hour.Max != 90 {
		t.Fatal("weighted parent wrong", hour)
	}
	duplicate := Point{At: base + 65000, MonoMS: 15000}
	duplicate.Set(CPUTemperature, 1000, 1000, Available)
	e.point(duplicate)
	if e.buckets[bucketKey{CPUTemperature, 3600, bucketStart(base, 3600, time.UTC)}].Count != 3 {
		t.Fatal("duplicate sample accounted")
	}
	rollback := Point{At: base + 30000, MonoMS: 20000}
	rollback.Set(CPUTemperature, 30, 30, Available)
	e.point(rollback)
	if len(matching(e, "clock_change")) != 1 {
		t.Fatal("clock rollback not retained")
	}
}
func TestT07TwoYearsRetentionAndDailyHistoryPreserved(t *testing.T) {
	s, _ := fixtureStore(t)
	ctx := context.Background()
	now := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	e := newEngine(time.UTC)
	// Sparse virtual-clock points model gaps, not fabricated continuous coverage.
	for day := 0; day < 740; day++ {
		at := now.AddDate(0, 0, day)
		p := Point{At: at.UnixMilli(), MonoMS: int64(day)*86400000 + 1}
		p.Set(CPUTemperature, float64(30+day%20), 0, Available)
		e.point(p)
		if _, err := s.Commit(ctx, e.batch(p.At)); err != nil {
			t.Fatal(err)
		}
		e.committed(p.At)
	}
	end := now.AddDate(0, 0, 740)
	if err := s.Maintain(ctx, end); err != nil {
		t.Fatal(err)
	}
	var minute, daily int
	s.db.QueryRow("SELECT COUNT(*) FROM metrics WHERE resolution=60").Scan(&minute)
	s.db.QueryRow("SELECT COUNT(*) FROM metrics WHERE resolution=86400").Scan(&daily)
	if minute > 7 || daily != 740 {
		t.Fatalf("retention minute=%d daily=%d", minute, daily)
	}
	history, err := s.History(ctx, HistoryQuery{Group: "temperature", From: now.UnixMilli(), To: end.UnixMilli(), Resolution: 86400})
	if err != nil || len(history.Series[1].Points) != 740 {
		t.Fatal("long-term summaries lost", err)
	}
	if s.Bytes() > s.budget {
		t.Fatal("budget exceeded")
	}
}
func TestT08BusyReadOnlyCorruptionBudgetAndBoundedQueue(t *testing.T) {
	s, path := fixtureStore(t)
	ctx := context.Background()
	_, err := s.db.Exec("BEGIN IMMEDIATE")
	if err != nil {
		t.Fatal(err)
	}
	other, err := OpenStore(path, time.FixedZone("unused", 0), 0, true)
	if other != nil {
		other.Close()
	} // timezone mismatch is rejected without changing history
	if err == nil {
		t.Fatal("timezone mismatch accepted")
	}
	s.db.Exec("ROLLBACK")
	ro, err := OpenStore(path, s.location, 0, true)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = ro.Commit(ctx, Batch{At: fixtureTime}); !errors.Is(err, ErrReadOnly) {
		t.Fatal(err)
	}
	ro.Close()
	s.budget = 1
	if _, err = s.Commit(ctx, Batch{At: fixtureTime}); !errors.Is(err, ErrBudget) {
		t.Fatal("budget ignored")
	}
	bad := filepath.Join(t.TempDir(), "health.db")
	original := []byte("fixture corrupt database preserved")
	os.WriteFile(bad, original, 0600)
	if _, err = OpenStore(bad, time.UTC, 0, false); !errors.Is(err, ErrCorrupt) {
		t.Fatal(err)
	}
	content, _ := os.ReadFile(bad)
	if string(content) != string(original) {
		t.Fatal("corrupt file overwritten")
	}
	m := &Monitor{config: Config{Enabled: true}, ctx: context.Background(), points: make(chan Point, 1)}
	if !m.Submit(powerPoint(0, 35, 0, 25)) || m.Submit(powerPoint(5, 35, 0, 25)) || m.dropped.Load() != 1 {
		t.Fatal("queue not bounded")
	}
}
func TestT09USBAndIOClassificationAndPrivacy(t *testing.T) {
	e := newEngine(time.UTC)
	d := USBDevice{Key: "hashed-device", Role: "storage"}
	disk := DiskCounter{Key: "hash-ufs", Role: "internal", ErrorState: Available}
	e.observation(Observation{At: fixtureTime, USBState: Available, USB: []USBDevice{d}, Disks: []DiskCounter{disk}})
	for i := int64(1); i <= 3; i++ {
		disk.ErrorCount = uint64(i)
		e.observation(Observation{At: fixtureTime + i*30000, USBState: Available, Disks: []DiskCounter{disk}})
		e.observation(Observation{At: fixtureTime + i*30000 + 15000, USBState: Available, USB: []USBDevice{d}})
	}
	if len(matching(e, "usb_flapping")) != 1 || len(matching(e, "io_error")) != 1 {
		t.Fatal("event dedup missing")
	}
	if matching(e, "usb_disconnect")[0].Evidence.Role != "storage" || matching(e, "io_error")[0].Evidence.Role != "internal" {
		t.Fatal("roles confused")
	}
	e.observation(Observation{At: fixtureTime + 200000, USBState: PermissionDenied})
	if len(matching(e, "usb_disconnect")) != 1 {
		t.Fatal("permission failure treated as disconnect")
	}
	raw, _ := json.Marshal(e.batch(fixtureTime + 200000))
	for _, secret := range []string{"serial", "token", "192.168", "commandLine", "kernelLog"} {
		if strings.Contains(string(raw), secret) {
			t.Fatalf("unsafe evidence %s", secret)
		}
	}
}
func TestT10BoundsAutoResolutionAndEventCursor(t *testing.T) {
	for _, q := range []HistoryQuery{{"../proc", 1, 10000, 60}, {"power", 1, 1, 0}, {"power", 1, math.MaxInt64, 0}, {"power", 1, 1000, 7}} {
		if _, err := ValidateHistory(q); err == nil {
			t.Fatal("invalid query accepted", q)
		}
	}
	q, err := ValidateHistory(HistoryQuery{"power", fixtureTime, fixtureTime + 365*86400000, 60})
	if err != nil || q.Resolution != 86400 {
		t.Fatal("query not bounded", q, err)
	}
	s, _ := fixtureStore(t)
	e := newEngine(time.UTC)
	for i := int64(0); i < 50; i++ {
		e.notice("fixture", strconvID(i), "fixture", fixtureTime+i, Evidence{Source: "fixture"})
	}
	if _, err = s.Commit(context.Background(), e.batch(fixtureTime+100)); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(context.Background(), EventQuery{From: 1, To: fixtureTime + 1000, Limit: 30})
	if err != nil || len(page.Events) != 30 || page.Next == "" {
		t.Fatal("pagination failed", err)
	}
	next, err := s.Events(context.Background(), EventQuery{From: 1, To: fixtureTime + 1000, Limit: 30, Cursor: page.Next})
	if err != nil || len(next.Events) != 20 || next.Events[0].ID == page.Events[29].ID {
		t.Fatal("cursor duplicate", err)
	}
}
func strconvID(n int64) string { return time.UnixMilli(n).Format("150405.000") }
func TestT12DisableReenablePreservesDatabase(t *testing.T) {
	path := t.TempDir()
	m, err := NewMonitor(Config{Directory: path, Enabled: true, ManualSource: true})
	if err != nil {
		t.Fatal(err)
	}
	m.SubmitObservation(Observation{At: fixtureTime, BootID: "fixture"})
	m.Submit(powerPoint(0, 35, 0, 25))
	m.Submit(powerPoint(5, 35, 0, 25))
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if err = m.Close(ctx); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(path, "health.db")
	before, _ := os.ReadFile(file)
	disabled, err := NewMonitor(Config{Directory: path, Enabled: false, ManualSource: true})
	if err != nil {
		t.Fatal(err)
	}
	if disabled.Submit(powerPoint(15, 35, 0, 25)) {
		t.Fatal("disabled source accepted")
	}
	if err = disabled.Close(ctx); err != nil {
		t.Fatal(err)
	}
	after, _ := os.ReadFile(file)
	if string(before) != string(after) {
		t.Fatal("disabled monitor wrote history")
	}
}
func BenchmarkHardwarePoint(b *testing.B) {
	e := newEngine(time.UTC)
	for i := 0; i < b.N; i++ {
		p := powerPoint(int64(i)*5, 35, 10, 25)
		e.point(p)
		if i%12 == 0 {
			e.committed(p.At)
		}
	}
}
