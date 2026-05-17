#!/usr/bin/env python3
"""PrivyPDF Redactor: batch PDF redaction tool with CLI and Tkinter GUI.

Copyright 2025 Nikita Alimbayev

Licensed under the Apache License, Version 2.0. See LICENSE for details.
"""

from __future__ import annotations

import argparse
import json
import queue
import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

try:
    import fitz
except ImportError:  # pragma: no cover - exercised only before install
    print(
        "PyMuPDF is not installed. Run: python3 -m pip install -r requirements.txt",
        file=sys.stderr,
    )
    raise SystemExit(1)


APP_DIR = Path(__file__).resolve().parent
APP_NAME = "PrivyPDF Redactor"
DEFAULT_INPUT_DIR = APP_DIR / "input"
DEFAULT_OUTPUT_DIR = APP_DIR / "output"
DEFAULT_CONFIG_PATH = APP_DIR / "privypdf_rules.json"
WEB_WORK_DIR = APP_DIR / ".privypdf_web"
VALIDATORS = ("free_text", "name", "email", "phone", "age")

EMAIL_RE = r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"
PHONE_RE = r"(?<!\d)(?:\+?\d[\d\s().-]{7,}\d)(?!\d)"
AGE_RE = r"\b(?:[1-9][0-9]?|1[01][0-9]|120)\b"

DEFAULT_RULES: dict[str, dict[str, object]] = {
    "name": {
        "title": "Names",
        "enabled_by_default": True,
        "validator": "name",
        "labels": [
            "your name",
            "full name",
            "name",
            "first name",
            "given name",
            "last name",
            "second name",
            "surname",
            "family name",
            "middle name",
            "participant name",
            "signature",
            "electronic signature",
        ],
    },
    "email": {
        "title": "Email addresses",
        "enabled_by_default": True,
        "validator": "email",
        "regex": EMAIL_RE,
        "labels": [
            "your email",
            "email",
            "e-mail",
            "email address",
            "mail",
        ],
    },
    "phone": {
        "title": "Phone numbers",
        "enabled_by_default": False,
        "validator": "phone",
        "regex": PHONE_RE,
        "labels": [
            "phone",
            "phone number",
            "mobile",
            "telephone",
            "contact number",
        ],
    },
    "age": {
        "title": "Age",
        "enabled_by_default": False,
        "validator": "age",
        "regex": AGE_RE,
        "labels": [
            "what's your age",
            "what is your age",
            "age",
        ],
    },
    "address": {
        "title": "Addresses",
        "enabled_by_default": False,
        "validator": "free_text",
        "labels": [
            "address",
            "street address",
            "city",
            "state",
            "zip",
            "zip code",
            "postal code",
        ],
    },
    "demographics": {
        "title": "Demographic answers",
        "enabled_by_default": False,
        "validator": "free_text",
        "labels": [
            "are you hispanic or latino",
            "what is your racial category",
            "gender",
            "are you legally blind or visually impaired",
        ],
    },
}


@dataclass(frozen=True)
class TextLine:
    page_index: int
    text: str
    rect: fitz.Rect
    block_no: int
    line_no: int


@dataclass(frozen=True)
class Redaction:
    page_index: int
    rect: fitz.Rect
    reason: str
    text: str


@dataclass
class ProcessOptions:
    categories: set[str]
    padding: float = 2.0
    all_emails: bool = False
    all_regex: bool = False
    custom_values: list[str] = field(default_factory=list)
    dry_run: bool = False
    overwrite: bool = True


@dataclass
class FileResult:
    input_path: Path
    output_path: Path
    redactions: list[Redaction]
    status: str
    error: str | None = None


ProgressCallback = Callable[[str], None]


def normalize(text: str) -> str:
    text = text.lower()
    text = text.replace("*", " ")
    text = text.replace("’", "'")
    text = re.sub(r"[^a-z0-9@._+\-'\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def load_rules(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, dict[str, object]]:
    rules = json.loads(json.dumps(DEFAULT_RULES))
    if not config_path.exists():
        return rules

    with config_path.open("r", encoding="utf-8") as file:
        user_rules = json.load(file)

    for key, value in user_rules.get("categories", {}).items():
        if key not in rules:
            rules[key] = {
                "title": key.replace("_", " ").title(),
                "enabled_by_default": False,
                "validator": "free_text",
                "labels": [],
            }
        rules[key].update({k: v for k, v in value.items() if k != "labels"})
        labels = list(rules[key].get("labels", []))
        labels.extend(value.get("labels", []))
        rules[key]["labels"] = sorted(set(labels), key=normalize)

    return rules


def default_categories(rules: dict[str, dict[str, object]]) -> set[str]:
    return {
        key
        for key, rule in rules.items()
        if bool(rule.get("enabled_by_default", False))
    }


def is_probable_question_number(text: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}\.?", text.strip()))


def is_probable_footer_or_header(text: str) -> bool:
    clean = text.strip().lower()
    return (
        not clean
        or "digital map study consent form" in clean
        or clean.startswith("http://")
        or clean.startswith("https://")
        or bool(re.fullmatch(r"\d+/\d+", clean))
        or bool(re.search(r"\d{1,2}/\d{1,2}/\d{2,4},", clean))
    )


def is_label_line(text: str, labels: Iterable[str]) -> bool:
    clean = normalize(text)
    if not clean:
        return False

    for label in labels:
        label_clean = normalize(label)
        if not label_clean:
            continue
        if clean == label_clean:
            return True
        if clean.startswith(label_clean + " "):
            tail = clean[len(label_clean) :].strip()
            if not tail or tail in {"required"} or is_probable_question_number(tail):
                return True
            if all(part in {"required"} or is_probable_question_number(part) for part in tail.split()):
                return True
    return False


def is_probable_name_value(text: str) -> bool:
    clean = text.strip()
    if not clean or re.search(EMAIL_RE, clean):
        return False
    if is_probable_question_number(clean) or is_probable_footer_or_header(clean):
        return False
    if any(char.isdigit() for char in clean):
        return False
    if len(clean) > 80:
        return False

    parts = [part for part in re.split(r"\s+", clean) if part]
    if not 1 <= len(parts) <= 5:
        return False
    return all(re.fullmatch(r"[A-Za-z][A-Za-z'’.-]*", part) for part in parts)


def value_matches_validator(text: str, validator: str, regex: str | None) -> bool:
    clean = text.strip()
    if is_probable_footer_or_header(clean):
        return False
    if validator == "age" and re.fullmatch(r"\d{1,3}\.", clean):
        return False
    if validator != "age" and is_probable_question_number(clean):
        return False
    if validator == "name":
        return is_probable_name_value(clean)
    if validator == "email":
        return bool(re.search(regex or EMAIL_RE, clean))
    if validator == "phone":
        return bool(re.search(regex or PHONE_RE, clean))
    if validator == "age":
        return bool(re.search(regex or AGE_RE, clean))
    return 0 < len(clean) <= 120


def padded(rect: fitz.Rect, padding: float) -> fitz.Rect:
    return fitz.Rect(
        rect.x0 - padding,
        rect.y0 - padding,
        rect.x1 + padding,
        rect.y1 + padding,
    )


def iter_lines(doc: fitz.Document) -> list[TextLine]:
    lines: list[TextLine] = []
    for page_index, page in enumerate(doc):
        data = page.get_text("dict", sort=True)
        for block_no, block in enumerate(data.get("blocks", [])):
            if block.get("type") != 0:
                continue
            for line_no, line in enumerate(block.get("lines", [])):
                text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
                if not text:
                    continue
                lines.append(
                    TextLine(
                        page_index=page_index,
                        text=text,
                        rect=fitz.Rect(line["bbox"]),
                        block_no=block_no,
                        line_no=line_no,
                    )
                )
    return lines


def find_regex_redactions(
    doc: fitz.Document,
    regex: str,
    reason: str,
    padding: float,
) -> list[Redaction]:
    redactions: list[Redaction] = []
    pattern = re.compile(regex)

    for page_index, page in enumerate(doc):
        words = page.get_text("words", sort=True)
        for word in words:
            text = word[4]
            match = pattern.search(text)
            if not match:
                continue
            rect = padded(fitz.Rect(word[:4]), padding)
            redactions.append(Redaction(page_index, rect, reason, match.group(0)))
    return redactions


def find_custom_value_redactions(
    doc: fitz.Document,
    values: Iterable[str],
    padding: float,
) -> list[Redaction]:
    redactions: list[Redaction] = []
    for page_index, page in enumerate(doc):
        for value in values:
            clean = value.strip()
            if not clean:
                continue
            for rect in page.search_for(clean):
                redactions.append(
                    Redaction(page_index, padded(rect, padding), "custom", clean)
                )
    return redactions


def find_value_after_label(
    lines: list[TextLine],
    labels: Iterable[str],
    value_kind: str,
    validator: str,
    regex: str | None,
    padding: float,
) -> list[Redaction]:
    redactions: list[Redaction] = []
    labels = tuple(labels)

    for index, line in enumerate(lines):
        if not is_label_line(line.text, labels):
            continue

        for candidate in lines[index + 1 : index + 10]:
            if candidate.page_index != line.page_index:
                break
            if not value_matches_validator(candidate.text, validator, regex):
                continue
            redactions.append(
                Redaction(
                    candidate.page_index,
                    padded(candidate.rect, padding),
                    value_kind,
                    candidate.text,
                )
            )
            break

    return redactions


def dedupe_redactions(redactions: Iterable[Redaction]) -> list[Redaction]:
    seen: set[tuple[int, int, int, int, int, str]] = set()
    unique: list[Redaction] = []

    for item in redactions:
        key = (
            item.page_index,
            round(item.rect.x0),
            round(item.rect.y0),
            round(item.rect.x1),
            round(item.rect.y1),
            item.reason,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)

    return unique


def detect_redactions(
    doc: fitz.Document,
    rules: dict[str, dict[str, object]],
    options: ProcessOptions,
) -> list[Redaction]:
    lines = iter_lines(doc)
    redactions: list[Redaction] = []

    for key in sorted(options.categories):
        rule = rules.get(key)
        if not rule:
            continue

        labels = tuple(str(label) for label in rule.get("labels", []))
        validator = str(rule.get("validator", "free_text"))
        regex = rule.get("regex")
        regex_text = str(regex) if regex else None

        if key == "email" and options.all_emails:
            redactions.extend(find_regex_redactions(doc, regex_text or EMAIL_RE, key, options.padding))
        elif regex_text and options.all_regex:
            redactions.extend(find_regex_redactions(doc, regex_text, key, options.padding))

        redactions.extend(
            find_value_after_label(
                lines=lines,
                labels=labels,
                value_kind=key,
                validator=validator,
                regex=regex_text,
                padding=options.padding,
            )
        )

    redactions.extend(find_custom_value_redactions(doc, options.custom_values, options.padding))
    return dedupe_redactions(redactions)


def make_output_path(input_path: Path, input_root: Path, output_root: Path) -> Path:
    try:
        relative = input_path.relative_to(input_root)
    except ValueError:
        relative = Path(input_path.name)
    return output_root / relative


def collect_pdf_files(input_path: Path) -> list[Path]:
    if input_path.is_file():
        if input_path.suffix.lower() != ".pdf":
            raise ValueError(f"Input file is not a PDF: {input_path}")
        return [input_path]
    if input_path.is_dir():
        return sorted(path for path in input_path.rglob("*.pdf") if path.is_file())
    raise ValueError(f"Input path does not exist: {input_path}")


def process_pdf(
    input_pdf: Path,
    output_pdf: Path,
    rules: dict[str, dict[str, object]],
    options: ProcessOptions,
) -> FileResult:
    doc = fitz.open(input_pdf)
    try:
        redactions = detect_redactions(doc, rules, options)
        if options.dry_run:
            return FileResult(input_pdf, output_pdf, redactions, "dry-run")
        if not redactions:
            output_pdf.parent.mkdir(parents=True, exist_ok=True)
            doc.save(output_pdf, garbage=4, deflate=True)
            return FileResult(input_pdf, output_pdf, redactions, "copied")

        for item in redactions:
            page = doc[item.page_index]
            page.add_redact_annot(item.rect, fill=(0, 0, 0))
        for page in doc:
            page.apply_redactions()

        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        if output_pdf.exists() and not options.overwrite:
            raise FileExistsError(f"Output file already exists: {output_pdf}")
        doc.save(output_pdf, garbage=4, deflate=True)
        return FileResult(input_pdf, output_pdf, redactions, "redacted")
    finally:
        doc.close()


def process_path(
    input_path: Path,
    output_dir: Path,
    rules: dict[str, dict[str, object]],
    options: ProcessOptions,
    progress: ProgressCallback | None = None,
) -> list[FileResult]:
    input_path = input_path.expanduser().resolve()
    output_dir = output_dir.expanduser().resolve()
    files = collect_pdf_files(input_path)
    input_root = input_path if input_path.is_dir() else input_path.parent

    if not files:
        raise ValueError(f"No PDF files found in: {input_path}")

    results: list[FileResult] = []
    total = len(files)
    for index, input_pdf in enumerate(files, start=1):
        output_pdf = make_output_path(input_pdf, input_root, output_dir)
        if progress:
            progress(f"[{index}/{total}] Processing {input_pdf.name}")
        try:
            result = process_pdf(input_pdf, output_pdf, rules, options)
        except Exception as exc:  # noqa: BLE001 - batch should continue
            result = FileResult(input_pdf, output_pdf, [], "error", str(exc))
        results.append(result)
        if progress:
            progress(format_result(result))
    return results


def format_result(result: FileResult) -> str:
    if result.status == "error":
        return f"ERROR: {result.input_path.name}: {result.error}"
    if result.status == "dry-run":
        return f"DRY RUN: {result.input_path.name}: {len(result.redactions)} redaction(s)"
    if result.status == "copied":
        return f"COPIED: {result.input_path.name}: no matches"
    return f"OK: {result.input_path.name}: {len(result.redactions)} redaction(s)"


def print_summary(results: list[FileResult]) -> None:
    total = len(results)
    failed = sum(1 for item in results if item.status == "error")
    redacted = sum(1 for item in results if item.status == "redacted")
    copied = sum(1 for item in results if item.status == "copied")
    dry = sum(1 for item in results if item.status == "dry-run")

    print("\nSummary")
    print(f"- files: {total}")
    print(f"- redacted: {redacted}")
    print(f"- copied without matches: {copied}")
    print(f"- dry-run: {dry}")
    print(f"- errors: {failed}")

    for result in results:
        if result.status == "error":
            print(format_result(result))
            continue
        if result.redactions:
            print(f"\n{result.input_path.name}")
            for item in result.redactions:
                print(f"  page {item.page_index + 1}: {item.reason}: {item.text!r}")


def create_default_folders() -> None:
    DEFAULT_INPUT_DIR.mkdir(exist_ok=True)
    DEFAULT_OUTPUT_DIR.mkdir(exist_ok=True)


def write_default_config(config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    if config_path.exists():
        return
    payload = {
        "categories": {
            key: {
                "title": value["title"],
                "enabled_by_default": value["enabled_by_default"],
                "validator": value["validator"],
                "labels": value["labels"],
                **({"regex": value["regex"]} if "regex" in value else {}),
            }
            for key, value in DEFAULT_RULES.items()
        }
    }
    config_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def save_rules(rules: dict[str, dict[str, object]], config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    payload = {"categories": rules}
    config_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def make_rule_key(title: str) -> str:
    key = normalize(title).replace(" ", "_").replace("-", "_")
    key = re.sub(r"[^a-z0-9_]", "", key)
    key = re.sub(r"_+", "_", key).strip("_")
    return key or "custom_field"


def unique_rule_key(base_key: str, rules: dict[str, dict[str, object]]) -> str:
    if base_key not in rules:
        return base_key
    index = 2
    while f"{base_key}_{index}" in rules:
        index += 1
    return f"{base_key}_{index}"


def safe_filename(name: str) -> str:
    clean = Path(name).name.strip()
    clean = re.sub(r"[^A-Za-z0-9._ -]", "_", clean)
    clean = clean.strip(" .")
    return clean or "document.pdf"


def add_rule(
    rules: dict[str, dict[str, object]],
    title: str,
    labels: list[str],
    validator: str = "free_text",
    enabled_by_default: bool = False,
    regex: str | None = None,
) -> str:
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Field name is required.")
    if validator not in VALIDATORS:
        raise ValueError(f"Validator must be one of: {', '.join(VALIDATORS)}")
    clean_labels = [label.strip() for label in labels if label.strip()]
    if not clean_labels:
        raise ValueError("Add at least one field label.")

    key = unique_rule_key(make_rule_key(clean_title), rules)
    rule: dict[str, object] = {
        "title": clean_title,
        "enabled_by_default": enabled_by_default,
        "validator": validator,
        "labels": clean_labels,
    }
    if regex:
        rule["regex"] = regex
    rules[key] = rule
    return key


def parse_csv_values(values: list[str] | None) -> list[str]:
    parsed: list[str] = []
    for value in values or []:
        parsed.extend(part.strip() for part in value.split(",") if part.strip())
    return parsed


def parse_categories(raw: str | None, rules: dict[str, dict[str, object]]) -> set[str]:
    if raw is None or raw.strip().lower() in {"", "default"}:
        return default_categories(rules)
    if raw.strip().lower() in {"all", "*"}:
        return set(rules)
    aliases = {"both": "name,email", "names": "name", "emails": "email"}
    raw = aliases.get(raw.strip().lower(), raw)
    categories = {part.strip() for part in raw.split(",") if part.strip()}
    unknown = categories - set(rules)
    if unknown:
        raise ValueError(f"Unknown categories: {', '.join(sorted(unknown))}")
    return categories


def print_fields(rules: dict[str, dict[str, object]]) -> None:
    print(f"{APP_NAME} fields")
    for key, rule in rules.items():
        default_mark = " default" if rule.get("enabled_by_default") else ""
        labels = ", ".join(str(label) for label in rule.get("labels", [])[:4])
        if len(rule.get("labels", [])) > 4:
            labels += ", ..."
        print(f"- {key}: {rule.get('title', key)} [{rule.get('validator', 'free_text')}]{default_mark}")
        print(f"  labels: {labels}")


def interactive_cli(rules: dict[str, dict[str, object]]) -> tuple[Path, Path, ProcessOptions]:
    create_default_folders()
    print(APP_NAME)
    print(f"Default input folder: {DEFAULT_INPUT_DIR}")
    print(f"Default output folder: {DEFAULT_OUTPUT_DIR}")

    input_text = input("Input PDF/folder [input]: ").strip()
    output_text = input("Output folder [output]: ").strip()

    print("\nWhat to hide? Press Enter for default: name + email.")
    for index, (key, rule) in enumerate(rules.items(), start=1):
        default_mark = " default" if rule.get("enabled_by_default") else ""
        print(f"{index}. {key} - {rule.get('title', key)}{default_mark}")
    print("all. Everything configured")

    category_text = input("Categories (comma-separated, e.g. name,email,age) [default]: ").strip()
    custom_text = input("Exact extra values to hide, comma-separated [none]: ").strip()

    input_path = Path(input_text).expanduser() if input_text else DEFAULT_INPUT_DIR
    output_dir = Path(output_text).expanduser() if output_text else DEFAULT_OUTPUT_DIR
    categories = parse_categories(category_text or None, rules)
    custom_values = parse_csv_values([custom_text]) if custom_text else []

    options = ProcessOptions(categories=categories, custom_values=custom_values)
    return input_path, output_dir, options


def run_web_gui() -> int:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse
    import base64
    import uuid
    import webbrowser

    create_default_folders()
    write_default_config()
    WEB_WORK_DIR.mkdir(exist_ok=True)
    rules = load_rules()
    jobs: dict[str, dict[str, object]] = {}
    rules_lock = threading.Lock()
    jobs_lock = threading.Lock()

    def serializable_rules() -> list[dict[str, object]]:
        return [
            {
                "key": key,
                "title": rule.get("title", key),
                "validator": rule.get("validator", "free_text"),
                "enabled_by_default": bool(rule.get("enabled_by_default", False)),
                "labels": list(rule.get("labels", [])),
            }
            for key, rule in rules.items()
        ]

    def result_payload(results: list[FileResult], job_id: str | None = None) -> list[dict[str, object]]:
        return [
            {
                "index": index,
                "input": str(result.input_path),
                "output": str(result.output_path),
                "status": result.status,
                "error": result.error,
                "download_url": (
                    f"/api/download?id={job_id}&index={index}"
                    if job_id and result.status in {"redacted", "copied"} and result.output_path.exists()
                    else None
                ),
                "redactions": [
                    {
                        "page": item.page_index + 1,
                        "reason": item.reason,
                        "text": item.text,
                    }
                    for item in result.redactions
                ],
            }
            for index, result in enumerate(results)
        ]

    page_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{APP_NAME}</title>
  <style>
    :root {{
      color-scheme: light;
      --bg: #f6f7f9;
      --panel: #ffffff;
      --line: #d8dde6;
      --text: #1d2430;
      --muted: #647084;
      --accent: #185abc;
      --accent-dark: #124494;
      --danger: #b3261e;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
    }}
    main {{
      width: min(1120px, calc(100vw - 32px));
      margin: 24px auto;
    }}
    header {{
      margin-bottom: 18px;
    }}
    h1 {{
      margin: 0 0 4px;
      font-size: 32px;
      letter-spacing: 0;
    }}
    p {{
      margin: 0;
      color: var(--muted);
      line-height: 1.45;
    }}
    section {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 18px;
      margin-bottom: 14px;
    }}
    h2 {{
      margin: 0 0 12px;
      font-size: 17px;
    }}
    label {{
      display: block;
      font-weight: 600;
      margin-bottom: 6px;
    }}
    input, select {{
      width: 100%;
      min-height: 38px;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 8px 10px;
      font: inherit;
      background: #fff;
    }}
    .grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 14px;
    }}
    .fields {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 8px 14px;
    }}
    .check {{
      display: flex;
      align-items: flex-start;
      gap: 9px;
      padding: 9px 10px;
      border: 1px solid var(--line);
      border-radius: 7px;
      min-height: 48px;
    }}
    .check input {{
      width: auto;
      min-height: auto;
      margin-top: 3px;
    }}
    .check span {{
      display: block;
      font-weight: 650;
    }}
    .check small {{
      display: block;
      color: var(--muted);
      margin-top: 2px;
    }}
    .row {{
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      align-items: center;
    }}
    button {{
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 9px 14px;
      background: #fff;
      font: inherit;
      font-weight: 700;
      cursor: pointer;
    }}
    button.primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
      padding: 12px 18px;
      font-size: 16px;
    }}
    button.primary:hover {{ background: var(--accent-dark); }}
    button:disabled {{
      opacity: .55;
      cursor: not-allowed;
    }}
    .options {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 8px;
    }}
    .option {{
      display: flex;
      gap: 8px;
      align-items: center;
      color: var(--text);
      font-weight: 500;
    }}
    .option input {{ width: auto; min-height: auto; }}
    progress {{
      width: 100%;
      height: 16px;
    }}
    pre {{
      margin: 10px 0 0;
      padding: 12px;
      min-height: 160px;
      max-height: 280px;
      overflow: auto;
      border-radius: 7px;
      background: #111827;
      color: #e5e7eb;
      font-size: 13px;
      line-height: 1.45;
      white-space: pre-wrap;
    }}
    .hint {{
      color: var(--muted);
      font-size: 13px;
      margin-top: 4px;
    }}
    .downloads {{
      display: grid;
      gap: 8px;
      margin-top: 10px;
    }}
    .downloads a {{
      display: inline-flex;
      width: fit-content;
      color: var(--accent);
      font-weight: 700;
      text-decoration: none;
    }}
    .downloads a:hover {{ text-decoration: underline; }}
    .error {{ color: var(--danger); }}
    @media (max-width: 760px) {{
      .grid {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
<main>
  <header>
    <h1>{APP_NAME}</h1>
    <p>Select fields, add your own labels, and create redacted PDF copies without touching originals.</p>
  </header>

  <section>
    <h2>Files</h2>
    <div class="grid">
      <div>
        <label for="inputPath">Input PDF or folder</label>
        <input id="inputPath">
        <div class="hint">Default: input folder inside this project.</div>
      </div>
      <div>
        <label for="outputPath">Output folder</label>
        <input id="outputPath">
        <div class="hint">Copies are saved with the same file names.</div>
      </div>
      <div style="grid-column: 1 / -1;">
        <label for="uploadFiles">Or attach PDF files directly</label>
        <input id="uploadFiles" type="file" accept="application/pdf,.pdf" multiple>
        <div class="hint">Attached files are processed in a temporary local workspace and can be downloaded after processing.</div>
      </div>
    </div>
  </section>

  <section>
    <div class="row" style="justify-content: space-between; margin-bottom: 12px;">
      <h2 style="margin: 0;">What to hide</h2>
      <div class="row">
        <button id="defaultBtn" type="button">Default</button>
        <button id="allBtn" type="button">All</button>
        <button id="clearBtn" type="button">Clear</button>
      </div>
    </div>
    <div id="fields" class="fields"></div>
  </section>

  <section>
    <h2>Add a custom field</h2>
    <div class="grid">
      <div>
        <label for="fieldTitle">Field name</label>
        <input id="fieldTitle" placeholder="Student IDs">
      </div>
      <div>
        <label for="fieldValidator">Value type</label>
        <select id="fieldValidator">
          <option value="free_text">Any text</option>
          <option value="name">Name</option>
          <option value="email">Email</option>
          <option value="phone">Phone</option>
          <option value="age">Age</option>
        </select>
      </div>
      <div style="grid-column: 1 / -1;">
        <label for="fieldLabels">Labels in PDF</label>
        <input id="fieldLabels" placeholder="Student ID, Participant ID">
        <div class="hint">Use the question labels that appear before the answer.</div>
      </div>
    </div>
    <div class="row" style="margin-top: 12px;">
      <label class="option"><input id="fieldDefault" type="checkbox"> Enable by default</label>
      <button id="addFieldBtn" type="button">Add field</button>
      <span id="fieldMessage" class="hint"></span>
    </div>
  </section>

  <section>
    <h2>Options</h2>
    <label for="customValues">Exact extra values to hide</label>
    <input id="customValues" placeholder="Jane Doe, jane@example.com">
    <div class="options" style="margin-top: 12px;">
      <label class="option"><input id="dryRun" type="checkbox"> Preview only</label>
      <label class="option"><input id="allEmails" type="checkbox"> Hide all emails in document</label>
      <label class="option"><input id="allRegex" type="checkbox"> Use regex globally for selected fields</label>
    </div>
  </section>

  <section>
    <div class="row" style="justify-content: space-between;">
      <h2 style="margin: 0;">Run</h2>
      <button id="startBtn" class="primary" type="button">Hide in PDFs</button>
    </div>
    <progress id="progress" value="0" max="1"></progress>
    <p id="status" class="hint">Ready</p>
    <div id="downloads" class="downloads"></div>
    <pre id="log"></pre>
  </section>
</main>

<script>
let state = null;
let currentJob = null;

const $ = (id) => document.getElementById(id);
const log = (line) => {{
  $("log").textContent += line + "\\n";
  $("log").scrollTop = $("log").scrollHeight;
}};

async function api(path, options = {{}}) {{
  const response = await fetch(path, {{
    headers: {{ "Content-Type": "application/json" }},
    ...options
  }});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Request failed");
  return data;
}}

function fileToBase64(file) {{
  return new Promise((resolve, reject) => {{
    const reader = new FileReader();
    reader.onload = () => {{
      const text = String(reader.result || "");
      resolve(text.includes(",") ? text.split(",", 2)[1] : text);
    }};
    reader.onerror = () => reject(reader.error || new Error("Could not read file"));
    reader.readAsDataURL(file);
  }});
}}

function renderFields() {{
  const box = $("fields");
  box.innerHTML = "";
  for (const rule of state.rules) {{
    const id = "field_" + rule.key;
    const label = document.createElement("label");
    label.className = "check";
    label.innerHTML = `
      <input type="checkbox" id="${{id}}" data-key="${{rule.key}}" ${{rule.enabled_by_default ? "checked" : ""}}>
      <div><span>${{rule.title}}</span><small>${{rule.key}} · ${{rule.validator}}</small></div>
    `;
    box.appendChild(label);
  }}
}}

function setSelection(mode) {{
  document.querySelectorAll("#fields input[type='checkbox']").forEach((input) => {{
    const rule = state.rules.find((item) => item.key === input.dataset.key);
    input.checked = mode === "all" ? true : mode === "clear" ? false : !!rule.enabled_by_default;
  }});
}}

async function loadState() {{
  state = await api("/api/state");
  $("inputPath").value = state.input_dir;
  $("outputPath").value = state.output_dir;
  renderFields();
}}

async function addField() {{
  $("fieldMessage").textContent = "";
  const payload = {{
    title: $("fieldTitle").value,
    labels: $("fieldLabels").value,
    validator: $("fieldValidator").value,
    enabled_by_default: $("fieldDefault").checked
  }};
  const data = await api("/api/add-field", {{ method: "POST", body: JSON.stringify(payload) }});
  state.rules = data.rules;
  renderFields();
  const checkbox = document.querySelector(`#fields input[data-key="${{data.key}}"]`);
  if (checkbox) checkbox.checked = true;
  $("fieldTitle").value = "";
  $("fieldLabels").value = "";
  $("fieldDefault").checked = false;
  $("fieldMessage").textContent = "Added.";
}}

async function startJob() {{
  $("log").textContent = "";
  $("downloads").innerHTML = "";
  $("status").textContent = "Starting...";
  $("startBtn").disabled = true;
  const categories = Array.from(document.querySelectorAll("#fields input:checked")).map((input) => input.dataset.key);
  const attachedFiles = Array.from($("uploadFiles").files || []);
  const files = [];
  for (const file of attachedFiles) {{
    files.push({{ name: file.name, data: await fileToBase64(file) }});
  }}
  const payload = {{
    input: $("inputPath").value,
    output: $("outputPath").value,
    files,
    categories,
    custom_values: $("customValues").value,
    dry_run: $("dryRun").checked,
    all_emails: $("allEmails").checked,
    all_regex: $("allRegex").checked
  }};
  const data = await api("/api/start", {{ method: "POST", body: JSON.stringify(payload) }});
  currentJob = data.job_id;
  pollJob();
}}

async function pollJob() {{
  if (!currentJob) return;
  const job = await api("/api/job?id=" + encodeURIComponent(currentJob));
  $("progress").max = Math.max(job.total || 1, 1);
  $("progress").value = job.progress || 0;
  $("status").textContent = job.status_text || job.status;
  $("log").textContent = (job.logs || []).join("\\n");
  $("log").scrollTop = $("log").scrollHeight;
  if (job.status === "running") {{
    setTimeout(pollJob, 600);
  }} else {{
    $("startBtn").disabled = false;
    $("downloads").innerHTML = "";
    for (const item of job.results || []) {{
      if (item.download_url) {{
        const link = document.createElement("a");
        const name = String(item.output || "redacted.pdf").split(/[\\\\/]/).pop();
        link.href = item.download_url;
        link.textContent = "Download " + name;
        link.download = name;
        $("downloads").appendChild(link);
      }}
    }}
    if (job.status === "error") {{
      $("status").innerHTML = `<span class="error">${{job.error}}</span>`;
    }}
  }}
}}

$("defaultBtn").addEventListener("click", () => setSelection("default"));
$("allBtn").addEventListener("click", () => setSelection("all"));
$("clearBtn").addEventListener("click", () => setSelection("clear"));
$("addFieldBtn").addEventListener("click", () => addField().catch((error) => $("fieldMessage").textContent = error.message));
$("startBtn").addEventListener("click", () => startJob().catch((error) => {{
  $("startBtn").disabled = false;
  $("status").innerHTML = `<span class="error">${{error.message}}</span>`;
}}));
loadState().catch((error) => log("ERROR: " + error.message));
</script>
</body>
</html>
"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def send_json(self, payload: dict[str, object], status: int = 200) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def read_json(self) -> dict[str, object]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/":
                data = page_html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if parsed.path == "/api/state":
                with rules_lock:
                    payload = {
                        "app": APP_NAME,
                        "input_dir": str(DEFAULT_INPUT_DIR),
                        "output_dir": str(DEFAULT_OUTPUT_DIR),
                        "rules": serializable_rules(),
                    }
                self.send_json(payload)
                return
            if parsed.path == "/api/job":
                job_id = parse_qs(parsed.query).get("id", [""])[0]
                with jobs_lock:
                    job = jobs.get(job_id)
                    if not job:
                        self.send_json({"error": "Job not found."}, 404)
                        return
                    self.send_json(job)
                return
            if parsed.path == "/api/download":
                query = parse_qs(parsed.query)
                job_id = query.get("id", [""])[0]
                try:
                    index = int(query.get("index", ["-1"])[0])
                except ValueError:
                    self.send_json({"error": "Invalid download index."}, 400)
                    return
                with jobs_lock:
                    job = jobs.get(job_id)
                    results = list(job.get("results", [])) if job else []
                if not job or not 0 <= index < len(results):
                    self.send_json({"error": "Download not found."}, 404)
                    return
                output_path = Path(str(results[index].get("output", ""))).resolve()
                try:
                    output_path.relative_to(WEB_WORK_DIR.resolve())
                except ValueError:
                    self.send_json({"error": "Download is only available for attached files."}, 403)
                    return
                if not output_path.exists():
                    self.send_json({"error": "Output file is missing."}, 404)
                    return
                data = output_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", f'attachment; filename="{output_path.name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_json({"error": "Not found."}, 404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            try:
                body = self.read_json()
                if parsed.path == "/api/add-field":
                    with rules_lock:
                        key = add_rule(
                            rules=rules,
                            title=str(body.get("title", "")),
                            labels=parse_csv_values([str(body.get("labels", ""))]),
                            validator=str(body.get("validator", "free_text")),
                            enabled_by_default=bool(body.get("enabled_by_default", False)),
                        )
                        save_rules(rules)
                        self.send_json({"key": key, "rules": serializable_rules()})
                    return
                if parsed.path == "/api/start":
                    categories = set(body.get("categories", []))
                    if not categories:
                        raise ValueError("Select at least one field to hide.")
                    job_id = uuid.uuid4().hex
                    job = {
                        "status": "running",
                        "status_text": "Queued",
                        "progress": 0,
                        "total": 1,
                        "logs": [],
                        "results": [],
                    }
                    with jobs_lock:
                        jobs[job_id] = job

                    def set_job(**updates: object) -> None:
                        with jobs_lock:
                            job.update(updates)

                    def add_log(message: str) -> None:
                        with jobs_lock:
                            job["logs"].append(message)
                            job["status_text"] = message
                        match = re.match(r"^\[(\d+)/(\d+)\]", message)
                        if match:
                            set_job(progress=int(match.group(1)), total=int(match.group(2)))

                    def worker() -> None:
                        try:
                            attached_files = list(body.get("files", []))
                            if attached_files:
                                job_root = WEB_WORK_DIR / job_id
                                input_path = job_root / "input"
                                output_path = job_root / "output"
                                input_path.mkdir(parents=True, exist_ok=True)
                                output_path.mkdir(parents=True, exist_ok=True)
                                used_names: set[str] = set()
                                for item in attached_files:
                                    if not isinstance(item, dict):
                                        continue
                                    filename = safe_filename(str(item.get("name", "document.pdf")))
                                    if not filename.lower().endswith(".pdf"):
                                        filename += ".pdf"
                                    stem = Path(filename).stem
                                    suffix = Path(filename).suffix
                                    final_name = filename
                                    counter = 2
                                    while final_name in used_names:
                                        final_name = f"{stem}_{counter}{suffix}"
                                        counter += 1
                                    used_names.add(final_name)
                                    file_data = base64.b64decode(str(item.get("data", "")), validate=True)
                                    (input_path / final_name).write_bytes(file_data)
                            else:
                                input_path = Path(str(body.get("input", DEFAULT_INPUT_DIR)))
                                output_path = Path(str(body.get("output", DEFAULT_OUTPUT_DIR)))
                            files = collect_pdf_files(input_path.expanduser())
                            set_job(total=len(files), progress=0, status_text=f"Starting: {len(files)} PDF file(s)")
                            options = ProcessOptions(
                                categories=categories,
                                all_emails=bool(body.get("all_emails", False)),
                                all_regex=bool(body.get("all_regex", False)),
                                custom_values=parse_csv_values([str(body.get("custom_values", ""))]),
                                dry_run=bool(body.get("dry_run", False)),
                            )
                            results = process_path(input_path, output_path, rules, options, progress=add_log)
                            errors = sum(1 for item in results if item.status == "error")
                            set_job(
                                status="done",
                                status_text=f"Done: {len(results)} file(s), {errors} error(s)",
                                progress=len(files),
                                results=result_payload(results, job_id if attached_files else None),
                            )
                        except Exception as exc:  # noqa: BLE001 - return friendly job error
                            set_job(status="error", status_text="Error", error=str(exc))

                    threading.Thread(target=worker, daemon=True).start()
                    self.send_json({"job_id": job_id})
                    return
                self.send_json({"error": "Not found."}, 404)
            except Exception as exc:  # noqa: BLE001 - API should report user-facing errors
                self.send_json({"error": str(exc)}, 400)

    server: ThreadingHTTPServer | None = None
    for port in range(8765, 8785):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        print("Could not start local app: no free port found.", file=sys.stderr)
        return 1

    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"{APP_NAME} is running at {url}")
    print("Press Ctrl+C to stop.")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


def run_gui() -> int:
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ModuleNotFoundError:
        print("Tkinter is not available in this Python. Starting the local desktop-style web app.")
        return run_web_gui()

    create_default_folders()
    write_default_config()
    rules = load_rules()

    root = tk.Tk()
    root.title(APP_NAME)
    root.geometry("980x760")
    root.minsize(880, 680)

    try:
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Title.TLabel", font=("Helvetica", 22, "bold"))
        style.configure("Subtitle.TLabel", font=("Helvetica", 11))
        style.configure("Primary.TButton", font=("Helvetica", 13, "bold"), padding=(14, 10))
        style.configure("Action.TButton", padding=(10, 6))
        style.configure("Card.TLabelframe", padding=12)
        style.configure("Card.TLabelframe.Label", font=("Helvetica", 11, "bold"))
    except tk.TclError:
        pass

    input_var = tk.StringVar(value=str(DEFAULT_INPUT_DIR))
    output_var = tk.StringVar(value=str(DEFAULT_OUTPUT_DIR))
    dry_run_var = tk.BooleanVar(value=False)
    all_emails_var = tk.BooleanVar(value=False)
    all_regex_var = tk.BooleanVar(value=False)
    custom_values_var = tk.StringVar()
    field_title_var = tk.StringVar()
    field_labels_var = tk.StringVar()
    field_validator_var = tk.StringVar(value="free_text")
    field_default_var = tk.BooleanVar(value=False)
    category_vars = {
        key: tk.BooleanVar(value=bool(rule.get("enabled_by_default", False)))
        for key, rule in rules.items()
    }
    log_queue: queue.Queue[object] = queue.Queue()
    running = tk.BooleanVar(value=False)

    main = ttk.Frame(root, padding=18)
    main.pack(fill="both", expand=True)
    main.columnconfigure(0, weight=1)
    main.rowconfigure(4, weight=1)

    header = ttk.Frame(main)
    header.grid(row=0, column=0, sticky="ew")
    header.columnconfigure(0, weight=1)
    ttk.Label(header, text=APP_NAME, style="Title.TLabel").grid(row=0, column=0, sticky="w")
    ttk.Label(
        header,
        text="Choose PDF files, select what to hide, then create protected copies.",
        style="Subtitle.TLabel",
    ).grid(row=1, column=0, sticky="w", pady=(2, 0))

    def choose_input() -> None:
        path = filedialog.askdirectory(title="Choose input folder")
        if path:
            input_var.set(path)

    def choose_input_file() -> None:
        path = filedialog.askopenfilename(title="Choose PDF", filetypes=[("PDF files", "*.pdf")])
        if path:
            input_var.set(path)

    def choose_output() -> None:
        path = filedialog.askdirectory(title="Choose output folder")
        if path:
            output_var.set(path)

    paths = ttk.LabelFrame(main, text="Files", style="Card.TLabelframe")
    paths.grid(row=1, column=0, sticky="ew", pady=(18, 10))
    paths.columnconfigure(1, weight=1)

    ttk.Label(paths, text="Input PDF or folder").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=5)
    ttk.Entry(paths, textvariable=input_var).grid(row=0, column=1, sticky="ew", pady=5)
    ttk.Button(paths, text="Choose folder", command=choose_input, style="Action.TButton").grid(row=0, column=2, padx=(8, 0))
    ttk.Button(paths, text="Choose PDF", command=choose_input_file, style="Action.TButton").grid(row=0, column=3, padx=(8, 0))

    ttk.Label(paths, text="Output folder").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=5)
    ttk.Entry(paths, textvariable=output_var).grid(row=1, column=1, sticky="ew", pady=5)
    ttk.Button(paths, text="Choose folder", command=choose_output, style="Action.TButton").grid(row=1, column=2, columnspan=2, padx=(8, 0), sticky="ew")

    workspace = ttk.Frame(main)
    workspace.grid(row=2, column=0, sticky="nsew")
    workspace.columnconfigure(0, weight=3)
    workspace.columnconfigure(1, weight=2)

    categories_frame = ttk.LabelFrame(workspace, text="Hide these fields", style="Card.TLabelframe")
    categories_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
    categories_frame.columnconfigure(0, weight=1)

    category_buttons = ttk.Frame(categories_frame)
    category_buttons.grid(row=0, column=0, sticky="ew", pady=(0, 8))

    category_grid = ttk.Frame(categories_frame)
    category_grid.grid(row=1, column=0, sticky="ew")

    def refresh_categories() -> None:
        for child in category_grid.winfo_children():
            child.destroy()
        for key in rules:
            if key not in category_vars:
                category_vars[key] = tk.BooleanVar(value=bool(rules[key].get("enabled_by_default", False)))
        for index, (key, rule) in enumerate(rules.items()):
            text = f"{rule.get('title', key)} ({key})"
            checkbox = ttk.Checkbutton(category_grid, text=text, variable=category_vars[key])
            checkbox.grid(row=index // 2, column=index % 2, sticky="w", padx=(0, 18), pady=4)

    def select_defaults() -> None:
        for key, var in category_vars.items():
            var.set(bool(rules.get(key, {}).get("enabled_by_default", False)))

    def select_all() -> None:
        for var in category_vars.values():
            var.set(True)

    def clear_selection() -> None:
        for var in category_vars.values():
            var.set(False)

    ttk.Button(category_buttons, text="Default", command=select_defaults, style="Action.TButton").pack(side="left")
    ttk.Button(category_buttons, text="All", command=select_all, style="Action.TButton").pack(side="left", padx=(8, 0))
    ttk.Button(category_buttons, text="Clear", command=clear_selection, style="Action.TButton").pack(side="left", padx=(8, 0))

    settings = ttk.LabelFrame(workspace, text="Add fields and options", style="Card.TLabelframe")
    settings.grid(row=0, column=1, sticky="nsew")
    settings.columnconfigure(1, weight=1)

    ttk.Label(settings, text="New field name").grid(row=0, column=0, sticky="w", pady=4)
    ttk.Entry(settings, textvariable=field_title_var).grid(row=0, column=1, sticky="ew", pady=4)
    ttk.Label(settings, text="Labels in PDF").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(settings, textvariable=field_labels_var).grid(row=1, column=1, sticky="ew", pady=4)
    ttk.Label(settings, text="Value type").grid(row=2, column=0, sticky="w", pady=4)
    ttk.Combobox(settings, textvariable=field_validator_var, values=VALIDATORS, state="readonly").grid(row=2, column=1, sticky="ew", pady=4)
    ttk.Checkbutton(settings, text="Enable by default", variable=field_default_var).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

    def add_field_from_ui() -> None:
        try:
            key = add_rule(
                rules=rules,
                title=field_title_var.get(),
                labels=parse_csv_values([field_labels_var.get()]),
                validator=field_validator_var.get(),
                enabled_by_default=field_default_var.get(),
            )
            save_rules(rules)
            category_vars[key] = tk.BooleanVar(value=True)
            field_title_var.set("")
            field_labels_var.set("")
            field_validator_var.set("free_text")
            field_default_var.set(False)
            refresh_categories()
            append_log(f"Added field: {rules[key].get('title')} ({key})")
        except Exception as exc:  # noqa: BLE001 - show friendly UI error
            messagebox.showerror(APP_NAME, str(exc))

    ttk.Button(settings, text="Add field", command=add_field_from_ui, style="Action.TButton").grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 12))

    ttk.Label(settings, text="Exact values to hide").grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 4))
    ttk.Entry(settings, textvariable=custom_values_var).grid(row=6, column=0, columnspan=2, sticky="ew")
    ttk.Label(settings, text="Separate multiple values with commas.", style="Subtitle.TLabel").grid(row=7, column=0, columnspan=2, sticky="w", pady=(2, 10))

    ttk.Checkbutton(settings, text="Preview only", variable=dry_run_var).grid(row=8, column=0, columnspan=2, sticky="w", pady=2)
    ttk.Checkbutton(settings, text="Hide all emails in document", variable=all_emails_var).grid(row=9, column=0, columnspan=2, sticky="w", pady=2)
    ttk.Checkbutton(settings, text="Use regex globally for selected fields", variable=all_regex_var).grid(row=10, column=0, columnspan=2, sticky="w", pady=2)

    refresh_categories()

    action_frame = ttk.Frame(main)
    action_frame.grid(row=3, column=0, sticky="ew", pady=(14, 8))
    action_frame.columnconfigure(0, weight=1)

    progress_bar = ttk.Progressbar(action_frame, mode="determinate", maximum=1)
    progress_bar.grid(row=0, column=0, sticky="ew", padx=(0, 12))

    status_var = tk.StringVar(value="Ready")
    ttk.Label(action_frame, textvariable=status_var).grid(row=1, column=0, sticky="w", pady=(4, 0))

    log_frame = ttk.LabelFrame(main, text="Progress", style="Card.TLabelframe")
    log_frame.grid(row=4, column=0, sticky="nsew")
    log_frame.columnconfigure(0, weight=1)
    log_frame.rowconfigure(0, weight=1)

    log = tk.Text(log_frame, height=12, wrap="word", borderwidth=0)
    log.grid(row=0, column=0, sticky="nsew")
    scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=log.yview)
    scrollbar.grid(row=0, column=1, sticky="ns")
    log.configure(yscrollcommand=scrollbar.set)

    def append_log(message: str) -> None:
        log.configure(state="normal")
        log.insert("end", message + "\n")
        log.see("end")
        log.configure(state="disabled")

    def finish_run(results: list[FileResult]) -> None:
        errors = sum(1 for item in results if item.status == "error")
        redacted = sum(1 for item in results if item.status == "redacted")
        copied = sum(1 for item in results if item.status == "copied")
        dry = sum(1 for item in results if item.status == "dry-run")
        status_var.set(f"Done: {len(results)} file(s), {errors} error(s)")
        append_log("")
        append_log("Summary")
        append_log(f"- redacted: {redacted}")
        append_log(f"- copied without matches: {copied}")
        append_log(f"- preview only: {dry}")
        append_log(f"- errors: {errors}")

    def poll_log() -> None:
        while True:
            try:
                event = log_queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(event, tuple):
                kind = event[0]
                if kind == "log":
                    message = str(event[1])
                    append_log(message)
                    status_var.set(message)
                elif kind == "progress":
                    _, current, total = event
                    progress_bar.configure(maximum=max(int(total), 1))
                    progress_bar.configure(value=int(current))
                elif kind == "done":
                    finish_run(event[1])
                    running.set(False)
                    start_button.configure(state="normal")
                elif kind == "error":
                    message = str(event[1])
                    append_log(f"ERROR: {message}")
                    status_var.set("Error")
                    running.set(False)
                    start_button.configure(state="normal")
                    messagebox.showerror(APP_NAME, message)
            else:
                message = str(event)
                append_log(message)
                status_var.set(message)
        root.after(150, poll_log)

    def worker() -> None:
        try:
            selected = {key for key, var in category_vars.items() if var.get()}
            if not selected:
                raise ValueError("Choose at least one category.")
            input_path = Path(input_var.get())
            output_path = Path(output_var.get())
            total_files = len(collect_pdf_files(input_path.expanduser()))
            log_queue.put(("progress", 0, total_files))
            log_queue.put(("log", f"Starting: {total_files} PDF file(s)"))
            options = ProcessOptions(
                categories=selected,
                all_emails=all_emails_var.get(),
                all_regex=all_regex_var.get(),
                custom_values=parse_csv_values([custom_values_var.get()]),
                dry_run=dry_run_var.get(),
            )
            progress_re = re.compile(r"^\[(\d+)/(\d+)\]")

            def report(message: str) -> None:
                match = progress_re.match(message)
                if match:
                    log_queue.put(("progress", int(match.group(1)), int(match.group(2))))
                log_queue.put(("log", message))

            results = process_path(
                input_path,
                output_path,
                rules,
                options,
                progress=report,
            )
            log_queue.put(("done", results))
        except Exception as exc:  # noqa: BLE001 - GUI should show any problem
            log_queue.put(("error", str(exc)))

    def start() -> None:
        if running.get():
            return
        log.configure(state="normal")
        log.delete("1.0", "end")
        log.configure(state="disabled")
        running.set(True)
        progress_bar.configure(value=0, maximum=1)
        start_button.configure(state="disabled")
        threading.Thread(target=worker, daemon=True).start()

    start_button = ttk.Button(action_frame, text="Hide in PDFs", command=start, style="Primary.TButton")
    start_button.grid(row=0, column=1, sticky="e")

    log.configure(state="disabled")
    poll_log()
    root.mainloop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"{APP_NAME}: hide sensitive values in PDF files with black redaction boxes.",
    )
    parser.add_argument(
        "input",
        nargs="?",
        type=Path,
        help="Input PDF or folder. Default: ./input",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Output folder. Default: ./output",
    )
    parser.add_argument(
        "--hide",
        default="default",
        help="Categories to hide: default, all, or comma-separated keys like name,email,age.",
    )
    parser.add_argument(
        "--custom-value",
        action="append",
        help="Exact extra value(s) to hide anywhere, comma-separated.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="JSON rules file. Default: ./privypdf_rules.json",
    )
    parser.add_argument(
        "--padding",
        type=float,
        default=2.0,
        help="Extra black-box padding in PDF points. Default: 2.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print detected values without writing PDFs.",
    )
    parser.add_argument(
        "--all-emails",
        action="store_true",
        help="Hide every email address in the PDF, not only values after email labels.",
    )
    parser.add_argument(
        "--all-regex",
        action="store_true",
        help="For regex-backed categories, hide every matching value in the PDF.",
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="Create input/output folders and the default rules file.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Open the desktop app interface.",
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Process ./input to ./output without the interactive menu.",
    )
    parser.add_argument(
        "--list-fields",
        action="store_true",
        help="Show configured fields and labels.",
    )
    parser.add_argument(
        "--add-field",
        metavar="TITLE",
        help="Add a new field category to privypdf_rules.json and exit.",
    )
    parser.add_argument(
        "--field-label",
        action="append",
        help="Label(s) for --add-field, comma-separated. Example: --field-label 'Student ID,Participant ID'",
    )
    parser.add_argument(
        "--field-validator",
        choices=VALIDATORS,
        default="free_text",
        help="Value type for --add-field. Default: free_text.",
    )
    parser.add_argument(
        "--field-default",
        action="store_true",
        help="Enable the new --add-field category by default.",
    )
    parser.add_argument(
        "--field-regex",
        help="Optional regex used by the new --add-field category.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.gui:
        return run_web_gui()

    create_default_folders()
    write_default_config(args.config)
    rules = load_rules(args.config)

    if args.init:
        print(f"Created/checked folders: {DEFAULT_INPUT_DIR}, {DEFAULT_OUTPUT_DIR}")
        print(f"Created/checked config: {args.config}")
        return 0

    if args.list_fields:
        print_fields(rules)
        return 0

    if args.add_field:
        try:
            key = add_rule(
                rules=rules,
                title=args.add_field,
                labels=parse_csv_values(args.field_label),
                validator=args.field_validator,
                enabled_by_default=args.field_default,
                regex=args.field_regex,
            )
        except ValueError as exc:
            parser.error(str(exc))
        save_rules(rules, args.config)
        print(f"Added field: {rules[key].get('title')} ({key})")
        print(f"Config updated: {args.config}")
        return 0

    if args.input is None and len(sys.argv) == 1:
        input_path, output_dir, options = interactive_cli(rules)
    else:
        try:
            categories = parse_categories(args.hide, rules)
        except ValueError as exc:
            parser.error(str(exc))
        input_path = args.input or DEFAULT_INPUT_DIR
        output_dir = args.output_dir
        options = ProcessOptions(
            categories=categories,
            padding=args.padding,
            all_emails=args.all_emails,
            all_regex=args.all_regex,
            custom_values=parse_csv_values(args.custom_value),
            dry_run=args.dry_run,
        )

    print(f"Input: {input_path}")
    print(f"Output folder: {output_dir}")
    print(f"Categories: {', '.join(sorted(options.categories))}")

    try:
        results = process_path(input_path, output_dir, rules, options, progress=print)
    except Exception as exc:  # noqa: BLE001 - command should explain cleanly
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print_summary(results)
    return 1 if any(item.status == "error" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
