"""The risk score gauge in templates/_viz.html hard-codes where each risk level starts.
These tests fail if the levels in webapp/risk.py change without the gauge being updated."""
import math
import re
from pathlib import Path

from tremor.webapp import risk

VIZ = (Path(__file__).resolve().parent.parent / "tremor" / "templates" / "_viz.html").read_text()


def score_at(vol: float) -> int:
    x = math.log(vol / risk.SCORE_LOW_VOL) / math.log(risk.SCORE_HIGH_VOL / risk.SCORE_LOW_VOL)
    return int(round(100 * min(1.0, max(0.0, x))))


def test_gauge_band_edges_match_the_risk_levels():
    edges = [int(v) for v in re.search(r"set edges = \[([\d, ]+)\]", VIZ).group(1).split(",")]
    expected = [0] + [score_at(bound) for bound, _ in risk.LEVELS[:-1]] + [100]
    assert edges == expected


def test_gauge_level_names_match_the_risk_levels():
    names = re.findall(r'"([A-Z][a-z ]+)": (\d)', re.search(r"set LEVEL_STEP = \{(.*?)\}", VIZ).group(1))
    assert [n for n, _ in names] == [label for _, label in risk.LEVELS]
    assert [int(i) for _, i in names] == list(range(1, len(risk.LEVELS) + 1))
