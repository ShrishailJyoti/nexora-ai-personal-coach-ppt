import os
import io
import csv
import json
import asyncio
import smtplib
import re
import math
import base64
import mimetypes
import uuid
import secrets
import hashlib
from pathlib import Path
from email.message import EmailMessage
from datetime import datetime

from dotenv import load_dotenv
try:
    import bcrypt
except ImportError:
    bcrypt = None
try:
    from passlib.context import CryptContext
except ImportError:
    CryptContext = None
from pypdf import PdfReader
from nicegui import ui, app
from sqlalchemy import create_engine, Column, Integer, String, Text, DateTime, Float, ForeignKey, func
from sqlalchemy.orm import declarative_base, sessionmaker

try:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.units import mm
    from xml.sax.saxutils import escape as xml_escape
except ImportError:
    SimpleDocTemplate = None


try:
    from docx import Document as DocxDocument
except ImportError:
    DocxDocument = None

try:
    import pandas as pd
except ImportError:
    pd = None

try:
    from PIL import Image
    import pytesseract
except ImportError:
    Image = None
    pytesseract = None

try:
    from pdf2image import convert_from_bytes
except ImportError:
    convert_from_bytes = None

try:
    from cryptography.fernet import Fernet
except ImportError:
    Fernet = None

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None

load_dotenv()

# =====================================================================
# 1. CONFIGURATION & PALETTES
# =====================================================================
APP_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = APP_DIR / "nexora_settings.json"
UPLOAD_DIR = APP_DIR / "uploads" / "support"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_SUPPORT_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_SUPPORT_TOTAL_UPLOAD_BYTES = 20 * 1024 * 1024
DATA_KEY_FILE = APP_DIR / "nexora_attachment.key"

def get_attachment_cipher():
    if not Fernet:
        return None
    env_key = os.getenv("NEXORA_DATA_KEY", "").strip()
    if env_key:
        return Fernet(env_key.encode("ascii"))
    if not DATA_KEY_FILE.exists():
        DATA_KEY_FILE.write_bytes(Fernet.generate_key())
    return Fernet(DATA_KEY_FILE.read_bytes())

ATTACHMENT_CIPHER = get_attachment_cipher()

DEFAULT_SETTINGS = {
    "provider": ("Gemini" if os.getenv("GEMINI_API_KEY") else ("OpenAI" if os.getenv("OPENAI_API_KEY") else "Gemini")),
    "api_key": os.getenv("GEMINI_API_KEY", os.getenv("OPENAI_API_KEY", "")),
    "model": os.getenv("GEMINI_MODEL", os.getenv("OPENAI_MODEL", "gemini-3.8-flash")),
    "smtp_host": os.getenv("SMTP_HOST", "smtp.gmail.com"),
    "smtp_port": int(os.getenv("SMTP_PORT", "587")),
    "smtp_user": os.getenv("SMTP_USER", ""), "smtp_pass": os.getenv("SMTP_PASS", ""),
    "admin_alert_email": os.getenv("ADMIN_ALERT_EMAIL", "admin@nexusai.local"),
}

def encrypt_local_text(value: str) -> str:
    if ATTACHMENT_CIPHER and value:
        return "NXR1:" + ATTACHMENT_CIPHER.encrypt(value.encode("utf-8")).decode("ascii")
    return value


def decrypt_local_text(value: str) -> str:
    if value and value.startswith("NXR1:") and ATTACHMENT_CIPHER:
        return ATTACHMENT_CIPHER.decrypt(value[5:].encode("ascii")).decode("utf-8")
    return value or ""


def load_settings():
    try:
        raw = SETTINGS_FILE.read_text(encoding="utf-8")
        if raw.startswith("NXR1:"):
            raw = decrypt_local_text(raw)
        data = json.loads(raw)
        return {**DEFAULT_SETTINGS, **data}
    except Exception:
        return DEFAULT_SETTINGS.copy()

APP_SETTINGS = load_settings()
OPENAI_API_KEY = APP_SETTINGS.get("api_key", "")
OPENAI_MODEL = APP_SETTINGS.get("model", "gemini-3.8-flash")
SMTP_HOST = APP_SETTINGS.get("smtp_host", "smtp.gmail.com")
SMTP_PORT = int(APP_SETTINGS.get("smtp_port", 587))
SMTP_USER = APP_SETTINGS.get("smtp_user", "")
SMTP_PASS = APP_SETTINGS.get("smtp_pass", "")
ADMIN_ALERT_EMAIL = APP_SETTINGS.get("admin_alert_email", "admin@nexusai.local")


def save_settings_file():
    raw = json.dumps(APP_SETTINGS, indent=2)
    SETTINGS_FILE.write_text(encrypt_local_text(raw), encoding="utf-8")


def make_llm_client():
    if not OpenAI or not OPENAI_API_KEY:
        return None
    provider = str(APP_SETTINGS.get("provider", "Gemini")).lower()
    if provider == "gemini":
        return OpenAI(api_key=OPENAI_API_KEY, base_url="https://generativelanguage.googleapis.com/v1beta/openai/")
    return OpenAI(api_key=OPENAI_API_KEY)

ACCENT_SWATCHES = {
    "Electric Indigo": {"primary": "#4f46e5", "grad": "linear-gradient(135deg, #4f46e5 0%, #2563eb 100%)"},
    "Cyber Emerald":   {"primary": "#059669", "grad": "linear-gradient(135deg, #059669 0%, #0d9488 100%)"},
    "Royal Violet":    {"primary": "#7c3aed", "grad": "linear-gradient(135deg, #7c3aed 0%, #9333ea 100%)"},
    "Sunset Amber":    {"primary": "#d97706", "grad": "linear-gradient(135deg, #d97706 0%, #ea580c 100%)"},
}

SURFACE_MODES = ["Light", "Slate Dark", "Midnight OLED"]

# New passwords use stdlib PBKDF2. Old bcrypt hashes remain supported and are upgraded on login.
LEGACY_PWD_CONTEXT = CryptContext(schemes=["bcrypt"], deprecated="auto") if CryptContext else None
PBKDF2_ITERATIONS = 310_000

def hash_password(password: str) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("Password cannot be empty.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(PBKDF2_ITERATIONS, base64.urlsafe_b64encode(salt).decode("ascii"), base64.urlsafe_b64encode(digest).decode("ascii"))

def verify_password(password: str, stored_hash: str) -> bool:
    if not isinstance(password, str) or not isinstance(stored_hash, str) or not stored_hash:
        return False
    try:
        if stored_hash.startswith("pbkdf2_sha256$"):
            _, rounds, salt_text, digest_text = stored_hash.split("$", 3)
            rounds = int(rounds)
            if rounds < 100_000 or rounds > 2_000_000:
                return False
            salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
            expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
            return secrets.compare_digest(actual, expected)
        if stored_hash.startswith(("$2a$", "$2b$", "$2y$")):
            if bcrypt is not None:
                return bcrypt.checkpw(password.encode("utf-8"), stored_hash.encode("ascii"))
            if LEGACY_PWD_CONTEXT is not None:
                return bool(LEGACY_PWD_CONTEXT.verify(password, stored_hash))
    except Exception:
        return False
    return False
llm_client = make_llm_client()

# =====================================================================
# 2. DATABASE MODELS (SQLAlchemy)
# =====================================================================
engine = create_engine(f"sqlite:///{(APP_DIR / 'nexus_v3.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    email = Column(String(150), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(30), default="user")


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id = Column(Integer, primary_key=True)
    user_email = Column(String(150), index=True)
    agent_type = Column(String(50), index=True)
    sender = Column(String(20))
    content = Column(Text)
    timestamp = Column(DateTime, default=datetime.utcnow)


class TaskItem(Base):
    __tablename__ = "tasks"
    id = Column(Integer, primary_key=True)
    user_email = Column(String(150), index=True)
    title = Column(String(200))
    due_time = Column(String(50))
    alerted = Column(Integer, default=0)


class EmailLog(Base):
    __tablename__ = "email_logs"
    id = Column(Integer, primary_key=True)
    user_email = Column(String(150))
    recipient = Column(String(150))
    subject = Column(String(200))
    body = Column(Text)
    delivery_status = Column(String(100))
    created_at = Column(DateTime, default=datetime.utcnow)


class QuizScore(Base):
    __tablename__ = "quiz_scores"
    id = Column(Integer, primary_key=True)
    user_email = Column(String(150), index=True)
    topic = Column(String(150))
    score = Column(Integer)
    total = Column(Integer)
    percentage = Column(Float)
    created_at = Column(DateTime, default=datetime.utcnow)


class SupportTicket(Base):
    __tablename__ = "support_tickets"
    id = Column(Integer, primary_key=True)
    user_email = Column(String(150))
    order_id = Column(String(50))
    issue = Column(Text)
    priority = Column(String(20), default="Medium")
    status = Column(String(30), default="Open")
    admin_note = Column(Text, default="")
    sector = Column(String(80), default="General Business")
    created_at = Column(DateTime, default=datetime.utcnow)


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    id = Column(Integer, primary_key=True)
    sector = Column(String(80), index=True)
    source_name = Column(String(255))
    chunk_text = Column(Text)
    owner_email = Column(String(150), default="*")
    created_at = Column(DateTime, default=datetime.utcnow)


class SupportAttachment(Base):
    __tablename__ = "support_attachments"
    id = Column(Integer, primary_key=True)
    ticket_id = Column(Integer, ForeignKey("support_tickets.id"), index=True)
    owner_email = Column(String(150), index=True)
    filename = Column(String(255))
    mime_type = Column(String(120))
    stored_path = Column(String(600))
    size_bytes = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id = Column(Integer, primary_key=True)
    actor_email = Column(String(150), index=True)
    action = Column(String(100))
    target = Column(String(255))
    details = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)


Base.metadata.create_all(bind=engine)

# Backward-compatible SQLite migration for databases created by earlier versions.
with engine.begin() as conn:
    ticket_columns = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(support_tickets)").fetchall()]
    if "sector" not in ticket_columns:
        conn.exec_driver_sql("ALTER TABLE support_tickets ADD COLUMN sector VARCHAR(80) DEFAULT 'General Business'")


def seed_initial_data():
    """Create the first administrator, or reset its password only on explicit operator request."""
    db = SessionLocal()
    try:
        admin = db.query(User).filter_by(role="admin").first()
        reset_password = os.getenv("NEXORA_ADMIN_RESET_PASSWORD", "").strip()
        if admin and reset_password:
            if len(reset_password) < 12:
                raise RuntimeError("NEXORA_ADMIN_RESET_PASSWORD must be at least 12 characters.")
            admin.password_hash = hash_password(reset_password)
            admin.email = (admin.email or "admin@nexus.ai").strip().lower()
            db.commit()
            print(f"[NEXORA] Administrator password reset for {admin.email}. Remove NEXORA_ADMIN_RESET_PASSWORD from the environment now.")
        elif not admin:
            bootstrap_password = os.getenv("NEXORA_BOOTSTRAP_ADMIN_PASSWORD", "").strip() or secrets.token_urlsafe(16)
            admin_email = "admin@nexus.ai"
            db.add(User(name="System Admin", email=admin_email, password_hash=hash_password(bootstrap_password), role="admin"))
            db.commit()
            (APP_DIR / "first_admin_credentials.txt").write_text(
                f"Initial administrator\nEmail: {admin_email}\nTemporary password: {bootstrap_password}\n\nChange this password after first sign-in and then delete this file.\n",
                encoding="utf-8",
            )
    finally:
        db.close()

seed_initial_data()

# =====================================================================
# 3. CORE SERVICES (SMTP, ASYNC LLM, QUIZ GENERATOR, CHAT MEMORY)
# =====================================================================
def send_real_or_simulated_email(to_addr: str, subject: str, body: str) -> str:
    """Send only through configured SMTP. Never report simulated delivery as sent."""
    if not SMTP_USER or not SMTP_PASS:
        return "Not sent: configure SMTP credentials in Admin → Email Settings first."
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = to_addr
        msg.set_content(body)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return "Delivered via SMTP"
    except Exception as exc:
        return f"SMTP delivery failed: {exc}"


def save_chat(user_email: str, agent_type: str, sender: str, content: str):
    db = SessionLocal()
    db.add(ChatMessage(user_email=user_email, agent_type=agent_type, sender=sender, content=content))
    db.commit()
    db.close()


def get_chat_history(user_email: str, agent_type: str):
    db = SessionLocal()
    rows = (
        db.query(ChatMessage)
        .filter_by(user_email=user_email, agent_type=agent_type)
        .order_by(ChatMessage.id.asc())
        .all()
    )
    db.close()
    return rows


def _sync_llm(system_prompt: str, user_prompt: str) -> str:
    global llm_client
    if not llm_client:
        return "AI is not configured yet. An administrator must add a valid Gemini or OpenAI API key in Admin → AI Provider Settings."
    try:
        resp = llm_client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.35,
        )
        return resp.choices[0].message.content or "The model returned an empty response."
    except Exception as e:
        message = str(e)
        if "401" in message or "authentication" in message.lower():
            return "API authentication failed (401). Check that the selected provider matches the key, revoke exposed keys, and save a new valid key in Admin → AI Provider Settings."
        if "403" in message:
            return "API access denied (403). Check API access, key restrictions and project permissions."
        if "404" in message:
            return f"Model or endpoint not found (404). Check the selected model name and provider. Details: {message[:500]}"
        if "429" in message or "quota" in message.lower():
            return "API quota or rate limit reached (429). Check billing, quota and retry later."
        return f"AI request failed: {message[:700]}"


async def ask_llm_async(system_prompt: str, user_prompt: str) -> str:
    return await asyncio.to_thread(_sync_llm, system_prompt, user_prompt)


# =====================================================================
# RETRIEVAL-AUGMENTED GENERATION (RAG)
# Local persistent text chunk store + BM25-style lexical retrieval.
# Documents remain in the local SQLite database; only retrieved passages
# are included in the provider prompt when a question is asked.
# =====================================================================
SUPPORT_SECTORS = [
    "E-Commerce", "Finance & Banking", "Healthcare & Hospitals",
    "Food Service & Restaurants", "FSSAI / Food Safety", "Education",
    "Travel & Hospitality", "Telecom", "General Business",
]

FSSAI_OFFICIAL_SOURCES = [
    ("FSSAI Regulations", "https://www.fssai.gov.in/food-law/regulations"),
    ("FoSCoS portal", "https://foscos.fssai.gov.in/"),
    ("FoSCoS user manual and resource material", "https://foscos.fssai.gov.in/user-manual"),
    ("Documents required for State License", "https://foscos.fssai.gov.in/document-required/SL"),
    ("About FoSCoS", "https://www.fssai.gov.in/business/about-foscos"),
]


def split_into_chunks(text: str, chunk_size: int = 1100, overlap: int = 160):
    clean = re.sub(r"\s+", " ", text or "").strip()
    if not clean:
        return []
    chunks, start = [], 0
    while start < len(clean):
        end = min(len(clean), start + chunk_size)
        if end < len(clean):
            boundary = clean.rfind(". ", start + int(chunk_size * 0.65), end)
            if boundary > start:
                end = boundary + 1
        part = clean[start:end].strip()
        if part:
            chunks.append(part)
        if end >= len(clean):
            break
        start = max(start + 1, end - overlap)
    return chunks


def lexical_relevance(query: str, passage: str) -> float:
    tokens = re.findall(r"[a-z0-9]{2,}", query.lower())
    if not tokens:
        return 0.0
    words = re.findall(r"[a-z0-9]{2,}", passage.lower())
    if not words:
        return 0.0
    counts = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    score = sum((1 + math.log(1 + counts.get(t, 0))) for t in set(tokens))
    phrase = query.lower().strip()
    if len(phrase) > 5 and phrase in passage.lower():
        score += 3.0
    return score / math.sqrt(len(words))


def store_knowledge_text(sector: str, source_name: str, text: str, owner_email: str = "*") -> int:
    chunks = split_into_chunks(text)
    if not chunks:
        return 0
    db = SessionLocal()
    db.add_all([KnowledgeChunk(sector=sector, source_name=source_name[:250], chunk_text=encrypt_local_text(c), owner_email=owner_email) for c in chunks])
    db.commit()
    db.close()
    return len(chunks)


def retrieve_knowledge(query: str, sector: str | None = None, owner_email: str | None = None, limit: int = 5):
    db = SessionLocal()
    q = db.query(KnowledgeChunk)
    if sector:
        q = q.filter(KnowledgeChunk.sector == sector)
    if owner_email:
        q = q.filter(KnowledgeChunk.owner_email.in_(["*", owner_email]))
    rows = q.order_by(KnowledgeChunk.id.desc()).limit(1500).all()
    db.close()
    ranked = []
    for row in rows:
        passage = decrypt_local_text(row.chunk_text)
        score = lexical_relevance(query, passage)
        if score > 0:
            ranked.append((score, row, passage))
    ranked.sort(key=lambda x: x[0], reverse=True)
    return [(row.source_name, passage, score) for score, row, passage in ranked[:limit]]


def make_rag_context(query: str, sector: str | None = None, owner_email: str | None = None, extra_chunks=None, include_db: bool = True):
    results = retrieve_knowledge(query, sector, owner_email) if include_db else []
    if extra_chunks:
        results.extend([(name, chunk, lexical_relevance(query, chunk)) for name, chunk in extra_chunks])
        results.sort(key=lambda x: x[2], reverse=True)
        results = results[:5]
    if not results:
        return "No matching passages were found in the uploaded knowledge base. Do not claim to have checked company documents."
    blocks = []
    for idx, (source, passage, score) in enumerate(results, 1):
        blocks.append(f"[Source {idx}: {source}]\n{passage}")
    return "Retrieved knowledge passages (use only when relevant; cite source names in your answer):\n\n" + "\n\n".join(blocks)


def seed_fssai_reference_knowledge():
    db = SessionLocal()
    already = db.query(KnowledgeChunk).filter_by(sector="FSSAI / Food Safety", owner_email="*").first()
    db.close()
    if already:
        return
    official_intro = (
        "FSSAI official reference index. The Food Safety Compliance System (FoSCoS) is the FSSAI online platform for food business licensing and registration, application tracking, renewal and modification workflows. "
        "The official FoSCoS resource material includes the Food Safety and Standards Act, 2006; Food Safety and Standards Rules, 2011; Food Safety and Standards Regulations; Gazette notifications; advisories and orders; document requirements; fee structure; inspection checklist; conditions of license; and annual return information. "
        "Requirements depend on the food business kind, activity, location and current official rules. Do not infer license category, fees, deadlines or eligibility from generic information. Check the current official FoSCoS portal and FSSAI regulations page. "
        "Official source: About FoSCoS — https://www.fssai.gov.in/business/about-foscos . "
        "Official source: FoSCoS user manual and resource material — https://foscos.fssai.gov.in/user-manual . "
        "Official source: FSSAI regulations — https://www.fssai.gov.in/food-law/regulations . "
        "Official source: FoSCoS portal — https://foscos.fssai.gov.in/ . "
        "Official source: State license document checklist — https://foscos.fssai.gov.in/document-required/SL . "
        "This knowledge index is an orientation only and is not a substitute for reading the latest notified regulation or obtaining qualified compliance advice."
    )
    store_knowledge_text("FSSAI / Food Safety", "FSSAI official reference index (official URLs embedded)", official_intro, "*")


seed_fssai_reference_knowledge()


def extract_uploaded_text(filename: str, raw: bytes) -> str:
    """Extract text from common support/learning formats; use optional local OCR for images/scanned PDFs."""
    low = filename.lower()
    if low.endswith((".jpg", ".jpeg", ".png", ".webp")) and Image and pytesseract:
        try:
            return pytesseract.image_to_string(Image.open(io.BytesIO(raw))).strip()
        except Exception:
            return ""
    if low.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(raw))
        extracted = "\n".join(f"[Page {i+1}]\n" + (page.extract_text() or "") for i, page in enumerate(reader.pages)).strip()
        if len(extracted) < 80 and convert_from_bytes and pytesseract:
            try:
                images = convert_from_bytes(raw, first_page=1, last_page=min(len(reader.pages), 8), dpi=160)
                ocr_pages = [f"[OCR Page {i+1}]\n" + pytesseract.image_to_string(img) for i, img in enumerate(images)]
                extracted = (extracted + "\n\n" + "\n\n".join(ocr_pages)).strip()
            except Exception:
                pass
        return extracted
    if low.endswith(".docx"):
        if not DocxDocument:
            return "DOCX extraction unavailable: install python-docx."
        doc = DocxDocument(io.BytesIO(raw))
        return "\n".join(par.text for par in doc.paragraphs if par.text.strip())
    if low.endswith((".xlsx", ".xls")):
        if not pd:
            return "Spreadsheet extraction unavailable: install pandas and openpyxl."
        frame = pd.read_excel(io.BytesIO(raw), sheet_name=None)
        return "\n\n".join(f"Sheet: {name}\n{df.head(200).to_string(index=False)}" for name, df in frame.items())
    if low.endswith(".csv"):
        if pd:
            return pd.read_csv(io.BytesIO(raw)).head(500).to_string(index=False)
        return raw.decode("utf-8-sig", errors="ignore")
    if low.endswith((".txt", ".md", ".json", ".log")):
        return raw.decode("utf-8-sig", errors="ignore")
    return ""


def _sync_llm_with_images(system_prompt: str, user_prompt: str, images: list[tuple[str, bytes]]) -> str:
    """Send text plus user-provided image evidence to a multimodal OpenAI-compatible endpoint."""
    global llm_client
    if not llm_client:
        return "AI is not configured. Ask an administrator to configure Gemini or OpenAI."
    content = [{"type": "text", "text": user_prompt}]
    for filename, raw in images[:4]:
        mime = mimetypes.guess_type(filename)[0] or "image/jpeg"
        if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            continue
        encoded = base64.b64encode(raw).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
    if len(content) == 1:
        return _sync_llm(system_prompt, user_prompt)
    try:
        resp = llm_client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": content}],
            temperature=0.25,
        )
        return resp.choices[0].message.content or "The model returned an empty response."
    except Exception as exc:
        return f"Image analysis could not be completed. Check that the selected model supports image input and that the API key has access. Details: {str(exc)[:500]}"


async def ask_llm_with_images(system_prompt: str, user_prompt: str, images: list[tuple[str, bytes]]) -> str:
    return await asyncio.to_thread(_sync_llm_with_images, system_prompt, user_prompt, images)


def save_support_attachment(ticket_id: int, owner_email: str, filename: str, mime_type: str, raw: bytes):
    safe_ext = Path(filename).suffix[:12]
    stored_name = f"{uuid.uuid4().hex}{safe_ext}"
    target = UPLOAD_DIR / (stored_name + ".enc")
    payload = ATTACHMENT_CIPHER.encrypt(raw) if ATTACHMENT_CIPHER else raw
    target.write_bytes(payload)
    db = SessionLocal()
    row = SupportAttachment(ticket_id=ticket_id, owner_email=owner_email, filename=Path(filename).name[:250],
                            mime_type=mime_type[:120], stored_path=str(target), size_bytes=len(raw))
    db.add(row); db.commit(); db.close()


def read_support_attachment(stored_path: str) -> bytes:
    payload = Path(stored_path).read_bytes()
    if ATTACHMENT_CIPHER:
        return ATTACHMENT_CIPHER.decrypt(payload)
    return payload


def get_ticket_attachments(ticket_id: int, owner_email: str | None = None):
    db = SessionLocal()
    q = db.query(SupportAttachment).filter_by(ticket_id=ticket_id)
    if owner_email:
        q = q.filter_by(owner_email=owner_email)
    rows = q.order_by(SupportAttachment.id.asc()).all()
    result = [{"id": r.id, "filename": r.filename, "mime_type": r.mime_type, "stored_path": r.stored_path, "size_bytes": r.size_bytes}
              for r in rows]
    db.close()
    return result


def write_audit_event(actor_email: str, action: str, target: str, details: str = ""):
    db = SessionLocal()
    db.add(AuditEvent(actor_email=actor_email, action=action[:100], target=target[:255], details=details[:4000]))
    db.commit(); db.close()


def export_learning_transcript(user_email: str, filetype: str):
    rows = get_chat_history(user_email, "learning")
    transcript = "NEXORA AI — LEARNING SESSION\n" + "=" * 36 + "\n\n"
    for item in rows:
        speaker = "You" if item.sender == "user" else "AI Tutor"
        transcript += f"{speaker} ({item.timestamp:%Y-%m-%d %H:%M}):\n{item.content}\n\n"
    if filetype == "txt":
        ui.download(transcript.encode("utf-8"), "learning_session.txt")
        return
    if not SimpleDocTemplate:
        ui.notify("PDF export requires reportlab. Install requirements.txt again.", type="warning")
        return
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, rightMargin=18*mm, leftMargin=18*mm, topMargin=18*mm, bottomMargin=18*mm)
    styles = getSampleStyleSheet()
    story = [Paragraph("NEXORA AI — Learning Session", styles["Title"]), Spacer(1, 8)]
    for item in rows:
        speaker = "You" if item.sender == "user" else "AI Tutor"
        story.append(Paragraph(f"<b>{speaker} — {item.timestamp:%Y-%m-%d %H:%M}</b>", styles["Heading3"]))
        safe = xml_escape(item.content).replace("\n", "<br/>")
        story.append(Paragraph(safe, styles["BodyText"]))
        story.append(Spacer(1, 8))
    doc.build(story)
    ui.download(output.getvalue(), "learning_session.pdf")


def _sync_generate_quiz(topic_or_notes: str) -> list:
    if not llm_client:
        return [
            {
                "q": "Which architecture pattern separates UI, business logic, and database persistence?",
                "options": ["Monolithic Script", "Layered / Modular Architecture", "Inline CSS", "Flat File Loop"],
                "answer": 1,
                "explanation": "Layered architecture isolates presentation, domain services, and SQLAlchemy models for maintainability.",
            },
            {
                "q": "Why should LLM calls run asynchronously in a web UI?",
                "options": ["To use more RAM", "To prevent blocking the event loop & UI spinner", "To disable dark mode", "To bypass SQL"],
                "answer": 1,
                "explanation": "Offloading blocking I/O keeps the NiceGUI WebSocket responsive while responses generate.",
            },
            {
                "q": "What is the primary benefit of Human-in-the-Loop (HITL) email dispatch?",
                "options": ["Slower typing", "Prevents accidental or hallucinated external emails", "Removes SMTP", "Deletes logs"],
                "answer": 1,
                "explanation": "HITL ensures a human verifies recipient, subject, and body before external transmission.",
            },
        ]
    prompt = (
        "Generate 4 multiple-choice questions based on the text/topic below. "
        "Return ONLY valid JSON as a list of objects with keys: "
        '"q" (string), "options" (list of 4 strings), "answer" (integer index 0-3), "explanation" (string).\n\n'
        f"Content:\n{topic_or_notes[:10000]}"
    )
    raw = _sync_llm("You are an exam generator that outputs strictly valid JSON arrays.", prompt)
    try:
        cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        data = json.loads(cleaned)
        if isinstance(data, list) and len(data) > 0:
            return data
    except Exception:
        pass
    return []


async def generate_quiz_async(topic_or_notes: str) -> list:
    return await asyncio.to_thread(_sync_generate_quiz, topic_or_notes)


# =====================================================================
# 4. TYPOGRAPHY, 3-WAY THEME ENGINE & BUTTON DESIGN SYSTEM
# =====================================================================
def apply_theme_and_fonts():
    accent_name = app.storage.user.get("accent_theme", "Electric Indigo")
    surface_mode = app.storage.user.get("surface_mode", "Light")
    swatch = ACCENT_SWATCHES.get(accent_name, ACCENT_SWATCHES["Electric Indigo"])

    ui.colors(primary=swatch["primary"], secondary="#64748b", accent=swatch["primary"])

    is_dark = surface_mode in ("Slate Dark", "Midnight OLED")
    dark = ui.dark_mode(value=is_dark)

    bg_color = "#f8fafc"
    card_bg = "#ffffff"
    border_col = "#e2e8f0"
    text_col = "#0f172a"

    if surface_mode == "Slate Dark":
        bg_color = "#0f172a"
        card_bg = "#1e293b"
        border_col = "#334155"
        text_col = "#f1f5f9"
    elif surface_mode == "Midnight OLED":
        bg_color = "#030712"
        card_bg = "#111827"
        border_col = "#1f2937"
        text_col = "#f9fafb"

    ui.add_head_html(f"""
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@600;700;800&display=swap" rel="stylesheet">
    <style>
        :root {{
            --nexus-bg: {bg_color};
            --nexus-card: {card_bg};
            --nexus-border: {border_col};
            --nexus-text: {text_col};
            --nexus-grad: {swatch['grad']};
            --nexus-primary: {swatch['primary']};
        }}
        body {{
            font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
            background-color: var(--nexus-bg) !important;
            color: var(--nexus-text) !important;
            transition: background-color 0.25s ease, color 0.25s ease;
        }}
        h1, h2, h3, .font-heading {{
            font-family: 'Plus Jakarta Sans', sans-serif !important;
            letter-spacing: -0.02em;
        }}
        .font-mono-code {{
            font-family: 'JetBrains Mono', monospace !important;
        }}
        .nexus-card {{
            background-color: var(--nexus-card) !important;
            border: 1px solid var(--nexus-border) !important;
            border-radius: 18px !important;
            box-shadow: 0 8px 30px -6px rgba(0, 0, 0, 0.08);
            transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease;
        }}
        .btn-hero {{
            background: var(--nexus-grad) !important;
            color: #ffffff !important;
            border-radius: 12px !important;
            font-family: 'Plus Jakarta Sans', sans-serif !important;
            font-weight: 700 !important;
            text-transform: none !important;
            box-shadow: 0 6px 18px -3px rgba(79, 70, 229, 0.35);
            transition: all 0.2s ease !important;
        }}
        .btn-hero:hover {{
            transform: translateY(-1.5px);
            filter: brightness(1.06);
        }}
        .btn-success {{
            background: linear-gradient(135deg, #059669 0%, #0d9488 100%) !important;
            color: #ffffff !important;
            border-radius: 12px !important;
            font-family: 'Plus Jakarta Sans', sans-serif !important;
            font-weight: 700 !important;
            text-transform: none !important;
            box-shadow: 0 6px 18px -3px rgba(5, 150, 105, 0.35);
        }}
        .btn-danger {{
            background: rgba(244, 63, 94, 0.12) !important;
            color: #f43f5e !important;
            border: 1px solid rgba(244, 63, 94, 0.35) !important;
            border-radius: 12px !important;
            font-family: 'Plus Jakarta Sans', sans-serif !important;
            font-weight: 600 !important;
            text-transform: none !important;
        }}
        .btn-danger:hover {{
            background: #f43f5e !important;
            color: #ffffff !important;
        }}
        .nexus-card {{ transition: transform .18s ease, box-shadow .18s ease; }}
        .nexus-card:hover {{ box-shadow: 0 14px 32px rgba(15,23,42,.07); }}
        .q-field--outlined .q-field__control {{ border-radius: 12px !important; }}
        .q-btn {{ letter-spacing: 0 !important; }}
        @media(max-width:640px) {{ .q-header {{ padding-left: 12px !important; padding-right: 12px !important; }} }}
        .prompt-chip {{
            border-radius: 9999px !important;
            font-size: 12px !important;
            font-weight: 500 !important;
            text-transform: none !important;
            border: 1px solid var(--nexus-border) !important;
            padding: 2px 12px !important;
        }}
    </style>
    """)
    return dark


def render_ai_bubble(text: str, label: str = "Assistant"):
    with ui.chat_message(name=label, sent=False).classes("w-full"):
        ui.markdown(text).classes("text-sm leading-relaxed")
        with ui.row().classes("items-center gap-1 mt-1 opacity-75 hover:opacity-100"):
            safe_js_text = json.dumps(text)
            ui.button(
                icon="content_copy",
                on_click=lambda t=safe_js_text: (
                    ui.run_javascript(f"navigator.clipboard.writeText({t})"),
                    ui.notify("Copied response to clipboard", type="info"),
                ),
            ).props("flat round dense size=xs").tooltip("Copy Response")
            ui.button(
                icon="volume_up",
                on_click=lambda t=safe_js_text: ui.run_javascript(
                    f"window.speechSynthesis.cancel(); window.speechSynthesis.speak(new SpeechSynthesisUtterance({t}));"
                ),
            ).props("flat round dense size=xs").tooltip("Read Aloud")


def get_current_user():
    raw_user = app.storage.user.get("user")
    if not isinstance(raw_user, dict):
        app.storage.user.pop("user", None)
        return None
    if not all(k in raw_user for k in ("name", "email", "role")):
        app.storage.user.pop("user", None)
        return None
    return raw_user


def build_layout(active_tab: str, page_title: str, content_fn):
    user = get_current_user()
    if not user:
        ui.navigate.to("/login")
        return

    apply_theme_and_fonts()
    brand_name = app.storage.general.get("brand_name", "NEXORA AI")
    current_accent = app.storage.user.get("accent_theme", "Electric Indigo")
    current_surface = app.storage.user.get("surface_mode", "Light")

    def check_due_tasks():
        now_hhmm = datetime.now().strftime("%H:%M")
        db = SessionLocal()
        due_items = db.query(TaskItem).filter_by(user_email=user["email"], due_time=now_hhmm, alerted=0).all()
        for item in due_items:
            item.alerted = 1
            ui.notify(f"ALARM: Task '{item.title}' is due now ({now_hhmm})!", type="warning", close_button=True, timeout=0)
        if due_items:
            db.commit()
        db.close()

    ui.timer(30.0, check_due_tasks)

    with ui.header().classes(
        "px-4 md:px-8 py-3 flex flex-wrap items-center justify-between gap-3 "
        "backdrop-blur-md border-b border-slate-200/70 dark:border-slate-800 bg-white/85 dark:bg-slate-950/85 text-slate-800 dark:text-slate-100"
    ):
        with ui.row().classes("items-center gap-2.5"):
            ui.icon("auto_awesome", size="28px").classes("text-primary")
            ui.label(brand_name).classes("font-heading text-lg md:text-xl font-extrabold")
            ui.badge(user.get("role", "user").upper(), color="primary").classes("font-mono-code text-xs px-2.5 py-0.5 rounded-full")

        with ui.row().classes("items-center gap-1.5 flex-wrap"):
            nav_items = [
                ("Overview", "/overview", "dashboard"),
                ("Assistant", "/", "smart_toy"),
                ("Learning", "/learning", "school"),
                ("Support", "/support", "support_agent"),
            ]
            if user.get("role") == "admin":
                nav_items.append(("Admin", "/admin", "admin_panel_settings"))

            for label, route, icon_name in nav_items:
                is_active = active_tab == label
                btn = ui.button(
                    label,
                    icon=icon_name,
                    on_click=lambda r=route: ui.navigate.to(r),
                ).props("unelevated" if is_active else "flat")
                btn.classes("btn-hero px-3.5 py-1.5" if is_active else "rounded-xl px-3.5 py-1.5 font-medium opacity-80 hover:opacity-100")

        with ui.row().classes("items-center gap-3 flex-wrap"):
            with ui.row().classes("items-center gap-1.5 px-2.5 py-1 rounded-full border border-slate-200 dark:border-slate-800"):
                for name, cfg in ACCENT_SWATCHES.items():
                    selected_ring = "ring-2 ring-offset-2 ring-slate-400 scale-110" if name == current_accent else "opacity-75 hover:opacity-100"
                    ui.button(
                        on_click=lambda n=name: (app.storage.user.update({"accent_theme": n}), ui.navigate.reload())
                    ).props("round unelevated size=xs").style(f"background-color: {cfg['primary']}; min-width: 18px; min-height: 18px;").classes(
                        f"transition-all {selected_ring}"
                    ).tooltip(f"Accent: {name}")

            ui.select(
                options=SURFACE_MODES,
                value=current_surface,
                on_change=lambda e: (app.storage.user.update({"surface_mode": e.value}), ui.navigate.reload()),
            ).props("dense outlined options-dense").classes("w-36 text-xs font-medium")

            ui.button(
                "Logout",
                icon="logout",
                on_click=lambda: (app.storage.user.clear(), ui.navigate.to("/login")),
            ).props("flat dense").classes("btn-danger px-3 py-1")

    with ui.column().classes("w-full max-w-7xl mx-auto px-4 md:px-8 py-6 gap-6"):
        with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
            ui.label(page_title).classes("font-heading text-2xl md:text-3xl font-extrabold")
            ui.label(f"{user.get('name', 'User')} • {user.get('email', '')}").classes(
                "font-mono-code text-xs text-slate-500 dark:text-slate-400"
            )
        content_fn(user)


# =====================================================================
# 5. LOGIN & REGISTRATION PAGE
# =====================================================================
@ui.page("/login")
def login_page():
    apply_theme_and_fonts()
    brand_name = app.storage.general.get("brand_name", "NEXORA AI")
    ui.add_head_html("""<style>
      .auth-shell{width:min(1120px,96vw);min-height:650px;display:grid;grid-template-columns:1.05fr .95fr;overflow:hidden;border:1px solid #e2e8f0;border-radius:28px;background:white;box-shadow:0 24px 70px rgba(15,23,42,.10)}
      .auth-brand{padding:56px;background:radial-gradient(circle at 10% 10%,rgba(99,102,241,.18),transparent 40%),linear-gradient(145deg,#f8fafc,#eefcf7);display:flex;flex-direction:column;justify-content:space-between}
      .auth-panel{padding:48px;display:flex;align-items:center;justify-content:center}
      .auth-panel-inner{width:100%;max-width:420px}
      .auth-orb{width:190px;height:190px;border-radius:48px;background:linear-gradient(135deg,#4f46e5,#0d9488);box-shadow:0 28px 60px rgba(79,70,229,.25);display:grid;place-items:center;color:white;font-size:76px;transform:rotate(-8deg);margin:34px auto}
      @media(max-width:800px){.auth-shell{grid-template-columns:1fr;min-height:unset}.auth-brand{padding:30px}.auth-panel{padding:28px 22px}.auth-orb{width:110px;height:110px;font-size:48px;margin:18px auto}.auth-brand-copy{display:none}}
    </style>""")
    with ui.column().classes("w-full min-h-screen items-center justify-center p-3 md:p-6"):
        with ui.element("div").classes("auth-shell"):
            with ui.element("section").classes("auth-brand"):
                with ui.column().classes("gap-3"):
                    with ui.row().classes("items-center gap-3"):
                        ui.icon("auto_awesome", size="34px").classes("text-primary")
                        ui.label(brand_name).classes("font-heading text-2xl font-extrabold text-slate-900")
                    ui.badge("INTELLIGENT WORKSPACE", color="positive")
                    ui.label("One workspace.\nA team of intelligent agents.").classes("font-heading text-4xl md:text-5xl font-extrabold leading-tight text-slate-900 whitespace-pre-line")
                    ui.label("Bring customer support, learning, documents and everyday business workflows together with AI and human oversight.").classes("text-base text-slate-600 max-w-lg leading-7")
                with ui.column().classes("auth-brand-copy gap-2"):
                    with ui.element("div").classes("auth-orb"):
                        ui.icon("hub", size="76px")
                    ui.label("Built for people and teams who want useful AI, clear answers and accountable workflows.").classes("text-sm text-slate-500 text-center max-w-md")
                    with ui.row().classes("justify-center gap-2 flex-wrap"):
                        for item in ["AI Agents", "Knowledge RAG", "Human Approval"]:
                            ui.badge(item, color="primary").props("outline")
            with ui.element("section").classes("auth-panel"):
                with ui.column().classes("auth-panel-inner gap-4"):
                    with ui.row().classes("w-full items-center justify-between"):
                        with ui.row().classes("items-center gap-2.5"):
                            ui.icon("auto_awesome", size="32px").classes("text-primary")
                            ui.label(brand_name).classes("font-heading text-2xl font-extrabold")

                        ui.select(
                            options=SURFACE_MODES,
                            value=app.storage.user.get("surface_mode", "Light"),
                            on_change=lambda e: (app.storage.user.update({"surface_mode": e.value}), ui.navigate.reload()),
                        ).props("dense outlined options-dense").classes("w-32 text-xs")

                    ui.label("Enterprise Multi-Agent AI Platform").classes("text-sm text-slate-500 dark:text-slate-400")

                    with ui.tabs().classes("w-full") as tabs:
                        login_tab = ui.tab("Sign In")
                        reg_tab = ui.tab("Create Account")

                    with ui.tab_panels(tabs, value=login_tab).classes("w-full bg-transparent"):
                        with ui.tab_panel(login_tab).classes("p-0 pt-3 gap-3 flex flex-col"):
                            email_in = ui.input("Email", placeholder="name@company.com").props("outlined").classes("w-full")
                            pass_in = ui.input("Password", password=True, password_toggle_button=True).props("outlined").classes("w-full")

                            def do_login():
                                address = (email_in.value or "").strip().lower()
                                password = pass_in.value or ""
                                if not address or not password:
                                    ui.notify("Enter both your email and password.", type="warning")
                                    return
                                db = SessionLocal()
                                try:
                                    u = db.query(User).filter(func.lower(User.email) == address).first()
                                    if not u or not verify_password(password, u.password_hash):
                                        ui.notify("Invalid email or password. Check your credentials or use the admin password reset procedure.", type="negative")
                                        return
                                    if not u.password_hash.startswith("pbkdf2_sha256$"):
                                        u.password_hash = hash_password(password)
                                        db.commit()
                                    app.storage.user["user"] = {"name": u.name, "email": u.email, "role": u.role}
                                    ui.navigate.to("/")
                                except Exception as exc:
                                    db.rollback()
                                    print(f"[NEXORA LOGIN ERROR] {type(exc).__name__}: {exc}")
                                    ui.notify("Login failed due to an application/database error. Check the console.", type="negative")
                                finally:
                                    db.close()

                            ui.button("Sign In to Workspace", icon="login", on_click=do_login).props("unelevated").classes(
                                "btn-hero w-full py-2.5 text-base"
                            )
                            reset_dialog = ui.dialog()
                            with reset_dialog, ui.card().classes("nexus-card p-5 w-96 max-w-full gap-3"):
                                ui.label("Password reset request").classes("font-heading text-lg font-bold")
                                ui.label("For security, password resets are handled by your workspace administrator.").classes("text-sm text-slate-500")
                                reset_email = ui.input("Account email").props("outlined dense type=email").classes("w-full")
                                def request_password_reset():
                                    address = (reset_email.value or "").strip().lower()
                                    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", address):
                                        ui.notify("Enter a valid email address.", type="warning"); return
                                    send_real_or_simulated_email(ADMIN_ALERT_EMAIL, "NEXORA password reset request", f"A password reset was requested for: {address}. Verify the user identity before resetting credentials.")
                                    ui.notify("If this account exists, the administrator has been notified. Contact your workspace administrator if email is not configured.", type="positive")
                                    reset_dialog.close()
                                with ui.row().classes("justify-end gap-2"):
                                    ui.button("Cancel", on_click=reset_dialog.close).props("flat")
                                    ui.button("Request reset", on_click=request_password_reset).props("unelevated color=primary")
                            ui.button("Forgot password?", on_click=reset_dialog.open).props("flat dense color=primary").classes("self-end text-xs")

                        with ui.tab_panel(reg_tab).classes("p-0 pt-3 gap-3 flex flex-col"):
                            r_name = ui.input("Full Name").props("outlined").classes("w-full")
                            r_email = ui.input("Email").props("outlined").classes("w-full")
                            r_pass = ui.input("Password", password=True).props("outlined").classes("w-full")
                            r_role = ui.select(["user", "student"], value="user", label="Account Type").props("outlined").classes("w-full")

                            def do_register():
                                if not r_name.value or not r_email.value or not r_pass.value:
                                    ui.notify("All fields are required", type="warning")
                                    return
                                if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", r_email.value.strip()):
                                    ui.notify("Enter a valid email address", type="warning")
                                    return
                                if len(r_pass.value) < 8:
                                    ui.notify("Use a password with at least 8 characters", type="warning")
                                    return
                                address = r_email.value.strip().lower()
                                db = SessionLocal()
                                try:
                                    if db.query(User).filter(func.lower(User.email) == address).first():
                                        ui.notify("Email already registered. Try signing in instead.", type="negative")
                                        return
                                    db.add(User(name=r_name.value.strip(), email=address,
                                                password_hash=hash_password(r_pass.value), role=r_role.value))
                                    db.commit()
                                except Exception as exc:
                                    db.rollback()
                                    print(f"[NEXORA REGISTRATION ERROR] {type(exc).__name__}: {exc}")
                                    ui.notify("Account could not be created. Check the application console.", type="negative")
                                    return
                                finally:
                                    db.close()
                                ui.notify("Account created! Please sign in with your email and password.", type="positive")
                                email_in.value = address
                                pass_in.value = ""
                                tabs.set_value(login_tab)

                            ui.button("Register Account", icon="person_add", on_click=do_register).props("unelevated").classes(
                                "btn-success w-full py-2.5 text-base"
                            )

@ui.page("/overview")
def overview_page():
    def render(user):
        db = SessionLocal()
        task_count = db.query(TaskItem).filter_by(user_email=user["email"]).count()
        ticket_query = db.query(SupportTicket)
        if user.get("role") != "admin":
            ticket_query = ticket_query.filter_by(user_email=user["email"])
        ticket_count = ticket_query.count()
        open_count = ticket_query.filter(SupportTicket.status != "Resolved").count()
        chat_count = db.query(ChatMessage).filter_by(user_email=user["email"]).count()
        db.close()
        with ui.row().classes("w-full gap-4 flex-wrap"):
            for title, value, icon_name, color in [
                ("My conversations", chat_count, "forum", "text-indigo-600"),
                ("My tasks", task_count, "task_alt", "text-emerald-600"),
                ("Support tickets", ticket_count, "confirmation_number", "text-violet-600"),
                ("Open tickets", open_count, "support_agent", "text-amber-600"),
            ]:
                with ui.card().classes("nexus-card flex-grow min-w-44 p-5 gap-2"):
                    with ui.row().classes("items-center justify-between"):
                        ui.label(title).classes("text-sm text-slate-500")
                        ui.icon(icon_name).classes(color)
                    ui.label(str(value)).classes("font-heading text-3xl font-extrabold")
        with ui.card().classes("nexus-card w-full p-6 gap-3"):
            ui.label("Your AI workspace").classes("font-heading text-xl font-bold")
            ui.label("Choose a workspace to continue. Your support requests and learning history stay connected to your account.").classes("text-sm text-slate-500")
            with ui.grid(columns=3).classes("w-full gap-3"):
                for title, description, route, icon_name in [
                    ("Personal Assistant", "Draft, plan and prepare approved actions.", "/", "smart_toy"),
                    ("Learning Studio", "Study with uploaded notes and export sessions.", "/learning", "school"),
                    ("Customer Support", "Describe issues and attach evidence.", "/support", "support_agent"),
                ]:
                    with ui.card().classes("border border-slate-200 rounded-2xl p-4 shadow-none"):
                        ui.icon(icon_name).classes("text-primary text-2xl")
                        ui.label(title).classes("font-bold")
                        ui.label(description).classes("text-xs text-slate-500")
                        ui.button("Open", on_click=lambda r=route: ui.navigate.to(r)).props("flat dense color=primary")
    build_layout("Overview", "Workspace Overview", render)
# =====================================================================
# 6. AGENT 1: PERSONAL ASSISTANT
# =====================================================================
@ui.page("/")
def assistant_page():
    def render(user):
        with ui.element("div").classes("w-full flex flex-col lg:flex-row gap-6"):
            with ui.card().classes("nexus-card w-full lg:w-3/5 p-6 flex flex-col gap-4"):
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label("Executive Assistant").classes("font-heading text-lg font-bold")
                    ui.button(
                        "Clear Chat",
                        icon="delete_sweep",
                        on_click=lambda: clear_agent_chat(user["email"], "assistant"),
                    ).props("flat dense").classes("btn-danger px-3 py-1 text-xs")

                chat_box = ui.scroll_area().classes(
                    "w-full h-96 p-4 rounded-2xl border border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/40"
                )

                def load_messages():
                    chat_box.clear()
                    with chat_box:
                        history = get_chat_history(user["email"], "assistant")
                        if not history:
                            ui.label("Try a quick prompt below or type your own request.").classes(
                                "text-sm text-slate-400 italic"
                            )
                        for m in history:
                            if m.sender == "user":
                                ui.chat_message(m.content, name="You", sent=True)
                            else:
                                render_ai_bubble(m.content, "Executive AI")
                    chat_box.scroll_to(percent=1.0)

                def clear_agent_chat(email: str, agent: str):
                    db = SessionLocal()
                    db.query(ChatMessage).filter_by(user_email=email, agent_type=agent).delete()
                    db.commit()
                    db.close()
                    load_messages()

                load_messages()

                with ui.row().classes("w-full gap-2 flex-wrap"):
                    chips = [
                        "Draft a polite project update email",
                        "Create a 3-point daily priority checklist",
                        "Summarize key meeting action items",
                    ]
                    for c in chips:
                        ui.button(c, on_click=lambda text=c: (setattr(prompt_in, "value", text))).props(
                            "flat dense"
                        ).classes("prompt-chip hover:border-primary")

                with ui.row().classes("w-full items-center gap-2"):
                    prompt_in = ui.input(placeholder="Ask your assistant anything...").props(
                        "outlined rounded dense"
                    ).classes("flex-grow")
                    spinner = ui.spinner("dots", size="md").classes("text-primary")
                    spinner.visible = False

                    async def send_msg():
                        txt = prompt_in.value.strip()
                        if not txt:
                            return
                        prompt_in.value = ""
                        save_chat(user["email"], "assistant", "user", txt)
                        load_messages()
                        spinner.visible = True
                        reply = await ask_llm_async("You are a sharp, executive personal assistant.", txt)
                        spinner.visible = False
                        save_chat(user["email"], "assistant", "ai", reply)
                        load_messages()

                    prompt_in.on("keydown.enter", send_msg)
                    ui.button("Send", icon="send", on_click=send_msg).props("unelevated").classes("btn-hero px-5 py-2")

            with ui.column().classes("w-full lg:w-2/5 gap-6"):
                with ui.card().classes("nexus-card w-full p-6 gap-3"):
                    ui.label("Tasks & Live Due-Time Alarms").classes("font-heading text-lg font-bold")
                    with ui.row().classes("w-full gap-2"):
                        t_title = ui.input(placeholder="Task title").props("outlined dense").classes("flex-grow")
                        t_due = ui.input(placeholder="HH:MM (24h)").props("outlined dense").classes("w-32 font-mono-code")

                    task_list_col = ui.column().classes("w-full gap-2")

                    def refresh_tasks():
                        task_list_col.clear()
                        db = SessionLocal()
                        tasks = db.query(TaskItem).filter_by(user_email=user["email"]).all()
                        db.close()
                        with task_list_col:
                            if not tasks:
                                ui.label("No active tasks. Set HH:MM (e.g. 14:30) for a live alarm.").classes("text-xs text-slate-400")
                            for t in tasks:
                                with ui.row().classes(
                                    "w-full items-center justify-between p-3 rounded-xl border border-slate-200/60 dark:border-slate-800"
                                ):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.badge(t.due_time, color="primary").classes("font-mono-code text-xs")
                                        ui.label(t.title).classes("text-sm font-medium")
                                    ui.button(
                                        icon="check_circle",
                                        color="positive",
                                        on_click=lambda tid=t.id: delete_task(tid),
                                    ).props("flat round dense").tooltip("Complete Task")

                    def add_task():
                        if not t_title.value.strip():
                            return
                        db = SessionLocal()
                        db.add(TaskItem(user_email=user["email"], title=t_title.value.strip(), due_time=t_due.value.strip() or "Today"))
                        db.commit()
                        db.close()
                        t_title.value = ""
                        t_due.value = ""
                        refresh_tasks()

                    def delete_task(tid: int):
                        db = SessionLocal()
                        db.query(TaskItem).filter_by(id=tid).delete()
                        db.commit()
                        db.close()
                        refresh_tasks()

                    ui.button("Add Task & Set Alarm", icon="alarm_add", on_click=add_task).props("unelevated").classes(
                        "btn-hero w-full py-2"
                    )
                    refresh_tasks()

                with ui.card().classes("nexus-card w-full p-6 gap-3"):
                    ui.label("Human-in-the-Loop Email Dispatch").classes("font-heading text-lg font-bold")
                    ui.label("AI can prepare a draft. Nothing is emailed until you review and approve it.").classes("text-xs text-slate-500")
                    e_to = ui.input("Recipient Email", placeholder="client@company.com").props("outlined dense type=email").classes("w-full")
                    e_sub = ui.input("Subject", placeholder="Executive Summary").props("outlined dense").classes("w-full")
                    e_body = ui.textarea("Email Body").props("outlined rows=4").classes("w-full")
                    approval_check = ui.checkbox("I reviewed the recipient, subject and complete message, and approve sending.")

                    async def draft_from_assistant():
                        history = get_chat_history(user["email"], "assistant")[-8:]
                        context = "\n".join(f"{m.sender}: {m.content}" for m in history)
                        if not context.strip():
                            ui.notify("Chat with the assistant first, then create an email draft.", type="warning")
                            return
                        draft = await ask_llm_async(
                            "Create a professional email draft from the conversation. Return exactly two sections: SUBJECT: ... and BODY: ... . Do not invent recipients or facts.",
                            context,
                        )
                        subject_match = re.search(r"SUBJECT:\s*(.*)", draft, re.I)
                        body_match = re.search(r"BODY:\s*([\s\S]*)", draft, re.I)
                        if subject_match:
                            e_sub.value = subject_match.group(1).strip()
                        if body_match:
                            e_body.value = body_match.group(1).strip()
                        else:
                            e_body.value = draft
                        approval_check.value = False
                        ui.notify("Draft prepared. Review and edit it before approving.", type="positive")

                    ui.button("Draft Email from Assistant Chat", icon="edit_note", on_click=draft_from_assistant).props("outline").classes("w-full")

                    def approve_and_send():
                        if not e_to.value.strip() or not e_sub.value.strip() or not e_body.value.strip():
                            ui.notify("Recipient, subject and body are required", type="warning")
                            return
                        if not approval_check.value:
                            ui.notify("Human approval is required before sending.", type="warning")
                            return
                        status = send_real_or_simulated_email(e_to.value.strip(), e_sub.value.strip(), e_body.value)
                        db = SessionLocal()
                        db.add(EmailLog(user_email=user["email"], recipient=e_to.value.strip(), subject=e_sub.value.strip(), body=e_body.value, delivery_status=status))
                        db.commit()
                        db.close()
                        write_audit_event(user["email"], "human_approved_email_send", e_to.value.strip(), f"Subject: {e_sub.value.strip()} | Result: {status}")
                        ui.notify(status, type="positive" if status.startswith("Delivered") else "negative")
                        if status.startswith("Delivered"):
                            e_to.value = ""
                            e_sub.value = ""
                            e_body.value = ""
                            approval_check.value = False

                    ui.button("Human Approves & Sends Email", icon="mark_email_read", on_click=approve_and_send).props("unelevated").classes("btn-success w-full py-2.5")

    build_layout("Assistant", "Personal Assistant Agent", render)


# =====================================================================
# 7. AGENT 2: STUDENT LEARNING AGENT
# =====================================================================
@ui.page("/learning")
def learning_page():
    def render(user):
        doc_state = {"text": "", "filename": "General Knowledge", "chunks": []}

        with ui.element("div").classes("w-full flex flex-col lg:flex-row gap-6"):
            with ui.column().classes("w-full lg:w-3/5 gap-6"):
                with ui.card().classes("nexus-card w-full p-6 gap-4"):
                    ui.label("AI Study Tutor & Document Q&A").classes("font-heading text-lg font-bold")

                    async def handle_upload(e):
                        raw = await e.file.read()
                        extracted = extract_uploaded_text(e.file.name, raw)
                        doc_state["text"] = extracted[:100000]
                        doc_state["chunks"] = split_into_chunks(doc_state["text"])
                        doc_state["filename"] = e.file.name
                        doc_badge.set_text(f"{e.file.name} ({len(doc_state['text'])} chars)")
                        ui.notify(f"Indexed {e.file.name}", type="positive")

                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                        ui.upload(label="Upload PDF / TXT Notes", on_upload=handle_upload, auto_upload=True).props(
                            "flat bordered dense accept=.pdf,.txt"
                        ).classes("w-full sm:w-auto")
                        doc_badge = ui.badge("No file loaded", color="secondary").classes("font-mono-code px-3 py-1")

                    tutor_chat = ui.scroll_area().classes(
                        "w-full h-64 p-4 rounded-2xl border border-slate-200 dark:border-slate-800 bg-slate-50/60 dark:bg-slate-950/40"
                    )

                    def load_tutor_chat():
                        tutor_chat.clear()
                        with tutor_chat:
                            for m in get_chat_history(user["email"], "learning"):
                                if m.sender == "user":
                                    ui.chat_message(m.content, name="You", sent=True)
                                else:
                                    render_ai_bubble(m.content, "AI Tutor")
                        tutor_chat.scroll_to(percent=1.0)

                    load_tutor_chat()
                    with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                        ui.button("Export Learning PDF", icon="picture_as_pdf", on_click=lambda: export_learning_transcript(user["email"], "pdf")).props("outline dense").classes("rounded-xl")
                        ui.button("Export Learning TXT", icon="description", on_click=lambda: export_learning_transcript(user["email"], "txt")).props("outline dense").classes("rounded-xl")

                    with ui.row().classes("w-full items-center gap-2"):
                        q_in = ui.input(placeholder="Ask a question about your uploaded notes...").props(
                            "outlined rounded dense"
                        ).classes("flex-grow")
                        tutor_spin = ui.spinner("dots", size="md").classes("text-primary")
                        tutor_spin.visible = False

                        async def ask_tutor():
                            q = q_in.value.strip()
                            if not q:
                                return
                            q_in.value = ""
                            save_chat(user["email"], "learning", "user", q)
                            load_tutor_chat()
                            tutor_spin.visible = True
                            local_chunks = [(doc_state["filename"], chunk) for chunk in doc_state.get("chunks", [])]
                            ctx = make_rag_context(q, extra_chunks=local_chunks, include_db=False) if local_chunks else "No learning document has been uploaded. Answer from general knowledge and say so when relevant."
                            ans = await ask_llm_async("You are an encouraging academic tutor. Explain clearly with examples. Ground document-specific answers in the retrieved passages and name the source. If the uploaded material does not contain the answer, say that clearly.", f"Question: {q}\n\n{ctx}")
                            tutor_spin.visible = False
                            save_chat(user["email"], "learning", "ai", ans)
                            load_tutor_chat()

                        q_in.on("keydown.enter", ask_tutor)
                        ui.button("Ask Tutor", icon="psychology", on_click=ask_tutor).props("unelevated").classes("btn-hero px-5 py-2")

                with ui.card().classes("nexus-card w-full p-6 gap-4"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                        ui.label("Interactive Auto-Graded AI Quiz").classes("font-heading text-lg font-bold")
                        quiz_spin = ui.spinner("dots", size="md").classes("text-primary")
                        quiz_spin.visible = False

                    with ui.row().classes("w-full items-center gap-2"):
                        quiz_topic_in = ui.input(
                            placeholder="Enter quiz topic (or leave blank to quiz your uploaded PDF)"
                        ).props("outlined dense").classes("flex-grow")

                        async def build_quiz():
                            source = doc_state["text"] if doc_state["text"] else quiz_topic_in.value.strip()
                            topic_label = quiz_topic_in.value.strip() or doc_state["filename"]
                            if not source:
                                ui.notify("Upload a PDF or enter a topic first!", type="warning")
                                return
                            quiz_spin.visible = True
                            questions = await generate_quiz_async(source)
                            quiz_spin.visible = False
                            render_quiz_form(topic_label, questions)

                        ui.button("Generate AI Quiz", icon="auto_fix_high", on_click=build_quiz).props("unelevated").classes(
                            "btn-hero px-4 py-2"
                        )

                    quiz_area = ui.column().classes("w-full gap-4")

                    def render_quiz_form(topic_label: str, questions: list):
                        quiz_area.clear()
                        if not questions:
                            with quiz_area:
                                ui.label("Could not parse quiz questions. Try again.").classes("text-rose-500 text-sm")
                            return

                        user_choices = {}
                        feedback_labels = []

                        with quiz_area:
                            for idx, item in enumerate(questions):
                                with ui.column().classes(
                                    "w-full p-4 rounded-xl border border-slate-200 dark:border-slate-800 gap-2"
                                ):
                                    ui.label(f"Q{idx + 1}. {item['q']}").classes("font-heading font-semibold text-sm")
                                    opts = {i: opt for i, opt in enumerate(item["options"])}
                                    ui.radio(opts, on_change=lambda e, q_i=idx: user_choices.update({q_i: e.value}))
                                    fb = ui.label("").classes("text-xs font-medium")
                                    fb.visible = False
                                    feedback_labels.append((fb, item))

                            def submit_quiz():
                                correct = 0
                                total = len(questions)
                                for idx, (fb, item) in enumerate(feedback_labels):
                                    chosen = user_choices.get(idx, -1)
                                    ans_idx = item["answer"]
                                    fb.visible = True
                                    if chosen == ans_idx:
                                        correct += 1
                                        fb.set_text(f"Correct! {item['explanation']}")
                                        fb.classes("text-emerald-500", remove="text-rose-500")
                                    else:
                                        fb.set_text(f"Incorrect (Correct: {item['options'][ans_idx]}). {item['explanation']}")
                                        fb.classes("text-rose-500", remove="text-emerald-500")

                                pct = (correct / total) * 100.0
                                db = SessionLocal()
                                db.add(QuizScore(
                                    user_email=user["email"],
                                    topic=topic_label[:60],
                                    score=correct,
                                    total=total,
                                    percentage=pct,
                                ))
                                db.commit()
                                db.close()
                                render_chart()
                                ui.notify(f"Quiz Graded: {correct}/{total} ({pct:.0f}%) — Saved to Analytics!", type="positive")

                            ui.button("Submit & Auto-Grade Quiz", icon="fact_check", on_click=submit_quiz).props(
                                "unelevated"
                            ).classes("btn-success w-full py-2.5")

            with ui.column().classes("w-full lg:w-2/5 gap-6"):
                with ui.card().classes("nexus-card w-full p-6 gap-3"):
                    with ui.row().classes("w-full items-center justify-between"):
                        ui.label("Mastery Analytics").classes("font-heading text-lg font-bold")

                        def export_scores_csv():
                            db = SessionLocal()
                            rows = db.query(QuizScore).filter_by(user_email=user["email"]).all()
                            db.close()
                            buf = io.StringIO()
                            writer = csv.writer(buf)
                            writer.writerow(["Topic", "Score", "Total", "Percentage", "Date"])
                            for r in rows:
                                writer.writerow([r.topic, r.score, r.total, f"{r.percentage:.1f}%", r.created_at])
                            ui.download(buf.getvalue().encode("utf-8"), "quiz_mastery_report.csv")

                        ui.button("Export CSV", icon="download", on_click=export_scores_csv).props("outline dense").classes(
                            "rounded-xl text-xs px-3"
                        )

                    chart_container = ui.column().classes("w-full")

                    def render_chart():
                        chart_container.clear()
                        db = SessionLocal()
                        scores = db.query(QuizScore).filter_by(user_email=user["email"]).order_by(QuizScore.id.asc()).all()
                        db.close()
                        topics = [s.topic for s in scores] if scores else ["Take a Quiz"]
                        pcts = [round(s.percentage, 1) for s in scores] if scores else [0]
                        accent_hex = ACCENT_SWATCHES.get(
                            app.storage.user.get("accent_theme", "Electric Indigo"),
                            ACCENT_SWATCHES["Electric Indigo"],
                        )["primary"]

                        with chart_container:
                            ui.echart({
                                "tooltip": {"trigger": "axis"},
                                "xAxis": {"type": "category", "data": topics},
                                "yAxis": {"type": "value", "max": 100},
                                "series": [{
                                    "data": pcts,
                                    "type": "bar",
                                    "itemStyle": {"borderRadius": [8, 8, 0, 0], "color": accent_hex},
                                }],
                            }).classes("w-full h-64")

                            if scores:
                                avg = sum(s.percentage for s in scores) / len(scores)
                                ui.label(f"Average Mastery Score: {avg:.1f}% across {len(scores)} quizzes").classes(
                                    "font-mono-code text-xs text-slate-500 mt-2"
                                )

                    render_chart()

    build_layout("Learning", "Student Learning Agent", render)


# =====================================================================
# 8. AGENT 3: CUSTOMER SUPPORT AGENT
# =====================================================================
@ui.page("/support")
def support_page():
    def render(user):
        support_agent_key = lambda sector: "support_" + re.sub(r"[^a-z0-9]+", "_", sector.lower()).strip("_")
        pending_files: list[dict] = []
        with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
            with ui.column().classes("gap-1"):
                ui.label("Customer Support Center").classes("font-heading text-xl font-bold")
                ui.label("Explain the problem, attach evidence and get a grounded response. Sensitive cases can be escalated to a human.").classes("text-sm text-slate-500")
            ui.badge("AI + HUMAN SUPPORT", color="positive")
        with ui.element("div").classes("w-full grid grid-cols-1 xl:grid-cols-5 gap-6"):
            with ui.card().classes("nexus-card xl:col-span-3 w-full p-5 md:p-6 gap-4"):
                sector_select = ui.select(SUPPORT_SECTORS, value="E-Commerce", label="Support industry / service").props("outlined dense options-dense").classes("w-full")
                sector_hint = ui.label("E-Commerce: orders, refunds, delivery, damaged products and seller policies.").classes("text-xs text-slate-500")
                sup_chat = ui.scroll_area().classes("w-full h-80 p-4 rounded-2xl border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/40")
                def load_sup_chat():
                    sup_chat.clear()
                    with sup_chat:
                        history = get_chat_history(user["email"], support_agent_key(sector_select.value))
                        if not history:
                            ui.label("Welcome. Describe your issue or attach a photo, screenshot, invoice or document.").classes("text-sm text-slate-400")
                        for m in history:
                            if m.sender == "user": ui.chat_message(m.content, name="You", sent=True)
                            else: render_ai_bubble(m.content, "NEXORA Support AI")
                    sup_chat.scroll_to(percent=1.0)
                load_sup_chat()
                sector_descriptions = {
                    "E-Commerce":"Orders, refunds, returns, delivery, damaged products and seller policies.",
                    "Finance & Banking":"Payment, billing and transaction support. Never request PIN, CVV, OTP or passwords.",
                    "Healthcare & Hospitals":"Appointments, admissions, insurance and billing navigation. No diagnosis or prescribing.",
                    "Food Service & Restaurants":"Orders, menu, allergen information, hygiene and delivery complaints.",
                    "FSSAI / Food Safety":"Food business compliance and safety guidance grounded in official/current uploaded sources.",
                    "Education":"Admissions, course, fee, timetable and student service queries.",
                    "Travel & Hospitality":"Reservations, cancellations, check-in and guest services.",
                    "Telecom":"Plans, billing, SIM and connectivity support. Never request OTP or account passwords.",
                    "General Business":"General customer service and issue escalation.",
                }
                def sector_changed(e):
                    sector_hint.set_text(sector_descriptions.get(sector_select.value, "Choose a support category."))
                    load_sup_chat()
                sector_select.on_value_change(sector_changed)
                with ui.row().classes("w-full gap-2 flex-wrap"):
                    for chip in ["My order arrived damaged", "I need help with a payment", "I want to book an appointment"]:
                        ui.button(chip, on_click=lambda text=chip: setattr(s_in, "value", text)).props("flat dense").classes("prompt-chip")
                ui.separator()
                ui.label("Attach evidence").classes("font-semibold text-sm")
                ui.label("PDF, JPG, JPEG, PNG, WEBP, DOCX, XLSX, CSV, TXT and Markdown • 8 MB per file • 20 MB total • up to 6 files").classes("text-xs text-slate-500")
                async def handle_support_upload(e):
                    try:
                        raw = await e.file.read()
                        name = Path(e.file.name).name
                        mime = getattr(e.file, "content_type", None) or mimetypes.guess_type(name)[0] or "application/octet-stream"
                        allowed = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".docx", ".xlsx", ".xls", ".csv", ".txt", ".md"}
                        if Path(name).suffix.lower() not in allowed:
                            ui.notify(f"Unsupported file type: {name}", type="warning"); return
                        if len(raw) > MAX_SUPPORT_UPLOAD_BYTES:
                            ui.notify(f"{name} exceeds the 8 MB per-file limit.", type="warning"); return
                        if len(pending_files) >= 6:
                            ui.notify("Maximum 6 attachments per request.", type="warning"); return
                        if sum(len(x["raw"]) for x in pending_files) + len(raw) > MAX_SUPPORT_TOTAL_UPLOAD_BYTES:
                            ui.notify("Total attachment size cannot exceed 20 MB per request.", type="warning"); return
                        pending_files.append({"filename": name, "mime": mime, "raw": raw})
                        refresh_pending_files()
                        ui.notify(f"Attached {name}", type="positive")
                    except Exception as exc:
                        ui.notify(f"Upload failed: {exc}", type="negative")
                ui.upload(on_upload=handle_support_upload, multiple=True, auto_upload=True).props("accept=.pdf,.jpg,.jpeg,.png,.webp,.docx,.xlsx,.xls,.csv,.txt,.md max-file-size=12582912").classes("w-full")
                pending_container = ui.column().classes("w-full gap-2")
                def refresh_pending_files():
                    pending_container.clear()
                    with pending_container:
                        if not pending_files:
                            ui.label("No attachments added yet.").classes("text-xs text-slate-400")
                        for idx, item in enumerate(pending_files):
                            with ui.row().classes("w-full items-center justify-between rounded-lg border border-slate-200 p-2"):
                                with ui.row().classes("items-center gap-2"):
                                    icon = "image" if item["mime"].startswith("image/") else ("picture_as_pdf" if item["filename"].lower().endswith(".pdf") else "description")
                                    ui.icon(icon).classes("text-primary")
                                    if item["mime"].startswith("image/"):
                                        preview_uri = f"data:{item['mime']};base64," + base64.b64encode(item["raw"]).decode("ascii")
                                        ui.image(preview_uri).classes("w-16 h-16 rounded-lg object-cover")
                                    with ui.column().classes("gap-0"):
                                        ui.label(item["filename"]).classes("text-sm font-medium")
                                        ui.label(f"{len(item['raw'])/1024:.0f} KB").classes("text-xs text-slate-400")
                                ui.button(icon="close", on_click=lambda i=idx: remove_pending(i)).props("flat round dense color=negative")
                def remove_pending(idx):
                    if 0 <= idx < len(pending_files): pending_files.pop(idx)
                    refresh_pending_files()
                refresh_pending_files()
                s_in = ui.textarea(placeholder="Describe the issue. Include an order number or reference if relevant...").props("outlined rows=3").classes("w-full")
                support_spinner = ui.spinner("dots", size="lg").classes("text-primary")
                support_spinner.visible = False
                async def send_sup():
                    txt = (s_in.value or "").strip()
                    if not txt and not pending_files:
                        ui.notify("Describe the issue or attach at least one file.", type="warning"); return
                    sector = sector_select.value
                    key = support_agent_key(sector)
                    file_snapshot = list(pending_files)
                    s_in.value = ""
                    labels = "\n\nAttachments: " + ", ".join(x["filename"] for x in file_snapshot) if file_snapshot else ""
                    save_chat(user["email"], key, "user", (txt or "Please inspect the attached evidence.") + labels)
                    load_sup_chat(); support_spinner.visible = True
                    text_evidence, image_evidence = [], []
                    for item in file_snapshot:
                        ext = Path(item["filename"]).suffix.lower()
                        if ext in {".jpg", ".jpeg", ".png", ".webp"}:
                            image_evidence.append((item["filename"], item["raw"]))
                            ocr_text = extract_uploaded_text(item["filename"], item["raw"])
                            if ocr_text.strip(): text_evidence.append(f"[OCR from {item['filename']}]\n{ocr_text[:8000]}")
                        else:
                            extracted = extract_uploaded_text(item["filename"], item["raw"])
                            if extracted.strip(): text_evidence.append(f"[Attachment: {item['filename']}]\n{extracted[:18000]}")
                            elif ext == ".pdf": text_evidence.append(f"[Attachment: {item['filename']}] No selectable PDF text was extracted. It may be a scanned PDF; please request an OCR-readable copy or screenshots of the relevant pages.")
                    rag = make_rag_context(txt or "Review the attached customer evidence", sector=sector, owner_email=user["email"])
                    sector_rules = {
                        "E-Commerce":"Do not invent order status, refund eligibility or delivery scans. Ask for order ID if needed. Review attached product photos and invoice evidence.",
                        "Finance & Banking":"Never request or expose OTP, PIN, CVV, passwords or full card/account credentials. Do not approve transactions or give individualized investment advice.",
                        "Healthcare & Hospitals":"Only provide administrative navigation. Do not diagnose, prescribe or interpret medical images/reports as a clinician. For emergencies advise contacting local emergency services.",
                        "Food Service & Restaurants":"Consider food hygiene and allergen safety. Do not guarantee allergen absence without verified ingredient and cross-contact records.",
                        "FSSAI / Food Safety":"Ground compliance claims in retrieved official sources and current uploaded regulations. Do not invent thresholds, license categories, fees or deadlines; cite source titles and official URLs.",
                        "Education":"Protect student records and do not disclose one student's information to another.",
                        "Travel & Hospitality":"Do not invent live reservation or cancellation status.",
                        "Telecom":"Never request OTP or passwords; do not invent network or account status.",
                        "General Business":"Be helpful and escalate sensitive, uncertain or policy-exception cases.",
                    }
                    attachment_text = "\n\n".join(text_evidence)[:24000]
                    prompt = f"Customer message: {txt or 'Please inspect the attached evidence.'}\n\nAttachment text:\n{attachment_text}\n\nKnowledge retrieval:\n{rag}\n\nReview the attached images if any. Separate observed facts from assumptions. If evidence is unclear, ask a focused follow-up. End with a concise next step and name the source documents used. Do not claim to have checked live order/account systems."
                    system = f"You are NEXORA AI's empathetic {sector} support specialist. {sector_rules.get(sector, '')} Follow privacy and safety rules. Ground company-policy answers in retrieved passages, cite source names, and clearly state when no relevant company source was found. Escalate sensitive, disputed or uncertain matters to a human."
                    if image_evidence: ans = await ask_llm_with_images(system, prompt, image_evidence)
                    else: ans = await ask_llm_async(system, prompt)
                    support_spinner.visible = False
                    save_chat(user["email"], key, "ai", ans)
                    load_sup_chat()
                    ui.notify("Analysis complete. Keep the attachments and submit a ticket if a human needs to review them.", type="info")
                with ui.row().classes("w-full items-center justify-end gap-2"):
                    ui.button("Analyse issue", icon="send", on_click=send_sup).props("unelevated").classes("btn-hero px-5")
            with ui.column().classes("xl:col-span-2 w-full gap-5"):
                with ui.card().classes("nexus-card w-full p-5 gap-3"):
                    ui.label("Create a support ticket").classes("font-heading text-lg font-bold")
                    ui.label("Attach evidence above; it will be securely linked to this ticket when submitted.").classes("text-xs text-slate-500")
                    ord_in = ui.input("Order / Reference ID", placeholder="Optional reference").props("outlined dense").classes("w-full")
                    prio_in = ui.select(["Low", "Medium", "High"], value="Medium", label="Priority").props("outlined dense").classes("w-full")
                    iss_in = ui.textarea("Issue summary", placeholder="Summarize what happened...").props("outlined rows=3").classes("w-full")
                    def create_ticket():
                        issue = (iss_in.value or "").strip()
                        if not issue and not pending_files:
                            ui.notify("Add an issue summary or attach evidence.", type="warning"); return
                        db = SessionLocal()
                        ticket = SupportTicket(user_email=user["email"], order_id=(ord_in.value or "").strip() or "N/A", issue=issue or "Customer submitted supporting evidence for review.", priority=prio_in.value, sector=sector_select.value, status="Human Review")
                        db.add(ticket); db.commit(); db.refresh(ticket); ticket_id = ticket.id; db.close()
                        saved = 0
                        for item in list(pending_files):
                            save_support_attachment(ticket_id, user["email"], item["filename"], item["mime"], item["raw"]); saved += 1
                        if prio_in.value == "High":
                            status = send_real_or_simulated_email(ADMIN_ALERT_EMAIL, f"[HIGH PRIORITY TICKET #{ticket_id}] {sector_select.value}", f"Customer: {user['email']}\nSector: {sector_select.value}\nIssue: {issue}\nAttachments: {saved}")
                        else: status = "No alert requested"
                        ui.notify(f"Ticket #{ticket_id} submitted with {saved} attachment(s). Status: Open. {status}", type="positive")
                        pending_files.clear(); refresh_pending_files(); ord_in.value = ""; iss_in.value = ""
                        refresh_my_tickets()
                    ui.button("Submit support request", icon="confirmation_number", on_click=create_ticket).props("unelevated").classes("btn-hero w-full py-2.5")
                with ui.card().classes("nexus-card w-full p-5 gap-3"):
                    ui.label("My support requests").classes("font-heading text-lg font-bold")
                    my_tickets = ui.column().classes("w-full gap-2")
                    def refresh_my_tickets():
                        my_tickets.clear(); db = SessionLocal(); rows = db.query(SupportTicket).filter_by(user_email=user["email"]).order_by(SupportTicket.id.desc()).limit(20).all(); db.close()
                        with my_tickets:
                            if not rows: ui.label("No support requests yet.").classes("text-xs text-slate-400")
                            for ticket in rows:
                                with ui.column().classes("w-full border border-slate-200 dark:border-slate-700 rounded-xl p-3 gap-1"):
                                    with ui.row().classes("w-full items-center justify-between"):
                                        ui.label(f"Ticket #{ticket.id}").classes("font-semibold text-sm")
                                        ui.badge(ticket.status, color="positive" if ticket.status == "Resolved" else "primary")
                                    ui.label(f"{ticket.sector} • {ticket.priority} priority • {ticket.created_at:%Y-%m-%d %H:%M UTC}").classes("text-xs text-slate-500")
                                    ui.label(ticket.issue).classes("text-sm")
                                    attachments = get_ticket_attachments(ticket.id, user["email"])
                                    for att in attachments:
                                        def download_attachment(path=att["stored_path"], filename=att["filename"]):
                                            try: ui.download(read_support_attachment(path), filename)
                                            except Exception: ui.notify("Attachment is no longer available.", type="negative")
                                        ui.button(att["filename"], icon="download", on_click=download_attachment).props("flat dense size=sm color=primary")
                                    if ticket.status == "Resolved":
                                        def reopen_ticket(ticket_id=ticket.id):
                                            db2 = SessionLocal(); row = db2.query(SupportTicket).filter_by(id=ticket_id, user_email=user["email"]).first()
                                            if row:
                                                row.status = "Open"; db2.commit()
                                                write_audit_event(user["email"], "ticket_reopened", f"ticket:{ticket_id}", "Customer reopened resolved support ticket")
                                            db2.close(); refresh_my_tickets()
                                        ui.button("Reopen ticket", icon="refresh", on_click=reopen_ticket).props("flat dense color=primary")
                    refresh_my_tickets()
    build_layout("Support", "Customer Support Agent", render)


# =====================================================================
# 9. ADMIN & WHITE-LABEL CONTROL CENTER
# =====================================================================
@ui.page("/admin")
def admin_page():
    def render(user):
        if user.get("role") != "admin":
            ui.label("Access Denied: Admin role required.").classes("text-rose-500 font-bold")
            return

        with ui.card().classes("nexus-card w-full p-6 gap-4"):
            ui.label("White-Label Workspace Branding").classes("font-heading text-lg font-bold")
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                brand_in = ui.input(
                    "Workspace Brand Name",
                    value=app.storage.general.get("brand_name", "NEXORA AI"),
                ).props("outlined dense").classes("w-64")

                def save_brand():
                    if brand_in.value.strip():
                        app.storage.general["brand_name"] = brand_in.value.strip()
                        ui.notify("Brand updated across all sessions!", type="positive")
                        ui.navigate.reload()

                ui.button("Apply Brand Name", icon="palette", on_click=save_brand).props("unelevated").classes(
                    "btn-hero px-4 py-2"
                )

        # Administrator-created IDs: public registration cannot grant admin access.
        with ui.card().classes("nexus-card w-full p-6 gap-4"):
            ui.label("Create User / Admin ID").classes("font-heading text-lg font-bold")
            ui.label("Only an authenticated administrator can assign the admin role.").classes("text-xs text-slate-500")
            with ui.row().classes("w-full gap-3 flex-wrap"):
                new_name = ui.input("Full name").props("outlined dense").classes("flex-grow")
                new_email = ui.input("Email address").props("outlined dense type=email").classes("flex-grow")
                new_password = ui.input("Temporary password (8+ chars)", password=True).props("outlined dense").classes("flex-grow")
                new_role = ui.select(["user", "student", "admin"], value="user", label="Role").props("outlined dense").classes("w-40")
            def admin_create_user():
                if not new_name.value.strip() or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", new_email.value.strip()) or len(new_password.value) < 8:
                    ui.notify("Enter a name, valid email and password of at least 8 characters.", type="warning")
                    return
                db = SessionLocal()
                if db.query(User).filter_by(email=new_email.value.strip().lower()).first():
                    db.close()
                    ui.notify("An account with this email already exists.", type="negative")
                    return
                db.add(User(name=new_name.value.strip(), email=new_email.value.strip().lower(), password_hash=hash_password(new_password.value), role=new_role.value))
                db.commit(); db.close()
                ui.notify(f"{new_role.value.title()} ID created successfully.", type="positive")
                new_name.value = ""; new_email.value = ""; new_password.value = ""
                render_users()
            ui.button("Create ID", icon="person_add", on_click=admin_create_user).props("unelevated").classes("btn-success")
            users_container = ui.column().classes("w-full gap-2")
            def render_users():
                users_container.clear()
                db = SessionLocal(); users = db.query(User).order_by(User.id.desc()).all(); db.close()
                with users_container:
                    for account in users:
                        with ui.row().classes("w-full items-center justify-between p-2 rounded-lg border border-slate-200 dark:border-slate-800"):
                            ui.label(f"{account.name} • {account.email}").classes("text-sm")
                            ui.badge(account.role.upper(), color="positive" if account.role == "admin" else "primary")
            render_users()

        with ui.card().classes("nexus-card w-full p-6 gap-4"):
            ui.label("AI Provider Settings").classes("font-heading text-lg font-bold")
            provider_sel = ui.select(["Gemini", "OpenAI"], value=APP_SETTINGS.get("provider", "Gemini"), label="AI Provider").props("outlined dense").classes("w-full")
            key_in = ui.input("API Key", value=APP_SETTINGS.get("api_key", ""), password=True, password_toggle_button=True).props("outlined dense").classes("w-full")
            model_in = ui.input("Model", value=APP_SETTINGS.get("model", "gemini-3.8-flash")).props("outlined dense").classes("w-full")
            async def test_ai_connection():
                ui.notify("Testing AI connection…", type="info")
                global llm_client, OPENAI_API_KEY, OPENAI_MODEL
                old_settings = APP_SETTINGS.copy()
                APP_SETTINGS["provider"] = provider_sel.value; APP_SETTINGS["api_key"] = key_in.value.strip(); APP_SETTINGS["model"] = model_in.value.strip()
                OPENAI_API_KEY = APP_SETTINGS["api_key"]; OPENAI_MODEL = APP_SETTINGS["model"]; llm_client = make_llm_client()
                result = await ask_llm_async("Reply with exactly: NEXORA CONNECTION OK", "Test connection")
                if "NEXORA CONNECTION OK" in result:
                    save_settings_file(); ui.notify("AI connection successful.", type="positive")
                else:
                    APP_SETTINGS.update(old_settings); OPENAI_API_KEY = APP_SETTINGS.get("api_key", ""); OPENAI_MODEL = APP_SETTINGS.get("model", "")
                    llm_client = make_llm_client(); ui.notify(result[:250], type="negative")
            def save_ai_settings():
                global llm_client, OPENAI_API_KEY, OPENAI_MODEL
                APP_SETTINGS["provider"] = provider_sel.value; APP_SETTINGS["api_key"] = key_in.value.strip(); APP_SETTINGS["model"] = model_in.value.strip()
                OPENAI_API_KEY = APP_SETTINGS["api_key"]; OPENAI_MODEL = APP_SETTINGS["model"]
                llm_client = make_llm_client(); save_settings_file()
                ui.notify("AI settings saved. Use Test Connection to verify.", type="positive")
            with ui.row().classes("gap-2 flex-wrap"):
                ui.button("Save AI Settings", icon="save", on_click=save_ai_settings).props("unelevated").classes("btn-hero")
                ui.button("Test Connection", icon="wifi_tethering", on_click=test_ai_connection).props("outline")

        with ui.card().classes("nexus-card w-full p-6 gap-4"):
            ui.label("Email / SMTP Settings").classes("font-heading text-lg font-bold")
            smtp_host_in = ui.input("SMTP Host", value=SMTP_HOST).props("outlined dense").classes("w-full")
            smtp_port_in = ui.number("SMTP Port", value=SMTP_PORT).props("outlined dense").classes("w-full")
            smtp_user_in = ui.input("SMTP Username / Sender Email", value=SMTP_USER).props("outlined dense").classes("w-full")
            smtp_pass_in = ui.input("SMTP App Password", value=SMTP_PASS, password=True).props("outlined dense").classes("w-full")
            alert_email_in = ui.input("Admin Alert Email", value=ADMIN_ALERT_EMAIL).props("outlined dense").classes("w-full")
            def save_smtp_settings():
                global SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, ADMIN_ALERT_EMAIL
                SMTP_HOST = smtp_host_in.value.strip(); SMTP_PORT = int(smtp_port_in.value or 587)
                SMTP_USER = smtp_user_in.value.strip(); SMTP_PASS = smtp_pass_in.value
                ADMIN_ALERT_EMAIL = alert_email_in.value.strip()
                APP_SETTINGS.update({"smtp_host": SMTP_HOST, "smtp_port": SMTP_PORT, "smtp_user": SMTP_USER, "smtp_pass": SMTP_PASS, "admin_alert_email": ADMIN_ALERT_EMAIL})
                save_settings_file(); ui.notify("SMTP settings saved. Email delivery will use these credentials.", type="positive")
            ui.button("Save Email Settings", icon="mail", on_click=save_smtp_settings).props("unelevated").classes("btn-success")

        with ui.card().classes("nexus-card w-full p-6 gap-4"):
            ui.label("RAG Knowledge Base — Upload Company Documents").classes("font-heading text-lg font-bold")
            ui.label("Upload approved policies, SOPs, FAQs, product manuals and regulatory documents. Text is chunked and stored locally in SQLite for retrieval.").classes("text-sm text-slate-500")
            kb_sector = ui.select(SUPPORT_SECTORS, value="FSSAI / Food Safety", label="Knowledge category").props("outlined dense").classes("w-full")
            async def kb_upload(e):
                try:
                    raw = await e.file.read(); extracted = extract_uploaded_text(e.file.name, raw)
                    count = store_knowledge_text(kb_sector.value, e.file.name, extracted, "*")
                    ui.notify(f"Added {count} RAG chunks from {e.file.name}.", type="positive" if count else "warning")
                    render_kb_list()
                except Exception as exc:
                    ui.notify(f"Could not index file: {exc}", type="negative")
            ui.upload(label="Upload PDF / TXT / MD / CSV / DOCX / XLSX", on_upload=kb_upload, auto_upload=True).props("flat bordered dense accept=.pdf,.txt,.md,.csv,.docx,.xlsx,.xls")
            kb_list = ui.column().classes("w-full gap-1")
            def render_kb_list():
                kb_list.clear(); db = SessionLocal(); rows = db.query(KnowledgeChunk.sector, KnowledgeChunk.source_name).distinct().limit(100).all(); db.close()
                with kb_list:
                    for sector, source_name in rows:
                        ui.label(f"{sector} • {source_name}").classes("text-xs text-slate-600")
            render_kb_list()

        with ui.card().classes("nexus-card w-full p-6 gap-3"):
            ui.label("FSSAI / Food Safety Official Reference Centre").classes("font-heading text-lg font-bold")
            ui.label("The AI answers from documents you upload to the FSSAI RAG category. These official portals are reference links, not an automatic legal certification service.").classes("text-xs text-slate-500")
            for title, url in FSSAI_OFFICIAL_SOURCES:
                ui.link(title, url, new_tab=True).classes("text-primary text-sm")

        with ui.card().classes("nexus-card w-full p-6 gap-4"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                ui.label("Support Ticket Queue & Resolution Manager").classes("font-heading text-lg font-bold")

                def export_tickets_csv():
                    db = SessionLocal()
                    rows = db.query(SupportTicket).all()
                    db.close()
                    buf = io.StringIO()
                    writer = csv.writer(buf)
                    writer.writerow(["ID", "Customer", "Sector", "Order ID", "Priority", "Status", "Issue", "Admin Note"])
                    for r in rows:
                        writer.writerow([r.id, r.user_email, r.sector, r.order_id, r.priority, r.status, r.issue, r.admin_note])
                    ui.download(buf.getvalue().encode("utf-8"), "support_tickets_export.csv")

                ui.button("Download CSV", icon="download", on_click=export_tickets_csv).props("outline dense").classes(
                    "rounded-xl px-4"
                )

            tickets_container = ui.column().classes("w-full gap-3")

            def render_tickets():
                tickets_container.clear()
                db = SessionLocal()
                tickets = db.query(SupportTicket).order_by(SupportTicket.id.desc()).all()
                db.close()

                with tickets_container:
                    if not tickets:
                        ui.label("No support tickets logged yet.").classes("text-sm text-slate-400")
                        return

                    for t in tickets:
                        prio_color = "negative" if t.priority == "High" else ("warning" if t.priority == "Medium" else "info")
                        with ui.row().classes(
                            "w-full items-center justify-between flex-wrap gap-3 p-4 rounded-xl border border-slate-200 dark:border-slate-800"
                        ):
                            with ui.column().classes("gap-1"):
                                with ui.row().classes("items-center gap-2"):
                                    ui.label(f"#{t.id}").classes("font-mono-code font-bold text-sm")
                                    ui.badge(t.priority, color=prio_color).classes("text-xs")
                                    ui.badge(t.status, color="primary").classes("text-xs")
                                    ui.label(f"{t.sector} • Order: {t.order_id} • {t.user_email}").classes("font-mono-code text-xs text-slate-500")
                                ui.label(t.issue).classes("text-sm")
                                for att in get_ticket_attachments(t.id):
                                    def admin_download(path=att["stored_path"], filename=att["filename"]):
                                        try: ui.download(read_support_attachment(path), filename)
                                        except Exception: ui.notify("Attachment is unavailable.", type="negative")
                                    ui.button(att["filename"], icon="download", on_click=admin_download).props("flat dense size=sm color=primary")

                            with ui.row().classes("items-center gap-2"):
                                status_sel = ui.select(
                                    ["Open", "AI Investigating", "Human Review", "In Progress", "Escalated", "Resolved"],
                                    value=t.status,
                                ).props("dense outlined options-dense").classes("w-36 text-xs")

                                def update_ticket(tid=t.id, sel=status_sel):
                                    db2 = SessionLocal()
                                    obj = db2.query(SupportTicket).filter_by(id=tid).first()
                                    if obj:
                                        previous = obj.status
                                        obj.status = sel.value
                                        db2.commit()
                                        write_audit_event(user["email"], "ticket_status_changed", f"ticket:{tid}", f"{previous} -> {sel.value}")
                                    db2.close()
                                    ui.notify(f"Ticket #{tid} marked {sel.value}", type="positive")
                                    render_tickets()

                                ui.button("Update", icon="save", on_click=update_ticket).props("unelevated dense").classes(
                                    "btn-success px-3 py-1 text-xs"
                                )

            render_tickets()

        with ui.card().classes("nexus-card w-full p-6 gap-4"):
            ui.label("Security & Human Approval Audit Trail").classes("font-heading text-lg font-bold")
            audit_box = ui.column().classes("w-full gap-2")
            db = SessionLocal()
            audit_rows = db.query(AuditEvent).order_by(AuditEvent.id.desc()).limit(100).all()
            db.close()
            if not audit_rows:
                ui.label("No audit events recorded yet.").classes("text-sm text-slate-400")
            else:
                with audit_box:
                    for event in audit_rows:
                        with ui.row().classes("w-full items-start justify-between gap-3 border-b border-slate-100 dark:border-slate-800 py-2"):
                            with ui.column().classes("gap-0"):
                                ui.label(f"{event.action} • {event.target}").classes("text-sm font-semibold")
                                ui.label(f"{event.actor_email} • {event.created_at:%Y-%m-%d %H:%M UTC}").classes("text-xs text-slate-500")
                                if event.details:
                                    ui.label(event.details).classes("text-xs text-slate-500")

    build_layout("Admin", "Admin & White-Label Control Center", render)


# =====================================================================
# 10. ENTRYPOINT
# =====================================================================
if __name__ in {"__main__", "__mp_main__"}:
    secret_file = APP_DIR / "nexora_storage_secret.txt"
    storage_secret = os.getenv("STORAGE_SECRET", "")
    if not storage_secret:
        if not secret_file.exists():
            secret_file.write_text(uuid.uuid4().hex + uuid.uuid4().hex, encoding="utf-8")
        storage_secret = secret_file.read_text(encoding="utf-8").strip()
    ui.run(
        title="NEXORA AI — Intelligent Workspace",
        port=8080,
        storage_secret=storage_secret,
        reload=False,
    )
