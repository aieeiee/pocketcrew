FROM python:3.12-alpine
WORKDIR /app
COPY gateway.py templates.py dashboard.html gwctl.py backup-db.py \
     manifest.webmanifest sw.js icon-192.png icon-512.png ./
COPY pocketcrew ./pocketcrew
COPY static ./static
RUN adduser -D gateway && mkdir -p /data && chown gateway /data
USER gateway
ENV GW_BIND=0.0.0.0 GW_PORT=8787 GW_DB=/data/gateway.db \
    GW_TOKENS_FILE=/data/tokens.json
VOLUME /data
EXPOSE 8787
# First run: create tokens in the volume, then start.
CMD ["sh", "-c", "python3 -c \"import json,secrets,os; p='/data/tokens.json'; os.path.exists(p) or open(p,'w').write(json.dumps({a:secrets.token_urlsafe(32) for a in ('owner','coordinator')}))\" && chmod 600 /data/tokens.json && exec python3 gateway.py"]
