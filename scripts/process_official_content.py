#!/usr/bin/env python3
"""Extract, validate and publish original study material from official Ministry PDFs.

Publication is gated by strict schema validation, exact source-evidence matching,
grade/subject allowlists, answer-index checks, and official-domain checks.
"""
import hashlib
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from openai import OpenAI
from pypdf import PdfReader

ROOT = Path(".")
REPORT = ROOT / "source-monitor.json"
CURRICULUM = ROOT / "curriculum.json"
STATE = ROOT / "curriculum-source-state.json"
MAX_PDF_BYTES = 18 * 1024 * 1024
MAX_PDFS_PER_RUN = 4
MAX_PAGES_PER_PDF = 30
CHUNK_PAGES = 4

STAGES = [
    "الصف الأول الابتدائي", "الصف الثاني الابتدائي", "الصف الثالث الابتدائي",
    "الصف الرابع الابتدائي", "الصف الخامس الابتدائي", "الصف السادس الابتدائي",
    "الصف الأول الإعدادي", "الصف الثاني الإعدادي", "الصف الثالث الإعدادي",
    "الصف الأول الثانوي", "الصف الثاني الثانوي", "الصف الثالث الثانوي",
]
PRIMARY_1_3 = ["اللغة العربية", "اللغة الإنجليزية", "الرياضيات", "التربية الدينية",
               "التربية البدنية والصحية", "أنشطة التوكاتسو", "Connect Plus"]
PRIMARY_4_6 = ["اللغة العربية", "اللغة الإنجليزية", "الرياضيات", "العلوم",
               "الدراسات الاجتماعية", "تكنولوجيا المعلومات والاتصالات",
               "التربية الدينية", "المهارات والأنشطة", "Connect Plus"]
PREP = ["اللغة العربية", "اللغة الإنجليزية", "الرياضيات", "العلوم",
        "الدراسات الاجتماعية", "تكنولوجيا المعلومات والاتصالات",
        "التربية الدينية", "اللغة الأجنبية الثانية"]
SECONDARY = ["اللغة العربية", "اللغة الأجنبية الأولى", "الرياضيات", "الفيزياء",
             "الكيمياء", "الأحياء", "التاريخ", "الجغرافيا", "الفلسفة والمنطق",
             "علم النفس والاجتماع", "الإحصاء", "التربية الدينية",
             "اللغة الأجنبية الثانية", "البرمجة والذكاء الاصطناعي"]

def allowed_subjects(stage):
    i = STAGES.index(stage)
    return PRIMARY_1_3 if i <= 2 else PRIMARY_4_6 if i <= 5 else PREP if i <= 8 else SECONDARY

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "lessons": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "stage": {"type": "string", "enum": STAGES},
                    "term": {"type": "string", "enum": ["الفصل الدراسي الأول", "الفصل الدراسي الثاني"]},
                    "subject": {"type": "string"},
                    "unit": {"type": "string"},
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "example": {"type": "string"},
                    "activity": {"type": "string"},
                    "sourcePage": {"type": "integer"},
                    "evidence": {"type": "string"}
                },
                "required": ["stage", "term", "subject", "unit", "title", "body",
                             "example", "activity", "sourcePage", "evidence"]
            }
        },
        "questions": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "stage": {"type": "string", "enum": STAGES},
                    "term": {"type": "string", "enum": ["الفصل الدراسي الأول", "الفصل الدراسي الثاني"]},
                    "subject": {"type": "string"},
                    "question": {"type": "string"},
                    "choices": {"type": "array", "items": {"type": "string"}},
                    "answer": {"type": "integer"},
                    "why": {"type": "string"},
                    "sourcePage": {"type": "integer"},
                    "evidence": {"type": "string"}
                },
                "required": ["stage", "term", "subject", "question", "choices",
                             "answer", "why", "sourcePage", "evidence"]
            }
        }
    },
    "required": ["lessons", "questions"]
}

def load_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))

def official_url(url, expected_host=None):
    host = (urlparse(url).hostname or "").lower()
    if not (host == "moe.gov.eg" or host.endswith(".moe.gov.eg")
            or host == "studentbooks.moe.gov.eg"):
        return False
    if expected_host:
        return host == expected_host or host.endswith("." + expected_host)
    return True

def download_pdf(url):
    if not official_url(url):
        raise ValueError("PDF link is not on an official Ministry domain")
    req = urllib.request.Request(url, headers={"User-Agent": "ZakkerOfficialContentBot/1.0"})
    with urllib.request.urlopen(req, timeout=45) as response:
        final_url = response.geturl()
        if not official_url(final_url):
            raise ValueError("PDF redirected outside official Ministry domains")
        content_type = (response.headers.get("Content-Type") or "").lower()
        data = response.read(MAX_PDF_BYTES + 1)
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("PDF exceeds size limit")
    if not data.startswith(b"%PDF-") and "pdf" not in content_type:
        raise ValueError("Downloaded resource is not a PDF")
    return data

def extract_pages(data):
    reader = PdfReader(__import__("io").BytesIO(data))
    pages = []
    for i, page in enumerate(reader.pages[:MAX_PAGES_PER_PDF], start=1):
        text = (page.extract_text() or "").strip()
        text = re.sub(r"[ \t]+", " ", text)
        if len(text) > 100:
            pages.append((i, text[:12000]))
    return pages

def ask_model(client, pdf_url, page_chunk):
    page_text = "\n\n".join(
        f"--- PAGE {number} ---\n{text}" for number, text in page_chunk
    )
    prompt = f"""
أنت محرر محتوى تعليمي مصري. استخرج فقط ما يمكن إثباته من النص المرفق.
الرابط الرسمي للملف: {pdf_url}
الصفحات المتاحة وأرقامها ظاهرة في النص.

قواعد صارمة:
- لا تخمّن الصف أو المادة أو الفصل. إذا لم يظهر دليل واضح، لا تنشئ عناصر.
- الصف يجب أن يكون من الصف الأول الابتدائي إلى الثالث الثانوي.
- المادة يجب أن تكون مادة مناسبة للصف وفق قائمة المنهج العامة المعروفة؛ سيتم التحقق منها آليًا أيضًا.
- أنشئ شرحًا ومثالًا ونشاطًا أصليًا موجزًا، ولا تنسخ فقرات الكتاب أو أسئلته حرفيًا.
- الأسئلة اختيار من متعدد بأربعة اختيارات، وإجابة واحدة صحيحة، والشرح يجب أن تدعمه الصفحة.
- كل درس وسؤال يجب أن يتضمن sourcePage الصحيح ورقم الصفحة كما ظهر، وevidence مقتبسًا قصيرًا حرفيًا من الصفحة نفسها لإثبات الصف/المادة/المفهوم والإجابة.
- evidence يجب أن يكون نصًا موجودًا حرفيًا في الصفحة، لا تعِد صياغته.
- لا تنشئ محتوى عند غموض المنهج أو وجود نقص أو تشويش في النص.
- لا تتجاوز 3 دروس و5 أسئلة لكل مجموعة صفحات.
- اترك المصفوفات فارغة إذا لم تتوفر أدلة كافية.

النص:
{page_text}
"""
    response = client.responses.create(
        model=os.environ.get("OPENAI_MODEL", "gpt-6.2-sol"),
        input=prompt,
        text={"format": {"type": "json_schema", "name": "curriculum_extract",
                         "strict": True, "schema": SCHEMA}},
        max_output_tokens=5000,
    )
    if not response.output_text:
        raise ValueError("AI returned no structured output")
    return json.loads(response.output_text)

def validate_and_prepare(result, page_map, pdf_url, pdf_hash):
    lessons, questions = [], []
    for kind in ("lessons", "questions"):
        for item in result.get(kind, []):
            stage = item.get("stage")
            if stage not in STAGES or item.get("subject") not in allowed_subjects(stage):
                continue
            page_no = item.get("sourcePage")
            evidence = (item.get("evidence") or "").strip()
            page_text = page_map.get(page_no, "")
            if not page_text or len(evidence) < 12 or evidence not in page_text:
                continue
            if kind == "lessons":
                if not item.get("title") or len(item.get("body", "")) < 40:
                    continue
            else:
                choices = item.get("choices", [])
                answer = item.get("answer")
                if len(choices) != 4 or not isinstance(answer, int) or answer < 0 or answer > 3:
                    continue
                if not item.get("why") or len(item.get("question", "")) < 10:
                    continue
            stable = hashlib.sha256(
                f"{pdf_hash}|{kind}|{page_no}|{item.get('title') or item.get('question')}".encode("utf-8")
            ).hexdigest()[:18]
            common = {
                "id": stable,
                "stage": stage,
                "term": item["term"],
                "subject": item["subject"],
                "sourceUrl": pdf_url,
                "sourcePage": page_no,
                "sourceEvidence": evidence,
                "verification": "automated-source-evidence-checked"
            }
            if kind == "lessons":
                lessons.append({**common, **{k: item[k] for k in
                    ["unit", "title", "body", "example", "activity"]}})
            else:
                questions.append({**common, **{k: item[k] for k in
                    ["question", "choices", "answer", "why"]}})
    return lessons, questions

def main():
    if not os.environ.get("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is not configured; extraction/publishing skipped.")
        return 0
    report = load_json(REPORT, {"sources": []})
    curriculum = load_json(CURRICULUM, {
        "schemaVersion": 1, "contentVersion": "2026.12.04.1",
        "updatedAt": "2026-12-04", "lessons": [], "questions": []
    })
    state = load_json(STATE, {"processed": {}})
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    processed = state.setdefault("processed", {})
    existing_lesson_ids = {x.get("id") for x in curriculum.get("lessons", [])}
    existing_question_ids = {x.get("id") for x in curriculum.get("questions", [])}
    added_lessons, added_questions, attempted = [], [], 0

    for source in report.get("sources", []):
        if source.get("status") != "ok":
            continue
        for url in source.get("officialPdfLinks", []):
            if attempted >= MAX_PDFS_PER_RUN:
                break
            if not official_url(url):
                continue
            try:
                pdf_bytes = download_pdf(url)
                digest = hashlib.sha256(pdf_bytes).hexdigest()
                key = hashlib.sha256(url.encode("utf-8")).hexdigest()
                if processed.get(key) == digest:
                    continue
                pages = extract_pages(pdf_bytes)
                if not pages:
                    processed[key] = digest
                    continue
                attempted += 1
                for start in range(0, len(pages), CHUNK_PAGES):
                    chunk = pages[start:start + CHUNK_PAGES]
                    extracted = ask_model(client, url, chunk)
                    page_map = {number: text for number, text in chunk}
                    ls, qs = validate_and_prepare(extracted, page_map, url, digest)
                    added_lessons.extend(x for x in ls if x["id"] not in existing_lesson_ids)
                    added_questions.extend(x for x in qs if x["id"] not in existing_question_ids)
                processed[key] = digest
            except Exception as exc:
                print(f"Skipped official PDF {url}: {str(exc)[:300]}", file=sys.stderr)
        if attempted >= MAX_PDFS_PER_RUN:
            break

    if added_lessons or added_questions:
        curriculum.setdefault("lessons", []).extend(added_lessons)
        curriculum.setdefault("questions", []).extend(added_questions)
        now = datetime.now(timezone.utc)
        curriculum["updatedAt"] = now.date().isoformat()
        curriculum["contentVersion"] = now.strftime("%Y.%m.%d.%H%M")
        curriculum["note"] = "ملخصات وأسئلة أصلية مولدة من مصادر وزارة رسمية، مع فحص آلي للأدلة والصف والمادة. يلزم استمرار المراجعة التعليمية."
        CURRICULUM.write_text(json.dumps(curriculum, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"pdfsProcessed": attempted, "lessonsPublished": len(added_lessons),
                      "questionsPublished": len(added_questions)}, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
