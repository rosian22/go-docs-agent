// Package shop serves items.
package shop

import (
	"encoding/json"
	"net/http"
	"strconv"
)

const maxSize = 5

type Color string

const (
	Red  Color = "red"
	Blue Color = "blue"
)

// Item is what the shop sells.
type Item struct {
	ID    int    `json:"id"`
	Color string `json:"color"`
	Size  int    `json:"size"`
	Note  string `json:"note,omitempty"`
	URL   string `json:"url"`
}

type Problem struct {
	Code string `json:"code"`
}

func Router() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /items", list)
	mux.HandleFunc("GET /items/{id}", item)
	return outer(inner(mux))
}

func reply(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, status int, code string) {
	reply(w, status, Problem{Code: code})
}

func list(w http.ResponseWriter, _ *http.Request) {
	reply(w, http.StatusOK, []Item{{ID: 7, Color: string(Red), Size: 1, URL: "/items/7"}})
}

func item(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.Atoi(r.PathValue("id"))
	if err != nil || id < 1 {
		fail(w, http.StatusBadRequest, "bad_id")
		return
	}
	size := 1
	if raw := r.URL.Query().Get("size"); raw != "" {
		if size, err = strconv.Atoi(raw); err != nil || size < 1 || size > maxSize {
			fail(w, http.StatusBadRequest, "bad_size")
			return
		}
	}
	if id != 7 {
		fail(w, http.StatusNotFound, "no_item")
		return
	}
	reply(w, http.StatusOK, Item{ID: id, Color: string(Red), Size: size, URL: "/items/7"})
}

// outer and inner do nothing. The test checks that the agent gets their order right.
func outer(next http.Handler) http.Handler { return next }

func inner(next http.Handler) http.Handler { return next }
