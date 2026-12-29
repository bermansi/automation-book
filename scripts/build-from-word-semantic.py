#!/usr/bin/env python3
"""Build the public Hebrew course book from the canonical Word structure.

Unlike the legacy importer, this importer does not use Pandoc block numbers.
It reads the Word numbering/heading structure, inserts temporary semantic
markers, converts with Pandoc, and splits questions at those markers.
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import re
import shutil
import sys
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from bs4 import BeautifulSoup, NavigableString, Tag
from lxml import etree


SCRIPT_DIR = Path(__file__).resolve().parent
LEGACY_PATH = SCRIPT_DIR / "build-from-word-pandoc.py"
legacy_spec = importlib.util.spec_from_file_location("automation_legacy_builder", LEGACY_PATH)
if legacy_spec is None or legacy_spec.loader is None:  # pragma: no cover
    raise SystemExit(f"Could not load shared build helpers from {LEGACY_PATH}")
legacy = importlib.util.module_from_spec(legacy_spec)
sys.modules[legacy_spec.name] = legacy
legacy_spec.loader.exec_module(legacy)

# The current Word stores the final ultrasonic wiring answer as floating Word
# artwork, which Pandoc does not expose.  Keep the verified flattened figure as
# a stable build asset, exactly like the other established Word-only diagrams.
if not any(item.key == "5-2-c" for item in legacy.WORD_VISUALS):
    legacy.WORD_VISUALS.append(
        legacy.WordVisualSpec(
            "5-2-c",
            "word-fixed-5-2-c.png",
            [],
            "חיבור חיישן אולטרסוני לבקר ארדואינו",
        )
    )


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML = "http://www.w3.org/XML/1998/namespace"
NS = {"w": W}
HEBREW_RE = re.compile(r"[\u0590-\u05FF]")
CHAPTER_RE = re.compile(r"^פרק\s+([1-9]\d*)\b\s*(.*)$")
MANUAL_QUESTION_RE = re.compile(r"^(\d+\.\d+\.\d+[א-ת]?)(?:(?:[.)]\s*|\s+)(.*))?$")
CHAPTER4_SECTION_RE = re.compile(r"^(4\.\d+)\s+(.+)$")
CHAPTER4_QUESTION_RE = re.compile(r"^(\d+)[.)]\s+(.+)$")
CHAPTER5_EXAM_RE = re.compile(r"^5\.\d+\s+(.+)$")
CONTROLLER_TEXT_QUESTION_RE = re.compile(r"^\d+[.)]\s*")
MARKER_RE = re.compile(r"\[\[AB(?:CHAPTER|SECTION|QUESTION|PART|SOLUTION):[^\]]+\]\]")
LIST_FORMAT_MARKER = "[[ABLISTFMT:hebrew]]"

EXCLUDED_PUBLIC_SECTIONS = {"4.8"}

REGULAR_VISUALS: Dict[str, Sequence[str]] = {
    "1.1.3": ("1-1-3-solution",),
    "1.7.4": ("1-7-4",),
    "2.1.1": ("2-1-1-karnaugh",),
    "2.1.2": ("2-1-2-karnaugh",),
    "2.2.1": (
        "2-2-1-fill-karnaugh",
        "2-2-1-drain-karnaugh",
        "2-2-1-light-karnaugh",
    ),
    "2.2.2": ("2-2-2-karnaugh",),
    "2.2.3": ("2-2-3-karnaugh",),
}

PART_VISUALS: Dict[Tuple[str, str], Sequence[str]] = {
    ("1.7.1", "ד"): ("1-7-1-d",),
    ("1.7.2", "ד"): ("1-7-2-d",),
    ("1.7.3", "ב"): ("1-7-3-b",),
    ("1.7.5", "ג"): ("1-7-5-c",),
    ("5.1.2", "א"): ("5-2-a",),
    ("5.1.2", "ג"): ("5-2-c",),
    ("5.1.3", "ג"): ("5-3-c",),
    ("5.1.5", "ג"): ("5-5-button", "5-5-circuit"),
}


@dataclass
class ParagraphRecord:
    paragraph_index: int
    body_index: int
    element: etree._Element
    text: str
    style: str
    num_id: Optional[str]
    level: Optional[int]
    chapter: Optional[str] = None


@dataclass
class SectionRecord:
    id: str
    chapter: str
    title: str
    paragraph_index: int
    marker: str


@dataclass
class PartRecord:
    label: str
    title: str
    paragraph_index: int
    solution_index: int
    marker: str
    solution_marker: str


@dataclass
class QuestionRecord:
    id: str
    chapter: str
    section: str
    title: str
    paragraph_index: int
    marker: str
    end_marker: Optional[str] = None
    solution_index: Optional[int] = None
    solution_marker: Optional[str] = None
    parts: List[PartRecord] = field(default_factory=list)
    part_label_scheme: Optional[str] = None
    part_labels: List[str] = field(default_factory=list)
    solution_part_layout: Optional[str] = None
    draft: bool = False


@dataclass
class Structure:
    chapters: List[dict]
    sections: List[SectionRecord]
    questions: List[QuestionRecord]
    draft_question_ids: List[str]


def qn(local: str) -> str:
    return f"{{{W}}}{local}"


def word_text(element: etree._Element) -> str:
    text = "".join(node.text or "" for node in element.findall(".//w:t", NS))
    text = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def paragraph_properties(element: etree._Element) -> Tuple[str, Optional[str], Optional[int]]:
    properties = element.find("w:pPr", NS)
    if properties is None:
        return "", None, None
    style_node = properties.find("w:pStyle", NS)
    style = style_node.get(qn("val"), "") if style_node is not None else ""
    numbering = properties.find("w:numPr", NS)
    if numbering is None:
        return style, None, None
    num_node = numbering.find("w:numId", NS)
    level_node = numbering.find("w:ilvl", NS)
    num_id = num_node.get(qn("val")) if num_node is not None else None
    level = int(level_node.get(qn("val"), "0")) if level_node is not None else 0
    return style, num_id, level


def add_prefix(paragraph: etree._Element, marker: str) -> None:
    # Marker paragraphs must become independent Pandoc blocks.  Otherwise Word
    # list items can be wrapped in one large <ol>, making separate questions
    # share the same top-level HTML boundary.  This only changes the temporary
    # DOCX used during the build; the manager's source file is never modified.
    properties = paragraph.find("w:pPr", NS)
    numbering = properties.find("w:numPr", NS) if properties is not None else None
    if numbering is not None:
        properties.remove(numbering)
    text_node = paragraph.find(".//w:t", NS)
    if text_node is None:
        run = etree.Element(qn("r"))
        text_node = etree.SubElement(run, qn("t"))
        insert_at = 1 if properties is not None else 0
        paragraph.insert(insert_at, run)
    text_node.set(f"{{{XML}}}space", "preserve")
    text_node.text = marker + (text_node.text or "")


def add_list_format_marker(paragraph: etree._Element) -> None:
    """Mark a Hebrew Word list without changing its numbering properties."""
    text_node = paragraph.find(".//w:t", NS)
    if text_node is None:
        return
    text_node.set(f"{{{XML}}}space", "preserve")
    text_node.text = LIST_FORMAT_MARKER + (text_node.text or "")


def word_numbering_formats(archive: zipfile.ZipFile) -> Dict[Tuple[str, int], str]:
    """Return Word numbering formats keyed by (numId, level)."""
    if "word/numbering.xml" not in archive.namelist():
        return {}
    numbering = etree.fromstring(archive.read("word/numbering.xml"))
    num_to_abstract = {
        node.get(qn("numId")): node.find("w:abstractNumId", NS).get(qn("val"))
        for node in numbering.findall("w:num", NS)
        if node.get(qn("numId")) is not None
        and node.find("w:abstractNumId", NS) is not None
    }
    formats: Dict[Tuple[str, int], str] = {}
    for abstract in numbering.findall("w:abstractNum", NS):
        abstract_id = abstract.get(qn("abstractNumId"))
        if abstract_id is None:
            continue
        for level in abstract.findall("w:lvl", NS):
            level_value = level.get(qn("ilvl"))
            format_node = level.find("w:numFmt", NS)
            if level_value is None or format_node is None:
                continue
            for num_id, mapped_abstract in num_to_abstract.items():
                if mapped_abstract == abstract_id:
                    formats[(num_id, int(level_value))] = format_node.get(qn("val"), "")
    return formats


def label_scheme(number_format: Optional[str]) -> Optional[str]:
    if number_format == "hebrew1":
        return "hebrew"
    if number_format in {"decimal", "decimalZero"}:
        return "numeric"
    return None


def sequential_labels(scheme: str, count: int) -> List[str]:
    if scheme == "hebrew":
        return [chr(ord("א") + index) for index in range(count)]
    if scheme == "numeric":
        return [str(index) for index in range(1, count + 1)]
    raise ValueError(f"Unsupported part-label scheme: {scheme}")


def source_part_label(
    record: ParagraphRecord,
    ordinal: int,
    numbering_formats: Dict[Tuple[str, int], str],
) -> str:
    scheme = label_scheme(numbering_formats.get((record.num_id, record.level)))
    if scheme is None:
        raise SystemExit(
            "Question parts must use either Hebrew letters or decimal numbers in Word; "
            f"could not read the format of: {record.text[:80]}"
        )
    return sequential_labels(scheme, ordinal)[-1]


def short_title(text: str, limit: int = 92) -> str:
    text = re.sub(r"^\d+(?:\.\d+)*(?:[א-ת])?[.)]?\s*", "", text).strip()
    if len(text) <= limit:
        return text
    clipped = text[:limit].rsplit(" ", 1)[0]
    return clipped.rstrip(" ,;:.-") + "…"


def established_titles() -> Tuple[Dict[str, str], Dict[Tuple[str, str], str], Dict[str, str]]:
    question_titles = {item.number: item.title for item in legacy.EXERCISES}
    part_titles: Dict[Tuple[str, str], str] = {}
    for grouped in legacy.GROUPED_EXERCISES:
        question_titles[grouped.number] = grouped.title
        for part in grouped.parts:
            part_titles[(grouped.number, part.label)] = part.title
    section_titles = {
        section["id"]: section["title"]
        for chapter in legacy.CHAPTERS
        for section in chapter["sections"]
    }
    return question_titles, part_titles, section_titles


TITLE_OVERRIDES, PART_TITLE_OVERRIDES, SECTION_TITLE_OVERRIDES = established_titles()


def source_part_title(question_id: str, label: str, ordinal: int, text: str) -> str:
    # Historical title/visual overrides were keyed by Hebrew labels.  Falling
    # back by position keeps them attached if a manager changes the Word list
    # for the same question from Hebrew letters to decimal numbers.
    hebrew_position = chr(ord("א") + ordinal - 1)
    return PART_TITLE_OVERRIDES.get(
        (question_id, label),
        PART_TITLE_OVERRIDES.get((question_id, hebrew_position), short_title(text, 74)),
    )


def solution_marker(text: str) -> bool:
    return legacy.is_solution_marker(text)


def find_part_question(
    records: Sequence[ParagraphRecord],
    lower: int,
    solution_index: int,
) -> Optional[ParagraphRecord]:
    for record in reversed(records[lower:solution_index]):
        text = record.text.strip()
        if record.level != 0 or not HEBREW_RE.search(text) or len(text) < 8:
            continue
        if solution_marker(text) or text.startswith("פרק "):
            continue
        return record
    return None


def explicit_part_labels(records: Sequence[ParagraphRecord]) -> Tuple[Optional[str], List[str]]:
    """Read answer headings typed directly in Word, such as א. or 1."""
    hebrew: List[str] = []
    numeric: List[str] = []
    for record in records:
        # Word can put several manually labelled parts in one paragraph,
        # separated by line breaks. Read those lines independently.
        pieces = []
        for node in record.element.iter():
            if node.tag == qn("t"):
                pieces.append(node.text or "")
            elif node.tag in {qn("br"), qn("cr")}:
                pieces.append("\n")
        for line in "".join(pieces).splitlines():
            text = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", line).strip()
            match = re.match(r"^([א-ת]|\d+)[.)]\s*", text)
            if not match:
                continue
            label = match.group(1)
            (numeric if label.isdigit() else hebrew).append(label)
    if hebrew and numeric:
        return "mixed", hebrew + numeric
    if hebrew:
        return "hebrew", hebrew
    if numeric:
        return "numeric", numeric
    return None, []


def configure_single_solution_parts(
    question: QuestionRecord,
    records: Sequence[ParagraphRecord],
    solution_index: int,
    end_index: int,
    numbering_formats: Dict[Tuple[str, int], str],
) -> None:
    """Discover a part list whose answers are collected in one solution block.

    The question's Word list determines both the label scheme and the number of
    parts.  Answers may be headed by explicit text (``א.``, ``1.``) or by a
    second Word list.  This metadata lets the HTML stage correct explicit
    labels without confusing lists inside an answer with new question parts.
    """

    question_groups: Dict[Tuple[str, int], List[ParagraphRecord]] = defaultdict(list)
    for record in records[question.paragraph_index + 1 : solution_index]:
        if record.num_id is None or record.level != 0:
            continue
        scheme = label_scheme(numbering_formats.get((record.num_id, record.level)))
        if scheme is not None:
            question_groups[(record.num_id, record.level)].append(record)

    candidates = [items for items in question_groups.values() if len(items) >= 2]
    # Include the solution marker itself: some Word questions begin their
    # collected solution with a heading such as "א. פתרון ...", which is both
    # the first answer label and the semantic solution boundary.
    answer_records = records[solution_index:end_index]
    explicit_scheme, explicit_labels = explicit_part_labels(answer_records)

    answer_groups: Dict[Tuple[str, int], List[ParagraphRecord]] = defaultdict(list)
    for record in answer_records:
        if record.num_id is None or record.level != 0:
            continue
        scheme = label_scheme(numbering_formats.get((record.num_id, record.level)))
        if scheme is not None:
            answer_groups[(record.num_id, record.level)].append(record)

    literal_scheme, literal_labels = explicit_part_labels(
        records[question.paragraph_index + 1:solution_index])
    if not candidates and literal_scheme in {"hebrew", "numeric"} and len(literal_labels) >= 2:
        count = len(literal_labels)
        # A mixed list can start with an actual Word list item and continue
        # with manually typed labels. Accept it only if the singleton is
        # before the literal labels, and they form the exact remaining sequence.
        if literal_labels == sequential_labels(literal_scheme, count + 1)[1:]:
            matching_first = [
                items[0] for items in question_groups.values()
                if len(items) == 1
                and label_scheme(numbering_formats.get((items[0].num_id, 0))) == literal_scheme
            ]
            if (len(matching_first) == 1
                    and matching_first[0].paragraph_index < next(
                        record.paragraph_index for record in records[question.paragraph_index + 1:solution_index]
                        if explicit_part_labels([record])[1])):
                literal_labels = sequential_labels(literal_scheme, count + 1)
                count += 1
        if literal_labels != sequential_labels(literal_scheme, count):
            raise SystemExit(f"Non-sequential question part labels in {question.id}: {literal_labels}")
        if explicit_scheme in {"hebrew", "numeric"} and explicit_labels == sequential_labels(explicit_scheme, count):
            question.part_label_scheme = literal_scheme
            question.part_labels = literal_labels
            question.solution_part_layout = "explicit"
            return
        for answer_items in answer_groups.values():
            if len(answer_items) != count:
                continue
            answer_scheme = label_scheme(numbering_formats.get((answer_items[0].num_id, 0)))
            if answer_scheme != literal_scheme:
                raise SystemExit(f"Word answer labels do not match question {question.id}; correct the private source.")
            question.part_label_scheme = literal_scheme
            question.part_labels = literal_labels
            question.solution_part_layout = "word-list"
            return

    # The real part list is normally the last repeated level-zero list before
    # the solution.  Require a complete answer mapping before recording it.
    for question_items in sorted(candidates, key=lambda items: items[-1].paragraph_index, reverse=True):
        count = len(question_items)
        scheme = label_scheme(
            numbering_formats.get((question_items[0].num_id, question_items[0].level))
        )
        if scheme is None:
            continue

        if explicit_scheme in {"hebrew", "numeric"}:
            if explicit_labels == sequential_labels(explicit_scheme, count):
                question.part_label_scheme = scheme
                question.part_labels = sequential_labels(scheme, count)
                question.solution_part_layout = "explicit"
                return

        if (explicit_scheme == scheme
                and explicit_labels == sequential_labels(scheme, count)[1:]
                and any(len(items) == 1 and label_scheme(numbering_formats.get((items[0].num_id, 0))) == scheme
                        for items in answer_groups.values())):
            question.part_label_scheme = scheme
            question.part_labels = sequential_labels(scheme, count)
            question.solution_part_layout = "explicit"
            return

        matching_answer_lists = []
        for answer_items in answer_groups.values():
            if len(answer_items) != count:
                continue
            answer_scheme = label_scheme(
                numbering_formats.get((answer_items[0].num_id, answer_items[0].level))
            )
            if answer_scheme == scheme:
                matching_answer_lists.append(answer_items)
            else:
                raise SystemExit(f"Word answer labels do not match question {question.id}; correct the private source.")
        if matching_answer_lists:
            question.part_label_scheme = scheme
            question.part_labels = sequential_labels(scheme, count)
            question.solution_part_layout = "word-list"
            return


def restore_state_space_arrays(records: Sequence[ParagraphRecord], questions: Sequence[QuestionRecord]) -> None:
    """Restore flattened state-space arrays in temporary conversion copies.

    The supplied equations use bracket delimiters with space-separated entries,
    rather than Word matrix objects. In section 1.4 the square A matrix fixes
    the state dimension. B and state vectors are columns; C and the vector
    multiplying the state in an output equation are rows. Existing real Word
    matrices are left intact. This does not change the private DOCX bytes.
    """
    m = "http://schemas.openxmlformats.org/officeDocument/2006/math"
    ns = {"m": m}
    tag = lambda name: f"{{{m}}}{name}"

    def cells(expression):
        groups = [[]]
        for child in expression:
            if child.tag == tag("r"):
                text = child.find(tag("t"))
                if text is not None and text.text and re.search(r"\s", text.text):
                    for chunk in re.split(r"(\s+)", text.text):
                        if not chunk:
                            continue
                        if chunk.isspace():
                            if groups[-1]:
                                groups.append([])
                        else:
                            run = copy.deepcopy(child)
                            run.find(tag("t")).text = chunk
                            groups[-1].append(run)
                    continue
            groups[-1].append(copy.deepcopy(child))
        return [group for group in groups if group]

    for question in questions:
        if question.section != "1.4":
            continue
        later = [q.paragraph_index for q in questions if q.paragraph_index > question.paragraph_index]
        upper = min(later) if later else len(records)
        delimiters = []
        for record in records[question.paragraph_index:upper]:
            for delimiter in record.element.findall(".//m:d", ns):
                beginning = delimiter.find("m:dPr/m:begChr", ns)
                expression = delimiter.find(tag("e"))
                if beginning is None or beginning.get(tag("val")) not in {"[", "|"} or expression is None:
                    continue
                if expression.find(".//m:m", ns) is not None:
                    continue
                groups = cells(expression)
                if len(groups) > 1:
                    delimiters.append((delimiter, expression, groups))
        square_sizes = [int(len(groups) ** .5) for _, _, groups in delimiters
                        if len(groups) >= 4 and int(len(groups) ** .5) ** 2 == len(groups)]
        if not square_sizes:
            continue
        dimension = max(square_sizes)
        for delimiter, expression, groups in delimiters:
            if len(groups) not in {dimension, dimension * dimension}:
                continue
            prefix = "".join("".join(sibling.itertext()) for sibling in list(delimiter.getparent())[:list(delimiter.getparent()).index(delimiter)])
            # Only a delimiter immediately after the output/C assignment is a
            # row vector. Later state vectors in that equation remain columns.
            row = bool(re.search(r"(?:C|Y|y(?:t)?|Vc(?:t)?)\s*=$", prefix.strip())) and not any(sibling.tag == tag("acc") for sibling in list(delimiter.getparent())[:list(delimiter.getparent()).index(delimiter)])
            columns = dimension if len(groups) == dimension * dimension or row else 1
            matrix = etree.Element(tag("m"))
            for start in range(0, len(groups), columns):
                matrix_row = etree.SubElement(matrix, tag("mr"))
                for group in groups[start:start + columns]:
                    entry = etree.SubElement(matrix_row, tag("e"))
                    entry.extend(group)
            for child in list(expression):
                expression.remove(child)
            expression.append(matrix)


def semantic_structure(source: Path, marked_output: Path) -> Structure:
    with zipfile.ZipFile(source, "r") as archive:
        numbering_formats = word_numbering_formats(archive)
        root = etree.fromstring(archive.read("word/document.xml"))
        body = root.find(qn("body"))
        if body is None:
            raise SystemExit("The Word file has no document body")

        fmt_spec = importlib.util.spec_from_file_location("book_word_format", SCRIPT_DIR / "word_format.py")
        fmt = importlib.util.module_from_spec(fmt_spec)
        fmt_spec.loader.exec_module(fmt)
        fmt.normalize(root)
        records: List[ParagraphRecord] = []
        paragraph_index = -1
        current_chapter: Optional[str] = None
        for body_index, element in enumerate(list(body)):
            if element.tag != qn("p"):
                continue
            paragraph_index += 1
            text = word_text(element)
            style, num_id, level = paragraph_properties(element)
            match = CHAPTER_RE.match(text)
            if style == "Heading1" and match:
                current_chapter = match.group(1)
            records.append(
                ParagraphRecord(
                    paragraph_index,
                    body_index,
                    element,
                    text,
                    style,
                    num_id,
                    level,
                    current_chapter,
                )
            )

        chapters: List[dict] = []
        sections: List[SectionRecord] = []
        questions: List[QuestionRecord] = []
        structural_num: Dict[str, str] = {}
        section_counter: Dict[str, int] = defaultdict(int)
        current_section: Dict[str, str] = {}
        question_counter: Dict[str, int] = defaultdict(int)
        chapter5_counter = 0
        seen_sections: set[str] = set()
        seen_questions: set[str] = set()
        chapter_markers: List[Tuple[int, str]] = []

        def add_section(section_id: str, chapter: str, title: str, record: ParagraphRecord) -> None:
            if section_id in seen_sections:
                return
            marker = f"[[ABSECTION:{section_id}]]"
            sections.append(
                SectionRecord(
                    section_id,
                    chapter,
                    short_title(title),
                    record.paragraph_index,
                    marker,
                )
            )
            seen_sections.add(section_id)
            add_prefix(record.element, marker)

        def add_question(question_id: str, chapter: str, section_id: str, title: str, record: ParagraphRecord) -> None:
            if question_id in seen_questions:
                raise SystemExit(f"Duplicate question number discovered in Word: {question_id}")
            marker = f"[[ABQUESTION:{question_id}]]"
            questions.append(
                QuestionRecord(
                    question_id,
                    chapter,
                    section_id,
                    "",
                    record.paragraph_index,
                    marker,
                )
            )
            seen_questions.add(question_id)
            add_prefix(record.element, marker)

        for record in records:
            text = record.text.strip()
            chapter_match = CHAPTER_RE.match(text)
            if record.style == "Heading1" and chapter_match:
                chapter = chapter_match.group(1)
                title = chapter_match.group(2).strip()
                marker = f"[[ABCHAPTER:{chapter}]]"
                chapter_markers.append((record.paragraph_index, marker))
                add_prefix(record.element, marker)
                chapters.append({"number": chapter, "title": title})
                continue

            chapter = record.chapter
            if chapter and chapter not in {"4", "5"}:
                explicit = MANUAL_QUESTION_RE.match(text)
                if explicit and explicit.group(1).startswith(chapter + "."):
                    question_id = explicit.group(1)
                    section_id = question_id.rsplit(".", 1)[0]
                    question_counter[section_id] = max(
                        question_counter[section_id],
                        int(re.match(r"\d+", question_id.rsplit(".", 1)[1]).group()),
                    )
                    add_question(question_id, chapter, section_id, explicit.group(2) or "", record)
                    continue

                # Standard structure for new chapters: Heading2 = subsection,
                # Heading3 = question. Existing Word multilevel lists remain supported.
                if record.style == "Heading2":
                    match = re.match(r"^(\d+\.\d+)\s+(.+)$", text)
                    if match and match.group(1).split(".")[0] != chapter:
                        raise SystemExit(f"Subsection does not belong to chapter {chapter}: {text}")
                    section_counter[chapter] += 1
                    section_id = match.group(1) if match else f"{chapter}.{section_counter[chapter]}"
                    section_counter[chapter] = int(section_id.split(".")[1])
                    current_section[chapter] = section_id
                    add_section(section_id, chapter, match.group(2) if match else text, record)
                    continue
                if record.style == "Heading3" and current_section.get(chapter):
                    section_id = current_section[chapter]
                    question_counter[section_id] += 1
                    add_question(f"{section_id}.{question_counter[section_id]}", chapter, section_id, text, record)
                    continue

                if chapter not in structural_num and record.level == 1 and record.num_id:
                    structural_num[chapter] = record.num_id
                if record.num_id != structural_num.get(chapter):
                    continue
                if record.level == 1:
                    section_counter[chapter] += 1
                    section_id = f"{chapter}.{section_counter[chapter]}"
                    current_section[chapter] = section_id
                    add_section(section_id, chapter, text, record)
                elif record.level == 2 and current_section.get(chapter):
                    section_id = current_section[chapter]
                    # Section 1.6 is intentionally laid out as three controller
                    # headings (P, PD, PI) containing five real questions.  The
                    # real question starts are discovered below from their
                    # local numbered-list paragraphs.
                    if section_id == "1.6":
                        continue
                    question_counter[section_id] += 1
                    ordinal = question_counter[section_id]
                    question_id = f"{section_id}.{ordinal}"
                    add_question(question_id, chapter, section_id, text, record)
                continue

            if chapter == "4":
                explicit = MANUAL_QUESTION_RE.match(text)
                if explicit and explicit.group(1).startswith("4."):
                    question_id = explicit.group(1)
                    section_id = question_id.rsplit(".", 1)[0]
                    add_question(question_id, chapter, section_id, explicit.group(2) or "", record)
                    continue
                section_match = CHAPTER4_SECTION_RE.match(text)
                if section_match:
                    section_id = section_match.group(1)
                    current_section[chapter] = section_id
                    add_section(section_id, chapter, section_match.group(2), record)
                    continue
                question_match = CHAPTER4_QUESTION_RE.match(text)
                section_id = current_section.get(chapter)
                if question_match and section_id:
                    ordinal = int(question_match.group(1))
                    question_id = f"{section_id}.{ordinal}"
                    question_counter[section_id] = max(question_counter[section_id], ordinal)
                    add_question(question_id, chapter, section_id, question_match.group(2), record)
                continue

            if chapter == "5":
                explicit = MANUAL_QUESTION_RE.match(text)
                if explicit and explicit.group(1).startswith("5."):
                    question_id = explicit.group(1)
                    section_id = question_id.rsplit(".", 1)[0]
                    add_question(question_id, chapter, section_id, explicit.group(2) or "", record)
                    continue
                if re.match(r"^5\.1\s+שאלות מורכבות", text):
                    current_section[chapter] = "5.1"
                    add_section("5.1", chapter, "שאלות מורכבות", record)
                    continue
                exam_match = CHAPTER5_EXAM_RE.match(text)
                if exam_match:
                    if current_section.get(chapter) == "5.1" and "שאלות מורכבות" in next((x.title for x in sections if x.id == "5.1"), ""):
                        ordinal = text.split()[0].split(".")[-1]
                        add_question(f"5.1.{ordinal}", chapter, "5.1", exam_match.group(1), record)
                        continue
                    chapter5_counter += 1
                    section_id = f"5.{chapter5_counter}"
                    current_section[chapter] = section_id
                    title = exam_match.group(1).strip()
                    add_section(section_id, chapter, title, record)
                    add_question(f"{section_id}.1", chapter, section_id, title, record)

        # Preserve the established five public controller questions.  In the
        # canonical Word file, the two P questions begin with literal "1)" and
        # "2)" text; the PD/PI questions use dedicated level-zero Word lists.
        controller_section = next((item for item in sections if item.id == "1.6"), None)
        next_section = next((item for item in sections if item.id == "1.7"), None)
        if controller_section is not None and not any(q.section == "1.6" for q in questions):
            upper = next_section.paragraph_index if next_section is not None else len(records)
            controller_records = records[controller_section.paragraph_index + 1 : upper]
            direct_starts = [record for record in controller_records
                             if record.level == 2 and record.num_id == structural_num.get("1")]
            # The October split source makes the five controller exercises real
            # question-level headings. Older sources use three P/PD/PI groups.
            controller_starts = direct_starts if len(direct_starts) >= 5 else [
                record for record in controller_records
                if CONTROLLER_TEXT_QUESTION_RE.match(record.text)
                or (record.level == 0 and record.num_id in {"25", "26"})
            ]
            if len(controller_starts) < 5:
                raise SystemExit(
                    "Section 1.6 must retain its five established controller questions; "
                    f"discovered {len(controller_starts)}"
                )
            for index, record in enumerate(controller_starts, start=1):
                add_question(f"1.6.{index}", "1", "1.6", record.text, record)

        boundaries: List[Tuple[int, str]] = chapter_markers
        boundaries += [(section.paragraph_index, section.marker) for section in sections]
        boundaries += [(question.paragraph_index, question.marker) for question in questions]
        boundaries.sort(key=lambda item: item[0])

        for question in questions:
            later = [item for item in boundaries if item[0] > question.paragraph_index]
            end_index = later[0][0] if later else len(records)
            question.end_marker = later[0][1] if later else None

            # A course manager can safely remove a question from the public
            # book without renumbering everything that follows it: keep the
            # styled question heading, and remove the question body and its
            # solution block.  Such an empty heading is a deliberate draft.
            # Detect it before the historical multi-part special cases below,
            # which otherwise expect their old part structure to be present.
            body_records = records[question.paragraph_index + 1 : end_index]
            if not any(record.text.strip() for record in body_records):
                question.draft = True
                continue

            # Two archived exams contain six lettered parts, but a few worked
            # answers begin immediately after the part instead of using a
            # standalone "פתרון" line.  Their six question paragraphs share
            # one Word list ID, so discover that repeated list semantically and
            # use the next paragraph as the implicit answer boundary when
            # needed.
            standalone_solutions = [record for record in body_records
                                    if re.fullmatch(r"פתרון\s*[:：]?", record.text.strip())]
            if question.id in {"1.7.1", "1.7.5"} and len(standalone_solutions) != 1:
                level_zero_by_list: Dict[str, List[ParagraphRecord]] = defaultdict(list)
                for record in records[question.paragraph_index + 1 : end_index]:
                    if record.level == 0 and record.num_id:
                        level_zero_by_list[record.num_id].append(record)
                six_part_lists = [items for items in level_zero_by_list.values() if len(items) == 6]
                if len(six_part_lists) != 1:
                    raise SystemExit(
                        f"Expected one six-part Word list in archived exam {question.id}; "
                        f"found {len(six_part_lists)}"
                    )
                candidates = six_part_lists[0]
                for index, candidate in enumerate(candidates):
                    part_end = candidates[index + 1].paragraph_index if index + 1 < len(candidates) else end_index
                    explicit_solution = next(
                        (
                            record
                            for record in records[candidate.paragraph_index + 1 : part_end]
                            if solution_marker(record.text)
                        ),
                        None,
                    )
                    solution = explicit_solution or records[candidate.paragraph_index + 1]
                    label = source_part_label(candidate, index + 1, numbering_formats)
                    part_marker = f"[[ABPART:{question.id}:{label}]]"
                    solution_token = f"[[ABSOLUTION:{question.id}:{label}]]"
                    add_prefix(candidate.element, part_marker)
                    add_prefix(solution.element, solution_token)
                    question.parts.append(
                        PartRecord(
                            label,
                            source_part_title(question.id, label, index + 1, candidate.text),
                            candidate.paragraph_index,
                            solution.paragraph_index,
                            part_marker,
                            solution_token,
                        )
                    )
                continue

            solutions = [
                record
                for record in records[question.paragraph_index + 1 : end_index]
                if solution_marker(record.text)
            ]
            # A collected solution may begin with a separate פתרון followed by
            # א. פתרון ...; that labelled heading is not a second solution.
            solutions = [record for record in solutions
                         if not (re.match(r"^א\s*\.", record.text)
                                 and any(prev.paragraph_index < record.paragraph_index
                                         and not any(r.num_id and r.level == 0
                                                     for r in records[prev.paragraph_index + 1:record.paragraph_index])
                                         for prev in standalone_solutions))]
            # The older reactor source has no explicit solution marker. The
            # prompt precedes the solution's variable table and worked outputs.
            if not solutions and question.id == "2.2.1":
                implicit_solution = next(
                    (
                        record
                        for record in body_records
                        if re.fullmatch(r"מנוע מילוי\s*:\s*", record.text.strip())
                    ),
                    None,
                )
                if implicit_solution is None:
                    raise SystemExit("Cannot locate the solution of 2.2.1: add a separate פתרון paragraph.")
                marker = f"[[ABSOLUTION:{question.id}:main]]"
                question.solution_index = implicit_solution.paragraph_index
                question.solution_marker = marker
                heading = records[question.paragraph_index].element
                for element in heading.itersiblings():
                    if element is implicit_solution.element:
                        add_prefix(element, marker)
                        break
                    if element.tag == qn("tbl"):
                        boundary = etree.Element(qn("p"))
                        add_prefix(boundary, marker)
                        element.addprevious(boundary)
                        break
                continue
            if not solutions:
                question.draft = True
                continue

            grouped = len(solutions) > 1
            if not grouped:
                solution = solutions[0]
                marker = f"[[ABSOLUTION:{question.id}:main]]"
                question.solution_index = solution.paragraph_index
                question.solution_marker = marker
                add_prefix(solution.element, marker)
                configure_single_solution_parts(
                    question,
                    records,
                    solution.paragraph_index,
                    end_index,
                    numbering_formats,
                )
                continue

            previous_solution = question.paragraph_index
            used_candidates: set[int] = set()
            for part_number, solution in enumerate(solutions, start=1):
                candidate = find_part_question(records, previous_solution + 1, solution.paragraph_index)
                if candidate is None or candidate.paragraph_index in used_candidates:
                    raise SystemExit(
                        f"Could not identify the question text before solution {part_number} of {question.id}"
                    )
                used_candidates.add(candidate.paragraph_index)
                label = source_part_label(candidate, part_number, numbering_formats)
                part_marker = f"[[ABPART:{question.id}:{label}]]"
                solution_token = f"[[ABSOLUTION:{question.id}:{label}]]"
                add_prefix(candidate.element, part_marker)
                add_prefix(solution.element, solution_token)
                question.parts.append(
                    PartRecord(
                        label,
                        source_part_title(question.id, label, part_number, candidate.text),
                        candidate.paragraph_index,
                        solution.paragraph_index,
                        part_marker,
                        solution_token,
                    )
                )
                previous_solution = solution.paragraph_index

        # Pandoc preserves decimal and Latin list formats in HTML, but it drops
        # Word's Hebrew numbering format. Add a temporary marker to list items
        # that still have their numbering properties so the HTML postprocessor
        # can restore א, ב, ג... exactly as written in Word.
        for record in records:
            if record.num_id is None or record.level is None:
                continue
            properties = record.element.find("w:pPr", NS)
            if properties is None or properties.find("w:numPr", NS) is None:
                continue
            if numbering_formats.get((record.num_id, record.level)) == "hebrew1":
                add_list_format_marker(record.element)

        restore_state_space_arrays(records, questions)
        replacement = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone="yes")
        marked_output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(marked_output, "w", compression=zipfile.ZIP_DEFLATED) as output:
            for item in archive.infolist():
                data = replacement if item.filename == "word/document.xml" else archive.read(item.filename)
                output.writestr(item, data)

    published_by_section = defaultdict(int)
    for question in questions:
        if not question.draft and question.section not in EXCLUDED_PUBLIC_SECTIONS:
            published_by_section[question.section] += 1

    chapter_data: List[dict] = []
    for chapter in chapters:
        chapter_sections = []
        for section in sections:
            if section.chapter != chapter["number"] or section.id in EXCLUDED_PUBLIC_SECTIONS:
                continue
            if not published_by_section[section.id]:
                continue
            chapter_sections.append({"id": section.id, "title": section.title})
        chapter_data.append(
            {
                "number": chapter["number"],
                "id": f"chapter-{chapter['number']}",
                "title": chapter["title"],
                "sections": chapter_sections,
            }
        )

    return Structure(
        chapter_data,
        sections,
        questions,
        [question.id for question in questions if question.draft],
    )


@dataclass
class MarkerPoint:
    block_index: int
    paragraph: Tag


def marker_point(children: Sequence[Tag], marker: str) -> MarkerPoint:
    for block_index, block in enumerate(children):
        node = block.find(string=lambda value: isinstance(value, str) and marker in value)
        if node is None:
            continue
        paragraph = node.find_parent("p")
        if paragraph is None:
            paragraph = node.parent
        if not isinstance(paragraph, Tag):
            break
        return MarkerPoint(block_index, paragraph)
    raise SystemExit(f"Pandoc output is missing semantic marker {marker}")


def clean_marker_paragraph(paragraph: Tag, *, solution: bool = False) -> str:
    soup = BeautifulSoup(str(paragraph), "html.parser")
    for node in list(soup.find_all(string=True)):
        original = str(node)
        cleaned = MARKER_RE.sub("", original)
        if solution:
            cleaned = re.sub(r"^\s*פתרון\s*:?[\u200e\u200f\s]*", "", cleaned, count=1)
        if cleaned != original:
            if cleaned:
                node.replace_with(NavigableString(cleaned))
            else:
                node.extract()
    result = str(soup).strip()
    if not soup.get_text(" ", strip=True) and not soup.find(["img", "table"]):
        return ""
    return result


def join_html(first: str, middle: Iterable[Tag]) -> str:
    remainder = legacy.clean_fragment(middle)
    return "\n".join(part for part in (first, remainder) if part and part.strip())


def end_block(children: Sequence[Tag], marker: Optional[str]) -> int:
    return marker_point(children, marker).block_index if marker else len(children)


def question_sort_key(question: QuestionRecord) -> Tuple[int, ...]:
    values = []
    for part in question.id.split("."):
        match = re.match(r"\d+", part)
        values.append(int(match.group()) if match else 0)
    return tuple(values)


CONTENT_PATTERNS = {
    "2.1.1": "בקר השק", "2.1.2": "בקר למקרר תעשייתי",
    "2.2.1": "ערבוב והזרמת שני חומרים", "2.2.2": "בקר לשער",
    "2.2.3": "האכלת כלב", "2.2.4": "לבקרת אקלים",
    "2.2.5": "מערכת ריסוס ענבים",
}


def content_key(number: str, html: str) -> str:
    if number.startswith("2."):
        text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
        for key, pattern in CONTENT_PATTERNS.items():
            if pattern in text:
                return key
        return "new:" + number
    return number


def attach_collected_part_visuals(html: str, question_id: str, visuals: dict) -> str:
    soup = BeautifulSoup(html, "html.parser")
    # Insert into the matching answer only; do not discard other answers' images.
    for (number, label), keys in PART_VISUALS.items():
        if number != question_id:
            continue
        candidates = [tag for tag in soup.find_all("p")
                      if re.match(r"^" + re.escape(label) + r"[.)]\s*", tag.get_text().strip())]
        if len(candidates) != 1:
            continue
        start = candidates[0]
        siblings = list(start.next_siblings)
        selected = [start]
        for tag in siblings:
            if isinstance(tag, Tag) and re.match(r"^[א-ת][.)]\s*", tag.get_text().strip()):
                break
            selected.append(tag)
        fragment = "".join(str(tag) for tag in selected)
        replacement = BeautifulSoup(legacy.attach_word_visuals(fragment, keys, visuals), "html.parser")
        for tag in list(replacement.contents):
            start.insert_before(tag)
        for tag in selected:
            tag.extract()
    return str(soup)


def build_exercises(
    structure: Structure,
    children: Sequence[Tag],
    visuals: Dict[str, legacy.WordVisualSpec],
) -> List[dict]:
    exercises: List[dict] = []
    for question in sorted(structure.questions, key=question_sort_key):
        if question.draft or question.section in EXCLUDED_PUBLIC_SECTIONS:
            continue
        question_point = marker_point(children, question.marker)
        question_end = end_block(children, question.end_marker)

        if not question.parts:
            if not question.solution_marker:
                raise SystemExit(f"Published question has no solution marker: {question.id}")
            solution_point = marker_point(children, question.solution_marker)
            question_html = join_html(
                clean_marker_paragraph(question_point.paragraph),
                children[question_point.block_index + 1 : solution_point.block_index],
            )
            solution_html = join_html(
                clean_marker_paragraph(solution_point.paragraph, solution=True),
                children[solution_point.block_index + 1 : question_end],
            )
            solution_html = legacy.attach_word_visuals(
                solution_html,
                REGULAR_VISUALS.get(content_key(question.id, question_html), ()),
                visuals,
            )
            solution_html = attach_collected_part_visuals(solution_html, question.id, visuals)
            if not question_html.strip() or not solution_html.strip():
                raise SystemExit(f"Empty question or solution after semantic import: {question.id}")
            exercise = {
                "id": legacy.exercise_id(question.id),
                "number": question.id,
                "section": question.section,
                "contentKey": content_key(question.id, question_html),
                "title": question.title,
                "questionHtml": question_html,
                "solutionHtml": solution_html,
            }
            if question.part_labels:
                exercise["partLabelScheme"] = question.part_label_scheme
                exercise["partLabels"] = question.part_labels
                exercise["solutionPartLayout"] = question.solution_part_layout
            exercises.append(exercise)
            continue

        first_part_point = marker_point(children, question.parts[0].marker)
        intro_html = legacy.clean_fragment(
            children[question_point.block_index + 1 : first_part_point.block_index]
        )
        parts = []
        for index, part in enumerate(question.parts):
            part_point = marker_point(children, part.marker)
            solution_point = marker_point(children, part.solution_marker)
            next_part_block = (
                marker_point(children, question.parts[index + 1].marker).block_index
                if index + 1 < len(question.parts)
                else question_end
            )
            part_question_html = join_html(
                clean_marker_paragraph(part_point.paragraph),
                children[part_point.block_index + 1 : solution_point.block_index],
            )
            part_solution_html = join_html(
                clean_marker_paragraph(solution_point.paragraph, solution=True),
                children[solution_point.block_index + 1 : next_part_block],
            )
            visual_keys = PART_VISUALS.get((question.id, part.label))
            if visual_keys is None:
                visual_keys = PART_VISUALS.get((question.id, chr(ord("א") + index)), ())
            part_solution_html = legacy.attach_word_visuals(
                part_solution_html,
                visual_keys,
                visuals,
            )
            if not part_question_html.strip() or not part_solution_html.strip():
                raise SystemExit(f"Empty content in {question.id} part {part.label}")
            parts.append(
                {
                    "label": part.label,
                    "title": "",
                    "questionHtml": part_question_html,
                    "solutionHtml": part_solution_html,
                }
            )
        exercises.append(
            {
                "id": legacy.exercise_id(question.id),
                "number": question.id,
                "section": question.section,
                "title": question.title,
                "questionHtml": intro_html,
                "parts": parts,
            }
        )

    return exercises


def preserve_word_list_formats(soup: BeautifulSoup) -> None:
    """Restore Hebrew list markers that Pandoc cannot express by itself."""
    for node in list(soup.find_all(string=lambda value: isinstance(value, str) and LIST_FORMAT_MARKER in value)):
        parent_list = node.find_parent("ol")
        if parent_list is not None:
            classes = set(parent_list.get("class", []))
            classes.add("word-list-hebrew")
            parent_list["class"] = sorted(classes)
            parent_list.attrs.pop("type", None)
        cleaned = str(node).replace(LIST_FORMAT_MARKER, "")
        if cleaned:
            node.replace_with(NavigableString(cleaned))
        else:
            node.extract()

    if LIST_FORMAT_MARKER in soup.get_text(" "):
        raise SystemExit("Could not remove all temporary Word list-format markers")


def normalize_explicit_solution_labels(
    solution_html: str,
    expected_scheme: Optional[str],
    expected_labels: Sequence[str],
    solution_layout: Optional[str],
) -> str:
    """Make collected answer labels follow the question's Word list.

    For an all-answers-at-the-end layout, the question list is authoritative.
    Explicit answer headings are rewritten from Hebrew to decimal or vice
    versa when necessary.  Ordered lists inside those explicit answers are
    supporting content rather than another set of parts, so lists using the
    same label scheme are displayed as bullets.
    """

    if solution_layout != "explicit" or expected_scheme is None or len(expected_labels) < 2:
        return solution_html

    solution_soup = BeautifulSoup(solution_html, "html.parser")
    labelled_nodes: List[Tuple[NavigableString, str]] = []
    for paragraph in solution_soup.find_all("p"):
        if paragraph.find_parent(["li", "table"]):
            continue
        # A number inside an LTR span later in a sentence is not a part label
        # (for example, the temperature in 'דיוק ... (80)').
        if not re.match(r"^\s*[\u200e\u200f\u202a-\u202e\u2066-\u2069]*([א-ת]|\d+)[.)]", paragraph.get_text()):
            continue
        for node in paragraph.find_all(string=True):
            original = str(node)
            match = re.match(
                r"^(\s*[\u200e\u200f\u202a-\u202e\u2066-\u2069]*)([א-ת]|\d+)([.)])",
                original,
            )
            if match:
                labelled_nodes.append((node, match.group(2)))
                break

    # Some answers use a real Word list for א and literal ב/ג/ד paragraphs.
    # Flatten that first one-item list into an explicit labelled paragraph so
    # all answers use the same sequence without altering the Word source.
    current_labels = [label for _, label in labelled_nodes]
    if current_labels == list(expected_labels)[1:]:
        first_list = solution_soup.find("ol")
        if first_list is not None and not first_list.find_parent("li"):
            items = first_list.find_all("li", recursive=False)
            if len(items) == 1 and int(first_list.get("start", 1)) == 1:
                paragraph = items[0].find("p")
                if paragraph is not None:
                    paragraph.insert(0, NavigableString(expected_labels[0] + ". "))
                    first_text = paragraph.find(string=True)
                    labelled_nodes.insert(0, (first_text, expected_labels[0]))
                    items[0].unwrap()
                    first_list.unwrap()

    found_labels = [label for _, label in labelled_nodes]
    found_scheme = None
    if found_labels and all(label.isdigit() for label in found_labels):
        found_scheme = "numeric"
    elif found_labels and all(not label.isdigit() for label in found_labels):
        found_scheme = "hebrew"

    if found_scheme is None or found_labels != sequential_labels(found_scheme, len(expected_labels)):
        raise SystemExit(
            "Could not match the collected solution headings to the question parts. "
            f"Expected {len(expected_labels)} sequential headings; found {found_labels}."
        )

    for (node, _), replacement in zip(labelled_nodes, expected_labels):
        original = str(node)
        updated = re.sub(
            r"^(\s*[\u200e\u200f\u202a-\u202e\u2066-\u2069]*)([א-ת]|\d+)([.)])",
            lambda match: match.group(1) + replacement + match.group(3),
            original,
            count=1,
        )
        node.replace_with(NavigableString(updated))

    for ordered in solution_soup.find_all("ol"):
        scheme = "hebrew" if "word-list-hebrew" in ordered.get("class", []) else "numeric"
        if scheme != expected_scheme:
            continue
        ordered.name = "ul"
        classes = [name for name in ordered.get("class", []) if name != "word-list-hebrew"]
        if classes:
            ordered["class"] = classes
        else:
            ordered.attrs.pop("class", None)
        ordered.attrs.pop("start", None)
        ordered.attrs.pop("type", None)

    return str(solution_soup).strip()


def postprocess_exercise_html(exercises: List[dict]) -> None:
    """Apply the established RTL/math cleanup after semantic markers are removed.

    Running this before marker discovery can split an ASCII marker across
    several inline spans, so it deliberately happens on the finished fragments.
    """

    def process(html: str) -> str:
        soup = BeautifulSoup(html, "html.parser")
        legacy.postprocess_soup(soup)
        return str(soup).strip()

    for exercise in exercises:
        for field_name in ("questionHtml", "solutionHtml"):
            if field_name in exercise:
                exercise[field_name] = process(exercise[field_name])
        # Preserve Word's Symbol alpha and superscript formatting in the approved
        # PT100 source; Pandoc flattens the superscript run into ordinary text.
        if exercise["number"] == "4.1.14":
            exercise["solutionHtml"] = exercise["solutionHtml"].replace(
                r"\text{α}\text{=3850}\text{/10}\text{6}",
                r"\alpha\text{=3850}\text{/}10^{6}",
            )
        # A Word inline image is anchored inside the Hebrew word של.
        # Keep the sentence intact and display the same image immediately after it.
        if exercise["number"] == "4.1.15":
            soup = BeautifulSoup(exercise["questionHtml"], "html.parser")
            img = soup.find("img", src=re.compile(r"(?:^|/)image4\.png$|chapter-4-image4\.png$"))
            if img and img.parent.name == "p" and img.parent.get_text(strip=True):
                paragraph = img.parent
                image_paragraph = soup.new_tag("p", dir="rtl")
                image_paragraph.append(img.extract())
                paragraph.smooth()
                paragraph.insert_after(image_paragraph)
                paragraph.insert_after("\n")
                exercise["questionHtml"] = str(soup)
        if exercise.get("contentKey") == "new:2.2.5" and "בצק לחלות" in exercise["questionHtml"]:
            # Word mixes one actual list item with three literal labels.
            # Combine them into a single RTL list, without changing text.
            q = BeautifulSoup(exercise["questionHtml"], "html.parser")
            qmain = q.find("ol", class_="word-list-hebrew", recursive=False)
            if qmain is None or len(qmain.find_all("li", recursive=False)) != 1:
                raise SystemExit("Unexpected first question part in 2.2.5")
            for label in "בגד":
                matches = [p for p in q.find_all("p", recursive=False)
                           if re.match(rf"^{label}\.\s+", p.get_text())]
                if len(matches) != 1 or not isinstance(matches[0].contents[0], NavigableString):
                    raise SystemExit(f"Unexpected question part {label} in 2.2.5")
                para = matches[0]
                para.contents[0].replace_with(re.sub(rf"^{label}\.\s+", "", str(para.contents[0]), count=1))
                item = q.new_tag("li", dir="rtl")
                item.append(para.extract())
                qmain.append(item)
            exercise["questionHtml"] = str(q).strip()

            # Four discontinuous Word list items are the four answer headings.
            # Attach each table, explanation and diagram to its own answer.
            a = BeautifulSoup(exercise["solutionHtml"], "html.parser")
            heads = a.find_all("ol", class_="word-list-hebrew", recursive=False)
            if ([head.get("start", "1") for head in heads] != ["1", "2", "3", "4"]
                    or any(len(head.find_all("li", recursive=False)) != 1 for head in heads)):
                raise SystemExit("Unexpected answer list structure for 2.2.5")
            for index, head in enumerate(heads):
                item = head.find("li", recursive=False)
                for node in list(head.next_siblings):
                    if index + 1 < len(heads) and node is heads[index + 1]:
                        break
                    if isinstance(node, Tag):
                        item.append(node.extract())
                # Put the Word diagram immediately before its accompanying text.
                for para in item.find_all("p", recursive=False):
                    if para.find("img", recursive=False) and para.get_text(strip=True):
                        img = para.find("img", recursive=False)
                        pic = a.new_tag("p", dir="rtl")
                        pic.append(img.extract())
                        para.insert_before(pic)
                if index:
                    heads[0].append(item.extract())
                    head.decompose()
            exercise["solutionHtml"] = str(a).strip()
        if exercise["number"] == "3.1.6" and "סופרנובה" in exercise["questionHtml"]:
            # The Word has two Hebrew parts and two numeric subparts of ב.
            # Nest the numeric list under ב in both question and solution,
            # preserving every original paragraph and picture.
            def strip_label(paragraph, pattern):
                node = paragraph.contents[0]
                if not isinstance(node, NavigableString) or not re.match(pattern, str(node)):
                    raise SystemExit("Unexpected 3.1.6 label: " + paragraph.get_text())
                node.replace_with(re.sub(pattern, "", str(node), count=1))

            q = BeautifulSoup(exercise["questionHtml"], "html.parser")
            qparas = q.find_all("p", recursive=False)
            heads = [para for para in qparas if re.match(r"^[אב]\.\s+", para.get_text())]
            subs = [para for para in qparas if re.match(r"^[12]\)\s+", para.get_text())]
            if len(heads) != 2 or len(subs) != 2:
                raise SystemExit("Unexpected question part structure for 3.1.6")
            qmain = q.new_tag("ol", attrs={"class": "word-list-hebrew"})
            heads[0].insert_before(qmain)
            for label, para in zip("אב", heads):
                strip_label(para, rf"^{label}\.\s+")
                item = q.new_tag("li", dir="rtl")
                item.append(para.extract())
                qmain.append(item)
            qsub = q.new_tag("ol")
            item.append(qsub)
            for n, para in enumerate(subs, 1):
                strip_label(para, rf"^{n}\)\s+")
                child = q.new_tag("li", dir="rtl")
                child.append(para.extract())
                qsub.append(child)
            exercise["questionHtml"] = str(q)

            a = BeautifulSoup(exercise["solutionHtml"], "html.parser")
            heads = a.find_all("ol", class_="word-list-hebrew", recursive=False)
            if len(heads) != 2 or [head.get("start", "1") for head in heads] != ["1", "2"]:
                raise SystemExit("Unexpected answer part structure for 3.1.6")
            first, second = heads
            first_item = first.find("li", recursive=False)
            second_item = second.find("li", recursive=False)
            if first_item is None or second_item is None:
                raise SystemExit("Missing 3.1.6 answer part")
            # Attach the continuation of א to its own list item.
            for element in list(first.next_siblings):
                if element is second:
                    break
                if isinstance(element, Tag):
                    first_item.append(element.extract())
            # Attach answer ב.1 and its supporting pictures, then ב.2.
            first_sub = second_item.find("p")
            strip_label(first_sub, r"^\(1\)\s+")
            asub = a.new_tag("ol")
            ai1 = a.new_tag("li", dir="rtl")
            ai1.append(first_sub.extract())
            asub.append(ai1)
            ai2 = a.new_tag("li", dir="rtl")
            asub.append(ai2)
            target = ai1
            for element in list(second.next_siblings):
                if not isinstance(element, Tag):
                    continue
                if re.match(r"^\(2\)\s+", element.get_text()):
                    strip_label(element, r"^\(2\)\s+")
                    target = ai2
                target.append(element.extract())
            if not ai2.find("p"):
                raise SystemExit("Missing 3.1.6 answer subpart 2")
            second_item.append(asub)
            first.append(second_item.extract())
            second.decompose()
            exercise["solutionHtml"] = str(a).strip()
            exercise.update(partLabelScheme="hebrew", partLabels=["א", "ב"], solutionPartLayout="word-list")
        if exercise["number"] == "2.2.2" and not exercise.get("partLabels"):
            soup = BeautifulSoup(exercise["solutionHtml"], "html.parser")
            ordered = soup.find("ol", class_="word-list-hebrew")
            if ordered and len(ordered.find_all("li", recursive=False)) == 2:
                for label, item in zip("אב", ordered.find_all("li", recursive=False)):
                    paragraph = item.find("p")
                    paragraph.insert(0, label + ". ")
                    ordered.insert_before(paragraph.extract())
                ordered.decompose()
                exercise["solutionHtml"] = str(soup)
                exercise.update(partLabelScheme="hebrew",partLabels=list("אבגד"),solutionPartLayout="explicit")
        if exercise["number"] == "2.2.4":
            soup = BeautifulSoup(exercise["solutionHtml"], "html.parser")
            for cell in soup.find_all("td"):
                for node in cell.find_all(string=True):
                    if str(node) in {"8280D", "0CS", "0TS", "1TS", "2TS"}:
                        v = str(node)
                        node.replace_with(v[-1]+v[:-1] if v == "8280D" else v[1:]+v[0])
            exercise["solutionHtml"] = str(soup)
        if exercise["number"] == "5.1.2" and not exercise.get("partLabels"):
            exercise.update(partLabelScheme="hebrew",partLabels=["א","ב","ג"],solutionPartLayout="explicit")
        if "questionHtml" in exercise and "solutionHtml" in exercise:
            exercise["solutionHtml"] = normalize_explicit_solution_labels(
                exercise["solutionHtml"],
                exercise.get("partLabelScheme"),
                exercise.get("partLabels", ()),
                exercise.get("solutionPartLayout"),
            )
        for part in exercise.get("parts", []):
            for field_name in ("questionHtml", "solutionHtml"):
                if field_name in part:
                    part[field_name] = process(part[field_name])


def preserve_316_picture_transform(exercises: List[dict], source: Path, docs_dir: Path) -> None:
    """Pandoc extracts the raw image without Word's picture crop/rotation.

    Restore the displayed transform of the picture in the new exercise, not
    its pixel values or marked submatrix. Work from the actual DOCX metadata.
    """
    from PIL import Image
    from io import BytesIO
    from posixpath import normpath

    exercise = next((item for item in exercises if item["number"] == "3.1.6" and "סופרנובה" in item["questionHtml"]), None)
    if exercise is None:
        return
    with zipfile.ZipFile(source) as archive:
        root = etree.fromstring(archive.read("word/document.xml"))
        body = root.find(qn("body"))
        paragraphs = list(body)
        start = next((i for i, para in enumerate(paragraphs)
                      if word_text(para).startswith("3.1.6 ")), None)
        if start is None:
            return
        pic = None
        for para in paragraphs[start + 1:]:
            if word_text(para).strip() == "פתרון":
                break
            pictures = para.xpath('.//*[local-name()="pic"]')
            if pictures:
                pic = pictures[0]
                break
        if pic is None:
            return
        blip = pic.xpath('.//*[local-name()="blip"]')[0]
        embed = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
        relationships = etree.fromstring(archive.read("word/_rels/document.xml.rels"))
        target = next(rel.get("Target") for rel in relationships if rel.get("Id") == embed)
        raw_path = target.lstrip("/") if target.startswith("/") else normpath("word/" + target)
        crop = pic.xpath('.//*[local-name()="srcRect"]')
        xfrm = pic.xpath('.//*[local-name()="xfrm"]')
        rotation = int(xfrm[0].get("rot", "0")) / 60000 if xfrm else 0
        if not crop and not rotation:
            return
        with Image.open(BytesIO(archive.read(raw_path))) as opened:
            im = opened.copy()
        if crop:
            w, h = im.size
            fraction = lambda key: int(crop[0].get(key, "0")) / 100000
            im = im.crop((round(w*fraction("l")), round(h*fraction("t")),
                          round(w*(1-fraction("r"))), round(h*(1-fraction("b")))))
        if rotation:
            im = im.rotate(-rotation, expand=True)
        name = "word-picture-3-1-6.png"
        im.save(docs_dir / "media" / name)
        soup = BeautifulSoup(exercise["questionHtml"], "html.parser")
        image = soup.find("img")
        if image is None:
            raise SystemExit("Missing question picture for 3.1.6")
        image["src"] = "media/" + name
        image["alt"] = "מטריצה בינרית 10 על 10 עם מקטע מסומן"
        # Word's displayed width after the quarter-turn is its original height.
        if xfrm:
            extent = xfrm[0].xpath('./*[local-name()="ext"]')
            if extent:
                axis = "cy" if round(rotation) % 180 == 90 else "cx"
                image["style"] = f"width:{int(extent[0].get(axis))/914400:.5f}in;"
        exercise["questionHtml"] = str(soup)


def build_data(
    original_source: Path,
    marked_source: Path,
    structure: Structure,
    html_path: Path,
    temp_dir: Path,
    docs_dir: Path,
) -> dict:
    raw_html = legacy.clean_raw_pandoc_html(html_path.read_text(encoding="utf-8"))
    soup = BeautifulSoup(raw_html, "html.parser")
    preserve_word_list_formats(soup)
    legacy.normalize_media(temp_dir, docs_dir, soup)
    body = soup.body or soup
    children = [child for child in body.children if isinstance(child, Tag)]
    visuals = legacy.render_word_visuals(original_source, docs_dir, temp_dir)
    exercises = build_exercises(structure, children, visuals)
    postprocess_exercise_html(exercises)
    preserve_316_picture_transform(exercises, original_source, docs_dir)
    legacy.rasterize_image_processing_matrices(exercises, docs_dir)
    legacy.stabilize_all_exercise_images(exercises, docs_dir)

    return {
        "source": "private Word source (included only in the local handoff ZIP; ignored by Git)",
        "build": "semantic-word-structure-v1-pandoc-word-drawings-rtl",
        "notes": (
            "Questions are discovered from the canonical Word hierarchy. "
            "Only sections containing complete published questions are shown. "
            "Section 4.8 is intentionally excluded from publication."
        ),
        "structure": {
            "discoveredQuestions": len(structure.questions),
            "publishedQuestions": len(exercises),
            "draftQuestions": structure.draft_question_ids,
            "excludedSections": sorted(EXCLUDED_PUBLIC_SECTIONS),
        },
        "chapters": structure.chapters,
        "exercises": exercises,
    }


def resolve_sources(sources: Sequence[Path], chapter_args: Sequence[str]) -> List[Tuple[Optional[str], Path]]:
    """Build exactly the active sources, without renumbering remaining chapters."""
    def number(value):
        if not re.fullmatch(r"[1-9]\d*", value):
            raise SystemExit(f"Invalid chapter number: {value}")
        return value
    mapping = {}
    def add(n, path):
        n = number(str(n))
        if n in mapping:
            raise SystemExit(f"Duplicate chapter assignment: {n}")
        mapping[n] = Path(path).expanduser().resolve()
    if chapter_args:
        if sources:
            raise SystemExit("Use positional sources OR --chapter NUMBER=FILE, not both.")
        for value in chapter_args:
            n, separator, filename = value.partition("=")
            if not separator or not filename:
                raise SystemExit("Expected --chapter NUMBER=FILE")
            add(n, filename)
    else:
        sources = [p.expanduser().resolve() for p in sources]
        if not sources:
            folder = SCRIPT_DIR.parent / "private-source" / "chapters"
            sources = [folder] if folder.exists() else [SCRIPT_DIR.parent / "private-source" / "Automation_book_current.docx"]
        if len(sources) == 1 and sources[0].is_dir():
            folder = sources[0]
            manifest = folder / "chapters.json"
            if manifest.exists():
                config = json.loads(manifest.read_text(encoding="utf-8"))
                for item in config["chapters"]:
                    path = (folder / item["file"]).resolve()
                    if not path.is_relative_to(folder):
                        raise SystemExit("Chapter source must be inside the chapter folder")
                    add(item["number"], path)
            else:
                for path in folder.glob("chapter-*.docx"):
                    m = re.fullmatch(r"chapter-([1-9]\d*)\.docx", path.name)
                    if m:
                        add(m.group(1), path)
        elif len(sources) == 1:
            return _check_sources([(None, sources[0])])
        else:
            # Canonical filenames keep chapter IDs stable even after removing a chapter.
            for path in sources:
                m = re.fullmatch(r"chapter-([1-9]\d*)\.docx", path.name)
                if not m:
                    raise SystemExit("Use --chapter NUMBER=FILE for noncanonical filenames")
                add(m.group(1), path)
    if not mapping:
        raise SystemExit("No active chapter sources; refusing to build an empty book")
    return _check_sources([(n, mapping[n]) for n in sorted(mapping, key=int)])


def _check_sources(resolved):
    for _, path in resolved:
        if not path.is_file() or path.suffix.lower() != ".docx":
            raise SystemExit(f"Word source not found or not a DOCX: {path}")
    if len({p for _, p in resolved}) != len(resolved):
        raise SystemExit("Each chapter must use a different Word file.")
    return resolved


def prepare_chapter(source: Path, number: str, destination: Path) -> Path:
    """Supply the chapter context when a split Word omits its chapter heading.

    Preserve all archive members, relationships, list IDs and local formatting.
    Never rewrite the user's source file or reset its numbering definitions.
    """
    with zipfile.ZipFile(source) as archive:
        root = etree.fromstring(archive.read("word/document.xml"))
        body = root.find(qn("body"))
        if body is None:
            raise SystemExit(f"No Word document body: {source}")
        # Repair source numbering/typography in the conversion copy only.
        paragraphs = body.findall(qn("p"))
        def prefix_label(index, label):
            para = paragraphs[index]
            props = para.find(qn("pPr"))
            if props is not None:
                num = props.find(qn("numPr"))
                if num is not None: props.remove(num)
            run = etree.Element(qn("r"))
            text = etree.SubElement(run, qn("t"))
            text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            text.text = label + ". "
            para.insert(1 if props is not None else 0, run)
        # The current uploads mix literal and automatic answer labels.
        if number == "1" and len(paragraphs) > 1492 and "פונקציית התמסורת מתארת" in word_text(paragraphs[1208]):
            for index, label in [(1208,"א"),(1250,"ה"),(1258,"ו"),(1290,"א"),(1298,"ב"),(1317,"ג"),(1323,"ד")]: prefix_label(index,label)
        if number == "2" and len(paragraphs)>130 and "נבחר במונה זמן" in word_text(paragraphs[129]):
            prefix_label(129,"א"); prefix_label(130,"ב")
        if number == "5" and len(paragraphs)>240 and "המערכת יכולה להיחשב" in word_text(paragraphs[241]): prefix_label(241,"א")
        def replace_runs(index, mapping):
            nodes = list(paragraphs[index].iter(qn("t")))
            for i, value in mapping.items(): nodes[i].text = value
        if number == "4" and len(paragraphs)>364 and word_text(paragraphs[364]).startswith("3.3.4"):
            replace_runs(364,{0:"4.",1:"3",3:"3"})
        if number == "1" and len(paragraphs)>1482 and "אות הבקרה:" in word_text(paragraphs[1482]):
            replace_runs(1482,{14:" אות הבקרה):"})
        if number == "5" and len(paragraphs)>244 and "חלקי 2" in word_text(paragraphs[162]):
            replace_runs(162,{7:"("})
            replace_runs(243,{3:"",4:"2.4V",5:")"})
            replace_runs(244,{7:")"})
            replace_runs(245,{3:"), "})
        for para in paragraphs:
            for node in para.iter(qn("t")):
                t = node.text or ""
                if number == "4" and t.startswith("3.3.4") and "מזון" in word_text(para): t = t.replace("3.3.4", "4.3.3", 1)
                for a,b in [("(u(t) אות הבקרה:","(u(t) אות הבקרה):"),(" )חלקי 2", " (חלקי 2"),("V2.4(","2.4V)"),("שוה 2.4(","שוה 2.4)"),("1.2,(","1.2),")]: t=t.replace(a,b)
                node.text=t
        headings = []
        for paragraph in body.findall(qn("p")):
            match = CHAPTER_RE.match(word_text(paragraph))
            if match:
                headings.append((paragraph, match))
        if any(match.group(1) != number for _, match in headings) or len(headings) > 1:
            raise SystemExit(f"Chapter {number} input contains a conflicting or repeated chapter heading: {source}")
        if headings:
            paragraph = headings[0][0]
            properties = paragraph.find(qn("pPr"))
            if properties is None:
                properties = etree.Element(qn("pPr"))
                paragraph.insert(0, properties)
            style = properties.find(qn("pStyle"))
            if style is None:
                style = etree.SubElement(properties, qn("pStyle"))
            style.set(qn("val"), "Heading1")
        else:
            title = next((chapter["title"] for chapter in legacy.CHAPTERS if chapter["number"] == number), f"פרק {number}")
            paragraph = etree.Element(qn("p"))
            properties = etree.SubElement(paragraph, qn("pPr"))
            etree.SubElement(properties, qn("pStyle")).set(qn("val"), "Heading1")
            etree.SubElement(etree.SubElement(paragraph, qn("r")), qn("t")).text = f"פרק {number} {title}"
            body.insert(0, paragraph)
        document = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as output:
            for item in archive.infolist():
                output.writestr(item, document if item.filename == "word/document.xml" else archive.read(item.filename))
    return destination


def combine_chapter_data(results: Sequence[Tuple[str, dict, Path]], docs_dir: Path) -> dict:
    """Merge independent builds; Word files commonly each contain image1.png."""
    data = {
        "source": "private Word sources (active chapter files; ignored by Git)",
        "build": "semantic-word-structure-v2-multi-word-pandoc-word-drawings-rtl",
        "notes": results[0][1]["notes"],
        "structure": {"discoveredQuestions": 0, "publishedQuestions": 0,
                      "draftQuestions": [], "excludedSections": sorted(EXCLUDED_PUBLIC_SECTIONS)},
        "chapters": [], "exercises": [],
    }
    media = docs_dir / "media"
    media.mkdir(parents=True, exist_ok=True)
    fixed_dir = SCRIPT_DIR.parent / "source" / "fixed-visuals"
    for number, chapter_data, chapter_docs in results:
        if [chapter["number"] for chapter in chapter_data["chapters"]] != [number]:
            raise SystemExit(f"Expected only chapter {number} in its Word source.")
        if not chapter_data["exercises"]:
            raise SystemExit(f"Chapter {number} produced no published questions; check its Word hierarchy.")
        serialized = json.dumps(chapter_data["exercises"], ensure_ascii=False)
        references = set(re.findall(r"media/([^\"'\\]+)", serialized))
        names = {}
        for name in sorted(references):
            source = chapter_docs / "media" / name
            # Preserve established fixed-figure names for existing validator/UI.
            destination_name = name if (fixed_dir / name).is_file() else f"chapter-{number}-{name}"
            destination = media / destination_name
            shutil.copy2(source, destination)
            names[name] = destination_name
        def remap(match):
            name = match.group(1)
            return "media/" + names[name]
        serialized = re.sub(r"media/([^\"'\\]+)", remap, serialized)
        exercises = json.loads(serialized)
        if any(not item["number"].startswith(number + ".") or not item["section"].startswith(number + ".") for item in exercises):
            raise SystemExit(f"A question was routed outside chapter {number}.")
        data["chapters"].extend(chapter_data["chapters"])
        data["exercises"].extend(exercises)
        for key in ("discoveredQuestions", "publishedQuestions"):
            data["structure"][key] += chapter_data["structure"][key]
        data["structure"]["draftQuestions"].extend(chapter_data["structure"]["draftQuestions"])
    numbers = [item["number"] for item in data["exercises"]]
    if len(numbers) != len(set(numbers)):
        raise SystemExit("Duplicate public question numbers across Word sources.")
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description="Build from one combined Word or a configurable set of chapter Word files.")
    parser.add_argument("source", nargs="*", type=Path, help="One combined DOCX, active chapter folder, or canonical chapter-N.docx files")
    parser.add_argument("--chapter", action="append", default=[], metavar="NUMBER=FILE", help="Explicit mapping; repeat for every active chapter")
    parser.add_argument("--out", type=Path, default=Path("docs"))
    args = parser.parse_args()
    sources = resolve_sources(args.source, args.chapter)
    args.out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as directory:
        temp_root = Path(directory)
        results = []
        for number, source in sources:
            temp_dir = temp_root / (number or "combined")
            temp_dir.mkdir()
            prepared = prepare_chapter(source, number, temp_dir / "chapter.docx") if number else source
            marked_source = temp_dir / "semantic-source.docx"
            structure = semantic_structure(prepared, marked_source)
            chapter_docs = temp_dir / "docs" if number else args.out
            html_path = legacy.run_pandoc(marked_source, temp_dir)
            chapter_data = build_data(prepared, marked_source, structure, html_path, temp_dir, chapter_docs)
            if number:
                results.append((number, chapter_data, chapter_docs))
                print(f"Chapter {number}: {len(chapter_data['exercises'])} published questions")
            else:
                data = chapter_data
        if results:
            data = combine_chapter_data(results, args.out)
    legacy.write_book_data(data, args.out)
    # Pruning is deliberately the final filesystem operation. Pandoc extracts
    # every image embedded in Word, while only the images referenced by public
    # book data may remain in docs/media.
    legacy.prune_unused_media(data, args.out)
    # Match the validator's exact view of the published JavaScript file. Some
    # Word images remain in a reused docs/media directory after conversion;
    # only references in the final public book data belong in the website.
    published_js = (args.out / "assets" / "book-data.js").read_text(encoding="utf-8")
    published_media = set(re.findall(r"media/([^\"'\\\\]+)", published_js))
    for media_path in (args.out / "media").iterdir():
        if media_path.is_file() and media_path.name not in published_media:
            media_path.unlink()
    print(
        f"Built {len(data['exercises'])} public questions from {len(sources)} Word file(s); "
        f"draft headings: {len(data['structure']['draftQuestions'])}."
    )


if __name__ == "__main__":
    main()
