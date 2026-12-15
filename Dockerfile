# Build the Go tools: our fact extractor and swag, the Swagger generator.
FROM golang:1.26-bookworm AS tools
ENV CGO_ENABLED=0
RUN go install github.com/swaggo/swag/cmd/swag@v1.16.6
WORKDIR /src
COPY tools/gofacts/ ./
RUN go mod tidy -diff >/dev/null 2>&1 || go mod tidy
RUN go vet ./... && go test ./... && go build -trimpath -o /go/bin/gofacts .

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git make ca-certificates && rm -rf /var/lib/apt/lists/*
# The agent builds, vets, tests and runs the target service, so it needs Go itself.
COPY --from=tools /usr/local/go /usr/local/go
COPY --from=tools /go/bin/gofacts /go/bin/swag /usr/local/bin/
ENV PATH=/usr/local/go/bin:$PATH GOTOOLCHAIN=local GOCACHE=/data/cache/go-build GOMODCACHE=/data/cache/go-mod CGO_ENABLED=0 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY agent ./agent
COPY evals ./evals
COPY tests ./tests
COPY pytest.ini ./
RUN useradd --create-home --uid 10001 agent && mkdir -p /data && chown agent:agent /data
USER agent
VOLUME /data
ENTRYPOINT ["python", "-m", "agent"]
CMD ["serve"]
