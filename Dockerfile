FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /code

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

ENV PATH="/code/.venv/bin:$PATH"

COPY . /code

RUN DJANGO_DEBUG=True python manage.py collectstatic --noinput

EXPOSE 8000

CMD ["gunicorn", "heart_anchor.wsgi:application", "--bind", "0.0.0.0:8000"]
