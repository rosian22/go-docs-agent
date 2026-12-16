package main

import (
	"fmt"
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"maps"
	"path/filepath"
	"slices"
	"sort"
	"strings"

	"golang.org/x/tools/go/packages"
)

type Facts struct {
	Module          string            `json:"module"`
	GoVersion       string            `json:"go_version"`
	Packages        []PackageFact     `json:"packages"`
	MainFile        string            `json:"main_file"`
	Routes          []Route           `json:"routes"`
	GlobalResponses []Response        `json:"global_responses"`
	Middleware      []string          `json:"middleware"` // symbol keys, outermost first
	EnvVars         []EnvVar          `json:"env_vars"`
	Symbols         map[string]Symbol `json:"symbols"`
	Schemas         map[string]Schema `json:"schemas"`
	Fields          []FieldFact       `json:"fields"`
	Tests           []TestFact        `json:"tests"`
	Unresolved      []Unresolved      `json:"unresolved"` // API code this program could not read
	External        []ExternalCall    `json:"external"`   // calls that leave this module
}

type PackageFact struct {
	Path    string   `json:"path"`
	Dir     string   `json:"dir"`
	Doc     string   `json:"doc,omitempty"`
	Files   []string `json:"files"`
	Imports []string `json:"imports"` // packages of this module only
}

// Symbol is a top-level declaration. Docs cite symbols, not line numbers,
// because adding annotations moves lines.
type Symbol struct {
	Kind    string `json:"kind"`
	Package string `json:"package"`
	File    string `json:"file"`
	Start   int    `json:"start"` // first line, doc comment included
	Decl    int    `json:"decl"`  // line of the declaration itself
	End     int    `json:"end"`
	Value   string `json:"value,omitempty"`

	Uses []string `json:"uses,omitempty"` // package-level constants and variables a function reads
}

type Route struct {
	ID          string     `json:"id"`
	Method      string     `json:"method"`
	Path        string     `json:"path"`
	Pattern     string     `json:"pattern"`
	Handler     string     `json:"handler"` // symbol key
	Params      []Param    `json:"params"`
	Responses   []Response `json:"responses"`
	RequestType string     `json:"request_type,omitempty"`
	Slice       []string   `json:"slice"`     // symbols reachable from the handler
	Constants   []string   `json:"constants"` // constant values this code uses, to try as parameter values
}

type Param struct {
	Name string `json:"name"`
	In   string `json:"in"`
	File string `json:"file"`
	Line int    `json:"line"`
}

type Response struct {
	Status   int    `json:"status"`
	BodyType string `json:"body_type,omitempty"`
	Schema   Schema `json:"body_schema,omitempty"`
	body     types.Type
	Consts   map[string]string `json:"consts,omitempty"` // constant string args by parameter name, e.g. code
	Source   string            `json:"source"`
	File     string            `json:"file"`
	Line     int               `json:"line"`
}

type EnvVar struct {
	Name    string  `json:"name"`
	Default *string `json:"default"`
	File    string  `json:"file"`
	Line    int     `json:"line"`
}

// FieldFact records what the code assigns to a response field, when the Go
// type alone does not say it.
type FieldFact struct {
	Type     string   `json:"type"`
	Field    string   `json:"field"`
	JSON     string   `json:"json"`
	File     string   `json:"file"`
	Line     int      `json:"line"`
	Enum     []string `json:"enum,omitempty"`
	Variants []string `json:"variants,omitempty"`
	Optional bool     `json:"optional,omitempty"`
}

type fnInfo struct {
	fn   *types.Func
	decl *ast.FuncDecl
	pkg  *packages.Package
}

type extractor struct {
	root   string
	fset   *token.FileSet
	pkgs   []*packages.Package
	local  map[*types.Package]bool
	funcs  map[*types.Func]*fnInfo
	facts  *Facts
	write  map[*types.Func]*writer
	assign map[*types.Var][]assigned
	// functions that read a request value whose name is passed in
	readers map[*types.Func][]reader
	vars    map[*types.Var]assigned // package variables and their first value
}

type assigned struct {
	expr ast.Expr
	info *types.Info
}

// writer describes a function that writes an HTTP response.
type writer struct {
	statusArg, bodyArg int // index of the parameter, or -1
	status             int
	body               types.Type
}

func Extract(root string) (*Facts, error) {
	root, err := filepath.Abs(root)
	if err != nil {
		return nil, err
	}
	if r, err := filepath.EvalSymlinks(root); err == nil {
		root = r
	}
	fset := token.NewFileSet()
	cfg := &packages.Config{Dir: root, Fset: fset, Tests: false, Mode: packages.NeedName | packages.NeedFiles | packages.NeedSyntax |
		packages.NeedTypes | packages.NeedTypesInfo | packages.NeedImports | packages.NeedDeps | packages.NeedModule}
	pkgs, err := packages.Load(cfg, "./...")
	if err != nil {
		return nil, err
	}
	for _, p := range pkgs {
		for _, e := range p.Errors {
			return nil, fmt.Errorf("the service does not type-check: %v", e)
		}
	}
	x := &extractor{root: root, fset: fset, pkgs: pkgs, local: map[*types.Package]bool{}, funcs: map[*types.Func]*fnInfo{},
		write: map[*types.Func]*writer{}, assign: map[*types.Var][]assigned{}, readers: map[*types.Func][]reader{}, vars: map[*types.Var]assigned{},
		facts: &Facts{Symbols: map[string]Symbol{}, Schemas: map[string]Schema{}, Routes: []Route{}, GlobalResponses: []Response{}, Middleware: []string{}, EnvVars: []EnvVar{}, Fields: []FieldFact{}, Tests: []TestFact{}, Unresolved: []Unresolved{}, External: []ExternalCall{}}}
	sort.Slice(pkgs, func(i, j int) bool { return pkgs[i].PkgPath < pkgs[j].PkgPath })
	for _, p := range pkgs {
		x.local[p.Types] = true
		if p.Module != nil {
			x.facts.Module, x.facts.GoVersion = p.Module.Path, p.Module.GoVersion
		}
	}
	x.indexDecls()
	x.indexAssignments()
	x.findUses()
	x.findWriters()
	x.findReaders()
	x.findRoutes()
	x.findGlobalResponses()
	x.findMiddleware()
	x.findEnv()
	x.findExternal()
	x.buildSchemas()
	x.findTests()
	sort.Slice(x.facts.Unresolved, func(i, j int) bool {
		a, b := x.facts.Unresolved[i], x.facts.Unresolved[j]
		return a.File < b.File || a.File == b.File && (a.Line < b.Line || a.Line == b.Line && a.What < b.What)
	})
	return x.facts, nil
}

func (x *extractor) pos(p token.Pos) (string, int) {
	pp := x.fset.Position(p)
	rel, err := filepath.Rel(x.root, pp.Filename)
	if err != nil {
		rel = pp.Filename
	}
	return filepath.ToSlash(rel), pp.Line
}

func (x *extractor) addSymbol(pkg, name, kind string, n ast.Node, doc *ast.CommentGroup, value string) {
	start := n.Pos()
	if doc != nil {
		start = doc.Pos()
	}
	file, s := x.pos(start)
	_, decl := x.pos(n.Pos())
	_, e := x.pos(n.End())
	x.facts.Symbols[file+"#"+name] = Symbol{Kind: kind, Package: pkg, File: file, Start: s, Decl: decl, End: e, Value: value}
}

func funcName(d *ast.FuncDecl) string {
	if d.Recv == nil || len(d.Recv.List) == 0 {
		return d.Name.Name
	}
	t := d.Recv.List[0].Type
	if s, ok := t.(*ast.StarExpr); ok {
		t = s.X
	}
	if i, ok := t.(*ast.IndexExpr); ok {
		t = i.X
	}
	if id, ok := t.(*ast.Ident); ok {
		return id.Name + "." + d.Name.Name
	}
	return d.Name.Name
}

func (x *extractor) indexDecls() {
	for _, p := range x.pkgs {
		pf := PackageFact{Path: p.PkgPath, Imports: []string{}}
		for path, imp := range p.Imports {
			if x.local[imp.Types] {
				pf.Imports = append(pf.Imports, path)
			}
		}
		sort.Strings(pf.Imports)
		for _, f := range p.Syntax {
			file, _ := x.pos(f.Pos())
			pf.Files = append(pf.Files, file)
			pf.Dir = filepath.ToSlash(filepath.Dir(file))
			if f.Doc != nil {
				pf.Doc = strings.TrimSpace(f.Doc.Text())
			}
			for _, d := range f.Decls {
				switch d := d.(type) {
				case *ast.FuncDecl:
					if fn, ok := p.TypesInfo.Defs[d.Name].(*types.Func); ok && d.Body != nil {
						x.funcs[fn] = &fnInfo{fn, d, p}
					}
					x.addSymbol(p.Name, funcName(d), "func", d, d.Doc, "")
					if p.Name == "main" && d.Name.Name == "main" && d.Recv == nil {
						x.facts.MainFile = file
					}
				case *ast.GenDecl:
					for _, s := range d.Specs {
						switch s := s.(type) {
						case *ast.TypeSpec:
							doc := s.Doc
							if doc == nil && len(d.Specs) == 1 {
								doc = d.Doc
							}
							x.addSymbol(p.Name, s.Name.Name, "type", s, doc, "")
						case *ast.ValueSpec:
							for i, id := range s.Names {
								if id.Name == "_" {
									continue
								}
								if v, ok := p.TypesInfo.Defs[id].(*types.Var); ok && i < len(s.Values) {
									x.vars[v] = assigned{s.Values[i], p.TypesInfo}
								}
								val := ""
								if c, ok := p.TypesInfo.Defs[id].(*types.Const); ok {
									val = constText(c.Val())
								}
								doc := s.Doc
								if doc == nil && len(d.Specs) == 1 {
									doc = d.Doc
								}
								x.addSymbol(p.Name, id.Name, d.Tok.String(), s, doc, val)
							}
						}
					}
				}
			}
		}
		x.facts.Packages = append(x.facts.Packages, pf)
	}
}

func constText(v constant.Value) string {
	if v.Kind() == constant.String {
		return constant.StringVal(v)
	}
	return v.ExactString()
}

// callee returns the static target of a call, or nil.
func callee(info *types.Info, c *ast.CallExpr) *types.Func {
	switch f := ast.Unparen(c.Fun).(type) {
	case *ast.Ident:
		fn, _ := info.Uses[f].(*types.Func)
		return fn
	case *ast.SelectorExpr:
		fn, _ := info.Uses[f.Sel].(*types.Func)
		return fn
	}
	return nil
}

func isMethod(fn *types.Func, pkg, recv, name string) bool {
	if fn == nil || fn.Name() != name || fn.Pkg() == nil || fn.Pkg().Path() != pkg {
		return false
	}
	r := fn.Signature().Recv()
	if recv == "" {
		return r == nil
	}
	if r == nil {
		return false
	}
	t := r.Type()
	if p, ok := t.(*types.Pointer); ok {
		t = p.Elem()
	}
	n, ok := t.(*types.Named)
	return ok && n.Obj().Name() == recv
}

func constString(info *types.Info, e ast.Expr) (string, bool) {
	tv, ok := info.Types[e]
	if !ok || tv.Value == nil || tv.Value.Kind() != constant.String {
		return "", false
	}
	return constant.StringVal(tv.Value), true
}

func constInt(info *types.Info, e ast.Expr) (int, bool) {
	tv, ok := info.Types[e]
	if !ok || tv.Value == nil || tv.Value.Kind() != constant.Int {
		return 0, false
	}
	v, ok := constant.Int64Val(tv.Value)
	return int(v), ok
}

func paramIndex(info *types.Info, fn *types.Func, e ast.Expr) int {
	e = ast.Unparen(e)
	if u, ok := e.(*ast.UnaryExpr); ok && u.Op == token.AND {
		e = u.X
	}
	id, ok := e.(*ast.Ident)
	if !ok {
		return -1
	}
	params := fn.Signature().Params()
	for i := 0; i < params.Len(); i++ {
		if info.Uses[id] == params.At(i) {
			return i
		}
	}
	return -1
}

// findWriters finds the functions that take a status (and maybe a body) and
// write a response, following wrappers until nothing new is found.
func (x *extractor) findWriters() {
	for changed := true; changed; {
		changed = false
		for fn, fi := range x.funcs {
			if x.write[fn] != nil || fn.Name() == "WriteHeader" {
				continue
			}
			w := &writer{statusArg: -1, bodyArg: -1}
			ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
				c, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				info, target := fi.pkg.TypesInfo, callee(fi.pkg.TypesInfo, c)
				switch {
				case isMethod(target, "net/http", "ResponseWriter", "WriteHeader"):
					if i := paramIndex(info, fn, c.Args[0]); i >= 0 {
						w.statusArg = i
					}
				case isMethod(target, "encoding/json", "Encoder", "Encode"), isMethod(target, "encoding/json", "", "Marshal"):
					if i := paramIndex(info, fn, c.Args[0]); i >= 0 {
						w.bodyArg = i
					} else {
						w.body = info.TypeOf(c.Args[0])
					}
				case target != nil && x.write[target] != nil:
					inner := x.write[target]
					if inner.statusArg >= 0 {
						if i := paramIndex(info, fn, c.Args[inner.statusArg]); i >= 0 {
							w.statusArg = i
						}
					}
					w.body = inner.body
					if inner.bodyArg >= 0 {
						if i := paramIndex(info, fn, c.Args[inner.bodyArg]); i >= 0 {
							w.bodyArg = i
						} else {
							w.body = info.TypeOf(c.Args[inner.bodyArg])
						}
					}
				}
				return true
			})
			if w.statusArg >= 0 {
				x.write[fn] = w
				changed = true
			}
		}
	}
}

// reach returns the module functions reachable from fn, fn first. A call
// through an interface of this module reaches everything that implements it.
func (x *extractor) reach(fn *types.Func) []*types.Func {
	seen, order := map[*types.Func]bool{fn: true}, []*types.Func{fn}
	for i := 0; i < len(order); i++ {
		fi := x.funcs[order[i]]
		if fi == nil {
			continue
		}
		ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
			if id, ok := n.(*ast.Ident); ok {
				if t, ok := fi.pkg.TypesInfo.Uses[id].(*types.Func); ok {
					for _, t := range append(x.implementations(t), t) {
						if x.funcs[t] != nil && !seen[t] {
							seen[t] = true
							order = append(order, t)
						}
					}
				}
			}
			return true
		})
	}
	return order
}

func (x *extractor) symbolOf(obj types.Object) string {
	file, _ := x.pos(obj.Pos())
	if fi := x.funcs0(obj); fi != nil {
		return file + "#" + funcName(fi.decl)
	}
	return file + "#" + obj.Name()
}

func (x *extractor) funcs0(obj types.Object) *fnInfo {
	fn, ok := obj.(*types.Func)
	if !ok {
		return nil
	}
	return x.funcs[fn]
}

func (x *extractor) findRoutes() {
	for _, p := range x.pkgs {
		for _, f := range p.Syntax {
			ast.Inspect(f, func(n ast.Node) bool {
				c, ok := n.(*ast.CallExpr)
				if !ok || len(c.Args) != 2 {
					return true
				}
				t := callee(p.TypesInfo, c)
				if !(isMethod(t, "net/http", "ServeMux", "HandleFunc") || isMethod(t, "net/http", "ServeMux", "Handle") ||
					isMethod(t, "net/http", "", "HandleFunc") || isMethod(t, "net/http", "", "Handle")) {
					return true
				}
				in, _ := x.pos(c.Pos())
				pattern, ok := constString(p.TypesInfo, c.Args[0])
				if !ok {
					x.unresolved(c, in, "a route whose pattern is not a constant")
					return true
				}
				h, wrappers := x.handlerOf(p.TypesInfo, c.Args[1])
				if h == nil {
					x.unresolved(c, in, "the route \""+pattern+"\": its handler is not a named function, so it has no place for annotations")
					return true
				}
				if !strings.Contains(pattern, " ") {
					x.unresolved(c, in, "the route \""+pattern+"\" accepts every method, only GET is described")
				}
				x.addRoute(pattern, h, wrappers)
				return true
			})
		}
	}
	sort.Slice(x.facts.Routes, func(i, j int) bool { return x.facts.Routes[i].ID < x.facts.Routes[j].ID })
}

func (x *extractor) addRoute(pattern string, h *types.Func, wrappers []*types.Func) {
	method, path := "GET", pattern
	if m, rest, ok := strings.Cut(pattern, " "); ok {
		method, path = m, strings.TrimSpace(rest)
	}
	path = strings.ReplaceAll(path, "{$}", "")
	path = strings.ReplaceAll(path, "...}", "}")
	r := Route{ID: method + " " + path, Method: method, Path: path, Pattern: pattern, Handler: x.symbolOf(h), Params: []Param{}, Responses: []Response{}}
	slice, seen := map[string]bool{}, map[string]bool{}
	fns, known := x.reach(h), map[*types.Func]bool{}
	for _, w := range wrappers {
		fns = append(fns, x.reach(w)...)
	}
	for _, fn := range fns {
		if known[fn] {
			continue
		}
		known[fn] = true
		fi := x.funcs[fn]
		info := fi.pkg.TypesInfo
		slice[x.symbolOf(fn)] = true
		ast.Inspect(fi.decl, func(n ast.Node) bool {
			switch n := n.(type) {
			case *ast.Ident:
				if obj := info.Uses[n]; obj != nil && x.local[obj.Pkg()] && obj.Parent() == obj.Pkg().Scope() {
					if _, isPkg := obj.(*types.PkgName); !isPkg {
						slice[x.symbolOf(obj)] = true
					}
				}
			case *ast.CallExpr:
				t := callee(info, n)
				if isMethod(t, "encoding/json", "Decoder", "Decode") {
					if ty := info.TypeOf(n.Args[0]); ty != nil {
						r.RequestType = x.typeKey(deref(ty))
					}
				}
				if isMethod(t, "net/http", "Request", "Cookie") {
					x.unresolved(n, x.symbolOf(fn), "a cookie, which Swagger 2.0 cannot describe")
				}
				r.Responses = append(r.Responses, x.response(fi, fn, n, t)...)
			}
			for _, in := range x.inputs(info, n) {
				name, ok := constString(info, in.name)
				if !ok {
					if paramIndex(info, fn, in.name) < 0 { // else the callers of this helper name it
						x.unresolved(n, x.symbolOf(fn), "a "+in.in+" parameter whose name is not a constant")
					}
				} else if !seen[in.in+name] {
					seen[in.in+name] = true
					file, line := x.pos(n.Pos())
					r.Params = append(r.Params, Param{name, in.in, file, line})
				}
			}
			return true
		})
		r.Responses = append(r.Responses, x.directResponses(fn, fi)...)
	}
	r.Constants = x.constants(fns)
	succeeds := false
	for _, u := range x.facts.Unresolved { // an unread response may be the one that succeeds
		succeeds = succeeds || slice[u.Symbol] && strings.HasPrefix(u.What, "a response ")
	}
	for _, resp := range r.Responses {
		succeeds = succeeds || resp.Status < 400
	}
	if !succeeds || len(r.Responses) == 0 { // Go answers 200 if a handler never sets a status
		f := x.facts.Symbols[r.Handler]
		r.Responses = append(r.Responses, Response{Status: 200, Source: r.Handler, File: f.File, Line: f.Decl})
	}
	for _, resp := range r.Responses {
		for _, s := range x.typeSymbols(resp.body) {
			slice[s] = true
		}
	}
	for todo := slices.Collect(maps.Keys(slice)); len(todo) > 0; todo = todo[1:] {
		for _, u := range x.facts.Symbols[todo[0]].Uses {
			if !slice[u] {
				slice[u] = true
				todo = append(todo, u)
			}
		}
	}
	for s := range slice {
		if _, ok := x.facts.Symbols[s]; ok {
			r.Slice = append(r.Slice, s)
		}
	}
	sort.Strings(r.Slice)
	x.facts.Routes = append(x.facts.Routes, r)
}

// response recognises a call that writes a response. It returns one entry for
// each status the call can have.
func (x *extractor) response(fi *fnInfo, fn *types.Func, c *ast.CallExpr, t *types.Func) []Response {
	info, source := fi.pkg.TypesInfo, x.symbolOf(fn)
	file, line := x.pos(c.Pos())
	r := Response{Source: source, File: file, Line: line}
	var status ast.Expr
	switch {
	case isMethod(t, "net/http", "", "NotFound"):
		r.Status, r.BodyType = 404, "text/plain"
		return []Response{r}
	case isMethod(t, "net/http", "", "Error"):
		status, r.BodyType = c.Args[2], "text/plain"
	case isMethod(t, "net/http", "", "Redirect"):
		status = c.Args[3]
	case t == nil || x.write[t] == nil:
		return nil
	default:
		w := x.write[t]
		status = c.Args[w.statusArg]
		body := w.body
		if w.bodyArg >= 0 {
			body = info.TypeOf(c.Args[w.bodyArg])
		}
		if body != nil {
			r.body = deref(body)
			r.BodyType = x.typeKey(r.body)
		}
		r.Consts = map[string]string{}
		params := t.Signature().Params()
		for i, a := range c.Args {
			if i < params.Len() {
				if s, ok := constString(info, a); ok {
					r.Consts[params.At(i).Name()] = s
				}
			}
		}
	}
	values, ok := intValues(info, fi.decl.Body, status)
	if !ok {
		if paramIndex(info, fn, status) < 0 { // else the callers of this helper set it
			x.unresolved(c, source, "a response whose status is not a constant")
		}
		return nil
	}
	var out []Response
	for _, v := range values {
		r.Status = v
		out = append(out, r)
	}
	return out
}

// findMiddleware reads the order of nested wrappers such as a(b(mux)). The
// outermost wrapper sees the request first, which is easy to get wrong.
func (x *extractor) findMiddleware() {
	isHandler := func(t types.Type) bool { return t != nil && types.TypeString(t, nil) == "net/http.Handler" }
	var chain func(info *types.Info, e ast.Expr) []string
	chain = func(info *types.Info, e ast.Expr) []string {
		c, ok := ast.Unparen(e).(*ast.CallExpr)
		if !ok {
			return nil
		}
		fn := callee(info, c)
		if fn == nil || x.funcs[fn] == nil {
			return nil
		}
		sig := fn.Type().(*types.Signature)
		if sig.Results().Len() != 1 || !isHandler(sig.Results().At(0).Type()) {
			return nil
		}
		for i, a := range c.Args {
			if i < sig.Params().Len() && isHandler(sig.Params().At(i).Type()) {
				return append([]string{x.symbolOf(fn)}, chain(info, a)...)
			}
		}
		return nil
	}
	for _, fi := range x.funcs {
		ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
			if e, ok := n.(*ast.CallExpr); ok {
				if got := chain(fi.pkg.TypesInfo, e); len(got) > len(x.facts.Middleware) {
					x.facts.Middleware = got
				}
			}
			return true
		})
	}
}

// findGlobalResponses records responses written outside any handler, which
// for net/http services means middleware.
func (x *extractor) findGlobalResponses() {
	inHandler := map[string]bool{}
	for _, r := range x.facts.Routes {
		for _, s := range r.Slice {
			inHandler[s] = true
		}
	}
	for fn, fi := range x.funcs {
		key := x.symbolOf(fn)
		if inHandler[key] || x.write[fn] != nil {
			continue
		}
		ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
			if c, ok := n.(*ast.CallExpr); ok {
				x.facts.GlobalResponses = append(x.facts.GlobalResponses, x.response(fi, fn, c, callee(fi.pkg.TypesInfo, c))...)
			}
			return true
		})
		if isWrapper(fn) {
			x.facts.GlobalResponses = append(x.facts.GlobalResponses, x.directResponses(fn, fi)...)
		}
	}
	sort.Slice(x.facts.GlobalResponses, func(i, j int) bool {
		a, b := x.facts.GlobalResponses[i], x.facts.GlobalResponses[j]
		return a.File+fmt.Sprint(a.Line) < b.File+fmt.Sprint(b.Line)
	})
}

func (x *extractor) findEnv() {
	readers := map[*types.Func]int{}
	for fn, fi := range x.funcs {
		ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
			if c, ok := n.(*ast.CallExpr); ok {
				t := callee(fi.pkg.TypesInfo, c)
				if isMethod(t, "os", "", "Getenv") || isMethod(t, "os", "", "LookupEnv") {
					if i := paramIndex(fi.pkg.TypesInfo, fn, c.Args[0]); i >= 0 {
						readers[fn] = i
					} else if name, ok := constString(fi.pkg.TypesInfo, c.Args[0]); ok {
						file, line := x.pos(c.Pos())
						x.facts.EnvVars = append(x.facts.EnvVars, EnvVar{Name: name, File: file, Line: line})
					}
				}
			}
			return true
		})
	}
	for _, fi := range x.funcs {
		ast.Inspect(fi.decl.Body, func(n ast.Node) bool {
			c, ok := n.(*ast.CallExpr)
			if !ok {
				return true
			}
			info := fi.pkg.TypesInfo
			i, ok := readers[callee(info, c)]
			if !ok {
				return true
			}
			name, ok := constString(info, c.Args[i])
			if !ok {
				return true
			}
			file, line := x.pos(c.Pos())
			e := EnvVar{Name: name, File: file, Line: line}
			for j, a := range c.Args {
				if v, ok := constString(info, a); ok && j != i {
					e.Default = &v
				}
			}
			x.facts.EnvVars = append(x.facts.EnvVars, e)
			return true
		})
	}
	sort.Slice(x.facts.EnvVars, func(i, j int) bool { return x.facts.EnvVars[i].Name < x.facts.EnvVars[j].Name })
}
