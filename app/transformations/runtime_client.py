from app.core.observability import traced as _log_traced, exception_event as _log_exception
from typing import Any, Dict
import json
import re

import httpx
from dataclasses import replace
from app.core.runtime_settings import RuntimeSettings
from app.transformations.request_context import runtime_template


STOP = re.compile(r'''<#stop\s+(\(?\s*"(?:\\.|[^"\\])*"(?:\s*\+\s*"(?:\\.|[^"\\])*")*\s*\)?)\s*>''')


def stop_message(template, error):
    """Return the template's own <#stop> message reported by Sculpt, or None.

    Sculpt has no typed validation error. FreeMarker puts the stop message at the start
    of its error text, so only a message declared in this template, at the start of a
    line and not followed by more words, is accepted. Anything else stays a render failure.
    """
    for match in STOP.finditer(template):
        try:
            message = ''.join(json.loads(part) for part in re.findall(r'"(?:\\.|[^"\\])*"', match[1]))
        except ValueError:
            continue
        if message.strip() and re.search(r'(?:^|\n|Cause given:\s*)' + re.escape(message) + r'\s*(?:\n|$)', error):
            return message
    return None


class FreeMarkerRuntimeClient:

    @_log_traced('app.transformations.runtime_client.FreeMarkerRuntimeClient.__init__', level=10)
    def __init__(self, base_url: str | None = None, *, settings: RuntimeSettings | None = None):
        self.settings = settings or RuntimeSettings.from_environment()
        if base_url is not None:
            self.settings = replace(self.settings, base_url=base_url.rstrip('/'))
        self.base_url = self.settings.base_url

    def _post(self, url: str, body: Dict[str, Any]):
        """One fresh connection per call. A bad socket is retried once before the save is abandoned."""
        last_error = None
        for attempt in range(2):
            try:
                return httpx.post(
                    url,
                    json=body,
                    headers=self.settings.headers(),
                    timeout=self.settings.timeout_seconds,
                    verify=self.settings.tls_verify,
                )
            except httpx.ConnectError as exc:
                last_error = exc
                if attempt == 0 and 'Bad file descriptor' in str(exc):
                    continue
                raise
        raise last_error

    @_log_traced('app.transformations.runtime_client.FreeMarkerRuntimeClient.health', level=10)
    def health(self, timeout=3.0):
        return {'status': 'NOT_CHECKED', 'reason': 'Sculpt has no health endpoint.'}

    @_log_traced('app.transformations.runtime_client.FreeMarkerRuntimeClient.execute', level=20)
    def execute(
        self,
        template: str,
        input_payload: Any,
        direction: str = 'RESPONSE',
        additionalProperties=None,
        headers=None,
        source_format='JSON',
        target_format='JSON',
        ideal_object=None,
    ) -> Dict[str, Any]:

        # Sculpt is the only renderer. Its FreeMarker `input` is the request wrapper,
        # so generated getJsonAsMap(input) calls are sent as the wrapper itself.
        if direction not in ('REQUEST', 'RESPONSE'):
            raise ValueError('Direction must be REQUEST or RESPONSE.')
        source_format, target_format = source_format.upper(), target_format.upper()
        if source_format not in ('JSON', 'XML', 'ISO') or target_format not in ('JSON', 'XML', 'ISO'):
            raise ValueError('Unsupported transformation format.')
        template_text = runtime_template(template, direction)
        # XML Sculpt passes input as a map. JSON and ISO pass a document getJsonAsMap can read.
        if target_format == 'XML':
            template_text = template_text.replace('JsonUtils.getJsonAsMap(input)', 'input')
        path = self.settings.request_path if direction == 'REQUEST' else self.settings.response_path
        body = {'type': source_format + 'TO' + target_format, 'template': template_text}
        if direction == 'REQUEST':
            body['input'] = {'inputRequest': input_payload, 'inputHeaders': headers or {},
                             'additionalProperties': additionalProperties or {}}
            body['idealObject'] = None
        else:
            body.update(responseObj=input_payload,
                # Sculpt renders only; expected-output comparison stays local.
                idealObject='',
                input={'additionalProperties': additionalProperties or {}})
        response = self._post(self.base_url + path, body)

        response.raise_for_status()

        try:
            result = response.json()
            if not isinstance(result, dict) or type(result.get('st')) is not bool:
                raise ValueError('Invalid Sculpt response.')
            if result['st']:
                if not isinstance(result.get('data'), str):
                    raise ValueError('Sculpt output must be text.')
                result = {'success': True, 'output': result['data']}
            else:
                detail = result.get('validationError') or result.get('devErrorMessage') or result.get('msg') or 'Sculpt rejected the transformation.'
                detail = detail if isinstance(detail, str) else json.dumps(detail)
                result = {'success': False, 'output': '', 'error': detail}
                message = stop_message(template, detail)
                if message is not None:
                    result.update(error_kind='validation_stop', validation_message=message)
            if not isinstance(result, dict) or not isinstance(result.get('success'), bool):
                raise ValueError('Invalid execution response.')
            if result['success'] and not isinstance(result.get('output'), str):
                raise ValueError('Execution output must be text.')
        except ValueError:
            # Treat a broken upstream contract as unavailable infrastructure, not a bad template.
            _log_exception('app.transformations.runtime_client:55', handled=True)
            raise httpx.HTTPStatusError(
                'Java execution service returned an incompatible response.',
                request=response.request,
                response=httpx.Response(502, json={'message':'Incompatible Java execution response.'}, request=response.request),
            ) from None
        return result
