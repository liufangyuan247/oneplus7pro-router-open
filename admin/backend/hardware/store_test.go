package hardware

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func fixtureStore(t *testing.T) (*Store, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "history.db")
	zone, err := time.LoadLocation("Asia/Shanghai")
	if err != nil {
		t.Fatal(err)
	}
	s, err := OpenStore(path, zone, 0, false)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	return s, path
}

func counterObservation(at int64, uptime float64, boot string, count uint64) Observation {
	return Observation{At: at, UptimeSeconds: uptime, BootID: boot, Disks: []DiskCounter{{Key: "fixture-internal", Role: "internal", Sectors: count}, {Key: "fixture-external", Role: "external", Sectors: count * 2}}}
}

func TestT03CounterTransactionsReopenResetAndRoleSeparation(t *testing.T) {
	s, path := fixtureStore(t)
	ctx := context.Background()
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	at := now.UnixMilli()
	for _, sample := range []Observation{counterObservation(at, 100, "boot-a", 5000), counterObservation(at+60000, 160, "boot-a", 7048)} {
		if _, err := s.Commit(ctx, Batch{Observation: &sample, At: sample.At}); err != nil {
			t.Fatal(err)
		}
	}
	stats, err := s.WriteSummary(ctx, now)
	if err != nil || stats.Total != 1048576 || stats.Today != 1048576 {
		t.Fatalf("wrong accounting %+v %v", stats, err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	zone, _ := time.LoadLocation("Asia/Shanghai")
	second, err := OpenStore(path, zone, 0, false)
	if err != nil {
		t.Fatal(err)
	}
	defer second.Close()
	replay := counterObservation(at+60000, 160, "boot-a", 7048)
	if _, err := second.Commit(ctx, Batch{Observation: &replay, At: replay.At}); err != nil {
		t.Fatal(err)
	}
	stats, err = second.WriteSummary(ctx, now)
	if err != nil || stats.Total != 1048576 {
		t.Fatal("backend restart double counted")
	}
	reset := counterObservation(at+120000, 220, "boot-a", 1)
	results, err := second.Commit(ctx, Batch{Observation: &reset, At: reset.At})
	if err != nil || results[0].Reason != "counter_regressed" || results[0].Bytes != 0 {
		t.Fatalf("counter reset jumped: %+v %v", results, err)
	}
	reboot := counterObservation(at+180000, 10, "boot-b", 999999)
	results, err = second.Commit(ctx, Batch{Observation: &reboot, At: reboot.At})
	if err != nil || results[0].Bytes != 0 {
		t.Fatal("boot change counted prior writes")
	}
}

func TestT03CounterRollbackDoesNotAdvanceBaselineBeforeAccounting(t *testing.T) {
	s, _ := fixtureStore(t)
	ctx := context.Background()
	at := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC).UnixMilli()
	first := counterObservation(at, 100, "boot", 10)
	if _, err := s.Commit(ctx, Batch{Observation: &first, At: at}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.db.Exec("CREATE TRIGGER fixture_failure BEFORE INSERT ON metadata WHEN NEW.key='last_commit' BEGIN SELECT RAISE(ABORT,'fixture full'); END"); err != nil {
		t.Fatal(err)
	}
	next := counterObservation(at+60000, 160, "boot", 2058)
	if _, err := s.Commit(ctx, Batch{Observation: &next, At: next.At}); err == nil {
		t.Fatal("fixture failure not exercised")
	}
	if _, err := s.db.Exec("DROP TRIGGER fixture_failure"); err != nil {
		t.Fatal(err)
	}
	results, err := s.Commit(ctx, Batch{Observation: &next, At: next.At})
	if err != nil || results[0].Bytes != 1048576 {
		t.Fatalf("lost/double delta: %+v %v", results, err)
	}
}

func TestT07CrossDayGapIsUnallocatedAndRollupsAreIdempotent(t *testing.T) {
	s, _ := fixtureStore(t)
	ctx := context.Background()
	zone, _ := time.LoadLocation("Asia/Shanghai")
	at := time.Date(2026, 1, 1, 23, 59, 0, 0, zone).UnixMilli()
	first := counterObservation(at, 100, "boot", 1)
	second := counterObservation(at+180000, 280, "boot", 2049)
	if _, err := s.Commit(ctx, Batch{Observation: &first, At: first.At}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Commit(ctx, Batch{Observation: &second, At: second.At}); err != nil {
		t.Fatal(err)
	}
	stats, err := s.WriteSummary(ctx, time.UnixMilli(second.At))
	if err != nil || stats.Total != 1048576 || stats.Unassigned != 1048576 || stats.Today != 0 {
		t.Fatalf("cross-day gap assigned to recovery day: %+v %v", stats, err)
	}
	b := Bucket{Metric: CPUTemperature, Resolution: 60, Start: second.At / 60000 * 60000, Min: 34, Max: 90, Sum: 124, Count: 2, CoverageMS: 10000, Last: 90, LastAt: second.At}
	for i := 0; i < 2; i++ {
		if _, err := s.Commit(ctx, Batch{Buckets: []Bucket{b}, At: second.At}); err != nil {
			t.Fatal(err)
		}
	}
	loaded, err := s.LoadBuckets(ctx, time.UnixMilli(second.At))
	if err != nil || len(loaded) != 1 || loaded[0].Count != 2 || loaded[0].Max != 90 {
		t.Fatalf("repeated commit amplified data: %+v %v", loaded, err)
	}
}

func TestT08CorruptAndNewerDatabaseArePreserved(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "corrupt.db")
	original := []byte("a deliberately corrupt fixture")
	if err := os.WriteFile(path, original, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := OpenStore(path, time.UTC, 0, false); !errors.Is(err, ErrCorrupt) {
		t.Fatalf("corruption was accepted: %v", err)
	}
	if after, _ := os.ReadFile(path); string(after) != string(original) {
		t.Fatal("corrupt file overwritten")
	}
	s, path := fixtureStore(t)
	if _, err := s.db.Exec("PRAGMA user_version=2"); err != nil {
		t.Fatal(err)
	}
	s.Close()
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	zone, _ := time.LoadLocation("Asia/Shanghai")
	if _, err := OpenStore(path, zone, 0, false); !errors.Is(err, ErrNewerSchema) {
		t.Fatalf("newer schema not protected: %v", err)
	}
	after, _ := os.ReadFile(path)
	if string(after) != string(before) {
		t.Fatal("newer file modified")
	}
}

func TestT12ReadOnlyHistoryCanBeReopenedWithoutWrites(t *testing.T) {
	s, path := fixtureStore(t)
	obs := UFSObservation{At: 100, Fields: map[string]UFSField{"eol_info": DecodeUFS("eol_info", "1", Available, "fixture", 100)}}
	if _, err := s.Commit(context.Background(), Batch{Observation: &Observation{UFS: &obs}, At: 100}); err != nil {
		t.Fatal(err)
	}
	s.Close()
	zone, _ := time.LoadLocation("Asia/Shanghai")
	reader, err := OpenStore(path, zone, 0, true)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	if _, err := reader.Commit(context.Background(), Batch{}); !errors.Is(err, ErrReadOnly) {
		t.Fatal("read-only mode wrote")
	}
	if got, err := reader.LatestUFS(context.Background()); err != nil || got.Fields["eol_info"].Label != "备用块正常" {
		t.Fatal("read-only history unavailable")
	}
}
