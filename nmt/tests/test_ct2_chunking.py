"""python -m pytest nmt/tests/test_ct2_chunking.py  (or run directly)"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from indic_translate_stream.ct2_server.chunking import chunk, join, split_sentences  # noqa: E402


def test_split_on_danda_and_marks():
    text = "मैं घर जा रहा हूँ। तुम कहाँ हो? ठीक है! फिर मिलेंगे."
    assert split_sentences(text) == ["मैं घर जा रहा हूँ।", "तुम कहाँ हो?", "ठीक है!", "फिर मिलेंगे."]


def test_danda_without_space_and_decimal_kept():
    assert split_sentences("बिल 2.5 हजार है।फिर देखेंगे") == ["बिल 2.5 हजार है।", "फिर देखेंगे"]


def test_no_punctuation_is_one_chunk():
    assert chunk("बस अभी आई नहीं है और मैं इंतजार कर रहा हूँ") == ["बस अभी आई नहीं है और मैं इंतजार कर रहा हूँ"]


def test_short_pieces_merge():
    assert chunk("हाँ। मैं कल सुबह दफ्तर जाऊँगा। ठीक।") == ["हाँ। मैं कल सुबह दफ्तर जाऊँगा। ठीक।"]


def test_long_run_cut_at_words():
    text = " ".join(["शब्द"] * 250)
    pieces = chunk(text, max_words=100)
    assert [len(p.split()) for p in pieces] == [100, 100, 50]


def test_each_sentence_own_chunk():
    text = "पाइपलाइन में मरम्मत चल रही है। शाम तक पानी आने की उम्मीद है। बच्चों को पानी बचाने को कहा।"
    assert len(chunk(text)) == 3


def test_join_spaces_and_skips_empty():
    assert join(["Hello.", " ", "How are you? "]) == "Hello. How are you?"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
