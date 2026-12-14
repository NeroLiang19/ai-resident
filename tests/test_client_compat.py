"""Compatibility with the dialects common OpenAI-compatible gateways speak."""

import json
import os
import time
import unittest
from unittest import mock

from resident.client import Client
from resident.config import Limits, ModelConfig, ResidentError
from tests.test_runner import completion, fake_model, finish


def config(base='http://127.0.0.1:9/v1', **overrides):
    values = {'base': base, 'key': 'unit-test-key', 'model': 'unit-test-model'}
    values.update(overrides)
    return ModelConfig(**values)


def reply_with(calls, content=None):
    return {'choices': [{'message': {'content': content, 'tool_calls': calls}}]}


def call(**fields):
    function = {'name': fields.pop('name', 'finish'), 'arguments': fields.pop('arguments', '{}')}
    return {'function': function, **fields}


class EndpointTests(unittest.TestCase):
    def test_endpoint_is_built_once_from_either_documented_base_form(self):
        for base, expected in (
            ('http://127.0.0.1:9/v1', 'http://127.0.0.1:9/v1/chat/completions'),
            ('http://127.0.0.1:9/v1/', 'http://127.0.0.1:9/v1/chat/completions'),
            ('http://127.0.0.1:9/v1/chat/completions', 'http://127.0.0.1:9/v1/chat/completions'),
            ('https://api.example.com/v1', 'https://api.example.com/v1/chat/completions'),
        ):
            with self.subTest(base=base):
                self.assertEqual(Client(config(base), Limits()).endpoint, expected)

    def test_token_cap_field_is_validated(self):
        self.assertEqual(Client(config(max_tokens_field='max_completion_tokens'),
                                Limits()).config.max_tokens_field, 'max_completion_tokens')
        for field in ('max_token', 'MAX_TOKENS', ''):
            with self.subTest(field=field), self.assertRaises(ResidentError):
                Client(config(max_tokens_field=field), Limits())

    def test_token_cap_field_comes_from_the_environment(self):
        with mock.patch.dict(os.environ, {'RESIDENT_MAX_TOKENS_FIELD': 'max_completion_tokens'}):
            self.assertEqual(ModelConfig.from_env().max_tokens_field, 'max_completion_tokens')
        with mock.patch.dict(os.environ):
            os.environ.pop('RESIDENT_MAX_TOKENS_FIELD', None)
            self.assertEqual(ModelConfig.from_env().max_tokens_field, 'max_tokens')


class RequestTests(unittest.TestCase):
    def test_payload_uses_the_configured_token_field(self):
        with fake_model([completion(finish())]) as (base, requests):
            client = Client(config(base, max_tokens_field='max_completion_tokens'), Limits())
            client.complete([{'role': 'user', 'content': 'hi'}], [], 321, time.monotonic() + 30)
        self.assertEqual(requests[0]['max_completion_tokens'], 321)
        self.assertNotIn('max_tokens', requests[0])
        self.assertEqual(requests[0]['model'], 'unit-test-model')

    def test_default_payload_keeps_max_tokens(self):
        with fake_model([completion(finish())]) as (base, requests):
            client = Client(config(base), Limits())
            client.complete([], [], 64, time.monotonic() + 30)
        self.assertEqual(requests[0]['max_tokens'], 64)
        self.assertNotIn('max_completion_tokens', requests[0])

    def test_usage_accepts_input_and_output_aliases(self):
        reply = {'usage': {'input_tokens': 7, 'output_tokens': 2},
                 'choices': [{'message': {'content': None, 'tool_calls': []}}]}
        with fake_model([reply]) as (base, _):
            client = Client(config(base), Limits())
            _, prompt, completion_tokens = client.complete([], [], 10, time.monotonic() + 30)
        self.assertEqual((prompt, completion_tokens), (7, 2))

    def test_usage_without_a_known_name_is_rejected(self):
        for usage in ({'total_tokens': 9}, {'prompt_tokens': 1}, {'prompt_tokens': -1, 'completion_tokens': 2},
                      {'prompt_tokens': '1', 'completion_tokens': 2}, {'prompt_tokens': True, 'completion_tokens': 2},
                      'prompt_tokens'):
            with self.subTest(usage=usage):
                reply = {'usage': usage, 'choices': [{'message': {'content': None, 'tool_calls': []}}]}
                with fake_model([reply]) as (base, _):
                    client = Client(config(base), Limits())
                    with self.assertRaises(ResidentError) as caught:
                        client.complete([], [], 10, time.monotonic() + 30)
                self.assertEqual(str(caught.exception), 'model response has invalid usage fields')


class AssistantMessageTests(unittest.TestCase):
    def test_missing_call_ids_become_unique_correlation_ids(self):
        message = Client.assistant_message(reply_with([
            call(name='list_files'), call(name='finish'),
        ]))
        self.assertEqual([item['id'] for item in message['tool_calls']], ['call-0', 'call-1'])

    def test_object_arguments_are_re_encoded_as_a_json_string(self):
        message = Client.assistant_message(reply_with([
            call(id='a', name='finish', arguments={'title': '灯', 'diary': '今天'}),
        ]))
        arguments = message['tool_calls'][0]['function']['arguments']
        self.assertIsInstance(arguments, str)
        self.assertEqual(sorted(json.loads(arguments)), ['diary', 'title'])

    def test_missing_type_defaults_to_function(self):
        message = Client.assistant_message(reply_with([call(id='a')]))
        self.assertEqual(message['tool_calls'][0]['type'], 'function')

    def test_invalid_shapes_are_still_rejected(self):
        cases = {
            'duplicate ids': [call(id='a'), call(id='a')],
            'non-function type': [call(id='a', type='custom')],
            'call is not an object': ['finish'],
            'function is not an object': [{'id': 'a', 'type': 'function', 'function': 'finish'}],
            'name is not text': [call(id='a', name=7)],
            'arguments are not text': [call(id='a', arguments=7)],
        }
        for label, calls in cases.items():
            with self.subTest(label), self.assertRaises(ResidentError) as caught:
                Client.assistant_message(reply_with(calls))
            self.assertEqual(str(caught.exception), 'model response has invalid message fields')
        for label, broken in (
            ('choices is text', {'choices': 'unit-test-key'}),
            ('choices is empty', {'choices': []}),
            ('message is missing', {'choices': [{}]}),
            ('tool_calls is text', {'choices': [{'message': {'content': None, 'tool_calls': 'finish'}}]}),
            ('content is a number', {'choices': [{'message': {'content': 7, 'tool_calls': []}}]}),
        ):
            with self.subTest(label), self.assertRaises(ResidentError):
                Client.assistant_message(broken)

    def test_plain_text_reply_is_kept_without_tool_calls(self):
        message = Client.assistant_message({'choices': [{'message': {'content': '你好'}}]})
        self.assertEqual(message, {'role': 'assistant', 'content': '你好'})


if __name__ == '__main__':
    unittest.main()
