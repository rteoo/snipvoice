"""Level analysis and echo checks behind two-sided meeting transcripts."""

import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from meeting_conversation import (
    FRAME_SECONDS,
    MAX_TIMELINE_SECONDS,
    measure_levels,
    plan_conversation,
    remove_echo,
)

RATE = 16000
BLOCK = 0.1


def track(name, levels, *, start=0.0, channels=1):
    """One 0.1 s block per level, each a constant signal of that amplitude."""
    frames = int(BLOCK * RATE)
    for index, level in enumerate(levels):
        event = {"type": "audio", "track": name, "rate": RATE, "channels": channels,
                 "frames": frames, "timestamp": start + index * BLOCK, "sequence": index}
        yield event, struct.pack("<f", level) * (frames * channels)


def plan(microphone, system, max_seconds=30.0):
    return plan_conversation(measure_levels(track("microphone", microphone)),
                             measure_levels(track("system", system)), max_seconds)


def spans(chunks, name):
    return [(chunk.start, chunk.end) for chunk in chunks if chunk.track == name]


QUIET = [0.0005]


class MeasureLevelsTests(unittest.TestCase):
    def test_levels_follow_the_meeting_clock_and_gaps_stay_silent(self):
        events = list(track("microphone", [0.2] * 5)) + list(track("microphone", [0.1] * 5, start=1.5))
        levels, peak = measure_levels(events)
        self.assertEqual(levels.size, round(2.0 / FRAME_SECONDS))
        self.assertAlmostEqual(float(levels[3]), 0.2, places=5)
        self.assertEqual(float(levels[round(1.0 / FRAME_SECONDS)]), 0.0)
        self.assertAlmostEqual(float(levels[-2]), 0.1, places=5)
        self.assertAlmostEqual(peak, 0.2, places=5)

    def test_channels_are_averaged_before_measuring(self):
        frames = int(BLOCK * RATE)
        event = {"rate": RATE, "channels": 2, "frames": frames, "timestamp": 0.0}
        levels, _peak = measure_levels([(event, struct.pack("<ff", 0.4, 0.0) * frames)])
        self.assertAlmostEqual(float(levels[0]), 0.2, places=5)

    def test_a_timestamp_past_the_ceiling_fails_instead_of_allocating(self):
        with self.assertRaises(ValueError):
            measure_levels(track("microphone", [0.1], start=MAX_TIMELINE_SECONDS))


class PlanConversationTests(unittest.TestCase):
    def assertSpans(self, actual, expected):
        """Edges land on 30 ms frames plus padding, so compare within a frame or two."""
        self.assertEqual(len(actual), len(expected), actual)
        for (start, end), (expected_start, expected_end) in zip(actual, expected):
            self.assertAlmostEqual(start, expected_start, delta=0.05)
            self.assertAlmostEqual(end, expected_end, delta=0.05)

    def test_each_side_is_planned_only_where_it_speaks_in_spoken_order(self):
        microphone = QUIET * 40 + [0.1] * 20 + QUIET * 40
        system = [0.1] * 30 + QUIET * 40 + [0.1] * 30
        chunks = plan(microphone, system)
        self.assertEqual([chunk.track for chunk in chunks], ["system", "microphone", "system"])
        # 0.3 s of padding on each side of the sound, clipped to the recording.
        self.assertSpans(spans(chunks, "microphone"), [(3.7, 6.3)])
        self.assertSpans(spans(chunks, "system"), [(0.0, 3.3), (6.7, 10.0)])

    def test_silence_on_both_sides_plans_nothing(self):
        self.assertEqual(plan([0.0] * 50, [0.0] * 50), [])
        self.assertEqual(plan([], []), [])

    def test_the_call_leaking_into_the_microphone_is_not_planned(self):
        # Speakers: the call reaches the microphone at a third of your voice.
        system = [0.2] * 50 + QUIET * 50
        microphone = [0.03] * 50 + QUIET * 10 + [0.1] * 30 + QUIET * 10
        self.assertSpans(spans(plan(microphone, system), "microphone"), [(5.7, 9.3)])

    def test_talking_over_the_call_on_headphones_keeps_both_sides(self):
        system = [0.3] * 50 + QUIET * 10
        microphone = QUIET * 20 + [0.05] * 20 + QUIET * 20
        chunks = plan(microphone, system)
        self.assertSpans(spans(chunks, "microphone"), [(1.7, 4.3)])
        self.assertSpans(spans(chunks, "system"), [(0.0, 5.3)])

    def test_a_call_that_never_goes_quiet_is_still_planned(self):
        # A webinar over a music bed: no quiet tenth to measure a floor from.
        chunks = spans(plan(QUIET * 600, [0.08, 0.12] * 300), "system")
        self.assertTrue(all(first[1] == second[0] for first, second in zip(chunks, chunks[1:])))
        self.assertSpans([(chunks[0][0], chunks[-1][1])], [(0.0, 60.0)])

    def test_speech_over_a_music_bed_is_planned_without_the_music(self):
        system = [0.03] * 30 + [0.1] * 20 + [0.03] * 50
        self.assertSpans(spans(plan(QUIET * 100, system), "system"), [(2.7, 5.3)])

    def test_a_microphone_chunk_knows_how_long_it_shared_with_the_call(self):
        # Talking over the call for two seconds, then answering once it stops.
        system = [0.3] * 50 + QUIET * 50
        microphone = QUIET * 20 + [0.2] * 20 + QUIET * 20 + [0.2] * 20 + QUIET * 20
        over, after = [chunk for chunk in plan(microphone, system) if chunk.track == "microphone"]
        self.assertAlmostEqual(over.call_seconds, 2.0, delta=0.1)
        self.assertEqual(after.call_seconds, 0.0)

    def test_a_long_turn_is_cut_at_its_quietest_moment(self):
        # 40 s of speech with a soft breath at 25 s.
        system = [0.1] * 250 + [0.01] * 2 + [0.1] * 148 + QUIET * 100
        chunks = spans(plan(QUIET * 500, system), "system")
        self.assertEqual(len(chunks), 2)
        self.assertTrue(25.0 <= chunks[0][1] <= 25.2, chunks)
        self.assertEqual(chunks[0][1], chunks[1][0])
        self.assertSpans([(chunks[0][0], chunks[1][1])], [(0.0, 40.3)])

    def test_unbroken_speech_never_exceeds_the_chunk_limit(self):
        chunks = spans(plan(QUIET * 800, [0.1] * 700 + QUIET * 100), "system")
        self.assertTrue(all(end - start <= 30.0 + 1e-6 for start, end in chunks))
        self.assertTrue(all(first[1] == second[0] for first, second in zip(chunks, chunks[1:])))
        self.assertSpans([(chunks[0][0], chunks[-1][1])], [(0.0, 70.3)])


class RemoveEchoTests(unittest.TestCase):
    def test_a_sentence_the_call_said_is_dropped_and_your_own_is_kept(self):
        mine = "Vamos fechar o contrato na sexta feira. Eu prefiro revisar antes."
        theirs = ["Então, vamos fechar o contrato na sexta-feira?"]
        self.assertEqual(remove_echo(mine, theirs), "Eu prefiro revisar antes.")

    def test_recognition_differences_still_match_on_half_the_words(self):
        mine = "we should ship the release on monday morning"
        theirs = ["I think we should ship the release on Monday."]
        self.assertEqual(remove_echo(mine, theirs), "")

    def test_short_answers_and_unrelated_speech_survive(self):
        theirs = ["Sim, pode ser. Ok, combinado então."]
        self.assertEqual(remove_echo("Sim. Ok.", theirs), "Sim. Ok.")
        self.assertEqual(remove_echo("Preciso sair mais cedo hoje.", theirs), "Preciso sair mais cedo hoje.")

    def test_your_words_survive_when_the_recognizer_fuses_them_with_echo(self):
        theirs = ["Perfeito. Então precisamos decidir se o lançamento fica para outubro ou para novembro."]
        mine = ("Perfeito! Então precisamos decidir se o lançamento fica para outubro ou para novembro "
                "novembro, porque a equipe de suporte ainda está em treinamento.")
        self.assertEqual(remove_echo(mine, theirs),
                         "novembro, porque a equipe de suporte ainda está em treinamento.")

    def test_reusing_a_short_phrase_of_the_call_is_not_echo(self):
        theirs = ["Podemos entregar na quinta de manhã se o fornecedor confirmar hoje."]
        mine = "Eu acho que na quinta de manhã fica apertado para o time inteiro."
        self.assertEqual(remove_echo(mine, theirs), mine)

    def test_nothing_heard_on_the_call_changes_nothing(self):
        self.assertEqual(remove_echo("  Texto intacto.  ", []), "  Texto intacto.  ")


if __name__ == "__main__":
    unittest.main()
