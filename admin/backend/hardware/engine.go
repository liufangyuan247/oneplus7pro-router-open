package hardware

import (
	"encoding/json"
	"sort"
	"strconv"
	"time"
)

type bucketKey struct {
	Metric     Metric
	Resolution int64
	Start      int64
}
type engine struct {
	location       *time.Location
	buckets        map[bucketKey]Bucket
	dirty          map[bucketKey]bool
	ring           []Point
	last           *Point
	ufs            *UFSObservation
	latest         Observation
	counters       *Observation
	pendingUFS     *UFSObservation
	metadata       map[string]string
	events         map[string]Event
	dirtyEvents    map[string]bool
	incidents      map[string][]Point
	dropped        uint64
	observedMS     int64
	lastCommit     int64
	rules          map[string]*ruleState
	settings       RuleSettings
	stats          Statistics
	usb            map[string]USBDevice
	usbLosses      map[string][]int64
	ioErrors       map[string]uint64
	post           map[string]int64
	lastEpisode    string
	episodeUntil   int64
	urgent         bool
	episodeMissing map[string]bool
	highWaterAt    int64
	baseline       map[string]UFSField
	hostWrites     uint64
	knownWrites    bool
}

func newEngine(location *time.Location) *engine {
	return &engine{location: location, buckets: map[bucketKey]Bucket{}, dirty: map[bucketKey]bool{}, metadata: map[string]string{}, events: map[string]Event{}, dirtyEvents: map[string]bool{}, incidents: map[string][]Point{}, rules: map[string]*ruleState{}, settings: DefaultRules(), usbLosses: map[string][]int64{}, ioErrors: map[string]uint64{}, post: map[string]int64{}, episodeMissing: map[string]bool{}}
}

func bucketStart(at int64, resolution int64, location *time.Location) int64 {
	if resolution == 86400 {
		local := time.UnixMilli(at).In(location)
		return time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, location).UnixMilli()
	}
	return at / (resolution * 1000) * (resolution * 1000)
}

func (e *engine) load(buckets []Bucket) {
	for _, b := range buckets {
		e.buckets[bucketKey{b.Metric, b.Resolution, b.Start}] = b
	}
}

func (e *engine) point(p Point) {
	if p.At <= 0 {
		return
	}
	if e.stats.Since == 0 {
		e.stats.Since = p.At
	}
	if e.last != nil && p.MonoMS <= e.last.MonoMS {
		return
	}
	var duration int64
	aggregate := p.At > e.highWaterAt
	if e.last != nil {
		duration = p.MonoMS - e.last.MonoMS
		if duration <= 0 || duration > 15000 || p.At <= e.last.At || p.At-e.last.At > 15000 {
			if p.At < e.last.At {
				e.ring = nil
				e.notice("clock_change", "system", "时钟回拨；重复时间桶暂停入账", p.At, Evidence{Source: "clock:wall-versus-monotonic", Reason: "cause_unknown"})
			} else if duration > 15000 {
				e.notice("sampling_gap", "system", "采集出现缺口，原因未知", p.At, Evidence{Source: "sampler", ObservedValue: number(float64(duration)), Reason: "missing_observations"})
			}
			if duration > 15000 {
				e.stats.MissingMS += duration
			}
			duration = 0
		}
	}
	for metric := Metric(0); metric < MetricCount; metric++ {
		if !aggregate || !p.Valid(metric) {
			continue
		}
		for _, resolution := range []int64{60, 300, 3600, 86400} {
			start := bucketStart(p.At, resolution, e.location)
			key := bucketKey{metric, resolution, start}
			b := e.buckets[key]
			if b.Count == 0 {
				b.Metric = metric
				b.Resolution = resolution
				b.Start = start
				b.Min = p.Values[metric]
				b.Max = p.Values[metric]
			}
			if p.At <= b.LastAt {
				continue
			}
			v := p.Values[metric]
			if v < b.Min {
				b.Min = v
			}
			if v > b.Max {
				b.Max = v
			}
			b.Sum += v
			b.Count++
			b.Last = v
			b.LastAt = p.At
			e.buckets[key] = b
			e.dirty[key] = true
			if duration > 0 && e.last.Valid(metric) {
				// Allocate coverage across both sides of bucket boundaries. Values
				// themselves are counted once, preserving weighted sums and peaks.
				from := p.At - duration
				for from < p.At {
					boundary := bucketStart(from, resolution, e.location)
					end := boundary + resolution*1000
					if resolution == 86400 {
						end = time.UnixMilli(boundary).In(e.location).AddDate(0, 0, 1).UnixMilli()
					}
					if end > p.At {
						end = p.At
					}
					k := bucketKey{metric, resolution, boundary}
					old, ok := e.buckets[k]
					if ok {
						old.CoverageMS += end - from
						e.buckets[k] = old
						e.dirty[k] = true
					}
					from = end
				}
			}
		}
	}
	if duration > 0 && aggregate {
		e.observedMS += duration
		e.stats.ObservedMS += duration
		if p.Valid(BatteryCurrent) && e.last.Valid(BatteryCurrent) {
			e.stats.CurrentObservedMS += duration
		}
		if p.Valid(CPUTemperature) && e.last.Valid(CPUTemperature) && p.Values[CPUTemperature] >= e.settings.CPUHigh && e.last.Values[CPUTemperature] >= e.settings.CPUHigh {
			e.stats.CPUHotMS += duration
		}
		if p.Valid(BatteryTemperature) && e.last.Valid(BatteryTemperature) && p.Values[BatteryTemperature] >= e.settings.BatteryHigh && e.last.Values[BatteryTemperature] >= e.settings.BatteryHigh {
			e.stats.BatteryHotMS += duration
		}
		if p.Valid(BatteryCurrent) && e.last.Valid(BatteryCurrent) && p.Values[BatteryCurrent] > 10 && e.last.Values[BatteryCurrent] > 10 {
			e.stats.DischargeMAh += (p.Values[BatteryCurrent] + e.last.Values[BatteryCurrent]) / 2 * float64(duration) / 3600000
		}
	}
	e.evaluate(p, duration)
	for episode, until := range e.post {
		if duration == 0 {
			e.episodeMissing[episode] = true
		}
		if p.At <= until {
			if len(e.incidents[episode]) < 241 {
				e.incidents[episode] = append(e.incidents[episode], p)
			}
		} else {
			delete(e.post, episode)
			for key, event := range e.events {
				if event.EpisodeID == episode {
					event.DetailState = "complete"
					event.DetailComplete = !e.episodeMissing[episode]
					if !event.DetailComplete {
						event.DetailState = "interrupted"
					}
					e.events[key] = event
					e.dirtyEvents[key] = true
				}
			}
			delete(e.episodeMissing, episode)
		}
	}
	e.ring = append(e.ring, p)
	if len(e.ring) > 1441 {
		copy(e.ring, e.ring[len(e.ring)-1441:])
		e.ring = e.ring[:1441]
	}
	copyPoint := p
	e.last = &copyPoint
	if aggregate {
		e.highWaterAt = p.At
	}
	e.metadata["metric_watermark"] = strconv.FormatInt(e.highWaterAt, 10)
	e.saveStats()
	e.trim()
}

func (e *engine) trim() {
	// Persisted inactive buckets can be discarded from RAM. During a database
	// outage, dirty state has a strict bound and loss is explicitly counted.
	if len(e.buckets) <= 640 {
		return
	}
	keys := make([]bucketKey, 0, len(e.buckets))
	for key := range e.buckets {
		keys = append(keys, key)
	}
	sort.Slice(keys, func(i, j int) bool {
		a, b := keys[i], keys[j]
		if e.dirty[a] != e.dirty[b] {
			return !e.dirty[a]
		}
		if a.Resolution != b.Resolution {
			return a.Resolution < b.Resolution
		}
		return a.Start < b.Start
	})
	for _, key := range keys[:len(keys)-640] {
		if e.dirty[key] {
			e.dropped++
		}
		delete(e.buckets, key)
		delete(e.dirty, key)
	}
}

func (e *engine) observation(o Observation) {
	e.observeEvents(o)
	if o.UFS != nil {
		baseline := map[string]UFSField{}
		for key, value := range e.baseline {
			baseline[key] = value
		}
		e.baseline = baseline
		for name, current := range o.UFS.Fields {
			if current.Status == Available {
				current.FirstSeenAt = current.SampledAt
				if e.ufs != nil {
					previous := e.ufs.Fields[name]
					if previous.Status != Available && previous.LastValid != nil {
						previous = *previous.LastValid
					}
					if previous.Code != nil && current.Code != nil && *previous.Code == *current.Code && previous.FirstSeenAt > 0 {
						current.FirstSeenAt = previous.FirstSeenAt
					}
				}
				if _, exists := e.baseline[name]; !exists {
					e.baseline[name] = current
				}
				o.UFS.Fields[name] = current
			}
			if current.Status != Available && e.ufs != nil {
				previous := e.ufs.Fields[name]
				if previous.Status == Available {
					previous.LastValid = nil
					current.LastValid = &previous
				} else if previous.LastValid != nil {
					copy := *previous.LastValid
					copy.LastValid = nil
					current.LastValid = &copy
				}
				o.UFS.Fields[name] = current
			}
		}
		e.ufs = o.UFS
		e.pendingUFS = o.UFS
		raw, _ := json.Marshal(e.baseline)
		e.metadata["ufs_baseline"] = string(raw)
	}
	if o.DiskState != "" {
		copy := o
		e.counters = &copy
		e.latest.Disks = o.Disks
		e.latest.DiskState = o.DiskState
		e.latest.WriteScope = o.WriteScope
		e.metadata["write_scope"] = o.WriteScope
	}
	if o.Capacities != nil {
		e.latest.Capacities = o.Capacities
	}
	if o.OOMState != "" {
		e.latest.OOMState = o.OOMState
		e.latest.OOMCount = o.OOMCount
	}
	e.latest.At = o.At
	e.latest.BootID = o.BootID
	e.latest.UptimeSeconds = o.UptimeSeconds
	e.latest.USB = o.USB
	e.latest.USBState = o.USBState
	merged := map[string]State{}
	for k, v := range e.latest.Capabilities {
		merged[k] = v
	}
	for k, v := range o.Capabilities {
		merged[k] = v
	}
	e.latest.Capabilities = merged
}

func (e *engine) batch(at int64) Batch {
	b := Batch{At: at, Metadata: map[string]string{}, IncidentPoints: e.incidents}
	pending := []string{}
	for id, event := range e.events {
		if event.DetailState == "recording" {
			pending = append(pending, id)
		}
	}
	raw, _ := json.Marshal(pending)
	e.metadata["pending_details"] = string(raw)
	for key := range e.dirty {
		b.Buckets = append(b.Buckets, e.buckets[key])
	}
	if e.counters != nil {
		copy := *e.counters
		b.Observation = &copy
	}
	if e.pendingUFS != nil {
		if b.Observation == nil {
			b.Observation = &Observation{At: e.pendingUFS.At}
		}
		b.Observation.UFS = e.pendingUFS
	}
	for key := range e.dirtyEvents {
		b.Events = append(b.Events, e.events[key])
	}
	for key, value := range e.metadata {
		b.Metadata[key] = value
	}
	return b
}

func (e *engine) interruptDetails() {
	for id, event := range e.events {
		if event.DetailState == "recording" {
			event.DetailState = "interrupted"
			event.DetailComplete = false
			e.events[id] = event
			e.dirtyEvents[id] = true
		}
	}
	e.post = map[string]int64{}
}

func (e *engine) committed(at int64) {
	e.dirty = map[bucketKey]bool{}
	e.dirtyEvents = map[string]bool{}
	e.incidents = map[string][]Point{}
	e.pendingUFS = nil
	e.counters = nil
	e.lastCommit = at
	e.urgent = false
	for key, event := range e.events {
		if _, recording := e.post[event.EpisodeID]; event.RecoveredAt != nil && !recording {
			delete(e.events, key)
		}
	}
}
