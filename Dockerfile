# The live web server: landing page, waitlist, public scorecard and the signed-in app.
# The daily forecast job does NOT run here; it runs in GitHub Actions and sends its
# results to this server (see tremor/publish.py and docs/hosting.md).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# libgomp1 is needed by LightGBM, which the forecasting code imports.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 sqlite3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY tremor ./tremor
COPY reports ./reports
COPY deploy/start.sh ./deploy/start.sh

# Everything that must survive a restart lives on the persistent disk mounted at /data.
# The code looks for its files in /app/data, so point that at the disk.
RUN ln -s /data /app/data && useradd --create-home --uid 1000 tremor
ENV TREMOR_SITE_DIR=/data/site \
    TREMOR_TRUST_PROXY=1

EXPOSE 8080
CMD ["sh", "deploy/start.sh"]
