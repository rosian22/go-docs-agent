// Command gofacts reads a Go HTTP service with the Go type checker.
//
//	gofacts facts <repo>            print routes, schemas, symbols, env vars as JSON
//	gofacts guard <before> <after>  fail unless the Go code is identical apart from comments
package main

import (
	"encoding/json"
	"fmt"
	"os"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "gofacts:", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	switch {
	case len(args) == 2 && args[0] == "facts":
		facts, err := Extract(args[1])
		if err != nil {
			return err
		}
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", "  ")
		enc.SetEscapeHTML(false)
		return enc.Encode(facts)
	case len(args) == 3 && args[0] == "guard":
		return Guard(args[1], args[2])
	}
	return fmt.Errorf("usage: gofacts facts <repo> | gofacts guard <before> <after>")
}
