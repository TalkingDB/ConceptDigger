FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md LICENCE-AGPL-3.0.txt ./
COPY concept_digger/ ./concept_digger/
# A normal (not editable) install. uvicorn runs from /app, which it puts first on the import
# path, so docker-compose.yml's mount of ./concept_digger there is what --reload serves.
# CPU-only torch first (for the relevance model): the default PyPI wheel bundles CUDA (GBs).
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir ".[server]"
# Bake the relevance model into the image, so a container starts
# without reaching Hugging Face and every replica runs the exact benchmarked revision.
RUN python -c "from concept_digger.relevance import default_filter; default_filter()"

ENV HF_HUB_OFFLINE=1

ENV PORT=5007
EXPOSE 5007

CMD ["uvicorn", "concept_digger.main:app", "--host", "0.0.0.0", "--port", "5007","--reload"]
