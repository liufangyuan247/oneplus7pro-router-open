package main

import (
	"strings"
	"testing"
)

func TestTailscaleStableReleaseMatchesInstallableARM64Package(t *testing.T) {
	for _, tc := range []struct {
		name, metadata, want string
	}{
		{
			name:     "stable packages lag newer GitHub release",
			metadata: `{"Version":"1.106.6","Tarballs":{"arm64":"tailscale_1.106.6_arm64.tgz"},"MSIs":{"amd64":"tailscale-setup-1.106.7-amd64.msi"}}`,
			want:     "v1.106.6",
		},
		{
			name:     "ARM64 stable package published",
			metadata: `{"Version":"1.106.7","Tarballs":{"arm64":"tailscale_1.106.7_arm64.tgz"}}`,
			want:     "v1.106.7",
		},
		{
			name:     "missing ARM64 package",
			metadata: `{"Version":"1.106.7","Tarballs":{"amd64":"tailscale_1.106.7_amd64.tgz"}}`,
		},
		{
			name:     "ARM64 package has different version",
			metadata: `{"Version":"1.106.7","Tarballs":{"arm64":"tailscale_1.106.6_arm64.tgz"}}`,
		},
		{
			name:     "preview is not stable",
			metadata: `{"Version":"1.107.0-dev","Tarballs":{"arm64":"tailscale_1.107.0-dev_arm64.tgz"}}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := parseTailscaleStableRelease(strings.NewReader(tc.metadata))
			if tc.want == "" {
				if err == nil || got != "" {
					t.Fatalf("unavailable package advertised: version=%q error=%v", got, err)
				}
				return
			}
			if err != nil || got != tc.want {
				t.Fatalf("got version=%q error=%v; want %q", got, err, tc.want)
			}
			if isNewerVersion("v1.106.6", got) != (tc.want == "v1.106.7") {
				t.Fatal("upgrade indicator does not match the installable package")
			}
		})
	}
}
