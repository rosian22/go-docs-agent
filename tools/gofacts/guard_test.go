package main

import (
	"os"
	"path/filepath"
	"testing"
)

const original = "package p\n\ntype T struct {\n\tA int `json:\"a\"`\n}\n\nfunc F(x int) int {\n\treturn x + 1\n}\n"

func tree(t *testing.T, files map[string]string) string {
	t.Helper()
	dir := t.TempDir()
	for name, body := range files {
		p := filepath.Join(dir, name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

func TestGuard(t *testing.T) {
	base := map[string]string{"p.go": original, "Makefile": "run:\n"}
	tests := []struct {
		name  string
		after map[string]string
		ok    bool
	}{
		{"unchanged", base, true},
		{"comments added", map[string]string{"p.go": "package p\n\n// T is documented.\ntype T struct {\n\tA int `json:\"a\"` // the a\n}\n\n// F adds one.\n// @Router / [get]\nfunc F(x int) int {\n\treturn x + 1 // sum\n}\n", "Makefile": "run:\n"}, true},
		{"new docs file", map[string]string{"p.go": original, "Makefile": "run:\n", "docs/a.md": "hi"}, true},
		{"constant changed", map[string]string{"p.go": "package p\n\ntype T struct {\n\tA int `json:\"a\"`\n}\n\nfunc F(x int) int {\n\treturn x + 2\n}\n", "Makefile": "run:\n"}, false},
		{"struct tag changed", map[string]string{"p.go": "package p\n\ntype T struct {\n\tA int `json:\"b\"`\n}\n\nfunc F(x int) int {\n\treturn x + 1\n}\n", "Makefile": "run:\n"}, false},
		{"build tag added", map[string]string{"p.go": "//go:build ignore\n\n" + original, "Makefile": "run:\n"}, false},
		{"other file changed", map[string]string{"p.go": original, "Makefile": "run: x\n"}, false},
		{"file deleted", map[string]string{"p.go": original}, false},
		{"go file added", map[string]string{"p.go": original, "Makefile": "run:\n", "docs/docs.go": "package docs\n"}, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := Guard(tree(t, base), tree(t, tt.after))
			if (err == nil) != tt.ok {
				t.Fatalf("Guard() error = %v, want ok = %v", err, tt.ok)
			}
		})
	}
}
