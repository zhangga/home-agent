"""Independent MCP workers share one write order, including direct note writes."""

import multiprocessing
import tempfile
import unittest
from pathlib import Path

from family_ov_fixture import FamilyOV
from home_agent.family_notes import FamilyNotes


def _save_from_another_worker(folder, started, saved):
    fixture = unittest.TestCase()
    try:
        ov = FamilyOV(fixture, folder)
        started.set()
        ov.notes.save([dict(category="general", title="学校通知", content="16:00 放学")],
                      added_by="家长", source="weixin")
        saved.set()
    finally:
        fixture.doCleanups()


class FamilyNotesConcurrencyTest(unittest.TestCase):
    def test_new_save_waits_for_another_process_to_finish_its_mutation(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx = multiprocessing.get_context("spawn")
        started, saved = ctx.Event(), ctx.Event()
        worker = ctx.Process(target=_save_from_another_worker, args=(folder, started, saved))
        try:
            with FamilyNotes(folder).mutation():
                worker.start()
                self.assertTrue(started.wait(timeout=10))
                self.assertFalse(saved.wait(timeout=0.25))
            worker.join(timeout=5)
            self.assertEqual(worker.exitcode, 0)
            self.assertTrue(saved.is_set())
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join()
