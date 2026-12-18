# Build the dependency-free native probe for the target architecture.
FROM golang:1.26-alpine AS probe-build
WORKDIR /src
COPY probe/go.mod ./
COPY probe/*.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /stolas-probe .

# Releases retain offline, checksum-verified APK bundles. A source checkout
# uses signed Alpine repositories instead of obsolete CDN package filenames.
FROM alpine:3.23.0@sha256:51183f2cfa6320055da30872f211093f9ff1d3cf06f39a0bdb212314c5dc7375
COPY config/apk.lock.json /tmp/apk.lock.json
COPY config/apk-*.lock /tmp/
COPY config/apk/ /tmp/apk-bundle/
# BusyBox wget and sha256sum bootstrap without an unpinned package install.
COPY tools/install-apk.sh /tmp/install-apk.sh
RUN if [ -f /tmp/apk-bundle/BUNDLED ]; then sh /tmp/install-apk.sh; \
    else apk add --no-cache python3 iperf3 iproute2 ca-certificates; fi \
    && rm -rf /tmp/install-apk.sh /tmp/apk.lock.json /tmp/apk-*.lock /tmp/apk-bundle \
    && python3 --version && iperf3 --version && ip -Version \
    && addgroup -g 10001 stolas && adduser -D -u 10001 -G stolas stolas \
    && mkdir /data && chown stolas:stolas /data
COPY --from=probe-build /stolas-probe /usr/local/bin/stolas-probe
WORKDIR /app
ARG STOLAS_INSTANCE_ID=development
LABEL org.stolas.instance=$STOLAS_INSTANCE_ID
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 STOLAS_DATA_DIR=/data
COPY agent /app/agent
COPY config/example.json /app/config/example.json
USER 10001:10001
# Exec form lets Docker kill and reap the Python probe itself on timeout.
HEALTHCHECK --interval=15s --timeout=5s CMD ["python3", "-c", "import os,urllib.request; h=os.getenv('STOLAS_LISTEN','127.0.0.1'); h='127.0.0.1' if h=='0.0.0.0' else h; r=urllib.request.Request('http://'+h+':'+os.getenv('STOLAS_PORT','8080')+'/healthz',headers={'Authorization':'Bearer '+os.environ['STOLAS_API_TOKEN']}); urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r,timeout=3)"]
ENTRYPOINT ["python3", "-m", "agent"]
CMD ["serve"]
