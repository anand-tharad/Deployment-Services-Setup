"""python -m pytest nmt/tests/test_ct2_chunking.py  (or run directly)"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from indic_translate_stream.ct2_server.chunking import chunk, join, split_long_sentence, split_sentences  # noqa: E402


def test_split_on_danda_pipe_and_marks():
    text = "मैं घर जा रहा हूँ। तुम कहाँ हो? ठीक है! फिर मिलेंगे. आगे देखो | बस"
    assert split_sentences(text) == ["मैं घर जा रहा हूँ।", "तुम कहाँ हो?", "ठीक है!", "फिर मिलेंगे.", "आगे देखो |", "बस"]


def test_danda_without_space_and_decimal_kept():
    assert split_sentences("बिल 2.5 हजार है।फिर देखेंगे") == ["बिल 2.5 हजार है।", "फिर देखेंगे"]


def test_short_sentence_not_split_at_clauses():
    assert chunk("बस अभी आई नहीं है और मैं इंतजार कर रहा हूँ") == ["बस अभी आई नहीं है और मैं इंतजार कर रहा हूँ"]


def test_short_pieces_merge():
    assert chunk("हाँ। मैं कल सुबह दफ्तर जाऊँगा। ठीक।") == ["हाँ। मैं कल सुबह दफ्तर जाऊँगा। ठीक।"]


def test_long_run_on_split_at_clause_ends():
    text = ("घुटने में बहुत दर्द हो रहा है आजकल पहले नहीं होता था टेन ईयर्स से डायबिटिक पेशेंट है "
            "और सीढ़ी चढ़ने में दिक्कत होती है और रात को नींद भी नहीं आती है दवाई ले रहे हैं")
    assert chunk(text) == ["घुटने में बहुत दर्द हो रहा है", "आजकल पहले नहीं होता था",
                           "टेन ईयर्स से डायबिटिक पेशेंट है", "और सीढ़ी चढ़ने में दिक्कत होती है",
                           "और रात को नींद भी नहीं आती है", "दवाई ले रहे हैं"]


def test_no_split_when_clause_continues():
    text = "मुझे लगता है कि " + " ".join(["दर्द"] * 40) + " बढ़ रहा है ना " + " ".join(["रोज़"] * 10)
    assert all(not p.startswith(("कि ", "ना ")) for p in split_long_sentence(text))


def test_long_clause_split_before_conjunction():
    text = " ".join(["दर्द"] * 30) + " और " + " ".join(["सूजन"] * 30) + " लेकिन " + " ".join(["बुखार"] * 5)
    pieces = split_long_sentence(text)
    assert pieces[1].startswith("और ") and pieces[2].startswith("लेकिन ")


def test_long_run_cut_at_words():
    text = " ".join(["शब्द"] * 250)
    assert [len(p.split()) for p in chunk(text, max_words=100)] == [100, 100, 50]


def test_each_sentence_own_chunk():
    text = "पाइपलाइन में मरम्मत चल रही है। शाम तक पानी आने की उम्मीद है। बच्चों को पानी बचाने को कहा।"
    assert len(chunk(text)) == 3


def test_join_ends_sentences_fixes_spaces_and_quotes():
    assert join(["Hello", " ", '"It stays high.', "How are you?", "stairs.The pain"]) == \
        "Hello. It stays high. How are you? stairs. The pain."
    assert join(['"Quoted" word']) == '"Quoted" word'
    assert join(["Only one"]) == "Only one"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
