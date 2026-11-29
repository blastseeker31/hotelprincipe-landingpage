FROM python:3.12-slim
WORKDIR /app
COPY server.py index.html reservar.html preguntas.html admin.html trabajo.html ./
COPY robots.txt sitemap.xml manifest.webmanifest ./
COPY css/ css/
COPY js/ js/
COPY assets/ assets/
RUN mkdir -p /app/data && useradd --uid 1000 --create-home appuser
ENV HOST=0.0.0.0 PORT=8080
EXPOSE 8080
USER appuser
CMD ["python3", "server.py"]
