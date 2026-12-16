"""What each step is made of, so the UI can show a list of work and where the agent is in it.

Each entry is (label, event name, always). The event is written when that piece of work
ends. Entries with always=False happen only sometimes, for example only on an update.
"""
WORK = {
    "prepare": [("Ask for the latest commits", "git ls-remote", False), ("Remove the old working copy", "rm -rf", False), ("Clone the fork", "git clone", False), ("Read new commits from the original repo", "git fetch original", False),
                ("List the new commits", "git log", False), ("Merge the original repo", "git merge original", False),
                ("Build the unchanged service", "go build", False), ("Vet it", "go vet", False), ("Run its tests", "go test", False)],
    "extract": [("Reset the working copy", "git reset", True), ("Read routes, types and symbols with the Go type checker", "gofacts facts", True)],
    "detect": [("List code that no page was written from", "code no page was written from", True), ("Hash the code behind each route and section", "hashes", True)],
    "analyse": [("Ask the model to describe the route", "analyst", True)],
    "render": [("Restore the clean code", "restore clean code", True), ("Write the annotations", "gofmt -w", True), ("Generate swagger.json and swagger.yaml", "swag init", True),
               ("Prove that only comments changed", "gofacts guard", True)],
    "spec_checks": [("Build the service", "go build", True), ("Start it and test every default, limit and allowed value", "probe", True),
                    ("Compare the specs with the code", "spec matches code", True), ("Compare the specs with the real answers", "spec matches running service", True)],
    "write": [("Ask the model to write the section", "writer-", True)],
    "doc_checks": [("Check citations, numbers, names and coverage", "docs match code", True)],
    "judge": [("Quick check of every sentence", "first-judge-", True), ("Full check where there is doubt", "judge-", False), ("Check that the quotes are real", "verdicts", True)],
    "assemble": [("Restore the clean code", "restore clean code", True), ("Generate swagger.json and swagger.yaml", "swag init", True), ("Find the new line numbers for links", "gofacts facts", True)],
    "final_gates": [("Build", "go build", True), ("Vet", "go vet", True), ("Run the tests", "go test", True), ("Prove that only comments changed", "gofacts guard", True)],
    "summarise": [("Ask the model what changed in the documentation", "summary", True), ("Check the code names it uses", "names in the summary", True)],
    "publish": [("Create the commit", "git commit", False), ("Save the patch", "git diff result", False), ("Save the bundle", "git bundle", False),
                ("Push the branch", "git push", False), ("Open the pull request", "github pull request", False)],
}


def matches(name, event):
    return event == name or event.startswith(name if name.endswith("-") else name + " ")


def progress(state, events, activity, step_status):
    """[{label, status, seconds}]. status: done, failed, running, waiting or skipped."""
    out = []
    for label, name, always in WORK.get(state, []):
        hits = [e for e in events if matches(name, e["name"]) and e["kind"] != "retry"]
        live = step_status == "running" and activity and matches(name, activity["name"])
        status = "running" if live else ("done" if hits[-1]["ok"] else "failed") if hits else "waiting" if step_status == "running" else "skipped"
        out.append({"label": label, "status": status, "seconds": sum(e["duration"] for e in hits), "times": len(hits), "optional": not always})
    return out
