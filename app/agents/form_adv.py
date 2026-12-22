"""Reads the Yes/No answers of Form ADV Part 1A, Item 11 (Disclosure Information).

SEC PDFs draw each radio button as one of two fixed images, which text extraction drops.
This finds those images by their exact bytes and pairs them with the printed questions by
position. No LLM and no image recognition: a mark that is not an exact match, a missing
question or an unexpected layout is a problem for a person, never a guess.
"""

import hashlib
import io
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from pypdf import PageObject, PdfReader
from pypdf.generic import ContentStream, StreamObject

TICKED = "d986fdf82b25ebbadd6bc381dfee820f832802795382581b159b91a5a31df575"
EMPTY = "8e54ea1bbd51c427c94761413a244445dade43e91549b35e4d03d2d8421cc49e"

# Every Item 11 question in form order, and how its printed line starts.
QUESTIONS: tuple[tuple[str, str], ...] = (
    ("11", "Do any of the events below involve you"),
    ("11.A(1)", "(1)"), ("11.A(2)", "(2)"),
    ("11.B(1)", "(1)"), ("11.B(2)", "(2)"),
    ("11.C(1)", "(1)"), ("11.C(2)", "(2)"), ("11.C(3)", "(3)"), ("11.C(4)", "(4)"), ("11.C(5)", "(5)"),
    ("11.D(1)", "(1)"), ("11.D(2)", "(2)"), ("11.D(3)", "(3)"), ("11.D(4)", "(4)"), ("11.D(5)", "(5)"),
    ("11.E(1)", "(1)"), ("11.E(2)", "(2)"), ("11.E(3)", "(3)"), ("11.E(4)", "(4)"),
    ("11.F", "F."), ("11.G", "G."),
    ("11.H(1)(a)", "(a)"), ("11.H(1)(b)", "(b)"), ("11.H(1)(c)", "(c)"), ("11.H(2)", "(2)"),
)
_START, _END = "Item 11 Disclosure Information", "Item 12 Small Businesses"
_ROW_REACH = 14.0  # a mark sits up to this many points below its question's first line

Matrix = tuple[float, float, float, float, float, float]


@dataclass(frozen=True)
class Item11:
    present: bool
    answers: dict[str, str] = field(default_factory=dict)  # question -> "yes" | "no"
    problem: str | None = None


@dataclass(frozen=True)
class _Mark:
    x: float
    y: float
    kind: str  # "text" | "image"
    value: str


class _Unreadable(Exception):
    pass


def read_item_11(pdf: bytes, text: str) -> Item11:
    if not re.search(r"do\s+any\s+of\s+the\s+events\s+below\s+involve\s+you", text, re.IGNORECASE):
        return Item11(present=False)
    try:
        rows = _collect(PdfReader(io.BytesIO(pdf)))
    except _Unreadable as exc:
        return Item11(True, problem=str(exc))
    except Exception as exc:  # odd PDFs raise many types from pypdf
        return Item11(True, problem=f"the page drawing could not be read ({type(exc).__name__})")

    # A "yes" that was read is reported even if the rest is unusable.
    if len(rows) != len(QUESTIONS):
        partial = {f"row {i}": a for i, (_, a) in enumerate(rows, 1) if a == "yes"}
        return Item11(True, partial, f"found {len(rows)} of {len(QUESTIONS)} answers")
    answers, problems = {}, []
    for (name, opening), (line, answer) in zip(QUESTIONS, rows):
        if not _squash(line).startswith(_squash(opening)):
            problems.append(f"{name} is not where the form should have it")
        elif answer is None:
            problems.append(f"{name} has no single readable answer")
        if answer:
            answers[name] = answer
    return Item11(True, answers, "; ".join(problems) or None)


def _collect(reader: PdfReader) -> list[tuple[str, str | None]]:
    """(question line, answer) from top to bottom of Item 11, across pages."""
    found: dict[float, tuple[str, str | None]] = {}
    started = False
    for page in reader.pages:
        if not _may_contain_item_11(page):
            continue
        marks = list(_walk(page))
        lines = _lines(marks)
        starts = [y for y, line in lines if _squash(line).startswith(_squash(_START))]
        if not starts:
            continue
        if len(starts) > 1:
            raise _Unreadable("the Item 11 heading appears more than once on a page")
        started = True
        top = starts[0]
        ends = [y for y, line in lines if y < top and _squash(line).startswith(_squash(_END))]
        bottom = max(ends, default=float("-inf"))
        left, low, right, high = (float(v) for v in page.mediabox)
        images = [
            m for m in marks
            if m.kind == "image" and bottom < m.y < top and left <= m.x <= right and low <= m.y <= high
        ]
        if not images:  # e.g. only the heading fits at the foot of this page
            if ends:
                return [found[k] for k in sorted(found)]
            continue
        yes_x, no_x = _columns(marks, top, bottom)

        rows: dict[float, list[_Mark]] = {}
        for m in images:
            rows.setdefault(round(m.y, 1), []).append(m)
        for y, row in rows.items():
            line = next((t for ly, t in sorted(lines) if -2 <= ly - y <= _ROW_REACH), "")
            # Distance from the heading identifies a row that two pages both show.
            key = round(top - y)
            entry = (line, _answer(row, yes_x, no_x))
            if found.setdefault(key, entry) != entry:
                raise _Unreadable("two pages show different answers for one question")
        if ends:
            return [found[k] for k in sorted(found)]
    raise _Unreadable("the end of Item 11 was not found" if started else "the Item 11 heading was not found")


def _answer(row: list[_Mark], yes_x: float, no_x: float) -> str | None:
    row = sorted(row, key=lambda m: m.x)
    if len(row) != 2 or abs(row[0].x - yes_x) > 15 or abs(row[1].x - no_x) > 15:
        return None
    return {(TICKED, EMPTY): "yes", (EMPTY, TICKED): "no"}.get((row[0].value, row[1].value))


def _columns(marks: list[_Mark], top: float, bottom: float) -> tuple[float, float]:
    """Where this form prints its Yes and No headers; every header must agree."""
    def column(word: str) -> float:
        xs = [m.x for m in marks if m.kind == "text" and bottom < m.y < top and m.value.strip() == word]
        if not xs or max(xs) - min(xs) > 5:
            raise _Unreadable(f"the {word} column was not found")
        return xs[0]

    yes, no = column("Yes"), column("No")
    if not yes < no:
        raise _Unreadable("the Yes and No columns are not in the expected order")
    return yes, no


def _lines(marks: list[_Mark]) -> list[tuple[float, str]]:
    rows: dict[float, list[_Mark]] = {}
    for m in marks:
        if m.kind == "text":
            rows.setdefault(round(m.y, 1), []).append(m)
    return [(y, "".join(m.value for m in sorted(row, key=lambda m: m.x))) for y, row in rows.items()]


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s).casefold()


def _may_contain_item_11(page: PageObject) -> bool:
    """Cheap byte check, so long filings do not pay to interpret every page."""
    streams = [page.get_contents()]
    streams += [x.get_object() for x in _xobjects(page).values()]
    return any(b"Disclosure" in s.get_data() for s in streams if s is not None and s.get("/Subtype") != "/Image")


def _xobjects(holder: dict) -> dict:
    resources = holder.get("/Resources")
    found = resources.get_object().get("/XObject") if resources is not None else None
    return found.get_object() if found is not None else {}


def _walk(page: PageObject) -> Iterator[_Mark]:
    contents = page.get_contents()
    if contents is not None:
        yield from _draw(contents, _xobjects(page), (1, 0, 0, 1, 0, 0), 0)


def _draw(stream: StreamObject, xobjects: dict, ctm: Matrix, depth: int) -> Iterator[_Mark]:
    """Interpret just enough of the drawing language to know where text and images land."""
    if depth > 5:
        raise _Unreadable("the page drawing is nested too deeply")
    stack: list[Matrix] = []
    tm: Matrix = (1, 0, 0, 1, 0, 0)
    for args, op in ContentStream(stream, None).operations:
        match op:
            case b"q":
                stack.append(ctm)
            case b"Q":
                ctm = stack.pop()
            case b"cm":
                ctm = _multiply(tuple(map(float, args)), ctm)
            case b"BT":
                tm = (1, 0, 0, 1, 0, 0)
            case b"Td":
                tm = _multiply((1, 0, 0, 1, float(args[0]), float(args[1])), tm)
            case b"Tj":
                at = _multiply(tm, ctm)
                raw = args[0]
                yield _Mark(at[4], at[5], "text", raw.decode("latin-1") if isinstance(raw, bytes) else str(raw))
            case b"Tm" | b"TD" | b"T*" | b"TJ" | b"'" | b'"':
                raise _Unreadable("this PDF was not produced by the SEC's form printer")
            case b"Do":
                target = xobjects[args[0]].get_object()
                if target["/Subtype"] == "/Image":
                    digest = hashlib.sha256(target._data).hexdigest()
                    # The images' lower-left corner; flipped or mirrored drawings are not trusted.
                    if ctm[0] <= 0 or ctm[3] <= 0 or ctm[1] or ctm[2]:
                        digest = "transformed"
                    yield _Mark(ctm[4], ctm[5], "image", digest)
                else:
                    matrix = tuple(map(float, target.get("/Matrix", (1, 0, 0, 1, 0, 0))))
                    yield from _draw(target, _xobjects(target), _multiply(matrix, ctm), depth + 1)


def _multiply(a: Matrix, b: Matrix) -> Matrix:
    return (
        a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
        a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
        a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5],
    )
