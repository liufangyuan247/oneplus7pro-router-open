package hardware

import (
	"context"
	"encoding/json"
	"time"
)

func appendCoarse(series *HistorySeries, b Bucket, resolution int64, location *time.Location) {
	b.Start = bucketStart(b.Start, resolution, location)
	b.Resolution = resolution
	if len(series.Points) == 0 || series.Points[len(series.Points)-1].Start != b.Start {
		series.Points = append(series.Points, b)
		return
	}
	old := &series.Points[len(series.Points)-1]
	if b.Min < old.Min {
		old.Min = b.Min
	}
	if b.Max > old.Max {
		old.Max = b.Max
	}
	old.Sum += b.Sum
	old.Count += b.Count
	old.CoverageMS += b.CoverageMS
	if b.LastAt > old.LastAt {
		old.LastAt = b.LastAt
		old.Last = b.Last
	}
}
func (s *Store) storageHistory(ctx context.Context, q HistoryQuery, result History) (History, error) {
	result.From = bucketStart(q.From, q.Resolution, s.location)
	series := HistorySeries{MetricDefinition: MetricDefinition{ID: "host_writes", Group: "storage", Unit: "bytes", Source: "sysfs:internal-ufs-sectors-written"}, Points: []Bucket{}}
	from := time.UnixMilli(q.From).In(s.location).Format("2006-01-02")
	to := time.UnixMilli(q.To - 1).In(s.location).Format("2006-01-02")
	rows, err := s.db.QueryContext(ctx, "SELECT day,SUM(bytes) FROM write_days WHERE role='internal' AND day>=? AND day<=? GROUP BY day ORDER BY day LIMIT 4096", from, to)
	if err != nil {
		return result, err
	}
	for rows.Next() {
		var day string
		var count int64
		if err = rows.Scan(&day, &count); err != nil {
			break
		}
		at, parseErr := time.ParseInLocation("2006-01-02", day, s.location)
		if parseErr != nil || count < 0 {
			err = ErrCorrupt
			break
		}
		start := bucketStart(at.UnixMilli(), q.Resolution, s.location)
		v := float64(count)
		if n := len(series.Points); n > 0 && series.Points[n-1].Start == start {
			b := &series.Points[n-1]
			b.Sum += v
			b.Min = b.Sum
			b.Max = b.Sum
			b.Last = b.Sum
			b.LastAt = at.UnixMilli()
		} else {
			series.Points = append(series.Points, Bucket{Metric: -1, Resolution: q.Resolution, Start: start, Min: v, Max: v, Sum: v, Count: 1, Last: v, LastAt: at.UnixMilli()})
		}
	}
	if err == nil {
		err = rows.Err()
	}
	rows.Close()
	if err != nil {
		return result, err
	}
	result.Series = append(result.Series, series)
	// Last state in each day/week; grade changes remain separately visible as
	// events. Never average numerical health codes or synthesize absent days.
	rows, err = s.db.QueryContext(ctx, `SELECT at,observation FROM ufs WHERE at IN (SELECT MAX(at) FROM ufs WHERE at>=? AND at<? GROUP BY at/? ORDER BY MAX(at) LIMIT 4096) ORDER BY at`, bucketStart(q.From, 86400, s.location), q.To, q.Resolution*1000)
	if err != nil {
		return result, err
	}
	grades := []HistorySeries{}
	for _, name := range UFSNames {
		grades = append(grades, HistorySeries{MetricDefinition: MetricDefinition{ID: name, Group: "storage", Unit: "code", Source: "sysfs:ufs-health-descriptor"}, Points: []Bucket{}})
	}
	for rows.Next() {
		var raw []byte
		var dayAt int64
		var ufs UFSObservation
		if err = rows.Scan(&dayAt, &raw); err != nil {
			break
		}
		if err = json.Unmarshal(raw, &ufs); err != nil {
			break
		}
		for i, name := range UFSNames {
			field := ufs.Fields[name]
			if field.Status != Available || field.Code == nil {
				continue
			}
			v := float64(*field.Code)
			grades[i].Points = append(grades[i].Points, Bucket{Metric: -1, Resolution: q.Resolution, Start: bucketStart(dayAt, q.Resolution, s.location), Min: v, Max: v, Sum: v, Count: 1, Last: v, LastAt: ufs.At})
		}
	}
	if err == nil {
		err = rows.Err()
	}
	rows.Close()
	if err != nil {
		return result, err
	}
	result.Series = append(result.Series, grades...)
	page, err := s.Events(ctx, EventQuery{From: q.From, To: q.To, Limit: 100})
	result.Events = page.Events
	return result, err
}
