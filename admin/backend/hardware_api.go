package main

import (
	"context"
	"database/sql"
	"encoding/hex"
	"errors"
	"net/http"
	"oneplus-router-admin/hardware"
	"strconv"
	"strings"
	"time"
)

func hardwareGET(w http.ResponseWriter, r *http.Request, allowed ...string) bool {
	if !method(w, r, http.MethodGet) {
		return false
	}
	if len(r.URL.RawQuery) > 1024 {
		jsonOut(w, 400, map[string]string{"error": "query too long"})
		return false
	}
	for key, values := range r.URL.Query() {
		known := false
		for _, name := range allowed {
			known = known || key == name
		}
		if !known || len(values) != 1 {
			jsonOut(w, 400, map[string]string{"error": "invalid query parameter"})
			return false
		}
	}
	w.Header().Set("Cache-Control", "no-store")
	return true
}
func hardwareError(w http.ResponseWriter, err error) {
	status := 503
	if errors.Is(err, sql.ErrNoRows) {
		status = 404
	}
	if errors.Is(err, hardware.ErrHistoryBusy) {
		status = 429
		w.Header().Set("Retry-After", "2")
	}
	jsonOut(w, status, map[string]string{"error": "hardware history unavailable; live monitoring is independent"})
}
func (s *Server) hardwareHistory(w http.ResponseWriter, r *http.Request) {
	if !hardwareGET(w, r, "group", "from", "to", "resolution") {
		return
	}
	from, e1 := strconv.ParseInt(r.URL.Query().Get("from"), 10, 64)
	to, e2 := strconv.ParseInt(r.URL.Query().Get("to"), 10, 64)
	resolution := int64(0)
	var e3 error
	if raw := r.URL.Query().Get("resolution"); raw != "" && raw != "auto" {
		resolution, e3 = strconv.ParseInt(raw, 10, 64)
	}
	q, err := hardware.ValidateHistory(hardware.HistoryQuery{Group: r.URL.Query().Get("group"), From: from, To: to, Resolution: resolution})
	if e1 != nil || e2 != nil || e3 != nil || err != nil || to > time.Now().Add(5*time.Minute).UnixMilli() {
		jsonOut(w, 400, map[string]string{"error": "invalid history range, group or resolution"})
		return
	}
	if s.hardware == nil {
		hardwareError(w, hardware.ErrHistoryUnavailable)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), time.Second)
	defer cancel()
	result, err := s.hardware.History(ctx, q)
	if err != nil {
		hardwareError(w, err)
		return
	}
	jsonOut(w, 200, result)
}
func (s *Server) hardwareEvents(w http.ResponseWriter, r *http.Request) {
	if !hardwareGET(w, r, "from", "to", "kind", "severity", "cursor", "limit") {
		return
	}
	q := hardware.EventQuery{From: 1, To: time.Now().Add(time.Minute).UnixMilli(), Limit: 30, Kind: r.URL.Query().Get("kind"), Severity: r.URL.Query().Get("severity"), Cursor: r.URL.Query().Get("cursor")}
	invalid := false
	for name, target := range map[string]*int64{"from": &q.From, "to": &q.To} {
		if raw := r.URL.Query().Get(name); raw != "" {
			value, err := strconv.ParseInt(raw, 10, 64)
			invalid = invalid || err != nil
			*target = value
		}
	}
	if raw := r.URL.Query().Get("limit"); raw != "" {
		v, err := strconv.Atoi(raw)
		invalid = invalid || err != nil
		q.Limit = v
	}
	invalid = invalid || q.From <= 0 || q.To <= q.From || q.To > time.Now().Add(5*time.Minute).UnixMilli() || q.Limit < 1 || q.Limit > 100 || len(q.Cursor) > 80 || (q.Kind != "" && q.Kind != "alert" && q.Kind != "observation") || (q.Severity != "" && q.Severity != "info" && q.Severity != "warning" && q.Severity != "critical")
	if q.Cursor != "" {
		parts := strings.Split(q.Cursor, ":")
		if len(parts) != 2 {
			invalid = true
		} else {
			_, err := strconv.ParseInt(parts[0], 10, 64)
			_, hexErr := hex.DecodeString(parts[1])
			invalid = invalid || err != nil || hexErr != nil || len(parts[1]) != 32
		}
	}
	if invalid {
		jsonOut(w, 400, map[string]string{"error": "invalid event filter"})
		return
	}
	if s.hardware == nil {
		hardwareError(w, hardware.ErrHistoryUnavailable)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), time.Second)
	defer cancel()
	result, err := s.hardware.Events(ctx, q)
	if err != nil {
		hardwareError(w, err)
		return
	}
	jsonOut(w, 200, result)
}
func (s *Server) hardwareEvent(w http.ResponseWriter, r *http.Request) {
	if !hardwareGET(w, r) {
		return
	}
	id := strings.TrimPrefix(r.URL.Path, "/api/hardware/events/")
	_, err := hex.DecodeString(id)
	if err != nil || len(id) != 32 {
		jsonOut(w, 400, map[string]string{"error": "invalid event id"})
		return
	}
	if s.hardware == nil {
		hardwareError(w, hardware.ErrHistoryUnavailable)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), time.Second)
	defer cancel()
	result, err := s.hardware.Event(ctx, id)
	if err != nil {
		hardwareError(w, err)
		return
	}
	jsonOut(w, 200, result)
}
