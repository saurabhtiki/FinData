from .base import *

DEBUG = True
WHITENOISE_AUTOREFRESH = True

# Demo: reading from database servers is on, for this machine only.
FINDATA = {**FINDATA, "ALLOW_DB_CONNECT": True, "DB_ALLOWED_HOSTS": ["localhost", "127.0.0.1"]}

# FinData's messages (demo.hooks.notify) are printed in the console instead of being emailed.
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
ADMINS = [("Demo admin", "admin@example.com")]
