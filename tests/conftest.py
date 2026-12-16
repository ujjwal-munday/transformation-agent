"""Tests default to an isolated database, never office credentials."""
import os

os.environ['APP_ENV'] = 'development'
os.environ['AUTH_MODE'] = 'gateway'
os.environ['DATABASE_URL'] = 'sqlite://'
# Sculpt is the only renderer and its URL is required. Loopback unless the Java acceptance run supplies one.
os.environ.setdefault('JAVA_RUNTIME_URL', 'http://127.0.0.1:8090')
# Never read a developer's real config.yaml.
os.environ['CONFIG_FILE'] = os.devnull
