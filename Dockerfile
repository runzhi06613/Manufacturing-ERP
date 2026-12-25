FROM golang:1.27.5-bookworm AS zoekt-builder
WORKDIR /build
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
COPY searchengine/go.mod searchengine/go.sum ./
RUN go mod download && go mod verify
COPY searchengine/*.go ./
RUN go test -mod=readonly -trimpath ./... \
    && go build -mod=readonly -trimpath -buildvcs=false -ldflags="-s -w" -o /erp-zoekt .

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
RUN groupadd --system erp && useradd --system --gid erp --create-home erp
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-chi-tra tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY --chown=erp:erp . .
COPY --from=zoekt-builder /erp-zoekt /app/bin/erp-zoekt
RUN install -d -o erp -g erp /app/staticfiles /app/media
USER erp
RUN python -c "from store.search_engine import matching_indices, search_stats; assert matching_indices(['paper cup', 'paper bag'], ['paper', 'cup']) == {0} and search_stats()['zoekt'] == 1"
RUN DJANGO_SECRET_KEY=build-time-static-collection-placeholder-only-do-not-use-in-runtime \
    python manage.py collectstatic --noinput

EXPOSE 8000
CMD ["sh", "/app/deploy/start-web.sh"]
