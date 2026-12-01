import unittest

from x96_recording_epoch_model import Fragment, RecordingModel


class RecordingEpochTests(unittest.TestCase):
    def model(self):
        model = RecordingModel()
        self.assertTrue(model.begin("run", negotiated=True))
        return model

    def feed(self, model, *rows):
        for sequence, generation, airing in rows:
            # The fixtures that begin at sequence zero explicitly supply the airing boundary.
            model.consume(Fragment("run", sequence, generation, airing, airing_start=(sequence == 0)))

    def parts(self, model):
        return [(p.run, p.airing, p.fragments, p.partial_start, p.partial_end) for p in model.finished]

    def test_normal_adjacent_airings_have_no_partial_flags(self):
        model = self.model()
        self.feed(model, (0, 0, "A"), (1, 0, "A"))
        model.consume(Fragment("run", 2, 1, "B", airing_start=True))
        self.feed(model, (3, 1, "B"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0, 1], False, False),
                                            ("run", "B", [2, 3], False, False)])
        self.assertEqual(model.cm_inputs(), [("run", (0, 1)), ("run", (2, 3))])

    def test_loss_is_not_attached_to_previous_or_recovered_airing(self):
        for recovered in ("A", "B"):
            with self.subTest(recovered=recovered):
                model = self.model()
                self.feed(model, (0, 0, "A"), (1, 1, None), (2, 1, None), (2, 1, None))
                self.assertEqual(self.parts(model), [("run", "A", [0], False, True)])
                self.feed(model, (3, 2, recovered), (4, 2, recovered))
                model.finish()
                self.assertEqual(self.parts(model)[1], ("run", recovered, [3, 4], True, False))
                self.assertEqual(model.skipped, [("run", 1), ("run", 2)])
                self.assertEqual(model.missing_ranges, [])
                self.assertEqual(model.cm_inputs(), [])

    def test_first_verified_decodable_video_starts_recovery(self):
        model = self.model()
        self.feed(model, (0, 0, "A"))
        model.consume(Fragment("run", 1, 0, "A", aligned=False))
        model.consume(Fragment("run", 2, 1, "B", complete=False))
        model.consume(Fragment("run", 3, 1, "B", decodable_video_start=False))
        self.feed(model, (4, 1, "B"))
        model.consume(Fragment("run", 5, 1, "B", decodable_video_start=False))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "B", [4, 5], True, False)])
        self.assertEqual(model.skipped, [("run", 1), ("run", 3)])
        self.assertEqual(model.missing_ranges, [("run", 2, 2)])
        self.assertEqual(model.cm_inputs(), [])

    def test_reconnect_retains_high_water_and_discards_replayed_fragments(self):
        model = self.model()
        self.feed(model, (0, 0, "A"), (1, 1, None))
        self.assertTrue(model.begin("run", negotiated=True))
        self.feed(model, (0, 0, "A"), (1, 1, None), (2, 2, "B"), (1, 1, None), (3, 2, "B"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "B", [2, 3], True, False)])
        self.assertEqual(model.skipped, [("run", 1)])

    def test_evicted_range_is_partial_even_with_valid_recovery_snapshot(self):
        model = self.model()
        self.feed(model, (0, 0, "A"), (7, 0, "A"))
        model.finish()
        self.assertEqual(model.missing_ranges, [("run", 1, 6)])
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "A", [7], True, False)])

    def test_generation_jump_without_sequence_gap_still_fences_old_part(self):
        model = self.model()
        self.feed(model, (0, 0, "A"), (1, 2, "A"))
        model.finish()
        self.assertEqual(model.missing_ranges, [])
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "A", [1], True, False)])

    def test_unexplained_same_airing_epoch_still_splits_conservatively(self):
        model = self.model()
        self.feed(model, (0, 0, "A"), (1, 1, "A"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "A", [1], True, False)])

    def test_loss_of_alignment_does_not_poison_the_producer_generation(self):
        for generation, airing in ((0, "A"), (0, "B"), (2, "B")):
            with self.subTest(generation=generation, airing=airing):
                model = self.model()
                self.feed(model, (0, 0, "A"))
                model.consume(Fragment("run", 1, generation, airing, aligned=False))
                self.assertEqual((model.generation, model.airing), (0, "A"))
                self.feed(model, (2, 0, "A"))
                model.finish()
                self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                                     ("run", "A", [2], True, False)])
                self.assertEqual(model.skipped, [("run", 1)])
                self.assertEqual(model.missing_ranges, [])

    def test_unproven_airing_edge_marks_both_parts_partial(self):
        model = self.model()
        self.feed(model, (0, 0, "A"), (1, 1, "B"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "B", [1], True, False)])

    def test_stale_generation_and_conflict_cannot_relabel_new_sequences(self):
        model = self.model()
        self.feed(model, (0, 1, "A"), (1, 0, "B"), (2, 1, "B"), (3, 1, "A"), (4, 2, "B"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "B", [4], True, False)])
        self.assertEqual(model.skipped, [("run", n) for n in [1, 2, 3]])

    def test_incomplete_fragment_does_not_advance_resume_cursor(self):
        model = self.model()
        self.feed(model, (0, 0, "A"))
        model.consume(Fragment("run", 1, 1, "untrusted", complete=False))
        self.assertEqual(model.last, 0)
        self.assertTrue(model.begin("run", negotiated=True))
        self.feed(model, (1, 1, "B"), (1, 1, "B"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("run", "B", [1], True, False)])
        self.assertEqual(model.missing_ranges, [])

    def test_sequence_zero_is_not_proof_of_airing_start(self):
        model = self.model()
        model.consume(Fragment("run", 0, 0, "A"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], True, False)])
        self.assertEqual(model.cm_inputs(), [])

    def test_exact_audio_only_boundary_closes_a_but_cannot_open_b(self):
        model = self.model()
        self.feed(model, (0, 0, "A"))
        model.consume(Fragment("run", 1, 1, "B", decodable_video_start=False, airing_start=True))
        self.feed(model, (2, 1, "B"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, False),
                                            ("run", "B", [2], True, False)])
        self.assertEqual(model.cm_inputs(), [("run", (0,))])

    def test_restart_requires_negotiation_and_retired_run_cannot_return(self):
        model = self.model()
        self.feed(model, (0, 0, "A"))
        self.assertFalse(model.begin("second", negotiated=False))
        model.consume(Fragment("second", 0, 0, "B"))
        self.assertTrue(model.begin("second", negotiated=True))
        self.assertFalse(model.begin("run", negotiated=True))
        model.consume(Fragment("run", 1, 1, "A"))
        model.consume(Fragment("second", 0, 0, "B"))
        model.finish()
        self.assertEqual(self.parts(model), [("run", "A", [0], False, True),
                                            ("second", "B", [0], True, False)])
