import os

from .settings import *  # noqa: F401,F403

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'postgres',
        'USER': os.getenv('TEST_DB_USER', ''),
        'PASSWORD': os.getenv('TEST_DB_PASSWORD', ''),
        'HOST': os.getenv('TEST_DB_HOST', ''),
        'PORT': os.getenv('TEST_DB_PORT', '5432'),
        'TEST': {'NAME': os.getenv('TEST_DB_NAME', 'test_halfnote')},
    }
}

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    }
}
