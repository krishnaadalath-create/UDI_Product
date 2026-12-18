# UNTESTED: Docker was not available in the authoring environment. Review before use.
FROM python:3.12-slim
WORKDIR /app
RUN useradd -r -u 10001 udi
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt redis cryptography psycopg[binary]
COPY . .
USER udi
CMD ["uvicorn", "udi.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
