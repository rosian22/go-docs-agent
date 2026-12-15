package main

import (
	"fmt"
	"reflect"
	"sort"
	"strings"
	"testing"
)

const service = `package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
)

type Body struct{ A int }

var rates = map[string]int{"RON": 1, "HUF": 2}

func main() { _ = http.ListenAndServe(":1", routes()) }

func routes() http.Handler {
	mux := http.NewServeMux()
	%s
	return mux
}

func reply(w http.ResponseWriter, status int, v any) {
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func queryOr(r *http.Request, name, def string) string { return first(r.URL.Query(), name, def) }

func first(q url.Values, name, def string) string {
	if v := q.Get(name); v != "" {
		return v
	}
	return def
}

func auth(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Key") == "" {
			http.Error(w, "no", http.StatusUnauthorized)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func h(w http.ResponseWriter, r *http.Request) {
	%s
}

var _ = fmt.Sprint
var _ = rates
`

func TestResolve(t *testing.T) {
	const route = `mux.HandleFunc("GET /x", h)`
	tests := []struct {
		name, route, body string
		params, responses []string
		unresolved        string
	}{
		{"query helper inside a helper", route, `_ = queryOr(r, "lang", "ro"); reply(w, 200, Body{})`, []string{"query lang"}, []string{"200 main.Body"}, ""},
		{"query by index", route, `_ = r.URL.Query()["tag"]; reply(w, 200, Body{})`, []string{"query tag"}, []string{"200 main.Body"}, ""},
		{"name not constant", route, `_ = queryOr(r, r.Method, ""); reply(w, 200, Body{})`, nil, []string{"200 main.Body"}, "a query parameter whose name is not a constant"},
		{"status in a variable", route, `st := 200; if r.Method == "" { st = 409 }; reply(w, st, Body{})`, nil, []string{"200 main.Body", "409 main.Body"}, ""},
		{"status not constant", route, `reply(w, len(r.Method), Body{})`, nil, []string{"200 "}, "a response whose status is not a constant"},
		{"only a status", route, `w.WriteHeader(204)`, nil, []string{"204 "}, ""},
		{"json without a status", route, `_ = json.NewEncoder(w).Encode(Body{})`, nil, []string{"200 main.Body"}, ""},
		{"text", route, `if r.Method == "" { http.Error(w, "no", 400); return }; fmt.Fprint(w, "hi")`, nil, []string{"200 ", "400 text/plain"}, ""},
		{"written by a library", route, `http.ServeFile(w, r, "x")`, nil, []string{"200 "}, "a response written by net/http.ServeFile"},
		{"wrapped handler", `mux.Handle("GET /x", auth(http.HandlerFunc(h)))`, `reply(w, 200, Body{})`, []string{"header X-Key"}, []string{"200 main.Body", "401 text/plain"}, ""},
		{"inline handler", `mux.HandleFunc("GET /x", func(w http.ResponseWriter, r *http.Request) { reply(w, 200, Body{}) })`, ``, nil, nil, `the route "GET /x": its handler is not a named function`},
		{"pattern not constant", `p := fmt.Sprint("GET /x"); mux.HandleFunc(p, h)`, ``, nil, nil, "a route whose pattern is not a constant"},
		{"any method", `mux.HandleFunc("/x", h)`, `reply(w, 200, Body{})`, nil, []string{"200 main.Body"}, "accepts every method"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			f, err := Extract(tree(t, map[string]string{"go.mod": "module x\n\ngo 1.22\n", "main.go": fmt.Sprintf(service, tt.route, tt.body)}))
			if err != nil {
				t.Fatal(err)
			}
			var params, responses, unresolved []string
			for _, r := range f.Routes {
				for _, p := range r.Params {
					params = append(params, p.In+" "+p.Name)
				}
				for _, p := range r.Responses {
					responses = append(responses, fmt.Sprintf("%d %s", p.Status, p.BodyType))
				}
			}
			sort.Strings(responses)
			for _, u := range f.Unresolved {
				unresolved = append(unresolved, u.What)
			}
			if !reflect.DeepEqual(params, tt.params) || !reflect.DeepEqual(responses, tt.responses) {
				t.Errorf("params %q, want %q; responses %q, want %q", params, tt.params, responses, tt.responses)
			}
			if got := strings.Join(unresolved, "; "); (got == "") != (tt.unresolved == "") || !strings.Contains(got, tt.unresolved) {
				t.Errorf("unresolved %q, want %q", got, tt.unresolved)
			}
			if len(f.GlobalResponses) > 0 && tt.name == "wrapped handler" {
				t.Errorf("a wrapper of one route must not count for all: %+v", f.GlobalResponses)
			}
		})
	}
}

func TestConstantsIncludeTheTableTheHandlerReads(t *testing.T) {
	f, err := Extract(tree(t, map[string]string{"go.mod": "module x\n\ngo 1.22\n", "main.go": fmt.Sprintf(service, `mux.HandleFunc("GET /x", h)`, `reply(w, rates[r.FormValue("c")]+200, Body{})`)}))
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(f.Routes[0].Constants, " "); !strings.Contains(got, "HUF") || !strings.Contains(got, "RON") {
		t.Errorf("constants = %s", got)
	}
}
