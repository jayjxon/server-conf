FROM python:3.12-slim

# One image serves every source behind the stream gateway: the gateway itself,
# the library (CNO/VidNest), and the KotoPlay anime service. curl: CNO's CDN
# requires HTTP/2 for media segments, which Python's stdlib does not speak.
# nodejs: CNO mints its `g=` gate token by running an obfuscated browser
# challenge, which the adapter evaluates in node's vm module; VidSrc's stream
# listing is decrypted by a WebAssembly module that is run the same way.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates nodejs \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1

WORKDIR /app

# every module is present in every container: the services differ only in the
# entrypoint the compose file names, so hls/koto are importable from all of them
COPY . .

EXPOSE 8787 8789 8790

CMD ["python3", "stream_gateway.py"]
