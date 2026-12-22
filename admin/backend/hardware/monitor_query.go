package hardware

import (
	"context"
	"errors"
)

var ErrHistoryUnavailable = errors.New("history_unavailable")
var ErrHistoryBusy = errors.New("history_query_capacity_reached")

func (m *Monitor) acquire(ctx context.Context) (func(), error) {
	select {
	case m.queries <- struct{}{}:
		return func() { <-m.queries }, nil
	default:
		return nil, ErrHistoryBusy
	}
}
func (m *Monitor) History(ctx context.Context, q HistoryQuery) (History, error) {
	q, err := ValidateHistory(q)
	if err != nil {
		return History{}, err
	}
	release, err := m.acquire(ctx)
	if err != nil {
		return History{}, err
	}
	defer release()
	if q.Resolution == 5 {
		reply := make(chan []Point, 1)
		select {
		case m.ringRequests <- reply:
		case <-ctx.Done():
			return History{}, ctx.Err()
		case <-m.done:
			return History{}, ErrHistoryUnavailable
		}
		var points []Point
		select {
		case points = <-reply:
		case <-ctx.Done():
			return History{}, ctx.Err()
		}
		result := History{From: q.From, To: q.To, Resolution: 5, Timezone: m.config.Timezone, Status: "available", Series: []HistorySeries{}, Events: []Event{}, Gaps: "invalid samples omitted; intervals >15 seconds are gaps"}
		for metric, definition := range Metrics {
			if !metricInGroup(Metric(metric), q.Group) {
				continue
			}
			series := HistorySeries{MetricDefinition: definition, Points: []Bucket{}}
			for _, p := range points {
				if p.At >= q.From && p.At < q.To && p.Valid(Metric(metric)) {
					v := p.Values[metric]
					series.Points = append(series.Points, Bucket{Metric: Metric(metric), Start: p.At, Resolution: 5, Min: v, Max: v, Sum: v, Count: 1, Last: v, LastAt: p.At})
				}
			}
			result.Series = append(result.Series, series)
		}
		if database := m.store.Load(); database != nil {
			if page, err := database.Events(ctx, EventQuery{From: q.From, To: q.To, Limit: 100}); err == nil {
				result.Events = page.Events
			}
		}
		return result, nil
	}
	database := m.store.Load()
	if database == nil {
		return History{}, ErrHistoryUnavailable
	}
	return database.History(ctx, q)
}
func (m *Monitor) Events(ctx context.Context, q EventQuery) (EventPage, error) {
	release, err := m.acquire(ctx)
	if err != nil {
		return EventPage{}, err
	}
	defer release()
	database := m.store.Load()
	if database == nil {
		return EventPage{}, ErrHistoryUnavailable
	}
	return database.Events(ctx, q)
}
func (m *Monitor) Event(ctx context.Context, id string) (EventDetail, error) {
	release, err := m.acquire(ctx)
	if err != nil {
		return EventDetail{}, err
	}
	defer release()
	database := m.store.Load()
	if database == nil {
		return EventDetail{}, ErrHistoryUnavailable
	}
	return database.Event(ctx, id)
}
