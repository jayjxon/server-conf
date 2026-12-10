# derper has no official Docker image, so build the pinned binary here.
# The tailscale release is pinned by module version; bump deliberately.
FROM golang:1-alpine AS build
ARG TAILSCALE_VERSION=v1.104.7
RUN go install tailscale.com/cmd/derper@${TAILSCALE_VERSION}

FROM alpine:3.21
RUN apk add --no-cache ca-certificates
COPY --from=build /go/bin/derper /usr/local/bin/derper
ENTRYPOINT ["/usr/local/bin/derper"]
