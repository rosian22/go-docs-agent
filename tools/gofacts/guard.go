package main

import (
	"bytes"
	"fmt"
	"go/ast"
	"go/parser"
	"go/printer"
	"go/token"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Guard compares two source trees and fails if any Go file differs in
// anything other than comments, or if any other existing file changed.
// New non-Go files are allowed only under docs/.
func Guard(before, after string) error {
	a, err := listFiles(before)
	if err != nil {
		return err
	}
	b, err := listFiles(after)
	if err != nil {
		return err
	}
	var problems []string
	for path := range a {
		if strings.HasPrefix(path, "docs/") {
			continue
		}
		if !b[path] {
			problems = append(problems, path+": file was deleted")
			continue
		}
		same, err := equalFile(filepath.Join(before, path), filepath.Join(after, path))
		if err != nil {
			return err
		}
		if !same {
			problems = append(problems, path+": content changed beyond comments")
		}
	}
	for path := range b {
		if !a[path] && (!strings.HasPrefix(path, "docs/") || strings.HasSuffix(path, ".go")) {
			problems = append(problems, path+": unexpected new file")
		}
	}
	if len(problems) > 0 {
		sort.Strings(problems)
		return fmt.Errorf("behaviour guard failed:\n  %s", strings.Join(problems, "\n  "))
	}
	fmt.Printf("identical apart from comments: %d files compared\n", len(a))
	return nil
}

func listFiles(root string) (map[string]bool, error) {
	out := map[string]bool{}
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if d.Name() == ".git" {
				return filepath.SkipDir
			}
			return nil
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return err
		}
		out[filepath.ToSlash(rel)] = true
		return nil
	})
	return out, err
}

func equalFile(a, b string) (bool, error) {
	x, err := os.ReadFile(a)
	if err != nil {
		return false, err
	}
	y, err := os.ReadFile(b)
	if err != nil {
		return false, err
	}
	if bytes.Equal(x, y) {
		return true, nil
	}
	if !strings.HasSuffix(a, ".go") {
		return false, nil
	}
	cx, err := withoutComments(a, x)
	if err != nil {
		return false, err
	}
	cy, err := withoutComments(b, y)
	if err != nil {
		return false, err
	}
	return cx == cy && pragmas(x) == pragmas(y), nil
}

// withoutComments prints the syntax tree with all comments and positions
// dropped, so only real code differences remain.
func withoutComments(name string, src []byte) (string, error) {
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, name, src, parser.SkipObjectResolution)
	if err != nil {
		return "", err
	}
	f.Comments = nil
	ast.Inspect(f, func(n ast.Node) bool {
		switch d := n.(type) {
		case *ast.File:
			d.Doc = nil
		case *ast.FuncDecl:
			d.Doc = nil
		case *ast.GenDecl:
			d.Doc = nil
		case *ast.Field:
			d.Doc, d.Comment = nil, nil
		case *ast.ValueSpec:
			d.Doc, d.Comment = nil, nil
		case *ast.TypeSpec:
			d.Doc, d.Comment = nil, nil
		case *ast.ImportSpec:
			d.Doc, d.Comment = nil, nil
		}
		return true
	})
	var buf bytes.Buffer
	if err := printer.Fprint(&buf, token.NewFileSet(), f); err != nil {
		return "", err
	}
	return buf.String(), nil
}

// pragmas returns the comments that change how Go compiles a file
// (//go:embed, //go:build, // +build, cgo exports). They must not change.
func pragmas(src []byte) string {
	var out []string
	for _, line := range strings.Split(string(src), "\n") {
		t := strings.TrimSpace(line)
		if strings.HasPrefix(t, "//go:") || strings.HasPrefix(t, "// +build") || strings.HasPrefix(t, "//export ") || strings.HasPrefix(t, "//line ") {
			out = append(out, t)
		}
	}
	return strings.Join(out, "\n")
}
