# project_creator/llm.py
"""LLM interface for extracting project work metadata."""

import json
import re
from pathlib import Path
from typing import Optional, cast

from llm_client import LLMClient

from ..core import utils
from ..core.pdf import extract_text_per_page
from ..core.prompts import PromptTemplate, build_prompt
from ..core.types import ProjectMetadata, StudentInfo

_EMAIL_PATTERNS = (
    re.compile(r"[A-Z0-9._%+-]+@smail\.th-koeln\.de", re.IGNORECASE),
    re.compile(r"[A-Z0-9._%+-]+@th-koeln\.de", re.IGNORECASE),
)


def student_from_email_summary(config_folder: str | Path) -> Optional[StudentInfo]:
    """Extract a student name and email from the nearby email summary.

    Only the first 15 lines are inspected.  The student domain is preferred
    over the general TH Köln domain, as summaries can contain other contacts.
    """
    summary_path = Path(config_folder) / ".emails_summary.md"
    print(f"🔎 Prüfe Namens-Fallback: {summary_path}")
    try:
        with summary_path.open(encoding="utf-8") as summary_file:
            first_lines = "".join(summary_file.readline() for _ in range(15))
    except FileNotFoundError:
        print(f"ℹ️  Keine E-Mail-Zusammenfassung gefunden: {summary_path}")
        return None
    except (OSError, UnicodeError) as exc:
        print(f"⚠️  E-Mail-Zusammenfassung konnte nicht gelesen werden: {exc}")
        return None

    email = next(
        (
            match.group(0).lower()
            for pattern in _EMAIL_PATTERNS
            for match in pattern.finditer(first_lines)
        ),
        None,
    )
    if not email:
        print(f"ℹ️  Keine passende TH-Köln-Studierendenadresse in {summary_path} gefunden")
        return None

    local_part = email.split("@", 1)[0]
    name_parts = [part for part in re.split(r"[._-]+", local_part) if part]
    if len(name_parts) < 2:
        print(f"⚠️  E-Mail-Adresse enthält keinen verwertbaren Vor-/Nachnamen: {email}")
        return None

    first_name = name_parts[0].capitalize()
    last_name = " ".join(part.capitalize() for part in name_parts[1:])
    student = {
        "name": f"{first_name} {last_name}",
        "first_name": first_name,
        "last_name": last_name,
        "email": email,
    }
    print(f"✅ Studierendenname aus {summary_path} übernommen: {student['name']} ({email})")
    return student


def _missing_name(name: object) -> bool:
    return not name or str(name).strip().lower() in {
        "unknown",
        "unknown author",
        "unbekannt",
        "none",
        "null",
    }


def extract_project_metadata(
    pdf_path: str,
    llm_client: LLMClient,
    config_folder: str | Path | None = None,
) -> ProjectMetadata:
    """Extract metadata from a project work PDF (title page).

    This function reads the first two pages of the PDF and uses an LLM to
    extract relevant information such as student name, matriculation number,
    project title, examiner name, and work type.

    Args:
        pdf_path: Path to the project work PDF file.
        llm_client: LLMClient instance for API access.

    Returns:
        dict: Dictionary containing extracted metadata with keys:
            - "student_name": Full name of the student
            - "student_first_name": First name only (for gender detection)
            - "id_number": Student's matriculation number
            - "title": Title of the project work
            - "first_examiner": Name of the first examiner
            - "first_examiner_christian": Christian name of examiner
            - "first_examiner_family": Family name of examiner
            - "work_type": Type of work (e.g., "Praxisprojekt")
    """
    # The caller normally validates the PDF path before reaching this function.
    # Avoid loading native PDF parsers for missing files, especially in callers
    # that only need the email-summary fallback.
    pages_text = extract_text_per_page(pdf_path, max_pages=2) if Path(pdf_path).is_file() else {}
    sample_text = "\n\n".join([pages_text.get(i, "") for i in sorted(pages_text.keys())])

    if not sample_text.strip():
        print("   ⚠️  Warnung: Kein Text auf den ersten beiden Seiten der Projektarbeit gefunden.")

    prompt = build_prompt(PromptTemplate.EXTRACT_PROJECT_METADATA, text=sample_text)

    messages = [{"role": "user", "content": prompt}]
    content = llm_client.chat_completion(messages)

    cleaned_content = utils.clean_json_response(content)

    try:
        metadata = cast(ProjectMetadata, json.loads(cleaned_content))
    except json.JSONDecodeError as e:
        print(f"   ⚠️  Fehler beim Parsen der Projekt-Metadaten-JSON vom LLM: {e}")
        print(f"   📄 Roh-Antwort vom LLM:\n{content}")
        metadata = {"error": "Could not parse JSON", "raw": content, "students": []}
        if config_folder:
            print("⚠️  PDF-Metadaten konnten nicht geparst werden; starte E-Mail-Fallback.")
            fallback_student = student_from_email_summary(config_folder)
            if fallback_student:
                metadata["students"] = [fallback_student]
                metadata["student_name"] = fallback_student["name"]
                metadata["student_first_name"] = fallback_student["first_name"]
                metadata["student_email"] = fallback_student["email"]
            else:
                print("❌ E-Mail-Fallback lieferte keinen Studierendennamen.")
        return cast(ProjectMetadata, metadata)

    # Ensure "students" list exists
    if "students" not in metadata or not isinstance(metadata["students"], list):
        # Create it from single-student fields if they exist
        if "student_name" in metadata:
            student: StudentInfo = {}
            student_name = metadata.get("student_name")
            student_first_name = metadata.get("student_first_name")
            id_number = metadata.get("id_number")
            student_email = metadata.get("student_email")
            if student_name is not None:
                student["name"] = student_name
            if student_first_name is not None:
                student["first_name"] = student_first_name
            if id_number is not None:
                student["id_number"] = id_number
            if student_email is not None:
                student["email"] = student_email
            metadata["students"] = [student]
        else:
            metadata["students"] = []

    # Normalize single-student keys for backward compatibility if not present
    if metadata["students"] and "student_name" not in metadata:
        first_student = metadata["students"][0]
        metadata["student_name"] = first_student.get("name")
        metadata["student_first_name"] = first_student.get("first_name")
        metadata["id_number"] = first_student.get("id_number")
        metadata["student_email"] = first_student.get("email")

    # If the document does not identify the student, use the nearby summary.
    name_missing = (
        not metadata.get("students")
        or _missing_name(metadata.get("student_name"))
        or _missing_name(metadata["students"][0].get("name"))
    )
    if name_missing:
        print(
            "⚠️  Kein verwertbarer Studierendenname aus dem PDF/LLM-Ergebnis: "
            f"student_name={metadata.get('student_name')!r}"
        )
    if config_folder and name_missing:
        print("🔄 Verwende .emails_summary.md als Fallback für den Studierendennamen.")
        fallback_student = student_from_email_summary(config_folder)
        if fallback_student:
            metadata["students"] = [fallback_student]
            metadata["student_name"] = fallback_student["name"]
            metadata["student_first_name"] = fallback_student["first_name"]
            metadata["student_email"] = fallback_student["email"]
        else:
            print("❌ Kein Name aus .emails_summary.md übernommen.")
    elif name_missing:
        print("ℹ️  Kein config_folder angegeben; .emails_summary.md kann nicht geprüft werden.")

    return metadata
