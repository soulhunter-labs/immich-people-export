FROM python:3.13-slim

# The tool has no dependencies, so nothing is downloaded during the build.
COPY src/immich_people_export /app/immich_people_export
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp

USER 1000:1000
ENTRYPOINT ["python", "-m", "immich_people_export"]
CMD ["--help"]
