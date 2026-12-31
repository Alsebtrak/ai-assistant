FROM ai_assistant-base:latest

WORKDIR /app
COPY app ./app

CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
