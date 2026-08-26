FROM python:3.12-slim

WORKDIR /app

# Root build context, same as the workers: shared/ has to be reachable, and it
# is not underneath this service's directory.
COPY services/orchestrator/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# One copy of the topic routing, imported by both sides. Publishing to a topic
# nothing consumes is silent -- the run just never starts -- so the orchestrator
# and the workers must not each keep their own idea of where work goes.
COPY shared/ ./shared/
COPY services/orchestrator/ ./

ENV PYTHONPATH=/app/shared:/app

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
