"""Entrada WSGI da API do Observa SP no servidor (gunicorn wsgi:app)."""
from app import create_app

app = create_app({"SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"timeout": 30}}})
