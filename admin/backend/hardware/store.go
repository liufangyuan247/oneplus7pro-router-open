package hardware

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"modernc.org/sqlite"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
	_ "time/tzdata"
)

const SchemaVersion = 1
const DefaultBudget = int64(128 * 1024 * 1024)

var ErrNewerSchema = errors.New("newer_hardware_history_schema")
var ErrCorrupt = errors.New("hardware_history_corrupt")
var ErrBudget = errors.New("hardware_history_budget_exhausted")
var ErrReadOnly = errors.New("hardware_history_read_only")

type Bucket struct {
	Resolution int64   `json:"resolution"`
	Start      int64   `json:"at"`
	Metric     Metric  `json:"metric"`
	Min        float64 `json:"min"`
	Max        float64 `json:"max"`
	Sum        float64 `json:"sum"`
	Count      uint64  `json:"count"`
	CoverageMS int64   `json:"coverageMs"`
	Last       float64 `json:"last"`
	LastAt     int64   `json:"lastAt"`
}

type Store struct {
	db       *sql.DB
	path     string
	budget   int64
	location *time.Location
	readOnly bool
}

const schema = `
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE metrics (metric INTEGER NOT NULL,resolution INTEGER NOT NULL,start INTEGER NOT NULL,
 minimum REAL NOT NULL,maximum REAL NOT NULL,total REAL NOT NULL,n INTEGER NOT NULL,coverage_ms INTEGER NOT NULL,
 last_value REAL NOT NULL,last_at INTEGER NOT NULL,PRIMARY KEY(metric,resolution,start)) WITHOUT ROWID;
CREATE TABLE disk_baselines (id TEXT PRIMARY KEY,boot TEXT NOT NULL,sectors TEXT NOT NULL,at INTEGER NOT NULL,
 uptime_ms INTEGER NOT NULL,role TEXT NOT NULL,total TEXT NOT NULL,unassigned TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE write_days (day TEXT NOT NULL,id TEXT NOT NULL,role TEXT NOT NULL,bytes INTEGER NOT NULL,
 PRIMARY KEY(day,id,role)) WITHOUT ROWID;
CREATE TABLE ufs (at INTEGER PRIMARY KEY,observation BLOB NOT NULL);
CREATE INDEX metrics_retention ON metrics(resolution,start);
CREATE TABLE events (id TEXT PRIMARY KEY,rule TEXT NOT NULL,device TEXT NOT NULL,kind TEXT NOT NULL,severity TEXT NOT NULL,
 first_at INTEGER NOT NULL,last_at INTEGER NOT NULL,recovered_at INTEGER,episode TEXT NOT NULL,payload BLOB NOT NULL) WITHOUT ROWID;
CREATE INDEX events_time ON events(first_at DESC,id);
CREATE INDEX events_episode ON events(episode,first_at DESC);
CREATE TABLE incident_points (episode TEXT NOT NULL,at INTEGER NOT NULL,payload BLOB NOT NULL,
 PRIMARY KEY(episode,at)) WITHOUT ROWID;
PRAGMA user_version=1;
`

func OpenStore(path string, location *time.Location, budget int64, readOnly bool) (*Store, error) {
	if budget == 0 {
		budget = DefaultBudget
	}
	if budget < 1024*1024 {
		return nil, ErrBudget
	}
	if location == nil {
		location = time.UTC
	}
	created := false
	if !readOnly {
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			return nil, err
		}
		file, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_RDWR, 0600)
		if err == nil {
			created = true
			file.Close()
		} else if !os.IsExist(err) {
			return nil, err
		}
	}
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || (!created && info.Size() == 0) {
		return nil, ErrCorrupt
	}
	if !readOnly {
		if err := os.Chmod(path, 0600); err != nil {
			return nil, err
		}
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	uriPath := filepath.ToSlash(abs)
	if filepath.VolumeName(abs) != "" && !strings.HasPrefix(uriPath, "/") {
		uriPath = "/" + uriPath
	}
	u := url.URL{Scheme: "file", Path: uriPath}
	query := url.Values{}
	query.Add("_pragma", "busy_timeout(40)")
	query.Add("_pragma", "cache_size(-512)")
	if readOnly || !created {
		query.Set("mode", "ro")
	} else {
		query.Set("mode", "rw")
	}
	u.RawQuery = query.Encode()
	db, err := sql.Open("sqlite", u.String())
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	db.SetMaxIdleConns(1)
	s := &Store{db: db, path: path, budget: budget, location: location, readOnly: readOnly}
	fail := func(err error) (*Store, error) { db.Close(); return nil, err }
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var version int
	if err := db.QueryRowContext(ctx, "PRAGMA user_version").Scan(&version); err != nil {
		if created {
			return fail(fmt.Errorf("initialize hardware history: %w", err))
		}
		var sqliteError *sqlite.Error
		if errors.As(err, &sqliteError) && (sqliteError.Code()&255 == 11 || sqliteError.Code()&255 == 26) {
			return fail(ErrCorrupt)
		}
		return fail(err)
	}
	if version > SchemaVersion {
		return fail(ErrNewerSchema)
	}
	if !created && version != SchemaVersion {
		return fail(ErrCorrupt)
	}
	if created {
		tx, err := db.BeginTx(ctx, nil)
		if err != nil {
			return fail(err)
		}
		if _, err = tx.ExecContext(ctx, schema); err != nil {
			tx.Rollback()
			return fail(err)
		}
		if _, err = tx.ExecContext(ctx, "INSERT INTO metadata VALUES('timezone',?)", location.String()); err != nil {
			tx.Rollback()
			return fail(err)
		}
		if err = tx.Commit(); err != nil {
			return fail(err)
		}
	} else {
		var result string
		if err := db.QueryRowContext(ctx, "PRAGMA quick_check").Scan(&result); err != nil {
			return fail(err)
		}
		if result != "ok" {
			return fail(ErrCorrupt)
		}
		var zone string
		if err := db.QueryRowContext(ctx, "SELECT value FROM metadata WHERE key='timezone'").Scan(&zone); err != nil {
			return fail(ErrCorrupt)
		}
		if zone != location.String() {
			return fail(errors.New("hardware_statistics_timezone_changed"))
		}
	}
	if !readOnly {
		if !created {
			db.Close()
			query.Set("mode", "rw")
			u.RawQuery = query.Encode()
			db, err = sql.Open("sqlite", u.String())
			if err != nil {
				return nil, err
			}
			db.SetMaxOpenConns(1)
			db.SetMaxIdleConns(1)
			s.db = db
		}
		reserve := int64(4 * 1024 * 1024)
		if budget < 8*1024*1024 {
			reserve = budget / 4
		}
		for _, statement := range []string{"PRAGMA journal_mode=WAL", "PRAGMA synchronous=FULL", "PRAGMA wal_autocheckpoint=256", "PRAGMA journal_size_limit=1048576", fmt.Sprintf("PRAGMA max_page_count=%d", (budget-reserve)/4096)} {
			if _, err := db.ExecContext(ctx, statement); err != nil {
				return fail(err)
			}
		}
	}
	return s, nil
}

func (s *Store) Close() error { return s.db.Close() }
func (s *Store) Bytes() int64 {
	var size int64
	for _, suffix := range []string{"", "-wal", "-shm"} {
		if info, err := os.Stat(s.path + suffix); err == nil {
			size += info.Size()
		}
	}
	return size
}
func (s *Store) Metadata(ctx context.Context, key string) (string, error) {
	var v string
	err := s.db.QueryRowContext(ctx, "SELECT value FROM metadata WHERE key=?", key).Scan(&v)
	return v, err
}
func setMetadata(ctx context.Context, tx *sql.Tx, key, value string) error {
	_, err := tx.ExecContext(ctx, "INSERT INTO metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, value)
	return err
}

type CounterResult struct {
	Bytes      uint64
	Unassigned uint64
	Role       string
	Reason     string
	Device     string
	At         int64
}
type Baseline struct {
	Boot       string
	Sectors    uint64
	At         int64
	UptimeMS   int64
	Role       string
	Total      uint64
	Unassigned uint64
}

func (s *Store) updateCounter(ctx context.Context, tx *sql.Tx, disk DiskCounter, obs Observation) (CounterResult, error) {
	result := CounterResult{Role: disk.Role, Device: disk.Key, At: obs.At}
	var previous Baseline
	var sectors, total, unassigned string
	err := tx.QueryRowContext(ctx, "SELECT boot,sectors,at,uptime_ms,role,total,unassigned FROM disk_baselines WHERE id=?", disk.Key).
		Scan(&previous.Boot, &sectors, &previous.At, &previous.UptimeMS, &previous.Role, &total, &unassigned)
	if err != nil && err != sql.ErrNoRows {
		return result, err
	}
	if err == nil {
		var e error
		if previous.Sectors, e = strconv.ParseUint(sectors, 10, 64); e != nil {
			return result, ErrCorrupt
		}
		if previous.Total, e = strconv.ParseUint(total, 10, 64); e != nil {
			return result, ErrCorrupt
		}
		if previous.Unassigned, e = strconv.ParseUint(unassigned, 10, 64); e != nil {
			return result, ErrCorrupt
		}
	}
	uptime := int64(obs.UptimeSeconds * 1000)
	first := err == sql.ErrNoRows
	if !first && previous.Boot == obs.BootID {
		if uptime > 0 && previous.UptimeMS > 0 && uptime <= previous.UptimeMS {
			return result, nil
		}
		if (uptime <= 0 || previous.UptimeMS <= 0) && obs.At <= previous.At {
			return result, nil
		}
	}
	switch {
	case obs.BootID == "":
		result.Reason = "boot_identity_unavailable"
	case first:
		result.Reason = "first_observation"
	case previous.Boot != obs.BootID:
		result.Reason = "system_boot_changed"
	case disk.Sectors < previous.Sectors:
		result.Reason = "counter_regressed"
	default:
		delta := disk.Sectors - previous.Sectors
		if delta > math.MaxUint64/512 || delta*512 > math.MaxInt64 || previous.Total > math.MaxUint64-delta*512 {
			result.Reason = "counter_overflow"
			break
		}
		result.Bytes = delta * 512
		day := time.UnixMilli(obs.At).In(s.location).Format("2006-01-02")
		previousDay := time.UnixMilli(previous.At).In(s.location).Format("2006-01-02")
		if day != previousDay || obs.At <= previous.At {
			result.Unassigned = result.Bytes
			result.Reason = "cross_day_or_clock_gap"
		} else {
			var old int64
			err := tx.QueryRowContext(ctx, "SELECT bytes FROM write_days WHERE day=? AND id=? AND role=?", day, disk.Key, disk.Role).Scan(&old)
			if err != nil && err != sql.ErrNoRows {
				return result, err
			}
			if old < 0 || uint64(old) > math.MaxInt64-result.Bytes {
				return result, errors.New("daily_write_counter_overflow")
			}
			if _, err := tx.ExecContext(ctx, "INSERT INTO write_days VALUES(?,?,?,?) ON CONFLICT(day,id,role) DO UPDATE SET bytes=excluded.bytes", day, disk.Key, disk.Role, old+int64(result.Bytes)); err != nil {
				return result, err
			}
		}
	}
	if previous.Unassigned > math.MaxUint64-result.Unassigned {
		return result, errors.New("unassigned_counter_overflow")
	}
	previous.Total += result.Bytes
	previous.Unassigned += result.Unassigned
	_, err = tx.ExecContext(ctx, "INSERT INTO disk_baselines VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET boot=excluded.boot,sectors=excluded.sectors,at=excluded.at,uptime_ms=excluded.uptime_ms,role=excluded.role,total=excluded.total,unassigned=excluded.unassigned", disk.Key, obs.BootID, strconv.FormatUint(disk.Sectors, 10), obs.At, uptime, disk.Role, strconv.FormatUint(previous.Total, 10), strconv.FormatUint(previous.Unassigned, 10))
	return result, err
}

type Batch struct {
	Buckets        []Bucket
	Observation    *Observation
	Events         []Event
	IncidentPoints map[string][]Point
	Metadata       map[string]string
	At             int64
}

func (s *Store) Commit(ctx context.Context, batch Batch) ([]CounterResult, error) {
	if s.readOnly {
		return nil, ErrReadOnly
	}
	if s.Bytes() > s.budget {
		return nil, ErrBudget
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var version int
	if err := tx.QueryRowContext(ctx, "PRAGMA user_version").Scan(&version); err != nil {
		return nil, err
	}
	if version != SchemaVersion {
		return nil, ErrNewerSchema
	}
	for _, b := range batch.Buckets {
		if b.Metric < 0 || b.Metric >= MetricCount || b.Count > math.MaxInt64 {
			return nil, errors.New("invalid_metric_bucket")
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO metrics VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(metric,resolution,start) DO UPDATE SET
 minimum=excluded.minimum,maximum=excluded.maximum,total=excluded.total,n=excluded.n,coverage_ms=excluded.coverage_ms,last_value=excluded.last_value,last_at=excluded.last_at`, b.Metric, b.Resolution, b.Start, b.Min, b.Max, b.Sum, b.Count, b.CoverageMS, b.Last, b.LastAt)
		if err != nil {
			return nil, err
		}
	}
	counters := []CounterResult{}
	if obs := batch.Observation; obs != nil {
		for _, d := range obs.Disks {
			r, err := s.updateCounter(ctx, tx, d, *obs)
			if err != nil {
				return nil, err
			}
			counters = append(counters, r)
		}
		if obs.UFS != nil {
			raw, err := json.Marshal(obs.UFS)
			if err != nil {
				return nil, err
			}
			day := bucketStart(obs.UFS.At, 86400, s.location)
			if _, err = tx.ExecContext(ctx, "INSERT INTO ufs VALUES(?,?) ON CONFLICT(at) DO UPDATE SET observation=excluded.observation", day, raw); err != nil {
				return nil, err
			}
		}
	}
	for _, event := range batch.Events {
		raw, err := json.Marshal(event)
		if err != nil {
			return nil, err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
 last_at=excluded.last_at,recovered_at=excluded.recovered_at,severity=excluded.severity,payload=excluded.payload`, event.ID, event.Rule, event.Device, event.Kind, event.Severity, event.FirstAt, event.LastAt, event.RecoveredAt, event.EpisodeID, raw)
		if err != nil {
			return nil, err
		}
	}
	for episode, points := range batch.IncidentPoints {
		for _, point := range points {
			raw, err := json.Marshal(point)
			if err != nil {
				return nil, err
			}
			if _, err = tx.ExecContext(ctx, "INSERT INTO incident_points VALUES(?,?,?) ON CONFLICT(episode,at) DO NOTHING", episode, point.At, raw); err != nil {
				return nil, err
			}
		}
	}
	for key, value := range batch.Metadata {
		if err := setMetadata(ctx, tx, key, value); err != nil {
			return nil, err
		}
	}
	if err := setMetadata(ctx, tx, "last_commit", strconv.FormatInt(batch.At, 10)); err != nil {
		return nil, err
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	return counters, nil
}

func (s *Store) LatestUFS(ctx context.Context) (*UFSObservation, error) {
	var raw []byte
	if err := s.db.QueryRowContext(ctx, "SELECT observation FROM ufs ORDER BY at DESC LIMIT 1").Scan(&raw); err != nil {
		return nil, err
	}
	var result UFSObservation
	err := json.Unmarshal(raw, &result)
	return &result, err
}
func (s *Store) LoadBuckets(ctx context.Context, at time.Time) ([]Bucket, error) {
	result := []Bucket{}
	for metric := Metric(0); metric < MetricCount; metric++ {
		for _, resolution := range []int64{60, 300, 3600, 86400} {
			start := at.UnixMilli() / (resolution * 1000) * (resolution * 1000)
			if resolution == 86400 {
				local := at.In(s.location)
				start = time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, s.location).UnixMilli()
			}
			var b Bucket
			err := s.db.QueryRowContext(ctx, "SELECT metric,resolution,start,minimum,maximum,total,n,coverage_ms,last_value,last_at FROM metrics WHERE metric=? AND resolution=? AND start=?", metric, resolution, start).Scan(&b.Metric, &b.Resolution, &b.Start, &b.Min, &b.Max, &b.Sum, &b.Count, &b.CoverageMS, &b.Last, &b.LastAt)
			if err == sql.ErrNoRows {
				continue
			}
			if err != nil {
				return nil, err
			}
			result = append(result, b)
		}
	}
	return result, nil
}

type WriteSummary struct {
	Today             uint64  `json:"today"`
	SevenDayDailyMean float64 `json:"sevenDayDailyMean"`
	ThirtyDays        uint64  `json:"thirtyDays"`
	Total             uint64  `json:"total"`
	Unassigned        uint64  `json:"unassigned"`
	Scope             string  `json:"scope"`
	Status            State   `json:"status"`
	ObservedDays      int     `json:"observedDays"`
	TodayObserved     bool    `json:"todayObserved"`
	MonthObservedDays int     `json:"monthObservedDays"`
}

func (s WriteSummary) MarshalJSON() ([]byte, error) {
	var today, week, month, total, unassigned any
	if s.TodayObserved {
		today = s.Today
	}
	if s.ObservedDays > 0 {
		week = s.SevenDayDailyMean
	}
	if s.MonthObservedDays > 0 {
		month = s.ThirtyDays
	}
	if s.Status == Available {
		total = s.Total
		unassigned = s.Unassigned
	}
	return json.Marshal(struct {
		Today             any    `json:"today"`
		Week              any    `json:"sevenDayDailyMean"`
		Month             any    `json:"thirtyDays"`
		Total             any    `json:"total"`
		Unassigned        any    `json:"unassigned"`
		Scope             string `json:"scope"`
		Status            State  `json:"status"`
		ObservedDays      int    `json:"observedDays"`
		MonthObservedDays int    `json:"monthObservedDays"`
	}{today, week, month, total, unassigned, s.Scope, s.Status, s.ObservedDays, s.MonthObservedDays})
}

func addUnsigned(a, b uint64) (uint64, error) {
	if a > math.MaxUint64-b {
		return a, errors.New("write_summary_overflow")
	}
	return a + b, nil
}
func (s *Store) WriteSummary(ctx context.Context, now time.Time) (WriteSummary, error) {
	result := WriteSummary{Status: Unavailable}
	rows, err := s.db.QueryContext(ctx, "SELECT total,unassigned FROM disk_baselines WHERE role='internal' AND boot<>''")
	if err != nil {
		return result, err
	}
	for rows.Next() {
		result.Status = Available
		var total, unassigned string
		if err = rows.Scan(&total, &unassigned); err != nil {
			break
		}
		a, e := strconv.ParseUint(total, 10, 64)
		if e != nil {
			err = e
			break
		}
		b, e := strconv.ParseUint(unassigned, 10, 64)
		if e != nil {
			err = e
			break
		}
		result.Total, err = addUnsigned(result.Total, a)
		if err != nil {
			break
		}
		result.Unassigned, err = addUnsigned(result.Unassigned, b)
		if err != nil {
			break
		}
	}
	if err == nil {
		err = rows.Err()
	}
	rows.Close()
	if err != nil {
		return result, err
	}
	local := now.In(s.location)
	today := local.Format("2006-01-02")
	week := local.AddDate(0, 0, -7).Format("2006-01-02")
	month := local.AddDate(0, 0, -29).Format("2006-01-02")
	rows, err = s.db.QueryContext(ctx, "SELECT day,bytes FROM write_days WHERE role='internal' AND day>=? AND day<=?", month, today)
	if err != nil {
		return result, err
	}
	defer rows.Close()
	var weekBytes uint64
	weekDays := map[string]bool{}
	monthDays := map[string]bool{}
	for rows.Next() {
		var day string
		var count int64
		if err := rows.Scan(&day, &count); err != nil {
			return result, err
		}
		if count < 0 {
			return result, ErrCorrupt
		}
		n := uint64(count)
		monthDays[day] = true
		result.ThirtyDays, err = addUnsigned(result.ThirtyDays, n)
		if err != nil {
			return result, err
		}
		if day == today {
			result.TodayObserved = true
			result.Today, err = addUnsigned(result.Today, n)
			if err != nil {
				return result, err
			}
		} else if strings.Compare(day, week) >= 0 {
			weekDays[day] = true
			weekBytes, err = addUnsigned(weekBytes, n)
			if err != nil {
				return result, err
			}
		}
	}
	result.ObservedDays = len(weekDays)
	result.MonthObservedDays = len(monthDays)
	if result.ObservedDays > 0 {
		result.SevenDayDailyMean = float64(weekBytes) / float64(result.ObservedDays)
	}
	return result, rows.Err()
}
