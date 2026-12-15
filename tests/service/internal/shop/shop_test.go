package shop

import (
	"net/http/httptest"
	"testing"
)

func TestItemNotFound(t *testing.T) {
	rec := httptest.NewRecorder()
	Router().ServeHTTP(rec, httptest.NewRequest("GET", "/items/8", nil))
	if rec.Code != 404 {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
}
