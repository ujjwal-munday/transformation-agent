"""Configuration for the organisation's Java execution service."""
import math
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass(frozen=True)
class RuntimeSettings:
    protocol: str = 'sculpt'
    request_path: str = '/sculpt/template/validate/v3'
    response_path: str = '/sculpt/template/validate/v2'
    base_url: str = ''
    transform_path: str = '/transform'
    health_path: str = '/health'
    timeout_seconds: float = 10.0
    tls_verify: bool = True
    bearer_token: str = field(default='', repr=False)

    def __post_init__(self):
        if self.protocol != 'sculpt':
            raise ValueError('The only renderer is the Sculpt API. Set JAVA_RUNTIME_PROTOCOL=sculpt.')
        url = urlsplit(self.base_url)
        if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError('JAVA_RUNTIME_URL must be an HTTP(S) service URL without credentials, query or fragment.')
        for path in (self.transform_path, self.health_path, self.request_path, self.response_path):
            if not path.startswith('/') or path.startswith('//') or '?' in path or '#' in path or '..' in path or '\\' in path:
                raise ValueError('Java runtime paths must be absolute service paths, not URLs or traversal paths.')
        if not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 120:
            raise ValueError('JAVA_RUNTIME_TIMEOUT_SECONDS must be greater than zero and at most 120.')
        if '\r' in self.bearer_token or '\n' in self.bearer_token:
            raise ValueError('Java runtime bearer token must not contain line breaks.')

    @classmethod
    def from_environment(cls, env=None):
        env = os.environ if env is None else env
        url = str(env.get('JAVA_RUNTIME_URL', '')).strip()
        if not url:
            raise ValueError('JAVA_RUNTIME_URL is required in config.yaml or the environment.')
        try:
            timeout = float(env.get('JAVA_RUNTIME_TIMEOUT_SECONDS', '10'))
        except (ValueError, TypeError):
            raise ValueError('JAVA_RUNTIME_TIMEOUT_SECONDS must be numeric.') from None
        tls = str(env.get('JAVA_RUNTIME_TLS_VERIFY', 'true')).strip().lower()
        if tls not in ('true', 'false', '1', '0', 'yes', 'no'):
            raise ValueError('JAVA_RUNTIME_TLS_VERIFY must be true or false.')
        token = str(env.get('JAVA_RUNTIME_BEARER_TOKEN', '')).strip()
        if token.lower().startswith('bearer '):
            token = token[7:].strip()
        return cls(
            protocol=env.get('JAVA_RUNTIME_PROTOCOL', 'sculpt'),
            request_path=env.get('JAVA_RUNTIME_REQUEST_PATH', '/sculpt/template/validate/v3'),
            response_path=env.get('JAVA_RUNTIME_RESPONSE_PATH', '/sculpt/template/validate/v2'),
            base_url=url.rstrip('/'),
            transform_path=env.get('JAVA_RUNTIME_TRANSFORM_PATH', '/transform'),
            health_path=env.get('JAVA_RUNTIME_HEALTH_PATH', '/health'),
            timeout_seconds=timeout,
            tls_verify=tls in ('true', '1', 'yes'),
            bearer_token=token,
        )

    def headers(self):
        return {'Authorization': 'Bearer ' + self.bearer_token} if self.bearer_token else {}
