package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"regexp"
	"sort"
)

// Unresolved is API code the extractor saw but could not read. Without this
// list, a missing route or parameter looks the same as one that does not exist.
type Unresolved struct {
	What   string `json:"what"`
	Symbol string `json:"symbol"` // the function it is in
	File   string `json:"file"`
	Line   int    `json:"line"`
}

func (x *extractor) unresolved(n ast.Node, symbol, what string) {
	file, line := x.pos(n.Pos())
	u := Unresolved{What: what, Symbol: symbol, File: file, Line: line}
	for _, old := range x.facts.Unresolved {
		if old == u {
			return // a helper is read once per route
		}
	}
	x.facts.Unresolved = append(x.facts.Unresolved, u)
}

// input is a read of a request value: which kind, and the expression that names it.
type input struct {
	in   string
	name ast.Expr
}

// reader is a function that reads the request value named by one of its parameters.
type reader struct {
	in  string
	arg int
}

func isNamed(t types.Type, pkg, name string) bool {
	if t == nil {
		return false
	}
	n, ok := types.Unalias(t).(*types.Named)
	return ok && n.Obj().Pkg() != nil && n.Obj().Pkg().Path() == pkg && n.Obj().Name() == name
}

// inputs returns what a node reads from the request, directly or through a helper.
func (x *extractor) inputs(info *types.Info, n ast.Node) []input {
	switch n := n.(type) {
	case *ast.IndexExpr:
		if isNamed(info.TypeOf(n.X), "net/url", "Values") {
			return []input{{"query", n.Index}}
		}
	case *ast.CallExpr:
		t := callee(info, n)
		switch {
		case isMethod(t, "net/http", "Request", "PathValue"):
			return []input{{"path", n.Args[0]}}
		case isMethod(t, "net/url", "Values", "Get"), isMethod(t, "net/url", "Values", "Has"), isMethod(t, "net/http", "Request", "FormValue"):
			return []input{{"query", n.Args[0]}}
		case isMethod(t, "net/http", "Header", "Get"):
			return []input{{"header", n.Args[0]}}
		case t != nil:
			var out []input
			for _, r := range x.readers[t] {
				if r.arg < len(n.Args) {
					out = append(out, input{r.in, n.Args[r.arg]})
				}
			}
			return out
		}
	}
	return nil
}

// findReaders finds helpers such as queryInt(r, "page", 1), following wrappers
// until nothing new is found.
func (x *extractor) findReaders() {
	for changed := true; changed; {
		changed = false
		for fn, fi := range x.funcs {
			info := fi.pkg.TypesInfo
			ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
				for _, in := range x.inputs(info, n) {
					r := reader{in.in, paramIndex(info, fn, in.name)}
					known := r.arg < 0
					for _, old := range x.readers[fn] {
						known = known || old == r
					}
					if !known {
						x.readers[fn] = append(x.readers[fn], r)
						changed = true
					}
				}
				return true
			})
		}
	}
}

// intValues returns every value an expression can have: a constant, or a local
// variable that is only ever set to constants.
func intValues(info *types.Info, body ast.Node, e ast.Expr) ([]int, bool) {
	if v, ok := constInt(info, e); ok {
		return []int{v}, true
	}
	id, ok := ast.Unparen(e).(*ast.Ident)
	if !ok {
		return nil, false
	}
	obj, ok := info.Uses[id].(*types.Var)
	if !ok || obj.Pkg() == nil || obj.Parent() == obj.Pkg().Scope() {
		return nil, false
	}
	isObj := func(e ast.Expr) bool {
		id, ok := ast.Unparen(e).(*ast.Ident)
		return ok && (info.Defs[id] == obj || info.Uses[id] == obj)
	}
	seen, good := map[int]bool{}, true
	set := func(e ast.Expr) {
		v, ok := constInt(info, e)
		good = good && ok
		seen[v] = true
	}
	ast.Inspect(body, func(n ast.Node) bool {
		switch n := n.(type) {
		case *ast.AssignStmt:
			for i, l := range n.Lhs {
				if isObj(l) {
					if len(n.Lhs) != len(n.Rhs) || n.Tok != token.ASSIGN && n.Tok != token.DEFINE {
						good = false
					} else {
						set(n.Rhs[i])
					}
				}
			}
		case *ast.ValueSpec:
			for i, name := range n.Names {
				if info.Defs[name] == obj && len(n.Values) > 0 {
					if len(n.Values) != len(n.Names) {
						good = false
					} else {
						set(n.Values[i])
					}
				}
			}
		case *ast.UnaryExpr:
			good = good && !(n.Op == token.AND && isObj(n.X))
		case *ast.IncDecStmt:
			good = good && !isObj(n.X)
		case *ast.RangeStmt:
			good = good && !(n.Key != nil && isObj(n.Key)) && !(n.Value != nil && isObj(n.Value))
		}
		return true
	})
	var out []int
	for v := range seen {
		out = append(out, v)
	}
	sort.Ints(out)
	return out, good && len(out) > 0
}

// directResponses reads what a function writes to the ResponseWriter itself,
// without a helper that takes the status. No WriteHeader means status 200.
func (x *extractor) directResponses(fn *types.Func, fi *fnInfo) []Response {
	if x.write[fn] != nil || fn.Name() == "WriteHeader" || fn.Name() == "Write" {
		return nil
	}
	info, source := fi.pkg.TypesInfo, x.symbolOf(fn)
	isW := func(e ast.Expr) bool { return isNamed(info.TypeOf(e), "net/http", "ResponseWriter") }
	var statuses []Response
	var bodies []types.Type
	var first ast.Node // the first write of a body
	wrote := func(n ast.Node) {
		if first == nil {
			first = n
		}
	}
	at := func(n ast.Node, status int) Response {
		file, line := x.pos(n.Pos())
		return Response{Status: status, Source: source, File: file, Line: line}
	}
	ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
		c, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		t := callee(info, c)
		switch {
		case isMethod(t, "net/http", "ResponseWriter", "WriteHeader"):
			if vs, ok := intValues(info, fi.decl.Body, c.Args[0]); ok {
				for _, v := range vs {
					statuses = append(statuses, at(c, v))
				}
			} else {
				x.unresolved(c, source, "a response whose status is not a constant")
			}
			return true
		case isMethod(t, "net/http", "ResponseWriter", "Write"):
			wrote(c)
			return true
		case isMethod(t, "encoding/json", "Encoder", "Encode"):
			s, _ := ast.Unparen(c.Fun).(*ast.SelectorExpr)
			if s == nil {
				return true
			}
			if e, ok := ast.Unparen(s.X).(*ast.CallExpr); ok && isMethod(callee(info, e), "encoding/json", "", "NewEncoder") && isW(e.Args[0]) {
				wrote(c)
				body := deref(info.TypeOf(c.Args[0]))
				bodies = append(bodies, body)
				if _, ok := body.Underlying().(*types.Interface); ok {
					x.unresolved(c, source, "a response body whose type is not known here")
				}
			}
			return true
		}
		if t == nil || t.Pkg() == nil || x.local[t.Pkg()] {
			return true
		}
		for _, a := range c.Args {
			if !isW(a) {
				continue
			}
			switch name := t.Pkg().Path() + "." + t.Name(); name {
			case "encoding/json.NewEncoder", "net/http.MaxBytesReader", "net/http.NewResponseController", "net/http.Error", "net/http.NotFound", "net/http.Redirect", "net/http.SetCookie":
			case "fmt.Fprint", "fmt.Fprintf", "fmt.Fprintln", "io.WriteString", "io.Copy":
				wrote(c)
			default:
				if t.Name() != "ServeHTTP" || !isWrapper(fn) { // a wrapper calls the next handler
					x.unresolved(c, source, "a response written by "+name)
				}
			}
		}
		return true
	})
	if len(statuses) == 0 && first != nil {
		statuses = append(statuses, at(first, 200))
	}
	if len(bodies) == 1 && len(statuses) == 1 {
		statuses[0].body, statuses[0].BodyType = bodies[0], x.typeKey(bodies[0])
	} else if len(bodies) > 0 {
		x.unresolved(first, source, "which response body belongs to which status")
	}
	return statuses
}

// isHandlerFunc reports whether fn is a func(http.ResponseWriter, *http.Request).
func isHandlerFunc(fn *types.Func) bool {
	s := fn.Signature()
	return s.Results().Len() == 0 && s.Params().Len() == 2 && isNamed(s.Params().At(0).Type(), "net/http", "ResponseWriter") && isNamed(deref(s.Params().At(1).Type()), "net/http", "Request")
}

// handlerOf finds the handler in the second argument of mux.Handle, and the
// wrappers around it, such as auth(http.HandlerFunc(h.list)).
func (x *extractor) handlerOf(info *types.Info, e ast.Expr) (handler *types.Func, wrappers []*types.Func) {
	var all []*types.Func
	inline, handlers := false, 0
	ast.Inspect(e, func(n ast.Node) bool {
		switch n := n.(type) {
		case *ast.FuncLit:
			inline = true
			return false // what an inline function calls is not the handler
		case *ast.Ident:
			if fn, ok := info.Uses[n].(*types.Func); ok && x.funcs[fn] != nil {
				all = append(all, fn)
				if isHandlerFunc(fn) {
					handler = fn
					handlers++
				}
			}
		}
		return true
	})
	if inline || handlers > 1 {
		return nil, nil
	}
	if handler == nil && len(all) == 1 { // a function that returns the handler
		s := all[0].Signature().Results()
		if s.Len() == 1 && (isNamed(s.At(0).Type(), "net/http", "Handler") || isNamed(s.At(0).Type(), "net/http", "HandlerFunc") || isFuncType(s.At(0).Type())) {
			return all[0], nil
		}
	}
	for _, fn := range all {
		if fn != handler {
			wrappers = append(wrappers, fn)
		}
	}
	return handler, wrappers
}

func isFuncType(t types.Type) bool {
	_, ok := t.Underlying().(*types.Signature)
	return ok
}

var plainValue = regexp.MustCompile(`^[\w.+-]{1,40}$`)

// constants lists the constant values used by some functions and by the package
// variables they read, such as the keys of a rates table. The prober sends them
// to find allowed values and defaults that a description left out.
func (x *extractor) constants(fns []*types.Func) []string {
	found, seen := map[string]bool{}, map[*types.Var]bool{}
	var visit func(info *types.Info, n ast.Node)
	visit = func(info *types.Info, n ast.Node) {
		ast.Inspect(n, func(n ast.Node) bool {
			e, ok := n.(ast.Expr)
			if !ok {
				return true
			}
			if tv := info.Types[e]; tv.Value != nil {
				if s := constText(tv.Value); plainValue.MatchString(s) {
					found[s] = true
				}
			}
			if id, ok := e.(*ast.Ident); ok {
				if v, ok := info.Uses[id].(*types.Var); ok && !seen[v] && x.vars[v].expr != nil {
					seen[v] = true
					visit(x.vars[v].info, x.vars[v].expr)
				}
			}
			return true
		})
	}
	for _, fn := range fns {
		if fi := x.funcs[fn]; fi != nil {
			visit(fi.pkg.TypesInfo, fi.decl.Body)
		}
	}
	out := make([]string, 0, len(found))
	for s := range found {
		out = append(out, s)
	}
	sort.Strings(out)
	return out
}

// isWrapper reports whether fn takes and returns an http.Handler.
func isWrapper(fn *types.Func) bool {
	s := fn.Signature()
	if s.Results().Len() != 1 || !isNamed(s.Results().At(0).Type(), "net/http", "Handler") {
		return false
	}
	for i := 0; i < s.Params().Len(); i++ {
		if isNamed(s.Params().At(i).Type(), "net/http", "Handler") {
			return true
		}
	}
	return false
}
