package hardware

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

var UFSNames = [...]string{"eol_info", "life_time_estimation_a", "life_time_estimation_b"}

func fileState(err error) State {
	if err == nil {
		return Available
	}
	if errors.Is(err, fs.ErrPermission) {
		return PermissionDenied
	}
	if errors.Is(err, fs.ErrNotExist) {
		return Unsupported
	}
	return Unavailable
}

func ParseCounter(text string) (uint64, error) {
	text = strings.TrimSpace(text)
	base := 10
	if len(text) > 2 && strings.EqualFold(text[:2], "0x") {
		text = text[2:]
		base = 16
	}
	return strconv.ParseUint(text, base, 64)
}

// ReadInt distinguishes a valid zero from failure. It is also used by the
// existing power reader so validity needs no duplicate hardware read.
func ReadInt(path string) (int64, State, string) {
	raw, err := boundedRead(path, 256)
	if err != nil {
		return 0, fileState(err), ""
	}
	text := strings.TrimSpace(string(raw))
	if len(text) > 128 {
		return 0, Invalid, ""
	}
	value, err := strconv.ParseInt(text, 10, 64)
	if err != nil {
		return 0, Invalid, text
	}
	return value, Available, text
}

func DecodeUFS(name, raw string, state State, source string, at int64) UFSField {
	f := UFSField{Reading: Reading{Raw: strings.TrimSpace(raw), Unit: "code", Status: state, Source: source, SampledAt: at}, Label: "未提供", Severity: "unknown"}
	if state != Available {
		return f
	}
	code, err := ParseCounter(raw)
	if err != nil || code > 255 {
		f.Status = Invalid
		f.Reason = "invalid_code"
		f.Label = "无法解析"
		return f
	}
	f.Code = &code
	v := float64(code)
	f.Value = &v
	if code == 0 {
		f.Status = Unsupported
		f.Value = nil
		f.Label = "设备未提供"
		return f
	}
	if name == "eol_info" {
		switch code {
		case 1:
			f.Label = "备用块正常"
			f.Severity = "ok"
		case 2:
			f.Label = "备用块警告"
			f.Severity = "warning"
		case 3:
			f.Label = "备用块严重"
			f.Severity = "critical"
		default:
			f.Status = Invalid
			f.Value = nil
			f.Reason = "reserved_code"
			f.Label = "未定义码"
		}
		return f
	}
	if code >= 1 && code <= 10 {
		f.Used = &Range{int(code-1) * 10, int(code) * 10}
		f.Remaining = &Range{100 - int(code)*10, 100 - int(code-1)*10}
		f.Label = "估计擦写额度"
		f.Severity = "ok"
		if code == 10 {
			f.Label = "接近估计擦写额度，请备份"
			f.Severity = "warning"
		}
	} else if code == 11 {
		f.Exceeded = true
		f.Label = "超过估计擦写寿命，请备份并评估更换"
		f.Severity = "critical"
	} else {
		f.Status = Invalid
		f.Reason = "reserved_code"
		f.Value = nil
		f.Label = "未定义码"
	}
	return f
}

// Reader only opens fixed sysfs/proc sources. Root and hooks support offline
// fixtures; HTTP handlers never accept a path or call this reader.
type Reader struct {
	Root         string
	ReadFile     func(string) ([]byte, error)
	Resolve      func(string) (string, error)
	nextUFS      time.Time
	nextCounters time.Time
	nextCapacity time.Time
}

func boundedRead(path string, limit int64) ([]byte, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, limit+1))
	if int64(len(raw)) > limit {
		return nil, errors.New("source_output_limit")
	}
	return raw, err
}

func (r *Reader) path(path string) string {
	if r.Root == "" {
		return path
	}
	return filepath.Join(r.Root, filepath.FromSlash(strings.TrimPrefix(path, "/")))
}
func (r *Reader) read(path string) ([]byte, error) {
	if r.ReadFile != nil {
		return r.ReadFile(r.path(path))
	}
	return boundedRead(r.path(path), 128*1024)
}
func (r *Reader) resolve(path string) (string, error) {
	if r.Resolve != nil {
		return r.Resolve(r.path(path))
	}
	return filepath.EvalSymlinks(r.path(path))
}
func (r *Reader) number(path string) (uint64, State) {
	raw, err := r.read(path)
	if err != nil {
		return 0, fileState(err)
	}
	v, err := ParseCounter(string(raw))
	if err != nil {
		return 0, Invalid
	}
	return v, Available
}
func identity(value string) string {
	h := sha256.Sum256([]byte(value))
	return hex.EncodeToString(h[:16])
}

func (r *Reader) ReadUFS(at time.Time) UFSObservation {
	directories := map[string]string{}
	for _, pattern := range []string{"/sys/devices/platform/soc/*.ufshc/health_descriptor", "/sys/devices/platform/*.ufshc/health_descriptor", "/sys/bus/platform/drivers/ufshcd/*/health_descriptor"} {
		paths, _ := filepath.Glob(r.path(pattern))
		for _, path := range paths {
			real, err := filepath.EvalSymlinks(path)
			if err == nil {
				directories[real] = path
			}
		}
	}
	controller := "/sys/devices/platform/soc/1d84000.ufshc/health_descriptor"
	if len(directories) == 1 {
		for _, path := range directories {
			controller = strings.TrimPrefix(filepath.ToSlash(path), filepath.ToSlash(r.Root))
			break
		}
	}
	result := UFSObservation{At: at.UnixMilli(), Controller: controller, Fields: map[string]UFSField{}, Status: "unknown"}
	for _, name := range UFSNames {
		raw, err := r.read(filepath.ToSlash(filepath.Join(controller, name)))
		state := fileState(err)
		if len(directories) > 1 {
			state = Unavailable
			raw = nil
		}
		field := DecodeUFS(name, string(raw), state, "sysfs:ufs/"+name, at.UnixMilli())
		if len(directories) > 1 {
			field.Reason = "multiple_controllers"
			field.Label = "无法确定控制器归属"
		}
		result.Fields[name] = field
	}
	result.Status = ufsSeverity(result.Fields)
	return result
}

func ufsSeverity(fields map[string]UFSField) string {
	result := "unknown"
	known := 0
	for _, f := range fields {
		if f.Severity == "critical" {
			return "critical"
		}
		if f.Severity == "warning" {
			result = "warning"
		}
		if f.Status == Available {
			known++
		}
	}
	if result == "warning" {
		return result
	}
	if known == len(UFSNames) {
		return "ok"
	}
	return "unknown"
}

func (r *Reader) disks() ([]DiskCounter, State, string) {
	entries, err := os.ReadDir(r.path("/sys/block"))
	if err != nil {
		return nil, fileState(err), "unknown"
	}
	dataPath := ""
	if raw, err := r.read("/proc/self/mountinfo"); err == nil {
		for _, line := range strings.Split(string(raw), "\n") {
			f := strings.Fields(line)
			if len(f) > 5 && f[4] == "/data" {
				dataPath, _ = r.resolve("/sys/dev/block/" + f[2])
				break
			}
		}
	}
	// Follow only the userdata mapping's slave chain; never count dm devices.
	for depth := 0; depth < 8 && dataPath != ""; depth++ {
		members, _ := filepath.Glob(filepath.Join(dataPath, "slaves", "*"))
		if len(members) != 1 {
			break
		}
		next, err := filepath.EvalSymlinks(members[0])
		if err != nil || next == dataPath {
			break
		}
		dataPath = next
	}
	result := []DiskCounter{}
	seen := map[string]bool{}
	internal := 0
	confirmed := false
	for _, entry := range entries {
		name := entry.Name()
		if strings.HasPrefix(name, "dm-") || strings.HasPrefix(name, "loop") || strings.HasPrefix(name, "zram") {
			continue
		}
		base := "/sys/block/" + name
		if _, err := r.read(base + "/partition"); err == nil {
			continue
		}
		real, err := r.resolve(base)
		if err != nil {
			continue
		}
		physical := filepath.ToSlash(real)
		role := ""
		if strings.Contains(physical, ".ufshc/") {
			role = "internal"
		} else if strings.Contains(physical, "/usb") {
			role = "external"
		} else {
			continue
		}
		device, err := r.read(base + "/dev")
		if err != nil {
			continue
		}
		number := strings.TrimSpace(string(device))
		if seen[number] {
			continue
		}
		seen[number] = true
		size, state := r.number(base + "/size")
		if state != Available || size > ^uint64(0)/512 {
			continue
		}
		raw, err := r.read(base + "/stat")
		if err != nil {
			continue
		}
		fields := strings.Fields(string(raw))
		if len(fields) < 7 {
			continue
		}
		sectors, err := strconv.ParseUint(fields[6], 10, 64)
		if err != nil {
			continue
		}
		errors, errorState := r.number(base + "/device/ioerr_cnt")
		userdata := dataPath != "" && (dataPath == real || strings.HasPrefix(filepath.ToSlash(dataPath), physical+"/"))
		if role == "internal" {
			internal++
			confirmed = confirmed || userdata
		}
		result = append(result, DiskCounter{Key: identity(physical + "|" + number + "|" + strconv.FormatUint(size, 10)), Role: role, Sectors: sectors, SizeBytes: size * 512, ErrorCount: errors, ErrorState: errorState, Source: "sysfs:block-stat-sectors-written", Userdata: userdata})
	}
	sort.Slice(result, func(i, j int) bool { return result[i].Key < result[j].Key })
	if internal == 0 {
		return result, Unsupported, "no_confirmed_ufs_units"
	}
	if !confirmed {
		return result, Available, "internal_ufs_units_userdata_mapping_unconfirmed"
	}
	return result, Available, "all_internal_ufs_logical_units_userdata_verified"
}

func (r *Reader) usb() ([]USBDevice, State) {
	entries, err := os.ReadDir(r.path("/sys/bus/usb/devices"))
	if err != nil {
		return nil, fileState(err)
	}
	networkPaths := []string{}
	if names, err := os.ReadDir(r.path("/sys/class/net")); err == nil {
		for _, name := range names {
			if path, err := r.resolve("/sys/class/net/" + name.Name() + "/device"); err == nil {
				networkPaths = append(networkPaths, filepath.ToSlash(path))
			}
		}
	}
	result := []USBDevice{}
	for _, entry := range entries {
		base := "/sys/bus/usb/devices/" + entry.Name()
		vendor, err := r.read(base + "/idVendor")
		if err != nil {
			continue
		}
		product, err := r.read(base + "/idProduct")
		if err != nil {
			continue
		}
		real, err := r.resolve(base)
		if err != nil {
			continue
		}
		role := "other"
		physical := filepath.ToSlash(real)
		for _, path := range networkPaths {
			relative := strings.TrimPrefix(path, physical+"/")
			if path == physical || (relative != path && strings.HasPrefix(relative, filepath.Base(physical)+":") && !strings.Contains(relative, "/")) {
				role = "network"
				break
			}
		}
		if interfaces, _ := filepath.Glob(r.path(base) + "/*/bInterfaceClass"); role == "other" {
			for _, path := range interfaces {
				raw, err := os.ReadFile(path)
				if err == nil && strings.TrimSpace(string(raw)) == "08" {
					role = "storage"
					break
				}
			}
		}
		if role == "other" {
			continue
		}
		result = append(result, USBDevice{Key: identity(physical + "|" + strings.TrimSpace(string(vendor)) + "|" + strings.TrimSpace(string(product))), Role: role})
	}
	sort.Slice(result, func(i, j int) bool { return result[i].Key < result[j].Key })
	return result, Available
}

func (r *Reader) Observe(at time.Time) Observation {
	o := Observation{At: at.UnixMilli(), Capabilities: map[string]State{"usb_presence": Available, "usb_resets": Unsupported, "kernel_log_stream": Unsupported, "thermal_throttle_evidence": Unsupported}}
	if raw, err := r.read("/proc/sys/kernel/random/boot_id"); err == nil {
		o.BootID = identity(strings.TrimSpace(string(raw)))
	}
	if raw, err := r.read("/proc/uptime"); err == nil {
		f := strings.Fields(string(raw))
		if len(f) > 0 {
			o.UptimeSeconds, _ = strconv.ParseFloat(f[0], 64)
		}
	}
	if !at.Before(r.nextUFS) {
		ufs := r.ReadUFS(at)
		o.UFS = &ufs
		r.nextUFS = at.Add(24 * time.Hour)
		if ufs.Status == "unknown" {
			r.nextUFS = at.Add(time.Hour)
		}
	}
	o.USB, o.USBState = r.usb()
	o.Capabilities["usb_presence"] = o.USBState
	if !at.Before(r.nextCounters) {
		o.Disks, o.DiskState, o.WriteScope = r.disks()
		r.nextCounters = at.Add(time.Minute)
		o.OOMState = Unsupported
		if raw, err := r.read("/proc/vmstat"); err == nil {
			for _, line := range strings.Split(string(raw), "\n") {
				f := strings.Fields(line)
				if len(f) == 2 && f[0] == "oom_kill" {
					if value, err := strconv.ParseUint(f[1], 10, 64); err == nil {
						o.OOMCount = value
						o.OOMState = Available
					}
					break
				}
			}
		}
	}
	if !at.Before(r.nextCapacity) {
		r.nextCapacity = at.Add(24 * time.Hour)
		o.Capacities = map[string]Reading{}
		for name, paths := range map[string][]string{"full_capacity": {"/sys/class/power_supply/bms/charge_full", "/sys/class/power_supply/battery/charge_full"}, "design_capacity": {"/sys/class/power_supply/bms/charge_full_design", "/sys/class/power_supply/battery/charge_full_design"}, "hardware_cycles": {"/sys/class/power_supply/battery/cycle_count", "/sys/class/power_supply/bms/cycle_count"}} {
			reading := Reading{Status: Unsupported, Unit: "mAh", SampledAt: at.UnixMilli()}
			if name == "hardware_cycles" {
				reading.Unit = "cycles"
			}
			for _, path := range paths {
				value, state := r.number(path)
				reading.Status = state
				reading.Source = "sysfs:" + strings.TrimPrefix(path, "/sys/class/power_supply/")
				if state != Available {
					continue
				}
				v := float64(value)
				reading.Raw = strconv.FormatUint(value, 10)
				if name != "hardware_cycles" {
					v /= 1000
					reading.RawUnit = "µAh"
					if v < 100 || v > 20000 {
						reading.Status = Invalid
						continue
					}
				} else {
					reading.RawUnit = "cycles"
				}
				reading.Value = &v
				break
			}
			o.Capacities[name] = reading
		}
	}
	return o
}
