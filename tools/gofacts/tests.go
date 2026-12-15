package main

import (
	"bytes"
	"go/ast"
	"go/parser"
	"go/printer"
	"go/token"
	"io/fs"
	"path/filepath"
	"sort"
	"strings"
)

// TestFact is what one test really tries. The docs print it as it is, so
// nobody has to trust a model about what the tests cover.
type TestFact struct {
	Name   string      `json:"name"`
	File   string      `json:"file"`
	Line   int         `json:"line"`
	Checks []TestCheck `json:"checks"`
}

// TestCheck is the body of a test, of a named subtest, or of a loop over a table.
type TestCheck struct {
	Name    string     `json:"name,omitempty"`
	Columns []string   `json:"columns,omitempty"`
	Rows    [][]string `json:"rows,omitempty"`
	Uses    []string   `json:"uses,omitempty"`     // inputs and calls with fixed values
	FailsIf []string   `json:"fails_if,omitempty"` // conditions that fail the test
}

func (x *extractor) findTests() {
	_ = filepath.WalkDir(x.root, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() || !strings.HasSuffix(p, "_test.go") {
			return nil
		}
		f, err := parser.ParseFile(x.fset, p, nil, parser.ParseComments)
		if err != nil {
			return nil
		}
		for _, d := range f.Decls {
			if fd, ok := d.(*ast.FuncDecl); ok && strings.HasPrefix(fd.Name.Name, "Test") && fd.Body != nil {
				x.addSymbol(f.Name.Name, fd.Name.Name, "test", fd, fd.Doc, "")
				file, line := x.pos(fd.Pos())
				x.facts.Tests = append(x.facts.Tests, TestFact{fd.Name.Name, file, line, readTest(x.fset, f, fd)})
			}
		}
		return nil
	})
	sort.Slice(x.facts.Tests, func(i, j int) bool {
		a, b := x.facts.Tests[i], x.facts.Tests[j]
		return a.File < b.File || a.File == b.File && a.Line < b.Line
	})
}

type testReader struct {
	fset   *token.FileSet
	file   *ast.File
	body   *ast.BlockStmt
	t      map[string]bool // names of the *testing.T variables
	checks []*TestCheck
}

func readTest(fset *token.FileSet, file *ast.File, fd *ast.FuncDecl) []TestCheck {
	r := &testReader{fset: fset, file: file, body: fd.Body, t: map[string]bool{}}
	ast.Inspect(fd, func(n ast.Node) bool {
		if ft, ok := n.(*ast.FuncType); ok {
			for _, p := range ft.Params.List {
				if strings.HasPrefix(r.text(p.Type), "*testing.") {
					for _, id := range p.Names {
						r.t[id.Name] = true
					}
				}
			}
		}
		return true
	})
	r.walk(fd.Body, r.add(&TestCheck{}))
	out := []TestCheck{}
	for _, c := range r.checks {
		if len(c.Rows)+len(c.Uses)+len(c.FailsIf) > 0 {
			out = append(out, *c)
		}
	}
	return out
}

func (r *testReader) add(c *TestCheck) *TestCheck {
	r.checks = append(r.checks, c)
	return c
}

func (r *testReader) text(n ast.Node) string {
	var b bytes.Buffer
	if err := printer.Fprint(&b, r.fset, n); err != nil {
		return ""
	}
	return strings.Join(strings.Fields(b.String()), " ")
}

func (r *testReader) walk(n ast.Node, cur *TestCheck) {
	ast.Inspect(n, func(n ast.Node) bool {
		switch n := n.(type) {
		case *ast.RangeStmt:
			if lit := r.table(n.X); lit != nil {
				c := &TestCheck{Name: cur.Name}
				c.Columns, c.Rows = r.rows(lit, n)
				r.walk(n.Body, r.add(c))
				return false
			}
		case *ast.IfStmt:
			if !r.fails(n.Body) {
				return true
			}
			cond := r.text(n.Cond)
			if n.Init != nil {
				cond = r.text(n.Init) + "; " + cond
			}
			if cond != "err != nil" { // only says that the test could not run
				cur.FailsIf = append(cur.FailsIf, cond)
			}
			if n.Else != nil {
				r.walk(n.Else, cur)
			}
			return false
		case *ast.AssignStmt:
			for _, v := range n.Rhs {
				if u, ok := v.(*ast.UnaryExpr); ok {
					v = u.X
				}
				if lit, ok := v.(*ast.CompositeLit); ok && len(lit.Elts) > 0 && !r.ranged(n) {
					cur.Uses = append(cur.Uses, r.text(n))
					return false
				}
			}
		case *ast.CallExpr:
			if sel, ok := n.Fun.(*ast.SelectorExpr); ok && r.isT(sel.X) {
				if sel.Sel.Name == "Run" && len(n.Args) == 2 {
					if name, ok := n.Args[0].(*ast.BasicLit); ok {
						r.walk(n.Args[1], r.add(&TestCheck{Name: strings.Trim(name.Value, "\"`")}))
						return false
					}
					return true
				}
				return false
			}
			if r.fixed(n) {
				cur.Uses = append(cur.Uses, r.text(n))
				return false
			}
		}
		return true
	})
}

func (r *testReader) isT(e ast.Expr) bool {
	id, ok := e.(*ast.Ident)
	return ok && r.t[id.Name]
}

// fails reports whether a block ends the test with an error.
func (r *testReader) fails(b *ast.BlockStmt) bool {
	for _, s := range b.List {
		if e, ok := s.(*ast.ExprStmt); ok {
			if c, ok := e.X.(*ast.CallExpr); ok {
				if sel, ok := c.Fun.(*ast.SelectorExpr); ok && r.isT(sel.X) && (strings.HasPrefix(sel.Sel.Name, "Error") || strings.HasPrefix(sel.Sel.Name, "F")) {
					return true
				}
			}
		}
	}
	return false
}

// fixed finds calls worth showing: they send a path, or hand literal values to a helper that gets t.
func (r *testReader) fixed(c *ast.CallExpr) bool {
	helper, literal, path := false, false, false
	for _, a := range c.Args {
		helper = helper || r.isT(a)
		ast.Inspect(a, func(n ast.Node) bool {
			switch n := n.(type) {
			case *ast.BasicLit:
				literal = true
				path = path || strings.HasPrefix(n.Value, `"/`)
			case *ast.CallExpr, *ast.FuncLit:
				return false
			}
			return true
		})
	}
	return path || helper && literal
}

// table returns the list or map literal behind the expression of a range loop.
func (r *testReader) table(e ast.Expr) *ast.CompositeLit {
	if id, ok := e.(*ast.Ident); ok {
		e = nil
		ast.Inspect(r.body, func(n ast.Node) bool {
			switch n := n.(type) {
			case *ast.AssignStmt:
				for i, l := range n.Lhs {
					if v, ok := l.(*ast.Ident); ok && v.Name == id.Name && i < len(n.Rhs) && len(n.Lhs) == len(n.Rhs) {
						e = n.Rhs[i]
					}
				}
			case *ast.ValueSpec:
				for i, v := range n.Names {
					if v.Name == id.Name && i < len(n.Values) {
						e = n.Values[i]
					}
				}
			}
			return true
		})
	}
	lit, _ := e.(*ast.CompositeLit)
	return lit
}

// ranged reports whether an assignment only defines a table, which is shown with its loop.
func (r *testReader) ranged(a *ast.AssignStmt) bool {
	found := false
	ast.Inspect(r.body, func(n ast.Node) bool {
		if s, ok := n.(*ast.RangeStmt); ok {
			if id, ok := s.X.(*ast.Ident); ok {
				for _, l := range a.Lhs {
					if v, ok := l.(*ast.Ident); ok && v.Name == id.Name {
						found = true
					}
				}
			}
		}
		return true
	})
	return found
}

// rows turns a table literal into columns and cells. Cells are Go source.
func (r *testReader) rows(lit *ast.CompositeLit, loop *ast.RangeStmt) (columns []string, rows [][]string) {
	name := func(e ast.Expr, other string) string {
		if id, ok := e.(*ast.Ident); ok && id.Name != "_" {
			return id.Name
		}
		return other
	}
	if _, ok := lit.Type.(*ast.MapType); ok {
		for _, e := range lit.Elts {
			if kv, ok := e.(*ast.KeyValueExpr); ok {
				rows = append(rows, []string{r.text(kv.Key), r.text(kv.Value)})
			}
		}
		return []string{name(loop.Key, "key"), name(loop.Value, "value")}, rows
	}
	if list, ok := lit.Type.(*ast.ArrayType); ok {
		columns = r.fields(list.Elt)
	}
	for _, e := range lit.Elts {
		row := make([]string, len(columns))
		one, ok := e.(*ast.CompositeLit)
		if len(columns) == 0 || !ok {
			columns = nil
			break
		}
		for i, v := range one.Elts {
			if kv, ok := v.(*ast.KeyValueExpr); ok {
				for j, c := range columns {
					if c == r.text(kv.Key) {
						row[j] = r.text(kv.Value)
					}
				}
			} else if i < len(row) {
				row[i] = r.text(v)
			}
		}
		rows = append(rows, row)
	}
	if columns != nil {
		return columns, rows
	}
	rows = nil
	for _, e := range lit.Elts {
		rows = append(rows, []string{r.text(e)})
	}
	return []string{name(loop.Value, "value")}, rows
}

// fields lists the field names of a struct type written in place or declared in the same file.
func (r *testReader) fields(t ast.Expr) (names []string) {
	if id, ok := t.(*ast.Ident); ok {
		ast.Inspect(r.file, func(n ast.Node) bool {
			if s, ok := n.(*ast.TypeSpec); ok && s.Name.Name == id.Name {
				t = s.Type
			}
			return true
		})
	}
	if s, ok := t.(*ast.StructType); ok {
		for _, f := range s.Fields.List {
			for _, id := range f.Names {
				names = append(names, id.Name)
			}
		}
	}
	return names
}
