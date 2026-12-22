package hardware

import (
	"context"
	"database/sql"
	"errors"
	"modernc.org/sqlite"
	"path/filepath"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

type Config struct {
	Directory    string
	Enabled      bool
	Timezone     string
	BudgetBytes  int64
	QueueSize    int
	Source       Source
	ManualSource bool
	Version      string
	Now          func() time.Time
	Rules        *RuleSettings
}
type StorageQuality struct {
	Status         string `json:"status"`
	Reason         string `json:"reason,omitempty"`
	LastCommitAt   int64  `json:"lastCommitAt"`
	Bytes          int64  `json:"bytes"`
	BudgetBytes    int64  `json:"budgetBytes"`
	DroppedSamples uint64 `json:"droppedSamples"`
}
type Summary struct {
	Enabled              bool                `json:"enabled"`
	Status               string              `json:"status"`
	At                   int64               `json:"at"`
	Since                int64               `json:"since"`
	Timezone             string              `json:"timezone"`
	UFS                  *UFSObservation     `json:"ufs"`
	UFSBaseline          map[string]UFSField `json:"ufsBaseline"`
	Rules                RuleSettings        `json:"rules"`
	Current              map[string]Reading  `json:"current"`
	Capacities           map[string]Reading  `json:"capacities"`
	Writes               *WriteSummary       `json:"writes"`
	Storage              StorageQuality      `json:"storage"`
	UnknownItems         int                 `json:"unknownItems"`
	ActiveAlerts         int                 `json:"activeAlerts"`
	Events               []Event             `json:"events"`
	Capabilities         map[string]State    `json:"capabilities"`
	Version              string              `json:"version"`
	ObservedMS           int64               `json:"observedMs"`
	Statistics           Statistics          `json:"statistics"`
	BackendUptimeSeconds float64             `json:"backendUptimeSeconds"`
}

type Monitor struct {
	config       Config
	started      time.Time
	points       chan Point
	observations chan Observation
	dropped      atomic.Uint64
	summary      atomic.Pointer[Summary]
	store        atomic.Pointer[Store]
	ctx          context.Context
	cancel       context.CancelFunc
	done         chan struct{}
	closeOnce    sync.Once
	queries      chan struct{}
	ringRequests chan chan []Point
}

func NewMonitor(config Config) (*Monitor, error) {
	if config.Now == nil {
		config.Now = time.Now
	}
	if config.Timezone == "" {
		config.Timezone = "Asia/Shanghai"
	}
	location, err := time.LoadLocation(config.Timezone)
	if err != nil {
		return nil, errors.New("invalid_hardware_statistics_timezone")
	}
	if config.BudgetBytes == 0 {
		config.BudgetBytes = DefaultBudget
	}
	if config.BudgetBytes < 1024*1024 || config.BudgetBytes > DefaultBudget {
		return nil, ErrBudget
	}
	if config.QueueSize <= 0 {
		config.QueueSize = 128
	}
	if config.QueueSize > 4096 {
		return nil, errors.New("hardware_queue_limit_exceeded")
	}
	if !filepath.IsAbs(config.Directory) {
		return nil, errors.New("hardware_directory_must_be_absolute")
	}
	if config.Source == nil && !config.ManualSource {
		config.Source = &Reader{}
	}
	if config.Rules != nil {
		if err := ValidateRules(*config.Rules); err != nil {
			return nil, err
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	m := &Monitor{config: config, started: config.Now(), points: make(chan Point, config.QueueSize), observations: make(chan Observation, 2), ctx: ctx, cancel: cancel, done: make(chan struct{}), queries: make(chan struct{}, 2), ringRequests: make(chan chan []Point, 2)}
	m.summary.Store(&Summary{Enabled: config.Enabled, Status: "unknown", Timezone: config.Timezone, Storage: StorageQuality{Status: "starting", BudgetBytes: config.BudgetBytes}, Current: map[string]Reading{}, Version: config.Version})
	go m.run(location)
	if config.Enabled && config.Source != nil {
		go m.observe()
	}
	return m, nil
}

func (m *Monitor) Enabled() bool { return m.config.Enabled }
func (m *Monitor) PointAt(at time.Time) Point {
	return Point{At: at.UnixMilli(), MonoMS: at.Sub(m.started).Milliseconds()}
}
func (m *Monitor) Submit(point Point) bool {
	if !m.config.Enabled || m.ctx.Err() != nil {
		return false
	}
	select {
	case m.points <- point:
		return true
	default:
		m.dropped.Add(1)
		return false
	}
}
func (m *Monitor) SubmitObservation(observation Observation) bool {
	if !m.config.Enabled || m.ctx.Err() != nil {
		return false
	}
	select {
	case m.observations <- observation:
		return true
	default:
		m.dropped.Add(1)
		return false
	}
}
func (m *Monitor) observe() {
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		m.SubmitObservation(m.config.Source.Observe(m.config.Now()))
		select {
		case <-m.ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
func storageReason(err error) string {
	var sqlerr *sqlite.Error
	if errors.As(err, &sqlerr) {
		switch sqlerr.Code() & 255 {
		case 5, 6:
			return "history_busy"
		case 8:
			return "read_only"
		case 11, 26:
			return "history_corrupt_preserved"
		case 13:
			return "storage_budget_exhausted"
		}
	}
	switch {
	case errors.Is(err, ErrCorrupt):
		return "history_corrupt_preserved"
	case errors.Is(err, ErrNewerSchema):
		return "newer_schema_preserved"
	case errors.Is(err, ErrBudget):
		return "storage_budget_exhausted"
	case errors.Is(err, ErrReadOnly):
		return "read_only"
	default:
		return "history_unavailable"
	}
}

func (m *Monitor) publish(e *engine, quality StorageQuality, writes *WriteSummary) {
	s := &Summary{Enabled: m.config.Enabled, Status: "unknown", At: m.config.Now().UnixMilli(), Since: m.started.UnixMilli(), Timezone: m.config.Timezone, UFS: e.ufs, Storage: quality, Current: map[string]Reading{}, Capacities: e.latest.Capacities, Writes: writes, Capabilities: e.latest.Capabilities, Version: m.config.Version, ObservedMS: e.observedMS, Events: []Event{}}
	s.Statistics = e.stats
	s.UFSBaseline = e.baseline
	s.Rules = e.settings
	s.ObservedMS = e.stats.ObservedMS
	s.Since = e.stats.Since
	s.BackendUptimeSeconds = m.config.Now().Sub(m.started).Seconds()
	if s.Since > 0 && s.At > s.Since {
		s.Statistics.Coverage = float64(s.Statistics.ObservedMS) / float64(s.At-s.Since)
		if s.Statistics.Coverage > 1 {
			s.Statistics.Coverage = 1
		}
	}
	s.Statistics.CycleMethod = "positive-discharge-current-integral; gaps >15s excluded; OnePlus sign convention"
	if reference, ok := e.latest.Capacities["design_capacity"]; ok && reference.Status == Available && reference.Value != nil && *reference.Value > 0 && e.stats.CurrentObservedMS > 0 {
		s.Statistics.EquivalentCycles = number(s.Statistics.DischargeMAh / *reference.Value)
	}
	for _, event := range e.events {
		if event.RecoveredAt == nil {
			s.Events = append(s.Events, event)
			if event.Kind == "alert" {
				s.ActiveAlerts++
				if event.Severity == "critical" {
					s.Status = "critical"
				} else if s.Status != "critical" {
					s.Status = "warning"
				}
			}
		}
	}
	known := 0
	if e.ufs != nil {
		for _, field := range e.ufs.Fields {
			if field.Status == Available {
				known++
			} else {
				s.UnknownItems++
			}
		}
		if s.Status != "critical" && s.Status != "warning" {
			s.Status = e.ufs.Status
		}
	}
	if e.last != nil {
		for metric := Metric(0); metric < MetricCount; metric++ {
			reading := e.last.Reading(metric)
			s.Current[Metrics[metric].ID] = reading
			if reading.Status == Available {
				known++
			} else {
				s.UnknownItems++
			}
		}
	} else {
		s.UnknownItems += int(MetricCount)
	}
	if e.ufs == nil {
		s.UnknownItems += 3
	}
	if e.last != nil {
		s.At = e.last.At
	}
	if known > 0 && s.Status == "unknown" {
		s.Status = "ok"
	}
	if !m.config.Enabled {
		s.Status = "disabled"
	}
	s.Storage.DroppedSamples = m.dropped.Load() + e.dropped
	s.Storage.LastCommitAt = e.lastCommit
	m.summary.Store(s)
}

func (m *Monitor) Summary() Summary {
	s := *m.summary.Load()
	if s.UFS != nil && m.config.Now().UnixMilli()-s.UFS.At > int64(48*time.Hour/time.Millisecond) {
		copy := *s.UFS
		copy.Status = "unknown"
		copy.Fields = map[string]UFSField{}
		for name, field := range s.UFS.Fields {
			if field.Status == Available {
				previous := field
				previous.LastValid = nil
				field.LastValid = &previous
				field.Status = Stale
				field.Value = nil
				field.Code = nil
				field.Label = "上次成功值已过期"
				s.UnknownItems++
			}
			copy.Fields[name] = field
		}
		s.UFS = &copy
		if s.ActiveAlerts == 0 && m.config.Enabled {
			s.Status = "unknown"
		}
	}
	if len(s.Current) > 0 && m.config.Now().UnixMilli()-s.At > 15000 {
		current := make(map[string]Reading, len(s.Current))
		for key, value := range s.Current {
			if value.Status == Available {
				value.Status = Stale
				value.Value = nil
				s.UnknownItems++
			}
			current[key] = value
		}
		s.Current = current
		if s.ActiveAlerts == 0 && m.config.Enabled {
			s.Status = "unknown"
		}
	}
	return s
}

func (m *Monitor) run(location *time.Location) {
	defer close(m.done)
	e := newEngine(location)
	if m.config.Rules != nil {
		e.settings = *m.config.Rules
	}
	quality := StorageQuality{Status: "starting", BudgetBytes: m.config.BudgetBytes}
	var writes *WriteSummary
	var database *Store
	open := func() {
		var err error
		database, err = OpenStore(filepath.Join(m.config.Directory, "health.db"), location, m.config.BudgetBytes, !m.config.Enabled)
		if err != nil {
			quality.Status = "unavailable"
			quality.Reason = storageReason(err)
			if quality.Reason != "history_corrupt_preserved" && quality.Reason != "newer_schema_preserved" {
				quality.Reason = "history_open_failed_restart_required"
			}
			return
		}
		quality.Status = "available"
		quality.Reason = ""
		quality.Bytes = database.Bytes()
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		failRestore := func() {
			database.Close()
			database = nil
			quality.Status = "unavailable"
			quality.Reason = "history_open_failed_restart_required"
		}
		ufs, err := database.LatestUFS(ctx)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			failRestore()
			return
		}
		buckets, err := database.LoadBuckets(ctx, m.config.Now())
		if err != nil {
			failRestore()
			return
		}
		metadata, err := database.AllMetadata(ctx)
		if err != nil {
			failRestore()
			return
		}
		active, err := database.ActiveEvents(ctx)
		if err != nil {
			failRestore()
			return
		}
		pending, err := database.PendingDetails(ctx, metadata)
		if err != nil {
			failRestore()
			return
		}
		active = append(active, pending...)
		e.ufs = ufs
		e.load(buckets)
		e.lastCommit, _ = strconv.ParseInt(metadata["last_commit"], 10, 64)
		e.restore(metadata, active)
		if previous := metadata["backend_version"]; previous != "" && previous != m.config.Version {
			e.notice("version_change", "system", "后台版本发生变化", m.config.Now().UnixMilli(), Evidence{Source: "build:version", Reason: "shutdown_cause_unknown"})
		}
		e.metadata["backend_version"] = m.config.Version
		if current, err := database.WriteSummary(ctx, m.config.Now()); err == nil {
			current.Scope = e.metadata["write_scope"]
			writes = &current
			e.knownWrites = current.Status == Available
			e.hostWrites = current.Total
		}
		m.store.Store(database)
	}
	open()
	m.publish(e, quality, writes)
	failures := 0
	nextAttempt := time.Time{}
	lastMaintenance := time.Time{}
	permanentFailure := false
	flush := func() {
		if !m.config.Enabled || permanentFailure {
			return
		}
		if m.config.Now().Before(nextAttempt) {
			return
		}
		if database == nil {
			// A failed initial restore cannot be merged safely with partial RAM
			// rollups. Preserve both and ask for a monitor restart after repair.
			// Transient failures after a successful open still retry below.
			return
		}
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		if lastMaintenance.IsZero() || m.config.Now().Sub(lastMaintenance) >= time.Hour || quality.Reason == "storage_budget_exhausted" {
			if err := database.Maintain(ctx, m.config.Now()); err != nil {
				quality.Status = "unavailable"
				quality.Reason = storageReason(err)
				nextAttempt = m.config.Now().Add(5 * time.Minute)
				return
			}
			lastMaintenance = m.config.Now()
		}
		_, err := database.Commit(ctx, e.batch(m.config.Now().UnixMilli()))
		if err != nil {
			quality.Status = "unavailable"
			quality.Reason = storageReason(err)
			permanentFailure = quality.Reason == "history_corrupt_preserved" || quality.Reason == "newer_schema_preserved"
			failures++
			delay := time.Minute * time.Duration(1<<min(failures-1, 4))
			nextAttempt = m.config.Now().Add(delay)
			return
		}
		e.committed(m.config.Now().UnixMilli())
		failures = 0
		nextAttempt = time.Time{}
		quality.Status = "available"
		quality.Reason = ""
		quality.Bytes = database.Bytes()
		if current, err := database.WriteSummary(ctx, m.config.Now()); err == nil {
			current.Scope = e.latest.WriteScope
			writes = &current
			e.knownWrites = current.Status == Available
			e.hostWrites = current.Total
		}
	}
	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()
	for {
		select {
		case point := <-m.points:
			e.point(point)
			e.uptimeMetadata(point.At)
			if e.urgent && (e.lastCommit == 0 || point.At-e.lastCommit >= 10000) {
				flush()
			}
			m.publish(e, quality, writes)
		case observation := <-m.observations:
			e.observation(observation)
			if e.lastCommit == 0 || (e.urgent && observation.At-e.lastCommit >= 10000) {
				flush()
			}
			m.publish(e, quality, writes)
		case <-ticker.C:
			flush()
			m.publish(e, quality, writes)
		case reply := <-m.ringRequests:
			reply <- append([]Point(nil), e.ring...)
		case <-m.ctx.Done():
			for {
				select {
				case p := <-m.points:
					e.point(p)
				case o := <-m.observations:
					e.observation(o)
				default:
					e.interruptDetails()
					flush()
					if database != nil {
						database.Close()
					}
					return
				}
			}
		}
	}
}

func (m *Monitor) Close(ctx context.Context) error {
	m.closeOnce.Do(m.cancel)
	select {
	case <-m.done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}
