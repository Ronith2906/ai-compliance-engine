"""Item 11 tick marks. The two images in fixtures/ are the genuine ones SEC PDFs use."""

from pathlib import Path

import pytest

from app.agents.form_adv import QUESTIONS, read_item_11
from app.agents.types import WorkerInput
from app.agents.workers import DisciplinaryWorker

FIXTURES = Path(__file__).parent / "fixtures"
TEXT = "Do any of the events below involve you or any of your supervised persons?"
TICK, NONE = "/T", "/E"


def build(yes=(), *, rows=None, split=13, end=True, marks=(TICK, NONE), headers=("Yes", "No"), extra=""):
    """A two-page Item 11. Like the real form, page two redraws page one's text off-page."""
    rows = QUESTIONS if rows is None else rows
    height = 1000

    def text(x, y, s):
        s = s.replace("(", r"\(").replace(")", r"\)")
        return f"BT /F 10 Tf {x} {y} Td ({s}) Tj ET\n"

    def page(shift, visible):
        body = text(20, 960 + shift, "Item 11 Disclosure Information")
        body += text(500, 940 + shift, headers[0]) + text(530, 940 + shift, headers[1])
        for i, (name, opening) in enumerate(rows):
            y = 920 - 40 * i + shift
            body += text(20, y, f"{opening} question")
            if i in visible:
                left, right = marks if name in yes else marks[::-1]
                for x, image in ((500, left), (530, right)):
                    if image:
                        body += f"q 13 0 0 16 {x} {y - 5} cm {image} Do Q\n"
        if end and visible.stop >= len(rows):
            body += text(20, 920 - 40 * len(rows) + shift, "Item 12 Small Businesses")
        return (body + extra).encode()

    pages = [page(0, range(0, split)), page(40 * split, range(split, len(rows)))]
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[6 0 R 8 0 R]/Count 2>>"]
    objects.append(b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")
    for name in ("ticked", "empty"):
        jpg = (FIXTURES / f"{name}.jpg").read_bytes()
        objects.append(
            b"<</Type/XObject/Subtype/Image/Width 17/Height 21/ColorSpace/DeviceRGB/BitsPerComponent 8"
            b"/Filter/DCTDecode/Length %d>>stream\n%s\nendstream" % (len(jpg), jpg)
        )
    for i, body in enumerate(pages):
        objects.append(
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 %d]/Contents %d 0 R"
            b"/Resources<</Font<</F 3 0 R>>/XObject<</T 4 0 R/E 5 0 R>>>>>>" % (height, 7 + 2 * i)
        )
        objects.append(b"<</Length %d>>stream\n%s\nendstream" % (len(body), body))
    out, offsets = b"%PDF-1.4\n", []
    for n, o in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj%s\nendobj\n" % (n, o)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, xref)


def yes_in(result):
    return {q for q, a in result.answers.items() if a == "yes"}


def test_reads_all_answers_across_pages():
    clean = read_item_11(build(), TEXT)
    assert clean.problem is None and len(clean.answers) == 25 and yes_in(clean) == set()
    for name, _ in QUESTIONS:  # each question on its own, so none can be off by one
        r = read_item_11(build({name}), TEXT)
        assert r.problem is None and yes_in(r) == {name}


@pytest.mark.parametrize("options", [
    {"rows": QUESTIONS[:-1]}, {"rows": QUESTIONS[:5] + QUESTIONS[6:] + (("x", "(9)"),)},
    {"end": False}, {"marks": (TICK, TICK)}, {"marks": (NONE, NONE)}, {"marks": (TICK, None)},
    {"headers": ("No", "Yes")}, {"headers": ("Yes", "Maybe")},
    {"extra": "1 0 0 1 0 0 Tm\n"},
])
def test_anything_unexpected_is_a_problem_not_an_answer(options):
    assert read_item_11(build(**options), TEXT).problem


def test_an_unknown_mark_image_is_not_guessed():
    pdf = build().replace((FIXTURES / "ticked.jpg").read_bytes()[-20:], b"\x00" * 20)
    assert read_item_11(pdf, TEXT).problem


def test_damaged_and_unrelated_pdfs():
    assert read_item_11(b"%PDF-1.4 junk", TEXT).problem
    assert read_item_11(b"%PDF-1.4 junk", "a brochure").present is False


def check(pdf, text, claim=None):
    figures = {"disciplinary_event": claim} if claim else {}
    r = DisciplinaryWorker().run(WorkerInput("form_adv", figures, {}, text, pdf))
    return r.facts.get("disciplinary_event_disclosed"), [f.item for f in r.findings if f.status == "not_checked"]


NO_CLAIM = {"value": False, "quote": "There are no disciplinary events."}
YES_CLAIM = {"value": True, "quote": "The SEC fined the firm."}


def test_worker_decision():
    assert check(build(), TEXT) == (False, [])
    assert check(build({"11.C(2)"}), TEXT) == (True, [])
    # The model cannot talk a ticked Yes away, and an event it found is not dropped.
    assert check(build({"11.C(2)"}), TEXT, NO_CLAIM) == (True, [])
    assert check(build(), TEXT, YES_CLAIM) == (True, [])
    # Unreadable marks: a clean claim is not enough, and a Yes that was read still counts.
    broken = {"rows": QUESTIONS[:-1]}
    assert check(build(**broken), TEXT, NO_CLAIM) == (None, ["Form ADV Item 11"])
    assert check(build({"11.C(2)"}, **broken), TEXT) == (True, ["Form ADV Item 11"])


def test_worker_on_a_brochure_without_item_11():
    assert check(b"", "text", NO_CLAIM) == (False, [])
    assert check(b"", "text", YES_CLAIM) == (True, [])
    for claim in (None, {"value": False, "quote": "Disciplinary Information"},
                  {"value": False, "quote": 'pled guilty or nolo contendere ("no contest")'},
                  {"value": False, "quote": "Are there no events?"}):
        assert check(b"", "text", claim) == (None, ["disciplinary history"])
