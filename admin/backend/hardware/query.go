package hardware

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"time"
)

const MaxHistoryPoints = 1500

type HistoryQuery struct {
	Group                string
	From, To, Resolution int64
}
type HistorySeries struct {
	MetricDefinition
	Points []Bucket `json:"points"`
}

func metricInGroup(m Metric, group string) bool {
	return Metrics[m].Group == group || (group == "power" && (m == BatteryTemperature || m == CPUUsage || m == CPUTemperature))
}

type History struct {
	From       int64           `json:"from"`
	To         int64           `json:"to"`
	Resolution int64           `json:"resolution"`
	Timezone   string          `json:"timezone"`
	Series     []HistorySeries `json:"series"`
	Events     []Event         `json:"events"`
	Status     string          `json:"status"`
	Gaps       string          `json:"gaps"`
}

func ValidateHistory(q HistoryQuery) (HistoryQuery, error) {
	if q.Group != "power" && q.Group != "temperature" && q.Group != "memory" && q.Group != "stability" && q.Group != "storage" {
		return q, errors.New("invalid_group")
	}
	if q.From <= 0 || q.To <= q.From || q.To-q.From > int64(10*366*24*time.Hour/time.Millisecond) {
		return q, errors.New("invalid_time_range")
	}
	if q.Resolution != 0 && q.Resolution != 5 && q.Resolution != 60 && q.Resolution != 300 && q.Resolution != 3600 && q.Resolution != 86400 && q.Resolution != 604800 {
		return q, errors.New("invalid_resolution")
	}
	span := q.To - q.From
	minimum := int64(60)
	switch {
	case span > int64(2*365*24*time.Hour/time.Millisecond):
		minimum = 86400
	case span > int64(90*24*time.Hour/time.Millisecond):
		minimum = 3600
	case span > int64(7*24*time.Hour/time.Millisecond):
		minimum = 300
	case span <= int64(2*time.Hour/time.Millisecond):
		minimum = 5
	}
	if q.Group == "storage" {
		minimum = 86400
	}
	if q.Resolution < minimum {
		q.Resolution = minimum
	}
	for _, r := range []int64{5, 60, 300, 3600, 86400, 604800} {
		if r >= q.Resolution && span/(r*1000) <= MaxHistoryPoints-2 {
			q.Resolution = r
			return q, nil
		}
	}
	return q, errors.New("too_many_history_points")
}
func (s *Store) History(ctx context.Context, q HistoryQuery) (History, error) {
	result := History{From: q.From, To: q.To, Resolution: q.Resolution, Timezone: s.location.String(), Series: []HistorySeries{}, Events: []Event{}, Status: "available", Gaps: "absent buckets and coverage below interval indicate missing observations; never interpolate"}
	if q.Group == "storage" {
		return s.storageHistory(ctx, q, result)
	}
	for metric, definition := range Metrics {
		if !metricInGroup(Metric(metric), q.Group) {
			continue
		}
		series := HistorySeries{MetricDefinition: definition, Points: []Bucket{}}
		storedResolution, limit := q.Resolution, MaxHistoryPoints
		if q.Resolution > 86400 {
			storedResolution = 86400
			limit = 4096
		}
		rows, err := s.db.QueryContext(ctx, `SELECT metric,resolution,start,minimum,maximum,total,n,coverage_ms,last_value,last_at FROM metrics WHERE metric=? AND resolution=? AND start>=? AND start<? ORDER BY start LIMIT ?`, metric, storedResolution, bucketStart(q.From, storedResolution, s.location), q.To, limit)
		if err != nil {
			return result, err
		}
		for rows.Next() {
			var b Bucket
			if err = rows.Scan(&b.Metric, &b.Resolution, &b.Start, &b.Min, &b.Max, &b.Sum, &b.Count, &b.CoverageMS, &b.Last, &b.LastAt); err != nil {
				break
			}
			if q.Resolution > storedResolution {
				appendCoarse(&series, b, q.Resolution, s.location)
			} else {
				series.Points = append(series.Points, b)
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
	}
	page, err := s.Events(ctx, EventQuery{From: q.From, To: q.To, Limit: 100})
	result.Events = page.Events
	return result, err
}

type EventQuery struct {
	From, To               int64
	Kind, Severity, Cursor string
	Limit                  int
}
type EventPage struct {
	Events []Event `json:"events"`
	Next   string  `json:"next"`
}

func (s *Store) Events(ctx context.Context, q EventQuery) (EventPage, error) {
	result := EventPage{Events: []Event{}}
	if q.Limit == 0 {
		q.Limit = 30
	}
	if q.Limit < 1 || q.Limit > 100 {
		return result, errors.New("invalid_limit")
	}
	query := "SELECT payload FROM events WHERE first_at>=? AND first_at<?"
	args := []any{q.From, q.To}
	if q.Kind != "" {
		query += " AND kind=?"
		args = append(args, q.Kind)
	}
	if q.Severity != "" {
		query += " AND severity=?"
		args = append(args, q.Severity)
	}
	if q.Cursor != "" {
		var at int64
		var id string
		if _, err := fmt.Sscanf(q.Cursor, "%d:%s", &at, &id); err != nil || len(id) != 32 {
			return result, errors.New("invalid_cursor")
		}
		query += " AND (first_at<? OR (first_at=? AND id<?))"
		args = append(args, at, at, id)
	}
	query += " ORDER BY first_at DESC,id DESC LIMIT ?"
	args = append(args, q.Limit+1)
	rows, err := s.db.QueryContext(ctx, query, args...)
	if err != nil {
		return result, err
	}
	defer rows.Close()
	for rows.Next() {
		var raw []byte
		var event Event
		if err = rows.Scan(&raw); err != nil {
			return result, err
		}
		if err = json.Unmarshal(raw, &event); err != nil {
			return result, err
		}
		result.Events = append(result.Events, event)
	}
	if len(result.Events) > q.Limit {
		result.Events = result.Events[:q.Limit]
		last := result.Events[len(result.Events)-1]
		result.Next = strconv.FormatInt(last.FirstAt, 10) + ":" + last.ID
	}
	return result, rows.Err()
}

type EventDetail struct {
	Event   Event                         `json:"event"`
	Points  []Point                       `json:"points"`
	Metrics [MetricCount]MetricDefinition `json:"metrics"`
}

func (s *Store) Event(ctx context.Context, id string) (EventDetail, error) {
	result := EventDetail{Points: []Point{}, Metrics: Metrics}
	var raw []byte
	if err := s.db.QueryRowContext(ctx, "SELECT payload FROM events WHERE id=?", id).Scan(&raw); err != nil {
		return result, err
	}
	if err := json.Unmarshal(raw, &result.Event); err != nil {
		return result, err
	}
	rows, err := s.db.QueryContext(ctx, "SELECT payload FROM incident_points WHERE episode=? ORDER BY at LIMIT 241", result.Event.EpisodeID)
	if err != nil {
		return result, err
	}
	defer rows.Close()
	for rows.Next() {
		var p Point
		if err = rows.Scan(&raw); err != nil {
			return result, err
		}
		if err = json.Unmarshal(raw, &p); err != nil {
			return result, err
		}
		result.Points = append(result.Points, p)
	}
	if len(result.Points) == 0 {
		result.Event.DetailState = "expired_or_unavailable"
		result.Event.DetailComplete = false
	}
	return result, rows.Err()
}
func (s *Store) ActiveEvents(ctx context.Context) ([]Event, error) {
	rows, err := s.db.QueryContext(ctx, "SELECT payload FROM events WHERE recovered_at IS NULL ORDER BY first_at DESC LIMIT 128")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	events := []Event{}
	for rows.Next() {
		var raw []byte
		var event Event
		if err = rows.Scan(&raw); err != nil {
			return nil, err
		}
		if err = json.Unmarshal(raw, &event); err != nil {
			return nil, err
		}
		events = append(events, event)
	}
	return events, rows.Err()
}

func (s *Store) PendingDetails(ctx context.Context, metadata map[string]string) ([]Event, error) {
	events := []Event{}
	var ids []string
	if metadata["pending_details"] == "" {
		return events, nil
	}
	if err := json.Unmarshal([]byte(metadata["pending_details"]), &ids); err != nil || len(ids) > 128 {
		return nil, ErrCorrupt
	}
	for _, id := range ids {
		var raw []byte
		if err := s.db.QueryRowContext(ctx, "SELECT payload FROM events WHERE id=?", id).Scan(&raw); err != nil {
			return nil, err
		}
		var event Event
		if err := json.Unmarshal(raw, &event); err != nil {
			return nil, err
		}
		if event.DetailState == "recording" && event.RecoveredAt != nil {
			events = append(events, event)
		}
	}
	return events, nil
}

// All resolutions are committed together before retention removes finer rows.
// Daily summaries and event summaries survive normal retention. Emergency
// cleanup only shortens fine history and incident payloads, never all history.
func (s *Store) Maintain(ctx context.Context, now time.Time) error {
	if s.readOnly {
		return ErrReadOnly
	}
	for _, item := range []struct {
		resolution int64
		age        time.Duration
	}{{60, 7 * 24 * time.Hour}, {300, 90 * 24 * time.Hour}, {3600, 2 * 365 * 24 * time.Hour}} {
		for batch := 0; batch < 4; batch++ {
			result, err := s.db.ExecContext(ctx, "DELETE FROM metrics WHERE (metric,resolution,start) IN (SELECT metric,resolution,start FROM metrics WHERE resolution=? AND start<? LIMIT 2048)", item.resolution, now.Add(-item.age).UnixMilli())
			if err != nil {
				return err
			}
			n, _ := result.RowsAffected()
			if n < 2048 {
				break
			}
			if err = s.checkpoint(ctx); err != nil {
				return err
			}
		}
	}
	if err := s.deleteBounded(ctx, `DELETE FROM incident_points WHERE (episode,at) IN (SELECT episode,at FROM incident_points WHERE at<? OR episode NOT IN (SELECT episode FROM events GROUP BY episode ORDER BY MAX(first_at) DESC LIMIT 100) LIMIT 256)`, 256, now.Add(-30*24*time.Hour).UnixMilli()); err != nil {
		return err
	}
	if s.Bytes() > s.budget*85/100 {
		if err := s.deleteBounded(ctx, "DELETE FROM incident_points WHERE (episode,at) IN (SELECT episode,at FROM incident_points WHERE at<? LIMIT 256)", 256, now.Add(-24*time.Hour).UnixMilli()); err != nil {
			return err
		}
		for _, resolution := range []int64{60, 300} {
			if err := s.deleteBounded(ctx, "DELETE FROM metrics WHERE (metric,resolution,start) IN (SELECT metric,resolution,start FROM metrics WHERE resolution=? AND start<? LIMIT 2048)", 2048, resolution, now.Add(-24*time.Hour).UnixMilli()); err != nil {
				return err
			}
		}
	}
	var busy, log, checkpoint int
	if err := s.db.QueryRowContext(ctx, "PRAGMA wal_checkpoint(TRUNCATE)").Scan(&busy, &log, &checkpoint); err != nil {
		return err
	}
	if s.Bytes() > s.budget {
		return ErrBudget
	}
	if s.Bytes() > s.budget*95/100 {
		var free int64
		if err := s.db.QueryRowContext(ctx, "PRAGMA freelist_count").Scan(&free); err != nil {
			return err
		}
		if free < 256 {
			return ErrBudget
		}
	}
	return nil
}

func (s *Store) deleteBounded(ctx context.Context, statement string, limit int, args ...any) error {
	for batch := 0; batch < 16; batch++ {
		result, err := s.db.ExecContext(ctx, statement, args...)
		if err != nil {
			return err
		}
		n, _ := result.RowsAffected()
		if n == 0 {
			return nil
		}
		if err = s.checkpoint(ctx); err != nil {
			return err
		}
		if n < int64(limit) {
			return nil
		}
	}
	return nil
}
func (s *Store) checkpoint(ctx context.Context) error {
	var busy, log, checkpoint int
	return s.db.QueryRowContext(ctx, "PRAGMA wal_checkpoint(TRUNCATE)").Scan(&busy, &log, &checkpoint)
}
func (s *Store) AllMetadata(ctx context.Context) (map[string]string, error) {
	result := map[string]string{}
	rows, err := s.db.QueryContext(ctx, "SELECT key,value FROM metadata")
	if err != nil {
		return result, err
	}
	defer rows.Close()
	for rows.Next() {
		var key, value string
		if err = rows.Scan(&key, &value); err != nil {
			return result, err
		}
		result[key] = value
	}
	return result, rows.Err()
}
