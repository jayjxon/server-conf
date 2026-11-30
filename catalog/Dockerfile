FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY catalog.py ./

EXPOSE 8791

CMD ["python3", "catalog.py"]
