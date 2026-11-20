"""Linux WSGI entry point; provisioning and migrations are separate operator tasks."""
from app_v3 import create_app

app = create_app()
if app.config['ENVIRONMENT'] != 'production':
    raise RuntimeError('Set ATTENDANCE_ENV=production and explicit HTTPS/database configuration.')
