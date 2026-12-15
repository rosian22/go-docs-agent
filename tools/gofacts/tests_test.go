package main

import (
	"go/ast"
	"go/parser"
	"go/token"
	"reflect"
	"testing"
)

func TestReadTest(t *testing.T) {
	src := `package p
func TestX(t *testing.T) {
	srv := start(t)
	p := Item{Price: 999}
	if got := p.Unit(); got != 849 { t.Fatalf("no") }
	get(t, srv, "/a?b=1", 200)
	if err != nil { t.Fatal(err) }
	t.Run("named", func(t *testing.T) { http.Post(srv.URL+"/", "", nil) })
	tests := []struct{ path string; status int }{{"/x", 400}, {status: 404, path: "/y"}}
	for _, tt := range tests {
		t.Run(tt.path, func(t *testing.T) { if call(tt.path) != tt.status { t.Error("no") } })
	}
	for in, want := range map[string]int{"a": 1} { if f(in) != want { t.Error() } }
	for _, in := range []string{"", "USD"} { if ok(in) { t.Fail() } }
}`
	fset := token.NewFileSet()
	f, err := parser.ParseFile(fset, "p_test.go", src, 0)
	if err != nil {
		t.Fatal(err)
	}
	want := []TestCheck{
		{Uses: []string{`p := Item{Price: 999}`, `get(t, srv, "/a?b=1", 200)`}, FailsIf: []string{"got := p.Unit(); got != 849"}},
		{Name: "named", Uses: []string{`http.Post(srv.URL+"/", "", nil)`}},
		{Columns: []string{"path", "status"}, Rows: [][]string{{`"/x"`, "400"}, {`"/y"`, "404"}}, FailsIf: []string{"call(tt.path) != tt.status"}},
		{Columns: []string{"in", "want"}, Rows: [][]string{{`"a"`, "1"}}, FailsIf: []string{"f(in) != want"}},
		{Columns: []string{"in"}, Rows: [][]string{{`""`}, {`"USD"`}}, FailsIf: []string{"ok(in)"}},
	}
	if got := readTest(fset, f, f.Decls[0].(*ast.FuncDecl)); !reflect.DeepEqual(got, want) {
		t.Errorf("got  %+v\nwant %+v", got, want)
	}
}
