package main

import (
	"net/http"
	"os"

	"shop/internal/shop"
)

func main() {
	port := os.Getenv("PORT")
	if port == "" {
		port = "8081"
	}
	if err := http.ListenAndServe(":"+port, shop.Router()); err != nil {
		os.Exit(1)
	}
}
