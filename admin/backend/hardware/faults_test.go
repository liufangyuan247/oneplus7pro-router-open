package hardware

import (
	"context"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestT08BusyFullAndReadOnlyCanRecoverWithoutDroppingHistory(t *testing.T) {
	s, path := fixtureStore(t)
	ctx := context.Background()
	other, err := OpenStore(path, s.location, 0, false)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close()
	if _, err = s.db.Exec("BEGIN IMMEDIATE"); err != nil {
		t.Fatal(err)
	}
	started := time.Now()
	_, err = other.Commit(ctx, Batch{At: fixtureTime, Metadata: map[string]string{"fixture": "locked"}})
	if err == nil || storageReason(err) != "history_busy" || time.Since(started) > time.Second {
		t.Fatalf("busy not bounded: %v", err)
	}
	s.db.Exec("ROLLBACK")
	if _, err = other.Commit(ctx, Batch{At: fixtureTime, Metadata: map[string]string{"fixture": "unlocked"}}); err != nil {
		t.Fatal(err)
	}
	s.db.Exec("PRAGMA query_only=ON")
	if _, err = s.Commit(ctx, Batch{At: fixtureTime + 1}); err == nil || storageReason(err) != "read_only" {
		t.Fatalf("read-only classification: %v", err)
	}
	s.db.Exec("PRAGMA query_only=OFF")
	var pages int
	if err = s.db.QueryRow("PRAGMA page_count").Scan(&pages); err != nil {
		t.Fatal(err)
	}
	s.db.Exec("PRAGMA max_page_count=" + strconv.Itoa(pages))
	big := Event{ID: "fixture-full", Title: strings.Repeat("x", 128*1024), FirstAt: fixtureTime, LastAt: fixtureTime}
	if _, err = s.Commit(ctx, Batch{At: fixtureTime + 2, Events: []Event{big}}); err == nil || storageReason(err) != "storage_budget_exhausted" {
		t.Fatalf("full classification: %v", err)
	}
	s.db.Exec("PRAGMA max_page_count=32768")
	if _, err = s.Commit(ctx, Batch{At: fixtureTime + 3}); err != nil {
		t.Fatal("cannot recover", err)
	}
	value, err := s.Metadata(ctx, "fixture")
	if err != nil || value != "unlocked" {
		t.Fatal("failed write destroyed earlier data")
	}
}

type blockingSource struct {
	entered chan struct{}
	release chan struct{}
}

func (s *blockingSource) Observe(time.Time) Observation {
	close(s.entered)
	<-s.release
	return Observation{}
}
func TestT08BlockedSourceDoesNotBlockSummarySubmitOrClose(t *testing.T) {
	source := &blockingSource{make(chan struct{}), make(chan struct{})}
	m, err := NewMonitor(Config{Directory: t.TempDir(), Enabled: true, Source: source})
	if err != nil {
		t.Fatal(err)
	}
	<-source.entered
	started := time.Now()
	m.Submit(powerPoint(0, 35, 0, 25))
	_ = m.Summary()
	if time.Since(started) > 100*time.Millisecond {
		t.Fatal("sensor read blocked critical path")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err = m.Close(ctx); err != nil {
		t.Fatal(err)
	}
	close(source.release)
}
func TestUFSUnknownCannotClearAndKnownSeverityCanEscalate(t *testing.T) {
	e := newEngine(time.UTC)
	for i, raw := range []string{"2", "3", "0"} {
		f := DecodeUFS("eol_info", raw, Available, "fixture", fixtureTime+int64(i))
		u := UFSObservation{At: fixtureTime + int64(i), Fields: map[string]UFSField{"eol_info": f}}
		e.observation(Observation{At: u.At, UFS: &u})
	}
	events := matching(e, "ufs_health")
	if len(events) != 1 || events[0].Severity != "critical" || events[0].RecoveredAt != nil {
		t.Fatal("UFS warning not retained/escalated", events)
	}
}

func TestT09InjectedResetStormIsWhitelistedAndBounded(t *testing.T) {
	e := newEngine(time.UTC)
	key := identity("fixture-network-adapter")
	for i := int64(0); i < 8; i++ {
		e.observation(Observation{At: fixtureTime + i*1000, Events: []DeviceEvent{{Kind: "usb_reset", Key: key, Role: "network"}, {Kind: "raw_log", Key: "credential-like-raw-key", Role: "network"}}})
	}
	if len(matching(e, "usb_reset")) != 1 || len(matching(e, "usb_flapping")) != 1 || matching(e, "usb_flapping")[0].Kind != "alert" {
		t.Fatal("reset classification or dedup wrong")
	}
	for i := 0; i < 1000; i++ {
		e.notice("storm", identity(strconv.Itoa(i)), "fixture", fixtureTime+20000, Evidence{Source: "fixture"})
	}
	if len(e.events) > 128 || len(e.post) > 4 || e.dropped == 0 {
		t.Fatal("storm bounds missing")
	}
}
func TestT07RestartClockRollbackDoesNotOverwritePersistedBuckets(t *testing.T) {
	s, _ := fixtureStore(t)
	e := newEngine(time.UTC)
	for sec := int64(0); sec <= 120; sec += 5 {
		e.point(powerPoint(sec, 35, 0, 25))
	}
	if _, err := s.Commit(context.Background(), e.batch(fixtureTime+120000)); err != nil {
		t.Fatal(err)
	}
	metadata, _ := s.AllMetadata(context.Background())
	restarted := newEngine(time.UTC)
	restarted.restore(metadata, nil)
	for sec := int64(0); sec <= 60; sec += 5 {
		p := powerPoint(sec, 90, 0, 25)
		restarted.point(p)
	}
	if len(restarted.dirty) != 0 {
		t.Fatal("clock rollback rewrote old aggregates")
	}
}
func TestUFSBaselineAndFirstSeenSurviveSameGradeAndMissingFields(t *testing.T) {
	e := newEngine(time.UTC)
	for i, raw := range []string{"2", "2", "0", "2", "3"} {
		at := fixtureTime + int64(i)*86400000
		u := UFSObservation{At: at, Fields: map[string]UFSField{"life_time_estimation_a": DecodeUFS("life_time_estimation_a", raw, Available, "fixture", at)}}
		e.observation(Observation{At: at, UFS: &u})
		if i < 4 && raw != "0" && e.ufs.Fields["life_time_estimation_a"].FirstSeenAt != fixtureTime {
			t.Fatal("same grade lost first-seen")
		}
	}
	if e.baseline["life_time_estimation_a"].SampledAt != fixtureTime || e.ufs.Fields["life_time_estimation_a"].FirstSeenAt != fixtureTime+4*86400000 {
		t.Fatal("baseline overwritten")
	}
}
func TestPrivateRuleConfigIsBoundedAndStrict(t *testing.T) {
	path := filepath.Join(t.TempDir(), "rules.json")
	rules, err := ReadRules(path)
	if err != nil || rules.CPUHigh != 85 {
		t.Fatal("missing config changed defaults")
	}
	os.WriteFile(path, []byte(`{"BatteryHigh":42,"BatteryRecover":39}`), 0600)
	rules, err = ReadRules(path)
	if err != nil || rules.BatteryHigh != 42 || rules.CPUDelayMS != 120000 {
		t.Fatal(err)
	}
	for _, raw := range []string{`{"command":"unsafe"}`, `{"CPUHigh":40,"CPURecover":80}`, `{"DrainDelayMS":1}`, `{} {}`} {
		os.WriteFile(path, []byte(raw), 0600)
		if _, err = ReadRules(path); err == nil {
			t.Fatal("invalid rules accepted", raw)
		}
	}
}

func TestRecoveredEventWithIncompletePostWindowIsInterruptedOnRestart(t *testing.T) {
	s, _ := fixtureStore(t)
	e := newEngine(time.UTC)
	for sec := int64(0); sec <= 200; sec += 5 {
		e.point(powerPoint(sec, 23, 200, 25))
	}
	for sec := int64(205); sec <= 400; sec += 5 {
		e.point(powerPoint(sec, 24, -300, 25))
	}
	if _, err := s.Commit(context.Background(), e.batch(fixtureTime+400000)); err != nil {
		t.Fatal(err)
	}
	metadata, _ := s.AllMetadata(context.Background())
	pending, err := s.PendingDetails(context.Background(), metadata)
	if err != nil || len(pending) != 1 {
		t.Fatalf("closed incomplete event not found: %v %+v", err, pending)
	}
	restored := newEngine(time.UTC)
	restored.restore(metadata, pending)
	events := matching(restored, "below_guard_drain")
	if len(events) != 1 || events[0].RecoveredAt == nil || events[0].DetailState != "interrupted" {
		t.Fatal("closed event incorrectly recording", events)
	}
}
