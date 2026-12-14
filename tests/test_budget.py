import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from resident.budget import daily_remaining
from resident.config import Limits, ResidentError
from tests import test_runner
from tests.test_runner import completion, fake_model, finish, tool


class DailyLimits(TestCase):
    def test_beijing_boundary_multiple_runs_including_failures(self):
        when = datetime(2026, 12, 14, 13, tzinfo=timezone.utc)
        with TemporaryDirectory() as root:
            logs = Path(root)
            for stamp in ['20261213T155959', '20261213T160000', '20261214T100000', '20261214T160000']:
                events = [dict(event='round',prompt_tokens=9,completion_tokens=3),
                          dict(event='tool',result='ok',tool='read_file',bytes=120),
                          dict(event='tool',result='ok',tool='write_notes',bytes=41),
                          dict(event='failure',total_tokens=12)]
                (logs / (stamp+'-test.jsonl')).write_text(''.join(json.dumps(row)+'\n' for row in events))
            remaining = daily_remaining(logs,when,Limits(tokens=30,rounds=4,daily_write_bytes=100))
            self.assertEqual((remaining.tokens,remaining.rounds,remaining.daily_write_bytes),(6,2,18))
            for limits in (Limits(rounds=2),Limits(daily_write_bytes=82),Limits(tokens=24)):
                with self.assertRaises(ResidentError):
                    daily_remaining(logs,when,limits)

    def test_second_cli_wake_cannot_reuse_budget(self):
        run = test_runner.RunnerTests()
        self.addCleanup(run.doCleanups)
        run.setUp()
        reply = completion(tool('write_notes',content='123'),finish('a','b'))
        with fake_model([reply,reply,reply,reply]) as (base,requests):
            run.model_wake(base)
            before = run.published()
            for key,value in [('TOKENS',13),('DAILY_WRITE_BYTES',5),('ROUNDS',1)]:
                message = run.model_wake(base,code=1,**{'RESIDENT_'+key:str(value)})
                self.assertIn('daily',message)
            self.assertEqual(len(requests),1)
            self.assertEqual(before,run.published())
