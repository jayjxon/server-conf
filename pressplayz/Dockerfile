FROM python:3.12-slim

# curl: CNO's CDN requires HTTP/2 for media segments, Python's stdlib only does
# HTTP/1.1. nodejs: CNO mints its `g=` gate token by running an obfuscated
# browser challenge that the adapter evaluates with node's vm module.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates nodejs \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY pressplayz_library.py ./

EXPOSE 8789

CMD ["python3", "pressplayz_library.py"]
