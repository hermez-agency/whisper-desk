"""Sliding prompt, vocabulary, and sorting out Whisper's hallucinations."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import context  # noqa: F401  (adds src/ to the import path)

from whisper_desk import transcriber
from whisper_desk.transcriber import (
    CONTEXT_CHARS,
    MAX_GAIN,
    PEAK_CEILING,
    VOICE_LEVEL,
    Transcriber,
    is_filler,
    voice_gain,
)

try:
    import numpy
except ImportError:  # CI only installs the standard library
    numpy = None

# transcribe() converts the PCM into floats with numpy before calling the
# model: without it, only the pure functions remain testable.
requires_numpy = unittest.skipUnless(numpy is not None, "numpy missing")


def settings(**overrides):
    model = {
        "name": "small",
        "device": "cpu",
        "compute_type": "int8",
        "language": "fr",
        "beam_size": 5,
        "initial_prompt": "",
        "vocabulary": "",
        "context": True,
        "corrections": True,
        "hesitations": True,
        "spoken_punctuation": True,
        "developer_syntax": True,
        "preload": False,
    }
    model.update(overrides)
    return {"model": model}


class Segment:
    """What faster-whisper returns, reduced to what the filter looks at."""

    def __init__(self, text: str, no_speech_prob: float = 0.0):
        self.text = text
        self.no_speech_prob = no_speech_prob


class FillerTest(unittest.TestCase):
    # The sample sentences stay in French: they are the credit lines Whisper
    # itself emits when it hears nothing, and the filter matches them verbatim.

    def test_a_subtitle_credit_never_comes_from_the_microphone(self):
        self.assertTrue(is_filler("Sous-titres réalisés par la communauté d'Amara.org", 0.0))
        self.assertTrue(is_filler("Sous-titrage Société Radio-Canada", 0.1))

    def test_a_thank_you_over_silence_is_a_hallucination(self):
        self.assertTrue(is_filler("Merci.", 0.9))

    def test_a_thank_you_actually_spoken_is_kept(self):
        """The same word, but the model did hear somebody speak."""
        self.assertFalse(is_filler("Merci.", 0.1))

    def test_punctuation_and_case_do_not_save_the_filler(self):
        self.assertTrue(is_filler("  « MERCI ! »  ", 0.8))

    def test_a_real_sentence_stays_even_on_a_high_no_speech(self):
        self.assertFalse(is_filler("we should add some pictures of blocks", 0.99))


class VoiceGainTest(unittest.TestCase):
    """A dictation said under the breath reaches the model at an ordinary level."""

    def test_an_ordinary_voice_is_left_as_it_is(self):
        self.assertEqual(voice_gain([0.08] * 20, 0.5), 1.0)

    def test_a_loud_voice_is_never_lowered(self):
        self.assertEqual(voice_gain([0.3] * 20, 0.95), 1.0)

    def test_a_low_voice_is_raised_to_an_ordinary_one(self):
        gain = voice_gain([0.005] * 20, 0.02)
        self.assertAlmostEqual(0.005 * gain, VOICE_LEVEL)

    def test_the_pauses_between_words_do_not_pass_for_a_quiet_voice(self):
        """Mostly silence, a few loud words: the voice is the loud part."""
        self.assertEqual(voice_gain([0.0005] * 15 + [0.08] * 5, 0.5), 1.0)

    def test_the_noise_of_the_room_is_not_raised_beyond_reason(self):
        self.assertEqual(voice_gain([0.0002] * 20, 0.001), MAX_GAIN)

    def test_the_loudest_sample_is_not_clipped(self):
        """A quiet voice with a click in it: the click sets the limit."""
        gain = voice_gain([0.005] * 20, 0.3)
        self.assertAlmostEqual(0.3 * gain, PEAK_CEILING)

    def test_nothing_to_measure_changes_nothing(self):
        self.assertEqual(voice_gain([], 0.0), 1.0)
        self.assertEqual(voice_gain([0.0] * 20, 0.0), 1.0)


class PromptTest(unittest.TestCase):
    def test_with_nothing_the_prompt_stays_empty(self):
        self.assertIsNone(Transcriber(settings()).prompt())

    def test_the_user_vocabulary_opens_the_prompt(self):
        transcriber = Transcriber(settings(initial_prompt="Technical dictation."))
        self.assertEqual(transcriber.prompt(), "Technical dictation.")

    def test_the_context_extends_the_priming_sentence(self):
        transcriber = Transcriber(settings(initial_prompt="Technical dictation."))
        self.assertEqual(
            transcriber.prompt("we should add"),
            "Technical dictation. we should add",
        )

    def test_the_context_is_capped_to_the_last_characters(self):
        """The model must keep the thread, not reread the whole dictation."""
        transcriber = Transcriber(settings())
        prompt = transcriber.prompt("word " * 400)
        self.assertLessEqual(len(prompt), CONTEXT_CHARS)

    def test_with_context_disabled_the_prompt_ignores_what_came_before(self):
        transcriber = Transcriber(settings(context=False))
        self.assertIsNone(transcriber.prompt("we should add"))

    def test_the_configured_words_make_the_hotwords(self):
        transcriber = Transcriber(settings(vocabulary=" Animalink, Kubernetes, pull request "))
        hotwords = transcriber.hotwords()
        for word in ("Animalink", "Kubernetes", "pull request"):
            self.assertIn(word, hotwords)

    def test_without_a_vocabulary_there_are_no_hotwords(self):
        self.assertIsNone(Transcriber(settings(vocabulary="  ")).hotwords())


class TranscribeTest(unittest.TestCase):
    def transcribe(self, segments, pcm=b"\x01\x02" * 800, context="", **overrides):
        transcriber = Transcriber(settings(**overrides))
        model = mock.Mock()
        model.transcribe.return_value = (iter(segments), None)
        transcriber._model = model
        text = transcriber.transcribe(pcm, context)
        return text, model.transcribe.call_args.kwargs

    @requires_numpy
    def test_the_sentences_are_glued_back_together(self):
        text, _ = self.transcribe([Segment("First sentence."), Segment("And the rest.")])
        self.assertEqual(text, "First sentence. And the rest.")

    @requires_numpy
    def test_the_hallucination_is_dropped_from_the_returned_text(self):
        text, _ = self.transcribe([
            Segment("we should add"),
            Segment("Merci.", no_speech_prob=0.95),
        ])
        self.assertEqual(text, "we should add")

    @requires_numpy
    def test_a_correction_said_aloud_is_carried_out(self):
        text, _ = self.transcribe([Segment("On se voit mardi, non, plutôt mercredi.")])
        self.assertEqual(text, "On se voit mercredi.")

    @requires_numpy
    def test_the_corrections_can_be_turned_off(self):
        text, _ = self.transcribe(
            [Segment("On se voit mardi, non, plutôt mercredi.")], corrections=False
        )
        self.assertEqual(text, "On se voit mardi, non, plutôt mercredi.")

    @requires_numpy
    def test_the_hesitations_are_left_out(self):
        text, _ = self.transcribe([Segment("Euh, je je pense qu'on peut y aller.")])
        self.assertEqual(text, "Je pense qu'on peut y aller.")

    @requires_numpy
    def test_a_hesitation_does_not_hide_a_correction(self):
        text, _ = self.transcribe([Segment("On se voit mardi, euh, non, plutôt mercredi.")])
        self.assertEqual(text, "On se voit mercredi.")

    @requires_numpy
    def test_the_hesitations_can_be_kept(self):
        text, _ = self.transcribe([Segment("Euh, je je pense.")], hesitations=False)
        self.assertEqual(text, "Euh, je je pense.")

    @requires_numpy
    def test_the_spoken_punctuation_is_written(self):
        text, _ = self.transcribe([Segment("Bonjour Marie virgule à la ligne, euh, merci point.")])
        self.assertEqual(text, "Bonjour Marie,\nMerci.")

    @requires_numpy
    def test_the_spoken_punctuation_can_be_kept_as_words(self):
        text, _ = self.transcribe([Segment("Bonjour virgule merci.")], spoken_punctuation=False)
        self.assertEqual(text, "Bonjour virgule merci.")

    @requires_numpy
    def test_the_names_said_in_a_style_are_written_in_it(self):
        text, _ = self.transcribe([Segment("Renomme camel case user name virgule puis relance.")])
        self.assertEqual(text, "Renomme userName, puis relance.")

    @requires_numpy
    def test_the_names_said_in_a_style_can_be_kept_as_words(self):
        text, _ = self.transcribe([Segment("Renomme camel case user name.")], developer_syntax=False)
        self.assertEqual(text, "Renomme camel case user name.")

    @requires_numpy
    def test_a_whispered_dictation_reaches_the_model_raised(self):
        quiet = numpy.full(16000, 100, dtype="<i2").tobytes()      # -50 dBFS
        model = Transcriber(settings())
        model._model = mock.Mock()
        model._model.transcribe.return_value = (iter([Segment("text")]), None)
        model.transcribe(quiet)
        audio = model._model.transcribe.call_args.args[0]
        self.assertAlmostEqual(float(numpy.max(numpy.abs(audio))), VOICE_LEVEL, places=4)

    @requires_numpy
    def test_an_ordinary_dictation_reaches_the_model_untouched(self):
        ordinary = numpy.full(16000, 3000, dtype="<i2").tobytes()
        model = Transcriber(settings())
        model._model = mock.Mock()
        model._model.transcribe.return_value = (iter([Segment("text")]), None)
        model.transcribe(ordinary)
        audio = model._model.transcribe.call_args.args[0]
        self.assertAlmostEqual(float(numpy.max(audio)), 3000 / 32768, places=6)

    @requires_numpy
    def test_the_vocabulary_goes_out_as_hotwords(self):
        _, kwargs = self.transcribe([Segment("text")], vocabulary="OpenRouter, GitHub repos")
        self.assertEqual(kwargs["hotwords"], "OpenRouter, GitHub repos")

    @requires_numpy
    def test_without_a_vocabulary_no_hotword_is_imposed(self):
        _, kwargs = self.transcribe([Segment("text")])
        self.assertIsNone(kwargs["hotwords"])

    @requires_numpy
    def test_the_context_does_reach_the_model(self):
        _, kwargs = self.transcribe([Segment("some pictures")], context="we should add")
        self.assertEqual(kwargs["initial_prompt"], "we should add")

    def test_without_sound_the_model_is_left_alone(self):
        transcriber = Transcriber(settings())
        transcriber._model = mock.Mock()
        self.assertEqual(transcriber.transcribe(b""), "")
        transcriber._model.transcribe.assert_not_called()


class LanguageTest(unittest.TestCase):
    """The language of each sentence, among those the user speaks."""

    def language(self, setting, probabilities=(), multilingual=True):
        transcriber = Transcriber(settings(language=setting))
        transcriber._model = mock.Mock()
        transcriber._model.model.is_multilingual = multilingual
        transcriber._model.detect_language.return_value = ("pt", 0.3, list(probabilities))
        return transcriber._language("audio"), transcriber._model.detect_language

    def test_the_setting_lists_the_languages_spoken(self):
        self.assertEqual(transcriber.languages("fr, en"), ["fr", "en"])
        self.assertEqual(transcriber.languages("FR,EN,fr"), ["fr", "en"])
        self.assertEqual(transcriber.languages("de en"), ["de", "en"])

    def test_auto_or_nothing_lists_no_language(self):
        self.assertEqual(transcriber.languages("auto"), [])
        self.assertEqual(transcriber.languages(""), [])

    def test_the_most_likely_of_the_allowed_languages_wins(self):
        heard = [("pt", 0.40), ("en", 0.35), ("fr", 0.20)]
        self.assertEqual(transcriber.pick_language(heard, ["fr", "en"]), "en")

    def test_an_allowed_language_never_heard_comes_last(self):
        self.assertEqual(transcriber.pick_language([("fr", 0.1)], ["en", "fr"]), "fr")

    def test_one_language_is_forced_without_listening(self):
        language, detect = self.language("fr")
        self.assertEqual(language, "fr")
        detect.assert_not_called()

    def test_auto_leaves_whisper_to_tell(self):
        language, detect = self.language("auto")
        self.assertIsNone(language)
        detect.assert_not_called()

    def test_a_short_french_reply_is_not_taken_for_portuguese(self):
        """"Oui." alone: Whisper's first guess is Portuguese, French comes next."""
        language, detect = self.language(
            "fr, en", [("pt", 0.26), ("fr", 0.21), ("es", 0.15), ("en", 0.08)]
        )
        self.assertEqual(language, "fr")
        self.assertTrue(detect.call_args.kwargs["vad_filter"])

    def test_an_english_sentence_is_written_in_english(self):
        language, _ = self.language("fr, en", [("en", 0.97), ("fr", 0.01)])
        self.assertEqual(language, "en")

    def test_an_english_only_model_is_not_asked(self):
        language, detect = self.language("fr, en", multilingual=False)
        self.assertEqual(language, "fr")
        detect.assert_not_called()

    @requires_numpy
    def test_the_language_chosen_reaches_the_model(self):
        transcriber = Transcriber(settings(language="fr, en"))
        model = mock.Mock()
        model.model.is_multilingual = True
        model.detect_language.return_value = ("en", 0.9, [("en", 0.9), ("fr", 0.05)])
        model.transcribe.return_value = (iter([Segment("Sounds good.")]), None)
        transcriber._model = model
        self.assertEqual(transcriber.transcribe(b"\x01\x02" * 800), "Sounds good.")
        self.assertEqual(model.transcribe.call_args.kwargs["language"], "en")


class DownloadTest(unittest.TestCase):
    """The first dictation waits for the model: the gauge says how long."""

    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache.cleanup)
        patcher = mock.patch.dict(os.environ, {"HF_HUB_CACHE": self.cache.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Path(self.cache.name) / "models--Systran--faster-whisper-small"

    def blob(self, name: str, size: int) -> None:
        (self.model / "blobs").mkdir(parents=True, exist_ok=True)
        (self.model / "blobs" / name).write_bytes(b"\0" * size)

    def test_nothing_on_disk_means_to_be_downloaded(self):
        self.assertFalse(transcriber.is_downloaded("small"))
        self.assertEqual(transcriber.download_progress("small"), 0.0)

    def test_the_gauge_follows_the_bytes_received(self):
        self.blob("model.bin.incomplete", 1_000_000)
        with mock.patch.dict(transcriber.MODEL_BYTES, {"small": 4_000_000}):
            self.assertAlmostEqual(transcriber.download_progress("small"), 0.25)

    def test_the_gauge_never_claims_to_be_done_early(self):
        self.blob("model.bin", 9_000_000)
        with mock.patch.dict(transcriber.MODEL_BYTES, {"small": 4_000_000}):
            self.assertLess(transcriber.download_progress("small"), 1.0)

    def test_a_snapshot_with_its_weights_is_downloaded(self):
        snapshot = self.model / "snapshots" / "abc123"
        snapshot.mkdir(parents=True)
        (snapshot / "model.bin").write_bytes(b"")
        self.assertTrue(transcriber.is_downloaded("small"))

    def test_the_english_variants_have_their_own_repository(self):
        self.assertTrue(
            str(transcriber._model_dir("small.en")).endswith("models--Systran--faster-whisper-small.en")
        )

    def test_a_local_model_needs_no_download(self):
        self.assertTrue(transcriber.is_downloaded(self.cache.name))

    def test_an_unknown_model_has_no_gauge(self):
        self.assertIsNone(transcriber.download_progress("my-own-model"))

    def test_the_download_goes_where_the_gauge_can_see_it(self):
        """Xet writes the file at the very end: plain HTTP lets it grow on disk."""
        fake = type(sys)("faster_whisper")
        fake.WhisperModel = lambda *args, **kwargs: object()
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HF_HUB_DISABLE_XET", None)
            Transcriber(settings()).load()
            self.assertEqual(os.environ["HF_HUB_DISABLE_XET"], "1")

    @requires_numpy
    def test_the_model_runs_once_as_soon_as_it_is_loaded(self):
        """The first sentence dictated does not pay for the first pass."""
        model = mock.Mock()
        model.transcribe.return_value = (iter([Segment("Sous-titrage FR")]), None)
        fake = type(sys)("faster_whisper")
        fake.WhisperModel = lambda *args, **kwargs: model
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}):
            Transcriber(settings()).load()
        model.transcribe.assert_called_once()
        audio = model.transcribe.call_args.args[0]
        self.assertEqual(len(audio), transcriber.WARM_UP_SAMPLES)
        self.assertFalse(model.transcribe.call_args.kwargs["vad_filter"])

    def test_a_failed_warm_up_does_not_fail_the_load(self):
        fake = type(sys)("faster_whisper")
        fake.WhisperModel = lambda *args, **kwargs: object()
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}):
            model = Transcriber(settings())
            model.load()
        self.assertTrue(model.is_loaded)
        self.assertIsNone(model.error)

    def test_a_choice_of_the_user_about_xet_is_kept(self):
        fake = type(sys)("faster_whisper")
        fake.WhisperModel = lambda *args, **kwargs: object()
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.dict(os.environ, {"HF_HUB_DISABLE_XET": "0"}):
            Transcriber(settings()).load()
            self.assertEqual(os.environ["HF_HUB_DISABLE_XET"], "0")


if __name__ == "__main__":
    unittest.main()
