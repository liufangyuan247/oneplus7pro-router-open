package main

import (
	"reflect"
	"testing"
)

func TestAria2RPCParams(t *testing.T) {
	tests := []struct {
		name   string
		secret string
		args   []any
		want   []any
	}{
		{name: "authentication disabled", args: []any{"gid"}, want: []any{"gid"}},
		{name: "authentication enabled", secret: "rpc-secret", args: []any{"gid"}, want: []any{"token:rpc-secret", "gid"}},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := aria2RPCParams(tt.secret, tt.args); !reflect.DeepEqual(got, tt.want) {
				t.Fatalf("aria2RPCParams() = %#v, want %#v", got, tt.want)
			}
		})
	}
}
