import os
import uuid
import base64
from datetime import datetime
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, send_from_directory, session
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.utils import secure_filename

import qrcode
from PIL import Image, ImageDraw, ImageFont

try:
    from openai import OpenAI
except Exception:
    OpenAI = None


# ------------------------------------------------------------
# Setup
# ------------------------------------------------------------

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

app = Flask(__name__)
app.config["SECRET_KEY"] = "boxly-dev-key"

app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + os.path.join(BASE_DIR, "boxly.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
QRCODE_FOLDER = os.path.join(BASE_DIR, "static", "qrcodes")

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(QRCODE_FOLDER, exist_ok=True)

db = SQLAlchemy(app)


# ------------------------------------------------------------
# Optional family login
# ------------------------------------------------------------

def get_family_password() -> str:
    return os.environ.get("BOXLY_PASSWORD", "").strip()


def login_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        pw = get_family_password()
        if not pw:
            return view_func(*args, **kwargs)  # login disabled
        if session.get("boxly_logged_in") is True:
            return view_func(*args, **kwargs)
        return redirect(url_for("login", next=request.path))
    return wrapper


@app.context_processor
def inject_globals():
    return {
        "login_enabled": bool(get_family_password()),
        "is_logged_in": bool(session.get("boxly_logged_in")),
    }


# ------------------------------------------------------------
# OpenAI optional client
# ------------------------------------------------------------

def get_openai_client():
    if OpenAI is None:
        return None
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        return None
    return OpenAI(api_key=api_key)


# ------------------------------------------------------------
# Models
# ------------------------------------------------------------

class Box(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    public_id = db.Column(db.String(36), unique=True, nullable=False)

    name = db.Column(db.String(120), nullable=False)
    location = db.Column(db.String(120), nullable=True)

    photo_filename = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    items = db.relationship("BoxItem", backref="box", cascade="all, delete-orphan")


class BoxItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    box_id = db.Column(db.Integer, db.ForeignKey("box.id"), nullable=False)
    name = db.Column(db.String(120), nullable=False)


@app.before_request
def ensure_db():
    db.create_all()


# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------

def allowed_image(filename: str) -> bool:
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    return ext in {"png", "jpg", "jpeg", "webp"}


def normalize_and_save_image(file_storage, save_path: str):
    img = Image.open(file_storage.stream)
    img.thumbnail((1600, 1600))
    img.save(save_path)


def parse_manual_items(text: str) -> list[str]:
    items = []
    for line in (text or "").split("\n"):
        s = line.strip()
        if s:
            items.append(s)
    return items


def dedupe_preserve_order(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for it in items:
        s = (it or "").strip()
        if not s:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _load_nice_font(size: int) -> ImageFont.ImageFont:
    """
    Try a nice system font on Windows. Fall back to default if not available.
    """
    candidates = [
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    """
    Wrap text so each line fits within max_width.
    """
    words = (text or "").strip().split()
    if not words:
        return []

    lines: list[str] = []
    current = words[0]
    for w in words[1:]:
        trial = f"{current} {w}"
        bbox = draw.textbbox((0, 0), trial, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = w
    lines.append(current)
    return lines


def generate_qr(public_id: str, box_name: str) -> str:
    """
    Generate a QR image that encodes the box URL, with the box name printed below it.
    Output filename remains <public_id>.png to keep URLs stable.
    """
    box_url = url_for("box_detail", public_id=public_id, _external=True)

    # Create QR (high error correction helps if you print smaller)
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=3,
    )
    qr.add_data(box_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")

    # Create label canvas: QR + text area
    qr_w, qr_h = qr_img.size

    padding = 30
    text_area_h = 130  # space under QR for name (2 lines)
    canvas_w = qr_w + padding * 2
    canvas_h = qr_h + padding * 2 + text_area_h

    canvas = Image.new("RGB", (canvas_w, canvas_h), "white")
    canvas.paste(qr_img, (padding, padding))

    draw = ImageDraw.Draw(canvas)
    font = _load_nice_font(size=28)

    # Wrap name into at most 2 lines
    max_text_width = canvas_w - padding * 2
    lines = _wrap_text(draw, box_name.strip() if box_name else "Doos", font, max_text_width)
    if len(lines) > 2:
        # If too long, merge and truncate
        merged = " ".join(lines)
        # crude truncation loop
        while merged and (draw.textbbox((0, 0), merged + "…", font=font)[2] > max_text_width):
            merged = merged[:-1].rstrip()
        lines = [merged + "…"] if merged else ["Doos"]

    # Center lines under QR
    y = padding + qr_h + 25
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        line_w = bbox[2] - bbox[0]
        x = (canvas_w - line_w) // 2
        draw.text((x, y), line, fill="black", font=font)
        y += (bbox[3] - bbox[1]) + 10

    filename = f"{public_id}.png"
    out_path = os.path.join(QRCODE_FOLDER, filename)
    canvas.save(out_path)
    return filename


def ai_suggest_items(image_path: str) -> list[str]:
    client = get_openai_client()
    if client is None:
        return []

    try:
        with open(image_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")

        ext = os.path.splitext(image_path)[1].lower().lstrip(".")
        if ext == "jpg":
            ext = "jpeg"
        mime = f"image/{ext}" if ext in {"jpeg", "png", "webp"} else "image/jpeg"
        data_url = f"data:{mime};base64,{b64}"

        prompt = (
            "Je ziet een foto van spullen in een opbergdoos voor thuis.\n"
            "Geef ALLEEN een JSON-array terug met itemnamen in het Nederlands.\n"
            "Als je twijfelt over de Nederlandse term, kies de meest gebruikte Nederlandse benaming.\n"
            "Wees conservatief: noem alleen items die je redelijk zeker herkent.\n"
            "Houd elk item kort (1–4 woorden) en zonder extra uitleg.\n"
            "Voorbeeld: [\"lego stenen\", \"kerstverlichting\", \"fotoalbum\"]\n"
        )

        resp = client.responses.create(
            model="gpt-4.1-mini",
            input=[{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt},
                    {"type": "input_image", "image_url": data_url},
                ],
            }],
        )

        text = (resp.output_text or "").strip()

        import json
        raw = json.loads(text)
        if not isinstance(raw, list):
            return []

        clean: list[str] = []
        for it in raw:
            if isinstance(it, str):
                s = it.strip()
                if s:
                    clean.append(s)

        return dedupe_preserve_order(clean)

    except Exception as e:
        print("AI error:", e)
        return []


def create_box_and_items(name: str, location: str | None, photo_filename: str | None, items: list[str]) -> str:
    public_id = str(uuid.uuid4())

    box = Box(
        public_id=public_id,
        name=name,
        location=location if location else None,
        photo_filename=photo_filename,
    )
    db.session.add(box)
    db.session.flush()

    for item in dedupe_preserve_order(items):
        db.session.add(BoxItem(box_id=box.id, name=item))

    db.session.commit()
    generate_qr(public_id, box.name)
    return public_id


def replace_items_for_box(box: Box, items: list[str]):
    BoxItem.query.filter_by(box_id=box.id).delete()
    db.session.flush()
    for item in dedupe_preserve_order(items):
        db.session.add(BoxItem(box_id=box.id, name=item))
    db.session.commit()


# ------------------------------------------------------------
# Auth routes
# ------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    pw = get_family_password()
    if not pw:
        return redirect(url_for("index"))

    if request.method == "POST":
        provided = request.form.get("password", "")
        if provided == pw:
            session["boxly_logged_in"] = True
            nxt = request.args.get("next") or url_for("index")
            return redirect(nxt)

        flash("Verkeerd wachtwoord.", "error")
        return redirect(url_for("login", next=request.args.get("next", "")))

    return render_template("login.html", next=request.args.get("next", ""))


@app.route("/logout")
def logout():
    session.pop("boxly_logged_in", None)
    return redirect(url_for("index"))


# ------------------------------------------------------------
# App routes
# ------------------------------------------------------------

@app.route("/")
@login_required
def index():
    q = request.args.get("q", "").strip()

    if q:
        like = f"%{q}%"
        boxes = (
            Box.query
            .join(BoxItem, isouter=True)
            .filter(
                db.or_(
                    Box.name.ilike(like),
                    Box.location.ilike(like),
                    BoxItem.name.ilike(like),
                )
            )
            .distinct()
            .order_by(Box.created_at.desc())
            .all()
        )
    else:
        boxes = Box.query.order_by(Box.created_at.desc()).all()

    ai_available = get_openai_client() is not None
    return render_template("index.html", boxes=boxes, q=q, ai_available=ai_available)


@app.route("/boxes/add", methods=["GET", "POST"])
@login_required
def add_box():
    ai_available = get_openai_client() is not None

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        location = request.form.get("location", "").strip()
        contents = request.form.get("contents", "")
        use_ai = request.form.get("use_ai") == "1"

        if not name:
            flash("Geef de doos een naam.", "error")
            return redirect(url_for("add_box"))

        photo_filename = None
        file = request.files.get("photo")
        if file and file.filename:
            if not allowed_image(file.filename):
                flash("Upload een afbeelding (png/jpg/jpeg/webp).", "error")
                return redirect(url_for("add_box"))

            safe = secure_filename(file.filename)
            ext = safe.rsplit(".", 1)[-1].lower()

            tmp_public = str(uuid.uuid4())
            photo_filename = f"{tmp_public}.{ext}"
            save_path = os.path.join(UPLOAD_FOLDER, photo_filename)
            normalize_and_save_image(file, save_path)

        manual_items = parse_manual_items(contents)

        if use_ai and ai_available and photo_filename:
            image_path = os.path.join(UPLOAD_FOLDER, photo_filename)
            ai_items = ai_suggest_items(image_path)

            return render_template(
                "ai_preview.html",
                name=name,
                location=location,
                photo_filename=photo_filename,
                manual_items=manual_items,
                ai_items=ai_items,
            )

        public_id = create_box_and_items(
            name=name,
            location=location,
            photo_filename=photo_filename,
            items=manual_items,
        )
        flash("Opgeslagen.", "ok")
        return redirect(url_for("box_detail", public_id=public_id))

    return render_template("add_box.html", ai_available=ai_available)


@app.route("/boxes/save_from_preview", methods=["POST"])
@login_required
def save_from_preview():
    name = request.form.get("name", "").strip()
    location = request.form.get("location", "").strip()
    photo_filename = request.form.get("photo_filename", "").strip() or None

    if not name:
        flash("Naam is verplicht.", "error")
        return redirect(url_for("add_box"))

    selected_ai_items = request.form.getlist("ai_item")
    manual_text = request.form.get("manual_text", "")
    manual_items = parse_manual_items(manual_text)

    items = dedupe_preserve_order(manual_items + selected_ai_items)

    public_id = create_box_and_items(
        name=name,
        location=location,
        photo_filename=photo_filename,
        items=items,
    )

    flash("Opgeslagen met AI-suggesties.", "ok")
    return redirect(url_for("box_detail", public_id=public_id))


@app.route("/boxes/<public_id>")
@login_required
def box_detail(public_id):
    box = Box.query.filter_by(public_id=public_id).first_or_404()
    qr_filename = f"{public_id}.png"
    return render_template("box_detail.html", box=box, qr_filename=qr_filename)


@app.route("/boxes/<public_id>/edit", methods=["GET", "POST"])
@login_required
def edit_box(public_id):
    box = Box.query.filter_by(public_id=public_id).first_or_404()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        location = request.form.get("location", "").strip()
        contents = request.form.get("contents", "")

        if not name:
            flash("Naam is verplicht.", "error")
            return redirect(url_for("edit_box", public_id=public_id))

        box.name = name
        box.location = location if location else None

        items = parse_manual_items(contents)
        replace_items_for_box(box, items)

        db.session.commit()

        # Regenerate QR so the printed name stays in sync
        generate_qr(box.public_id, box.name)

        flash("Bijgewerkt.", "ok")
        return redirect(url_for("box_detail", public_id=public_id))

    contents_text = "\n".join([it.name for it in box.items])
    return render_template("edit_box.html", box=box, contents_text=contents_text)


@app.route("/boxes/<public_id>/delete", methods=["POST"])
@login_required
def delete_box(public_id):
    box = Box.query.filter_by(public_id=public_id).first_or_404()

    try:
        qr_path = os.path.join(QRCODE_FOLDER, f"{public_id}.png")
        if os.path.exists(qr_path):
            os.remove(qr_path)
    except Exception:
        pass

    try:
        if box.photo_filename:
            p = os.path.join(UPLOAD_FOLDER, box.photo_filename)
            if os.path.exists(p):
                os.remove(p)
    except Exception:
        pass

    db.session.delete(box)
    db.session.commit()
    flash("Verwijderd.", "ok")
    return redirect(url_for("index"))


@app.route("/scan")
@login_required
def scan():
    return render_template("scan.html")


@app.route("/qrcodes/<filename>")
@login_required
def qrcodes(filename):
    return send_from_directory(QRCODE_FOLDER, filename)


@app.route("/uploads/<filename>")
@login_required
def uploads(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)


# ------------------------------------------------------------
# Run (HTTPS with mkcert)
# ------------------------------------------------------------

if __name__ == "__main__":
    cert_path = os.path.join(BASE_DIR, "certs", "192.168.2.120.pem")
    key_path = os.path.join(BASE_DIR, "certs", "192.168.2.120-key.pem")

    app.run(
        host="0.0.0.0",
        port=5000,
        debug=True,
        ssl_context=(cert_path, key_path)
    )
