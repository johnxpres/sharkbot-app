FROM python:3.12-slim
WORKDIR /app
COPY . /app
EXPOSE 8080
ENV PORT=8080
CMD ["python", "-m", "sharkbot", "ui", "--host", "0.0.0.0", "--port", "8080"]
