package main

import (
	"testing"
	"time"
)

func TestTrafficCountersDirectClientAndLocal(t *testing.T) {
	raw := "v1 boot-1 1700000000 ppp0 eth1\nup 192.0.2.10 12000\ndown 192.0.2.10 800\nlocal-up - 600\nlocal-down - 900\n"
	meta, stats, err := parseTrafficCounters(raw)
	if err != nil {
		t.Fatal(err)
	}
	if stats["192.0.2.10"] != (netCounter{rx: 12000, tx: 800}) || stats[routerTrafficKey] != (netCounter{rx: 600, tx: 900}) {
		t.Fatalf("incorrect counters: %#v", stats)
	}
	s := &Server{}
	s.ingestTrafficCounters(meta, stats)
	// Reading the same sampler output twice must not move the baseline.
	s.ingestTrafficCounters(meta, stats)
	if len(s.clientTrafficSamples) != 1 {
		t.Fatal("duplicate timestamp was sampled twice")
	}
	meta.SampledAt += 5
	stats["192.0.2.10"] = netCounter{rx: 22000, tx: 1800}
	stats[routerTrafficKey] = netCounter{rx: 1600, tx: 3900}
	s.ingestTrafficCounters(meta, stats)
	_, rates := s.getClientTrafficSnapshot()
	if rates["192.0.2.10"].rx != 2000 || rates[routerTrafficKey].tx != 600 {
		t.Fatalf("incorrect rates, sample map reused: %#v", rates)
	}
	meta.Epoch = "boot-2"
	meta.SampledAt += 5
	stats["192.0.2.10"] = netCounter{rx: 10, tx: 20}
	s.ingestTrafficCounters(meta, stats)
	totals, rates := s.getClientTrafficSnapshot()
	if totals["192.0.2.10"].rx != 10 || len(rates) != 0 {
		t.Fatal("reset froze totals or caused a rate spike")
	}
}

func TestTrafficCountersRejectIncomplete(t *testing.T) {
	for _, raw := range []string{
		"", "v1 epoch wrong ppp0 eth1", "v1 epoch 1700000000 ppp0 eth1\nlocal-up - 10\n",
		"v1 epoch 1700000000 ppp0 eth1\nup 192.0.2.10 -1\nlocal-up - 0\nlocal-down - 0",
		"v1 epoch 1700000000 ppp0 eth1\nup invalid 1\nlocal-up - 0\nlocal-down - 0",
		"v1 epoch 1700000000 ppp0 eth1\nlocal-up - 0\nlocal-up - 1\nlocal-down - 0",
	} {
		if _, _, err := parseTrafficCounters(raw); err == nil {
			t.Fatalf("accepted incomplete counters: %q", raw)
		}
	}
}

func TestTrafficSampleStaleness(t *testing.T) {
	s := &Server{trafficAccounting: TrafficAccounting{Epoch: "boot", SampledAt: time.Now().Add(-time.Minute).Unix(), UploadBps: 1000}}
	if meta := s.readTrafficAccounting(); meta.Available || meta.UploadBps != 0 {
		t.Fatal("stale sample shown as live")
	}
	s.trafficAccounting.SampledAt = time.Now().Unix()
	if !s.readTrafficAccounting().Available {
		t.Fatal("fresh sample unavailable")
	}
}

func TestClientTrafficCounterReset(t *testing.T) {
	s := &Server{}
	at := time.Now()
	s.updateClientTraffic(at, map[string]netCounter{"a": {rx: 1000, tx: 1000}})
	s.updateClientTraffic(at.Add(5*time.Second), map[string]netCounter{"a": {rx: 10, tx: 10}})
	s.updateClientTraffic(at.Add(10*time.Second), map[string]netCounter{"a": {rx: 510, tx: 1010}})
	totals, rates := s.getClientTrafficSnapshot()
	if totals["a"].rx != 510 || rates["a"].rx != 100 || rates["a"].tx != 200 {
		t.Fatalf("incorrect reset recovery: %v %v", totals, rates)
	}
}
