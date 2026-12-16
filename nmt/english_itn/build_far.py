# SPDX-License-Identifier: Apache-2.0
"""Build the English ITN grammar for final translations: numbers only.

Classes: cardinal, decimal, money, measure, date (NeMo English ITN, cased input).
Left out on purpose: time (reads "BP one forty over ninety" as 01:40), whitelist
(no -> NO, doctor -> dr.), electronic (at -> @), ordinal (first -> 1st), telephone.
Measure drops hour/minute/second units, so durations stay written out.
Rationale: nmt/README.md (English ITN).

Runs at image build time, needs nemo_text_processing and pynini:
    python build_far.py /app/english_itn/english_itn.far
"""

import sys

import pynini
from pynini.lib import pynutil

from nemo_text_processing.inverse_text_normalization.en.taggers.cardinal import CardinalFst
from nemo_text_processing.inverse_text_normalization.en.taggers.date import DateFst
from nemo_text_processing.inverse_text_normalization.en.taggers.decimal import DecimalFst
from nemo_text_processing.inverse_text_normalization.en.taggers.measure import MeasureFst
from nemo_text_processing.inverse_text_normalization.en.taggers.money import MoneyFst
from nemo_text_processing.inverse_text_normalization.en.taggers.ordinal import OrdinalFst
from nemo_text_processing.inverse_text_normalization.en.taggers.punctuation import PunctuationFst
from nemo_text_processing.inverse_text_normalization.en.taggers.word import WordFst
from nemo_text_processing.inverse_text_normalization.en.verbalizers.verbalize_final import VerbalizeFinalFst
from nemo_text_processing.text_normalization.en.graph_utils import (
    INPUT_CASED,
    NEMO_SIGMA,
    delete_extra_space,
    delete_space,
)

TIME_UNITS = ["hour", "minute", "second", "Hour", "Minute", "Second"]


def classify_fst():
    case = INPUT_CASED
    cardinal = CardinalFst(input_case=case)
    decimal = DecimalFst(cardinal, input_case=case)
    ordinal = OrdinalFst(cardinal, input_case=case)  # only inside dates ("the fifteenth of january")
    measure = MeasureFst(cardinal=cardinal, decimal=decimal, input_case=case).fst
    no_time_unit = pynini.difference(NEMO_SIGMA, NEMO_SIGMA + pynini.union(*TIME_UNITS) + NEMO_SIGMA)
    measure = no_time_unit.optimize() @ measure

    classify = (
        pynutil.add_weight(DateFst(ordinal=ordinal, input_case=case).fst, 1.09)
        | pynutil.add_weight(decimal.fst, 1.1)
        | pynutil.add_weight(measure, 1.1)
        | pynutil.add_weight(cardinal.fst, 1.1)
        | pynutil.add_weight(MoneyFst(cardinal=cardinal, decimal=decimal, input_case=case).fst, 1.1)
        | pynutil.add_weight(WordFst().fst, 100)
    )
    punct = pynutil.insert("tokens { ") + pynutil.add_weight(PunctuationFst().fst, weight=1.1) + pynutil.insert(" }")
    token = pynutil.insert("tokens { ") + classify + pynutil.insert(" }")
    token_plus_punct = pynini.closure(punct + pynutil.insert(" ")) + token + pynini.closure(pynutil.insert(" ") + punct)
    graph = token_plus_punct + pynini.closure(delete_extra_space + token_plus_punct)
    return (delete_space + graph + delete_space).optimize()


def main(out_path):
    with pynini.Far(out_path, mode="w") as far:
        far["classify"] = classify_fst()
        far["verbalize"] = VerbalizeFinalFst().fst.optimize()
    print(f"wrote {out_path}")


if __name__ == "__main__":
    main(sys.argv[1])
