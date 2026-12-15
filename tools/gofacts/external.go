package main

import (
	"go/ast"
	"go/types"
	"sort"
	"strings"

	"golang.org/x/tools/go/packages"
)

// ExternalCall is a place where the service talks to something outside this
// module. The API can stay the same while these change, so the docs must name them.
type ExternalCall struct {
	Kind   string `json:"kind"`   // HTTP, database, network, email, program or library
	Target string `json:"target"` // what is called, e.g. net/http.Client.Do or github.com/x/y
	Symbol string `json:"symbol"` // the function that calls it
}

// outside lists the standard library functions that leave the process.
var outside = map[string]string{
	"net/http.Client.Do": "HTTP", "net/http.Client.Get": "HTTP", "net/http.Client.Head": "HTTP", "net/http.Client.Post": "HTTP", "net/http.Client.PostForm": "HTTP",
	"net/http.Get": "HTTP", "net/http.Head": "HTTP", "net/http.Post": "HTTP", "net/http.PostForm": "HTTP", "net/http.RoundTripper.RoundTrip": "HTTP", "net/http.Transport.RoundTrip": "HTTP",
	"database/sql.Open": "database", "database/sql.OpenDB": "database",
	"net.Dial": "network", "net.DialTimeout": "network", "net.Dialer.Dial": "network", "net.Dialer.DialContext": "network", "crypto/tls.Dial": "network", "net/rpc.Dial": "network", "net/rpc.DialHTTP": "network",
	"net/smtp.SendMail": "email", "net/smtp.Dial": "email",
	"os/exec.Command": "program", "os/exec.CommandContext": "program",
}

// fullName is package path, receiver type and name.
func fullName(fn *types.Func) string {
	name := fn.Name()
	if r := fn.Signature().Recv(); r != nil {
		if n, ok := deref(r.Type()).(*types.Named); ok {
			name = n.Obj().Name() + "." + name
		}
	}
	return fn.Pkg().Path() + "." + name
}

func (x *extractor) findExternal() {
	seen := map[ExternalCall]bool{}
	for fn, fi := range x.funcs {
		ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
			id, ok := n.(*ast.Ident)
			if !ok {
				return true
			}
			t, ok := fi.pkg.TypesInfo.Uses[id].(*types.Func)
			if !ok || t.Pkg() == nil || x.local[t.Pkg()] {
				return true
			}
			c := ExternalCall{Target: fullName(t), Symbol: x.symbolOf(fn)}
			if c.Kind = outside[c.Target]; c.Kind == "" {
				if first, _, _ := strings.Cut(t.Pkg().Path(), "/"); !strings.Contains(first, ".") {
					return true // the rest of the standard library
				}
				c.Kind, c.Target = "library", t.Pkg().Path()
			}
			if !seen[c] {
				seen[c] = true
				x.facts.External = append(x.facts.External, c)
			}
			return true
		})
	}
	sort.Slice(x.facts.External, func(i, j int) bool {
		a, b := x.facts.External[i], x.facts.External[j]
		return a.Symbol+a.Target < b.Symbol+b.Target
	})
}

// implementations returns the functions of this module behind a method of one of its interfaces.
func (x *extractor) implementations(m *types.Func) (out []*types.Func) {
	recv := m.Signature().Recv()
	if recv == nil || !x.local[m.Pkg()] {
		return nil
	}
	iface, ok := recv.Type().Underlying().(*types.Interface)
	if !ok {
		return nil
	}
	for fn := range x.funcs {
		r := fn.Signature().Recv()
		if r != nil && fn.Name() == m.Name() && (types.Implements(r.Type(), iface) || types.Implements(types.NewPointer(r.Type()), iface)) {
			out = append(out, fn)
		}
	}
	sort.Slice(out, func(i, j int) bool { return x.symbolOf(out[i]) < x.symbolOf(out[j]) })
	return out
}

// findUses notes which package-level constants and variables each function,
// table and constant reads, e.g. a rates table and the currencies in it.
func (x *extractor) findUses() {
	note := func(key string, p *packages.Package, n ast.Node) {
		used := map[string]bool{}
		ast.Inspect(n, func(n ast.Node) bool {
			if id, ok := n.(*ast.Ident); ok {
				switch obj := p.TypesInfo.Uses[id].(type) {
				case *types.Const, *types.Var:
					if x.local[obj.Pkg()] && obj.Parent() == obj.Pkg().Scope() {
						used[x.symbolOf(obj)] = true
					}
				}
			}
			return true
		})
		s := x.facts.Symbols[key]
		for k := range used {
			s.Uses = append(s.Uses, k)
		}
		sort.Strings(s.Uses)
		x.facts.Symbols[key] = s
	}
	for fn, fi := range x.funcs {
		note(x.symbolOf(fn), fi.pkg, fi.decl)
	}
	for _, p := range x.pkgs {
		for _, f := range p.Syntax {
			for _, d := range f.Decls {
				d, ok := d.(*ast.GenDecl)
				if !ok {
					continue
				}
				for _, s := range d.Specs {
					if s, ok := s.(*ast.ValueSpec); ok {
						for _, id := range s.Names {
							if id.Name != "_" {
								note(x.symbolOf(p.TypesInfo.Defs[id]), p, s)
							}
						}
					}
				}
			}
		}
	}
}
