package main

import (
	"go/ast"
	"go/constant"
	"go/parser"
	"go/token"
	"go/types"
	"io/fs"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
)

// Schema is a JSON Schema document.
type Schema map[string]any

func deref(t types.Type) types.Type {
	if p, ok := types.Unalias(t).(*types.Pointer); ok {
		return p.Elem()
	}
	return types.Unalias(t)
}

func (x *extractor) typeKey(t types.Type) string {
	return types.TypeString(t, func(p *types.Package) string { return p.Name() })
}

func (x *extractor) named(key string) *types.Named {
	for _, p := range x.pkgs {
		for _, n := range p.Types.Scope().Names() {
			if tn, ok := p.Types.Scope().Lookup(n).(*types.TypeName); ok {
				if nt, ok := tn.Type().(*types.Named); ok && x.typeKey(nt) == key {
					return nt
				}
			}
		}
	}
	return nil
}

// typeSymbols lists a type and every module type its fields use.
func (x *extractor) typeSymbols(root types.Type) []string {
	var out []string
	seen := map[types.Type]bool{}
	var visit func(t types.Type)
	visit = func(t types.Type) {
		t = types.Unalias(t)
		if seen[t] {
			return
		}
		seen[t] = true
		switch t := t.(type) {
		case *types.Pointer:
			visit(t.Elem())
		case *types.Slice:
			visit(t.Elem())
		case *types.Map:
			visit(t.Elem())
		case *types.Named:
			if x.local[t.Obj().Pkg()] {
				out = append(out, x.symbolOf(t.Obj()))
				visit(t.Underlying())
			}
		case *types.Struct:
			for i := 0; i < t.NumFields(); i++ {
				visit(t.Field(i).Type())
				for _, v := range x.variants(t.Field(i), map[*types.Var]bool{}) {
					visit(v)
				}
			}
		}
	}
	if root != nil {
		visit(root)
	}
	return out
}

// indexAssignments remembers every expression stored in a struct field.
func (x *extractor) indexAssignments() {
	for _, p := range x.pkgs {
		info := p.TypesInfo
		for _, f := range p.Syntax {
			ast.Inspect(f, func(n ast.Node) bool {
				switch n := n.(type) {
				case *ast.CompositeLit:
					for _, e := range n.Elts {
						if kv, ok := e.(*ast.KeyValueExpr); ok {
							if id, ok := kv.Key.(*ast.Ident); ok {
								if v, ok := info.Uses[id].(*types.Var); ok && v.IsField() {
									x.assign[v] = append(x.assign[v], assigned{kv.Value, info})
								}
							}
						}
					}
				case *ast.AssignStmt:
					for i, l := range n.Lhs {
						if s, ok := l.(*ast.SelectorExpr); ok && len(n.Lhs) == len(n.Rhs) {
							if v, ok := info.Uses[s.Sel].(*types.Var); ok && v.IsField() {
								x.assign[v] = append(x.assign[v], assigned{n.Rhs[i], info})
							}
						}
					}
				}
				return true
			})
		}
	}
}

// variants finds the concrete types stored in an interface field, following
// field-to-field copies such as Specs: p.Specs.
func (x *extractor) variants(f *types.Var, seen map[*types.Var]bool) []types.Type {
	if _, ok := f.Type().Underlying().(*types.Interface); !ok || seen[f] {
		return nil
	}
	seen[f] = true
	found := map[string]types.Type{}
	for _, a := range x.assign[f] {
		t := a.info.TypeOf(a.expr)
		if t == nil {
			continue
		}
		if _, isIface := t.Underlying().(*types.Interface); !isIface {
			found[x.typeKey(deref(t))] = deref(t)
			continue
		}
		if s, ok := ast.Unparen(a.expr).(*ast.SelectorExpr); ok {
			if src, ok := a.info.Uses[s.Sel].(*types.Var); ok && src.IsField() {
				for _, v := range x.variants(src, seen) {
					found[x.typeKey(v)] = v
				}
			}
		}
	}
	keys := make([]string, 0, len(found))
	for k := range found {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]types.Type, 0, len(keys))
	for _, k := range keys {
		out = append(out, found[k])
	}
	return out
}

// enumOf returns the declared constants of a named string type.
func (x *extractor) enumOf(t types.Type) []string {
	n, ok := types.Unalias(t).(*types.Named)
	if !ok || !x.local[n.Obj().Pkg()] {
		return nil
	}
	if b, ok := n.Underlying().(*types.Basic); !ok || b.Info()&types.IsString == 0 {
		return nil
	}
	type cv struct {
		pos token.Pos
		v   string
	}
	var cs []cv
	scope := n.Obj().Pkg().Scope()
	for _, name := range scope.Names() {
		if c, ok := scope.Lookup(name).(*types.Const); ok && types.Identical(c.Type(), n) {
			cs = append(cs, cv{c.Pos(), constant.StringVal(c.Val())})
		}
	}
	sort.Slice(cs, func(i, j int) bool { return cs[i].pos < cs[j].pos })
	var out []string
	for _, c := range cs {
		out = append(out, c.v)
	}
	return out
}

// fieldEnum finds the allowed values of a string field that is always filled
// by converting one named string type, such as string(p.Category).
func (x *extractor) fieldEnum(f *types.Var) []string {
	if e := x.enumOf(f.Type()); e != nil {
		return e
	}
	var enum []string
	for i, a := range x.assign[f] {
		c, ok := ast.Unparen(a.expr).(*ast.CallExpr)
		if !ok || len(c.Args) != 1 || !a.info.Types[c.Fun].IsType() {
			return nil
		}
		e := x.enumOf(a.info.TypeOf(c.Args[0]))
		if e == nil || (i > 0 && strings.Join(e, ",") != strings.Join(enum, ",")) {
			return nil
		}
		enum = e
	}
	return enum
}

func (x *extractor) schemaOf(t types.Type) Schema {
	t = types.Unalias(t)
	switch t := t.(type) {
	case *types.Pointer:
		return x.schemaOf(t.Elem())
	case *types.Named:
		if t.Obj().Pkg() != nil && t.Obj().Pkg().Path() == "time" && t.Obj().Name() == "Time" {
			return Schema{"type": "string", "format": "date-time"}
		}
		if _, ok := t.Underlying().(*types.Struct); ok && x.local[t.Obj().Pkg()] {
			key := x.typeKey(t)
			if _, done := x.facts.Schemas[key]; !done {
				x.facts.Schemas[key] = Schema{}
				x.facts.Schemas[key] = x.structSchema(key, t.Underlying().(*types.Struct))
			}
			return Schema{"$ref": "#/schemas/" + key}
		}
		s := x.schemaOf(t.Underlying())
		if e := x.enumOf(t); e != nil {
			s["enum"] = e
		}
		return s
	case *types.Basic:
		switch {
		case t.Info()&types.IsString != 0:
			return Schema{"type": "string"}
		case t.Info()&types.IsBoolean != 0:
			return Schema{"type": "boolean"}
		case t.Info()&types.IsInteger != 0:
			return Schema{"type": "integer"}
		case t.Info()&types.IsFloat != 0:
			return Schema{"type": "number"}
		}
	case *types.Slice:
		if b, ok := t.Elem().(*types.Basic); ok && b.Kind() == types.Byte {
			return Schema{"type": "string", "format": "byte"}
		}
		return Schema{"type": "array", "items": x.schemaOf(t.Elem())}
	case *types.Array:
		return Schema{"type": "array", "items": x.schemaOf(t.Elem())}
	case *types.Map:
		return Schema{"type": "object", "additionalProperties": x.schemaOf(t.Elem())}
	case *types.Struct:
		return x.structSchema("", t)
	}
	return Schema{}
}

func (x *extractor) structSchema(owner string, s *types.Struct) Schema {
	props, required := map[string]any{}, []string{}
	for i := 0; i < s.NumFields(); i++ {
		f := s.Field(i)
		tag := reflect.StructTag(s.Tag(i)).Get("json")
		name, opts, _ := strings.Cut(tag, ",")
		if tag == "-" || !f.Exported() && !f.Embedded() {
			continue
		}
		if f.Embedded() && name == "" {
			if st, ok := deref(f.Type()).Underlying().(*types.Struct); ok {
				inner := x.structSchema(owner, st)
				for k, v := range inner["properties"].(map[string]any) {
					props[k] = v
				}
				required = append(required, inner["required"].([]string)...)
				continue
			}
		}
		if name == "" {
			name = f.Name()
		}
		optional := strings.Contains(opts, "omitempty") || strings.Contains(opts, "omitzero")
		ps := x.schemaOf(f.Type())
		file, line := x.pos(f.Pos())
		ff := FieldFact{Type: owner, Field: f.Name(), JSON: name, File: file, Line: line, Optional: optional}
		if e := x.fieldEnum(f); e != nil {
			ps["enum"], ff.Enum = e, e
		}
		if vs := x.variants(f, map[*types.Var]bool{}); len(vs) > 0 {
			var one []any
			for _, v := range vs {
				one = append(one, x.schemaOf(v))
				ff.Variants = append(ff.Variants, x.typeKey(v))
			}
			ps = Schema{"oneOf": one}
		}
		props[name] = ps
		if !optional {
			required = append(required, name)
		}
		x.facts.Fields = append(x.facts.Fields, ff)
	}
	return Schema{"type": "object", "properties": props, "required": required, "additionalProperties": false}
}

func (x *extractor) buildSchemas() {
	fill := func(rs []Response) {
		for i := range rs {
			if rs[i].body != nil {
				rs[i].Schema = x.schemaOf(rs[i].body)
			}
		}
	}
	for _, r := range x.facts.Routes {
		if n := x.named(r.RequestType); n != nil {
			x.schemaOf(n)
		}
		fill(r.Responses)
	}
	fill(x.facts.GlobalResponses)
	sort.Slice(x.facts.Fields, func(i, j int) bool {
		a, b := x.facts.Fields[i], x.facts.Fields[j]
		return a.File < b.File || a.File == b.File && a.Line < b.Line
	})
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
			if fd, ok := d.(*ast.FuncDecl); ok && strings.HasPrefix(fd.Name.Name, "Test") {
				x.addSymbol(f.Name.Name, fd.Name.Name, "test", fd, fd.Doc, "")
				file, _ := x.pos(fd.Pos())
				x.facts.Tests = append(x.facts.Tests, file+"#"+fd.Name.Name)
			}
		}
		return nil
	})
	sort.Strings(x.facts.Tests)
}
