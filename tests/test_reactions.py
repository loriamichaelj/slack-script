import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from helpers import NOW, make_series, make_spec
from test_pipeline_e2e import BASE, SPIKE_72, FakeProvider, FakeThreads

from anomaly_alerts import pipeline
from anomaly_alerts.config import Config, SlackConfig
from anomaly_alerts.providers import ProviderPool
from anomaly_alerts.slack.bot import SlackBot
from anomaly_alerts.state import StateStore

QUIET_72 = (BASE + [12] * 12)[:72]


class ReactionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "s.json"
        self.posted, self.threads = [], FakeThreads()

    def run_at(self, minutes, values=SPIKE_72):
        state = StateStore(self.state, 3600)
        state.load()
        cfg = Config(SlackConfig("X", 3600, 10), self.state, None, [make_spec()])
        return pipeline.run(
            cfg,
            ProviderPool({"aws": FakeProvider({"cpu": make_series(values)})}),
            [],
            state,
            self.posted.append,
            NOW + timedelta(minutes=minutes),
            threads=self.threads,
        )

    def test_eyes_acknowledge_and_silence_the_reminders(self):
        self.run_at(0)
        self.threads.reacted = {"ts-1": {"eyes": ["U1"]}}
        self.run_at(5)
        self.assertEqual(len(self.threads.notes), 1)
        self.assertIn("Acknowledged by <@U1>", self.threads.notes[0][1])
        self.run_at(61)  # after the cooldown: the top message updates, no reply
        self.assertEqual(self.threads.quiet, [True])
        self.run_at(66)
        self.assertEqual(len(self.threads.notes), 1)  # noted once

    def test_no_bell_mutes_for_a_day(self):
        self.run_at(0)
        self.threads.reacted = {"ts-1": {"no_bell": ["U2"]}}
        result = self.run_at(61)
        self.assertEqual((result.silenced, result.posted), (1, 0))
        self.assertIn("Muted by <@U2> for 24 h", self.threads.notes[0][1])
        self.assertEqual([c[0] for c in self.threads.calls], ["open"])  # still open, not resolved
        later = self.run_at(25 * 60)
        self.assertEqual(later.silenced, 0)  # the mute ran out

    def test_a_missing_scope_leaves_alerts_alone(self):
        self.run_at(0)
        self.threads.reactions_error = True
        result = self.run_at(61)
        self.assertEqual(result.posted, 1)
        self.assertEqual(self.threads.notes, [])

    def test_a_resolved_alert_forgets_its_acknowledgement(self):
        self.run_at(0)
        self.threads.reacted = {"ts-1": {"eyes": ["U1"]}}
        self.run_at(5)
        for m in (10, 15, 20):
            self.run_at(m, QUIET_72)
        state = StateStore(self.state, 3600)
        state.load()
        self.assertEqual(state.open_threads(), {})
        self.assertTrue(all(state.acked_by(fp) is None for fp in state._entries))


class BotReactionTests(unittest.TestCase):
    def test_reads_reactions_by_name(self):
        import json

        class Response:
            def __init__(self, data):
                self.data = data

            def read(self):
                return json.dumps(self.data).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        sent = []

        def opener(request, timeout):
            sent.append(request.data.decode())
            return Response(
                {
                    "ok": True,
                    "message": {"reactions": [{"name": "eyes", "users": ["U1"], "count": 1}]},
                }
            )

        bot = SlackBot("xoxb-test", "C1", opener=opener)
        self.assertEqual(bot.reactions("123.4"), {"eyes": ["U1"]})
        self.assertIn("timestamp=123.4", sent[0])
