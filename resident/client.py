"""Small OpenAI-compatible HTTP adapter with fixed, credential-free errors."""

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from resident.config import ResidentError


MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, config, limits):
        self.config = config
        self.limits = limits
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            parsed = urllib.parse.urlsplit(config.base)
            parsed.port
            if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment):
                raise ValueError
            if parsed.scheme == 'http' and parsed.hostname not in {'127.0.0.1', '::1', 'localhost'}:
                raise ValueError
            if not config.key.isascii() or any(ord(char) < 33 or ord(char) >= 127 for char in config.key):
                raise ValueError
            if config.max_tokens_field not in {'max_tokens', 'max_completion_tokens'}:
                raise ValueError
        except ValueError:
            raise ResidentError('invalid model API configuration') from None
        # The base may already point at the endpoint itself, which some gateways document.
        if parsed.path.rstrip('/').endswith('/chat/completions'):
            self.endpoint = config.base.rstrip('/')
        else:
            self.endpoint = config.base.rstrip('/') + '/chat/completions'

    def complete(self, messages, tools, max_tokens, deadline):
        payload = json.dumps({
            'model': self.config.model,
            'messages': messages,
            'tools': tools,
            self.config.max_tokens_field: max_tokens,
        }, ensure_ascii=True).encode('utf-8')
        try:
            request = urllib.request.Request(self.endpoint, data=payload, headers={
                'Authorization': f'Bearer {self.config.key}',
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                # Gateways behind Cloudflare refuse the default urllib signature.
                'User-Agent': 'ai-resident/1.0',
            }, method='POST')
        except (ValueError, UnicodeError):
            raise ResidentError('invalid model API configuration') from None
        for attempt in range(self.limits.http_retries + 1):
            if time.monotonic() >= deadline:
                raise ResidentError('wake time limit exhausted')
            try:
                with self.opener.open(request, timeout=self.limits.http_timeout_seconds) as response:
                    data = response.read(MAX_RESPONSE_BYTES + 1)
                break
            except urllib.error.HTTPError as exc:
                status = exc.code
                exc.close()
                if attempt == self.limits.http_retries or not (status == 429 or 500 <= status < 600):
                    raise ResidentError(f'model HTTP error {status}') from None
                delay = min(60, self.limits.http_backoff_seconds * 2 ** min(attempt, 10))
                if time.monotonic() + delay >= deadline:
                    raise ResidentError('wake time limit exhausted') from None
                time.sleep(delay)
            except (OSError, ValueError, http.client.HTTPException):
                raise ResidentError('model connection failed') from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise ResidentError('model response exceeded the byte limit')
        try:
            reply = json.loads(data)
        except (ValueError, RecursionError):
            raise ResidentError('model returned invalid JSON') from None
        try:
            usage = reply['usage']
            # OpenAI names them prompt/completion; some compatible gateways use input/output.
            prompt = usage['prompt_tokens'] if 'prompt_tokens' in usage else usage['input_tokens']
            completion = usage['completion_tokens'] if 'completion_tokens' in usage else usage['output_tokens']
            if type(prompt) is not int or type(completion) is not int or min(prompt, completion) < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ResidentError('model response has invalid usage fields') from None
        return reply, prompt, completion

    @staticmethod
    def assistant_message(reply):
        try:
            message = reply['choices'][0]['message']
            content = message.get('content')
            calls = message.get('tool_calls', [])
            if content is not None and not isinstance(content, str):
                raise ValueError
            if not isinstance(calls, list):
                raise ValueError
            clean_calls = []
            identifiers = set()
            for index, call in enumerate(calls):
                if not isinstance(call, dict):
                    raise ValueError
                identifier, function = call.get('id'), call['function']
                name, arguments = function['name'], function['arguments']
                if call.get('type', 'function') != 'function':
                    raise ValueError
                # A few gateways return the arguments as an object instead of a JSON string.
                if isinstance(arguments, dict):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                # Gateways that omit the call id still need a unique correlation id.
                if not isinstance(identifier, str) or not identifier:
                    identifier = f'call-{index}'
                if (not isinstance(name, str) or not isinstance(arguments, str)
                        or identifier in identifiers):
                    raise ValueError
                identifiers.add(identifier)
                clean_calls.append({'id': identifier, 'type': 'function', 'function': {
                    'name': name, 'arguments': arguments,
                }})
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            raise ResidentError('model response has invalid message fields') from None
        assistant = {'role': 'assistant', 'content': content}
        if clean_calls:
            assistant['tool_calls'] = clean_calls
        return assistant
