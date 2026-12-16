"""Production WSGI entrypoint for DineFlow QR (use with Gunicorn or Waitress)."""

from app import create_app
from config import ProductionConfig

application = create_app(ProductionConfig)
app = application
