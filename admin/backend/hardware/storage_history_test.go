package hardware

import (
	"context"
	"encoding/json"
	"testing"
	"time"
)

func TestStorageHistoryTenYearsIsBoundedAndWritesAreSummed(t *testing.T) {
	s, _ := fixtureStore(t)
	ctx := context.Background()
	start := time.Date(2016, 1, 1, 0, 0, 0, 0, s.location)
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	for day := 0; day < 3660; day++ {
		at := start.AddDate(0, 0, day)
		if _, err = tx.Exec("INSERT INTO write_days VALUES(?,?,?,?)", at.Format("2006-01-02"), "fixture", "internal", 1024); err != nil {
			t.Fatal(err)
		}
		code := "2"
		if day >= 3650 {
			code = "3"
		}
		u := UFSObservation{At: at.Add(12 * time.Hour).UnixMilli(), Fields: map[string]UFSField{"life_time_estimation_a": DecodeUFS("life_time_estimation_a", code, Available, "fixture", at.UnixMilli())}}
		raw, _ := json.Marshal(u)
		if _, err = tx.Exec("INSERT INTO ufs VALUES(?,?)", at.UnixMilli(), raw); err != nil {
			t.Fatal(err)
		}
	}
	if err = tx.Commit(); err != nil {
		t.Fatal(err)
	}
	q, err := ValidateHistory(HistoryQuery{Group: "storage", From: start.UnixMilli(), To: start.AddDate(0, 0, 3660).UnixMilli()})
	if err != nil || q.Resolution != 604800 {
		t.Fatal("long range not downsampled", q, err)
	}
	result, err := s.History(ctx, q)
	if err != nil {
		t.Fatal(err)
	}
	if len(result.Series) != 4 || len(result.Series[0].Points) > 1500 {
		t.Fatal("unbounded storage history")
	}
	total := 0.0
	for _, b := range result.Series[0].Points {
		total += b.Sum
		if b.Count != 1 {
			t.Fatal("counter was averaged")
		}
	}
	if total != 3660*1024 {
		t.Fatal("writes lost/doubled", total)
	}
	points := result.Series[2].Points
	if len(points) == 0 || len(points) > 1500 || points[len(points)-1].Last != 3 {
		t.Fatal("grade last state not preserved")
	}
	if len(points) != len(result.Series[0].Points) {
		t.Fatal("UFS and write time axes diverged")
	}
	for i, p := range points {
		if p.Start != result.Series[0].Points[i].Start {
			t.Fatal("UFS daily states shifted across weekly boundary")
		}
	}
}
func TestWeeklyRollupsPreserveWeightedMeanAndPeak(t *testing.T) {
	series := HistorySeries{}
	first := Bucket{Start: fixtureTime, Min: 10, Max: 10, Sum: 10, Count: 1, Last: 10, LastAt: fixtureTime, CoverageMS: 5000}
	second := Bucket{Start: fixtureTime + 86400000, Min: 10, Max: 40, Sum: 60, Count: 3, Last: 40, LastAt: fixtureTime + 86400000, CoverageMS: 15000}
	appendCoarse(&series, first, 604800, time.UTC)
	appendCoarse(&series, second, 604800, time.UTC)
	if len(series.Points) != 1 {
		t.Fatal("fixture crossed weekly boundary")
	}
	b := series.Points[0]
	if b.Sum/float64(b.Count) != 17.5 || b.Max != 40 || b.CoverageMS != 20000 || b.Last != 40 {
		t.Fatal("coarse rollup lost peak/weight/coverage", b)
	}
}
