package hardware

import (
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func fixtureFile(t *testing.T, root, name, value string) {
	t.Helper()
	path := filepath.Join(root, filepath.FromSlash(strings.TrimPrefix(name, "/")))
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(value), 0600); err != nil {
		t.Fatal(err)
	}
}

func TestT01UFSFieldsAreNamedIndependentAndDecodeRanges(t *testing.T) {
	root := t.TempDir()
	base := "/sys/devices/platform/soc/1d84000.ufshc/health_descriptor/"
	for name, value := range map[string]string{"life_time_estimation_b": "2\n", "eol_info": "0x01\n", "life_time_estimation_a": "02"} {
		fixtureFile(t, root, base+name, value)
	}
	r := Reader{Root: root}
	obs := r.ReadUFS(time.Unix(100, 0))
	if obs.Status != "ok" || obs.Fields["eol_info"].Label != "备用块正常" {
		t.Fatalf("unexpected UFS: %+v", obs)
	}
	for _, name := range UFSNames[1:] {
		f := obs.Fields[name]
		if f.Used == nil || *f.Used != (Range{10, 20}) || *f.Remaining != (Range{80, 90}) {
			t.Fatalf("wrong interval: %+v", f)
		}
	}
	r.ReadFile = func(path string) ([]byte, error) {
		if strings.HasSuffix(path, "life_time_estimation_b") {
			return nil, fs.ErrPermission
		}
		return os.ReadFile(path)
	}
	obs = r.ReadUFS(time.Unix(200, 0))
	if obs.Fields["life_time_estimation_b"].Status != PermissionDenied || obs.Fields["eol_info"].Status != Available {
		t.Fatal("field failure contaminated other fields")
	}
}

func TestT02UnknownCodesNeverBecomeNormalOrInventPercentages(t *testing.T) {
	for _, input := range []struct {
		name, raw string
		severity  string
		status    State
	}{
		{"eol_info", "2", "warning", Available}, {"eol_info", "0x03", "critical", Available},
		{"life_time_estimation_a", "10", "warning", Available}, {"life_time_estimation_a", "0x0b", "critical", Available},
		{"life_time_estimation_b", "0", "unknown", Unsupported}, {"life_time_estimation_b", "255", "unknown", Invalid},
		{"life_time_estimation_b", "bad", "unknown", Invalid},
	} {
		f := DecodeUFS(input.name, input.raw, Available, "fixture", 100)
		if f.Severity != input.severity || f.Status != input.status || f.Raw != input.raw {
			t.Fatalf("wrong code handling: %+v", f)
		}
		if input.raw == "0x0b" && (!f.Exceeded || f.Used != nil || f.Remaining != nil) {
			t.Fatal("exceeded lifetime became fake percentage")
		}
	}
	f := DecodeUFS("life_time_estimation_a", "10", Available, "fixture", 100)
	if *f.Used != (Range{90, 100}) {
		t.Fatal("top normal range incorrect")
	}
}

func TestT03DiskDiscoveryExcludesPartitionsDMAndUSBAndDoesNotAssumeSDA(t *testing.T) {
	root := t.TempDir()
	for _, name := range []string{"sdx", "sdx1", "dm-0", "sdz", "loop0", "zram0"} {
		fixtureFile(t, root, "/sys/block/"+name+"/stat", "0 0 0 0 0 0 2048 0 0 0 0")
		fixtureFile(t, root, "/sys/block/"+name+"/size", "100000")
		fixtureFile(t, root, "/sys/block/"+name+"/dev", map[string]string{"sdx": "8:32", "sdx1": "8:33", "sdz": "8:48"}[name])
	}
	fixtureFile(t, root, "/sys/block/sdx1/partition", "1")
	fixtureFile(t, root, "/proc/self/mountinfo", "1 0 253:0 / /data rw - ext4 /dev/dm-0 rw")
	r := Reader{Root: root, Resolve: func(path string) (string, error) {
		p := filepath.ToSlash(path)
		if strings.HasSuffix(p, "/sys/dev/block/253:0") {
			return "/devices/soc/1d84000.ufshc/block/sdx/sdx1", nil
		}
		if strings.HasSuffix(p, "/sys/block/sdx") {
			return "/devices/soc/1d84000.ufshc/block/sdx", nil
		}
		if strings.HasSuffix(p, "/sys/block/sdz") {
			return "/devices/usb1/1-1/block/sdz", nil
		}
		return "", fs.ErrNotExist
	}}
	disks, state, scope := r.disks()
	if state != Available || !strings.Contains(scope, "userdata_verified") {
		t.Fatalf("unconfirmed mapping: %s %s", state, scope)
	}
	internal, external := 0, 0
	for _, d := range disks {
		if d.Role == "internal" {
			internal++
			if d.Sectors != 2048 || !d.Userdata {
				t.Fatal("wrong physical counter")
			}
		} else if d.Role == "external" {
			external++
		}
	}
	if internal != 1 || external != 1 {
		t.Fatalf("double counted: %+v", disks)
	}
}

func TestValidZeroIsDifferentFromMissingAndBadValues(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "sensor")
	if err := os.WriteFile(path, []byte("0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if v, state, _ := ReadInt(path); v != 0 || state != Available {
		t.Fatal("zero treated as failure")
	}
	if _, state, _ := ReadInt(path + "missing"); state != Unsupported {
		t.Fatal("missing treated as zero")
	}
	point := Point{}
	point.Set(USBVoltage, 0, 0, Available)
	if point.Reading(USBVoltage).Value == nil {
		t.Fatal("valid zero lost")
	}
	point.Set(USBVoltage, 0, 0, Unavailable)
	if point.Reading(USBVoltage).Value != nil {
		t.Fatal("failed read became zero")
	}
}

func TestUSBDiscoveryDoesNotClassifyAncestorHubsAsNetworkAdapters(t *testing.T) {
	root := t.TempDir()
	for _, name := range []string{"1-1", "1-1.1", "1-1.2"} {
		fixtureFile(t, root, "/sys/bus/usb/devices/"+name+"/idVendor", "1234")
		fixtureFile(t, root, "/sys/bus/usb/devices/"+name+"/idProduct", "5678")
	}
	// Windows fixture names cannot contain ':'; only the class-file shape is
	// relevant to storage discovery. Network resolution below uses real names.
	fixtureFile(t, root, "/sys/bus/usb/devices/1-1.2/fixture-interface/bInterfaceClass", "08")
	fixtureFile(t, root, "/sys/class/net/eth0/placeholder", "fixture")
	physical := filepath.ToSlash(filepath.Join(root, "sys/devices/controller/usb1/1-1"))
	r := Reader{Root: root, Resolve: func(path string) (string, error) {
		path = filepath.ToSlash(path)
		if strings.HasSuffix(path, "/sys/class/net/eth0/device") {
			return physical + "/1-1.1/1-1.1:1.0", nil
		}
		name := filepath.Base(path)
		if name == "1-1" {
			return physical, nil
		}
		return physical + "/" + name, nil
	}}
	devices, state := r.usb()
	if state != Available || len(devices) != 2 {
		t.Fatalf("hub duplicated as adapter: %+v %v", devices, state)
	}
	roles := map[string]int{}
	for _, d := range devices {
		roles[d.Role]++
	}
	if roles["network"] != 1 || roles["storage"] != 1 {
		t.Fatal(roles)
	}
}
