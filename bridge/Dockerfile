FROM golang:1.26-alpine AS build
COPY main.go /src/main.go
RUN CGO_ENABLED=0 go build -ldflags "-s -w" -o /bridge /src/main.go
FROM scratch
COPY --from=build /bridge /bridge
