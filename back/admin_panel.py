import json
"""Админка сайта: /admin. Чистый FastAPI, без сторонних админок."""
import html
import math
import os
import uuid
from pathlib import Path
from urllib.parse import quote
from PIL import Image

from datetime import datetime
import jwt
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from jwt.exceptions import PyJWTError
from sqlalchemy import func
from sqlalchemy.orm import Session

from auth import ALGORITHM, SECRET_KEY, create_token, verify_password
from database import get_db
from payments import sber as sber_module
import settings_store
from models import ContactMessage, Donation, Log, Manager, Order, Picture

UPLOAD_DIR = Path(__file__).resolve().parent / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB


router = APIRouter(prefix="/admin", include_in_schema=False)


@router.get("", include_in_schema=False)
def admin_root_redirect():
    return RedirectResponse("/admin/", status_code=302)


def current_admin(request: Request) -> str:
    token = request.cookies.get("admin_token")
    if not token:
        raise HTTPException(status_code=302, headers={"Location": "/admin/login"})
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except PyJWTError:
        raise HTTPException(status_code=302, headers={"Location": "/admin/login"})
    return payload.get("login", "")


TEMPLATE = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>@TITLE@</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;background:#f6f7f9;color:#111}
header{background:#111827;color:#fff;padding:12px 20px;display:flex;gap:16px;align-items:center}
header a{color:#93c5fd;text-decoration:none}
main{padding:20px;max-width:1100px;margin:0 auto}
table{border-collapse:collapse;width:100%;background:#fff}
td,th{border:1px solid #e5e7eb;padding:8px 10px;text-align:left;font-size:14px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:16px;margin-bottom:16px}
input,select,button,textarea{padding:8px 10px;margin:4px 0;font-size:14px}
button{cursor:pointer}
img.thumb{width:60px;height:60px;object-fit:cover}

[contenteditable]{outline:none;cursor:text}
[contenteditable]:focus{background:#eef6ff;box-shadow:0 0 0 2px #93c5fd inset}
.flash-ok{background:#d1fae5 !important;transition:background 0.3s}
.flash-err{background:#fee2e2 !important;transition:background 0.3s}
.modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center;z-index:999}
.modal{background:#fff;border-radius:10px;padding:24px;max-width:600px;width:90%;max-height:90vh;overflow-y:auto}
.modal h3{margin-top:0}
.modal img{width:120px;height:120px;object-fit:cover;border-radius:8px;float:left;margin:0 16px 12px 0}
.modal textarea{width:100%;min-height:140px;font-family:inherit}
.modal .meta{color:#6b7280;font-size:12px;margin-top:4px}
.btn-icon{padding:4px 8px !important;margin:0 !important;font-size:12px}
.btn-warn{background:#f59e0b;color:#fff}
.btn-danger{background:#ef4444;color:#fff}
.col-actions{white-space:nowrap}
#toast{position:fixed;top:16px;right:16px;z-index:1000;padding:12px 18px;border-radius:8px;color:#fff;font-size:14px;opacity:0;transition:opacity .3s;pointer-events:none;max-width:360px;box-shadow:0 4px 12px rgba(0,0,0,.25)}
#toast.ok{background:#16a34a}
#toast.err{background:#dc2626}
[data-tip]{position:relative}
[data-tip]:hover::after{content:attr(data-tip);position:absolute;bottom:calc(100% + 6px);left:50%;transform:translateX(-50%);background:#111827;color:#fff;font-size:11px;padding:4px 8px;border-radius:4px;white-space:nowrap;z-index:200;pointer-events:none}
[data-tip]:hover::before{content:"";position:absolute;bottom:calc(100% + 2px);left:50%;transform:translateX(-50%);border:4px solid transparent;border-top-color:#111827;z-index:200;pointer-events:none}
</style></head><body>
<header><b>Админка</b>
<a href="/admin/">Статистика</a>
<a href="/admin/pictures">Рисунки</a>
<a href="/admin/pictures/upload">+ Картинка</a>
<a href="/admin/orders">Заказы</a>
<a href="/admin/donations">Пожертвования</a>
<a href="/admin/contacts">Обращения</a>
<a href="/admin/logs">Лог</a>
<a href="/admin/settings">Настройки</a>
<span style="margin-left:auto">@LOGIN@ · <a href="/admin/logout">выйти</a></span>
</header><main>@BODY@</main></body></html>"""


def page(title: str, body: str, login: str) -> str:
    return TEMPLATE.replace("@TITLE@", title).replace("@BODY@", body).replace("@LOGIN@", login)


LOGIN_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>Вход</title>
<style>body{font-family:system-ui,sans-serif;background:#f6f7f9;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
form{background:#fff;padding:24px 28px;border:1px solid #e5e7eb;border-radius:10px;display:flex;flex-direction:column}
input{margin:6px 0;padding:9px 10px}button{margin-top:10px;padding:10px;cursor:pointer}</style></head>
<body><form method="post" action="/admin/login"><h2>Вход в админку</h2>
<input name="login" placeholder="Логин" required>
<input name="password" type="password" placeholder="Пароль" required>
<button>Войти</button></form></body></html>"""


# ---------- вход / выход ----------
@router.get("/login", response_class=HTMLResponse)
def login_page():
    return LOGIN_PAGE


@router.post("/login")
def do_login(login: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    manager = db.query(Manager).filter(Manager.login == login).first()
    if not manager or manager.status != "active" or not verify_password(password, manager.password_hash):
        return HTMLResponse(
            LOGIN_PAGE.replace("<button>", "<p style='color:#b91c1c'>Неверный логин или пароль</p><button>"),
            status_code=401,
        )
    response = RedirectResponse("/admin/", status_code=302)
    response.set_cookie(
        "admin_token",
        create_token(manager.id, manager.login),
        httponly=True,
        max_age=12 * 3600,
        samesite="lax",
        secure=os.getenv("BASE_URL", "").startswith("https://"),
    )
    return response


@router.get("/logout")
def logout():
    response = RedirectResponse("/admin/login", status_code=302)
    response.delete_cookie("admin_token")
    return response


# ---------- статистика ----------
@router.get("/", response_class=HTMLResponse)
def dashboard(login: str = Depends(current_admin), db: Session = Depends(get_db)):
    pic_total = db.query(func.count(Picture.id)).scalar() or 0
    pic_avail = db.query(func.count(Picture.id)).filter(Picture.status == "available").scalar() or 0
    pic_sold = db.query(func.count(Picture.id)).filter(Picture.status == "sold").scalar() or 0
    don_total = db.query(func.count(Donation.id)).scalar() or 0
    don_sum = db.query(func.sum(Donation.price)).filter(Donation.status == "confirmed").scalar() or 0
    man_total = db.query(func.count(Manager.id)).scalar() or 0
    log_total = db.query(func.count(Log.id)).scalar() or 0
    body = f"""<h2>Статистика</h2><div class="card"><table>
    <tr><th>Рисунков всего</th><td>{pic_total}</td></tr>
    <tr><th>Доступно / продано</th><td>{pic_avail} / {pic_sold}</td></tr>
    <tr><th>Пожертвований</th><td>{don_total}</td></tr>
    <tr><th>Сумма подтверждённых пожертвований</th><td>{don_sum} ₽</td></tr>
    <tr><th>Менеджеров</th><td>{man_total}</td></tr>
    <tr><th>Записей в логе</th><td>{log_total}</td></tr>
    </table></div>"""
    return page("Статистика", body, login)


# ---------- рисунки ----------
@router.get("/pictures", response_class=HTMLResponse)
def pictures(login: str = Depends(current_admin), db: Session = Depends(get_db)):
    rows = db.query(Picture).order_by(Picture.time.desc()).all()
    # HIH-3: собираем данные заказов для колонки "Продано за" и отмены
    order_ids = [p.order_id for p in rows if p.order_id]
    orders = {o.id: o for o in db.query(Order).filter(Order.id.in_(order_ids)).all()} if order_ids else {}
    meta = {}
    tr = ""
    for p in rows:
        title = html.escape(getattr(p, "title", "") or f"#{p.id}")
        author = html.escape(getattr(p, "author", "") or "—")
        age = getattr(p, "age", 0) or "—"
        min_price = getattr(p, "min_price", None)
        if min_price is None:
            min_price = 500
        # "Продано за" — ищем цену по picture.id в items snapshot заказа
        sold_for = "—"
        meta[p.id] = {"title": getattr(p, "title", "") or f"#{p.id}", "img": p.image_path, "history": getattr(p, "history", "") or ""}
        changed = p.status_changed_at or p.sold_at
        status_changed = changed.strftime('%d.%m %H:%M') if changed else '—'
        cancel_btn = ""
        if p.order_id:
            o = orders.get(p.order_id)
            if o:
                if o.cancelled_at:
                    sold_for = f'<span style="color:#9ca3af">отменено</span>'
                else:
                    for item in (o.items or []):
                        if item.get("id") == p.id:
                            sold_for = f'{int(item.get("price", 0))} ₽'
                            break
            cancel_btn = f'<button type="button" class="btn-icon btn-warn" data-tip="Отменить заказ (вернуть в продажу)" onclick="cancelOrder({p.id})">⤺</button>'
        elif p.status == "sold":
            sold_for = "ручной"
        history_short = html.escape((getattr(p, "history", "") or "")[:40])
        if len(getattr(p, "history", "") or "") > 40:
            history_short += "…"
        tr += f"""<tr data-id="{p.id}">
        <td><img class="thumb" src="{p.image_path}"></td>
        <td contenteditable="true" data-field="title">{title}</td>
        <td contenteditable="true" data-field="author">{author}</td>
        <td contenteditable="true" data-field="age" style="max-width:60px">{age}</td>
        <td contenteditable="true" data-field="min_price" title="Нажмите, чтобы изменить минимальную цену в рублях" style="max-width:100px">{min_price:g} ₽</td>
        <td>
            <select onchange="changeStatus({p.id}, this)" data-prev="{p.status}">
                <option {'selected' if p.status == 'available' else ''}>available</option>
                <option {'selected' if p.status == 'sold' else ''}>sold</option>
                <option {'selected' if p.status == 'archive' else ''}>archive</option>
            </select></td>
        <td>{status_changed}</td>
        <td>{sold_for}</td>
        <td class="col-actions">
            <button type="button" class="btn-icon" data-tip="История работы" onclick="openHistory({p.id})">📖</button>
            {cancel_btn}
            <form method="post" action="/admin/pictures/{p.id}/delete" style="margin:0;display:inline" onsubmit="return confirm('Удалить картину?')">
                <button type="submit" class="btn-icon btn-danger" data-tip="Удалить картину">✕</button>
            </form>
        </td>
        </tr>"""
    body = f"""<h2>Рисунки</h2><div class="card"><table>
    <tr><th>Превью</th><th>Название</th><th>Имя</th><th>Возраст</th><th>Мин. цена, ₽</th><th>Статус</th><th>Смена статуса</th><th>Продано за</th><th></th></tr>{tr}</table>
    <p class="hint">Чтобы изменить минимальную цену, нажмите на сумму, введите цену в рублях и нажмите Enter или кликните вне поля.</p></div>
<script type="application/json" id="hist-data">{json.dumps(meta, ensure_ascii=False)}</script>
<div id="toast"></div>
<script>
document.querySelectorAll('td[contenteditable]').forEach(td => {{
    let orig = td.textContent;
    td.addEventListener('blur', save);
    td.addEventListener('keydown', e => {{
        if (e.key === 'Enter') {{ e.preventDefault(); td.blur(); }}
        if (e.key === 'Escape') {{ td.textContent = orig; td.blur(); }}
    }});
    td.addEventListener('focus', () => {{ orig = td.textContent; }});
    async function save() {{
        const id = td.parentElement.dataset.id;
        const field = td.dataset.field;
        const value = td.textContent.replace(/\\s*₽\\s*$/, '').trim();
        const unchanged = field === 'min_price' ? value + ' ₽' === orig : value === orig;
        if (unchanged) return;
        try {{
            const r = await fetch(`/admin/pictures/${{id}}/update`, {{
                method: 'POST', headers: {{'Content-Type':'application/json'}},
                body: JSON.stringify({{[field]: value}})
            }});
            if (!r.ok) {{
                const j = await r.json().catch(() => ({{detail: 'Ошибка'}}));
                throw new Error(j.detail || 'Ошибка');
            }}
            td.classList.add('flash-ok');
            setTimeout(() => td.classList.remove('flash-ok'), 1000);
            if (field === 'min_price') td.textContent = value + ' ₽';
            orig = td.textContent;
        }} catch (e) {{
            toast('Не удалось: ' + e.message, false);
            td.textContent = orig;
            td.classList.add('flash-err');
            setTimeout(() => td.classList.remove('flash-err'), 1500);
        }}
    }}
}});
function toast(msg, ok) {{
    const t = document.getElementById('toast');
    t.textContent = msg;
    t.className = ok ? 'ok' : 'err';
    t.style.opacity = 1;
    clearTimeout(t._h);
    t._h = setTimeout(() => t.style.opacity = 0, 4000);
}}
async function changeStatus(id, sel) {{
    const fd = new FormData();
    fd.append('status', sel.value);
    const r = await fetch(`/admin/pictures/${{id}}/status`, {{method: 'POST', body: fd}});
    if (r.ok) {{ toast('Статус обновлён: ' + sel.value, true); setTimeout(() => location.reload(), 700); }}
    else {{ const j = await r.json().catch(() => ({{detail: 'Ошибка'}})); toast(j.detail, false); sel.value = sel.dataset.prev; }}
}}
async function cancelOrder(id) {{
    if (!confirm('Отменить заказ? Картина вернётся в продажу, заказ будет помечен как отменённый.')) return;
    const r = await fetch(`/admin/pictures/${{id}}/cancel_order`, {{method: 'POST'}});
    if (r.ok) {{ toast('Заказ отменён, картина снова в продаже', true); setTimeout(() => location.reload(), 700); }}
    else {{ const j = await r.json().catch(() => ({{detail: 'Ошибка'}})); toast('Ошибка: ' + j.detail, false); }}
}}
const META = JSON.parse(document.getElementById('hist-data').textContent);
function openHistory(id) {{
    const m = META[id];
    document.querySelectorAll('.modal-bg').forEach(e => e.remove());
    const bg = document.createElement('div');
    bg.className = 'modal-bg';
    bg.onclick = e => {{ if (e.target === bg) bg.remove(); }};
    bg.innerHTML = `<div class="modal">
        <img src="${{m.img}}">
        <h3>${{m.title}}</h3>
        <textarea id="h-text">${{(m.history || '').replace(/</g,'&lt;')}}</textarea>
        <div class="meta">Мин. цена редактируется прямо в таблице</div>
        <div style="margin-top:12px;text-align:right">
            <button type="button" onclick="this.closest('.modal-bg').remove()">Отмена</button>
            <button type="button" onclick="saveHistory(${{id}})">Сохранить</button>
        </div>
    </div>`;
    document.body.appendChild(bg);
}}
async function saveHistory(id) {{
    const t = document.querySelector('#h-text').value;
    const r = await fetch(`/admin/pictures/${{id}}/update`, {{
        method: 'POST', headers: {{'Content-Type':'application/json'}},
        body: JSON.stringify({{history: t}})
    }});
    if (r.ok) location.reload();
    else {{ const j = await r.json().catch(() => ({{detail: 'Ошибка'}})); alert('Ошибка: ' + j.detail); }}
}}
document.addEventListener('keydown', e => {{
    if (e.key === 'Escape') document.querySelectorAll('.modal-bg').forEach(e => e.remove());
}});
</script>"""
    return page("Рисунки", body, login)


@router.post("/pictures/{picture_id}/update")
async def picture_update(picture_id: int, request: Request, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    """HIH-3: inline-редактирование полей картины (whitelist)."""
    data = await request.json()
    p = db.query(Picture).filter(Picture.id == picture_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Картина не найдена")
    for k, v in data.items():
        if k in ("title", "author"):
            v = str(v).strip()
            if not v:
                raise HTTPException(status_code=400, detail="Поле не может быть пустым")
            if len(v) > 200:
                raise HTTPException(status_code=400, detail="Слишком длинно")
            setattr(p, k, v)
        elif k == "age":
            try:
                v = int(str(v).strip())
            except ValueError:
                raise HTTPException(status_code=400, detail="Возраст — число")
            if not 1 <= v <= 18:
                raise HTTPException(status_code=400, detail="Возраст 1–18")
            p.age = v
        elif k == "min_price":
            try:
                v = float(str(v).strip().replace(",", "."))
            except ValueError:
                raise HTTPException(status_code=400, detail="Цена — число")
            if not math.isfinite(v) or v < 0:
                raise HTTPException(status_code=400, detail="Цена должна быть неотрицательным числом")
            p.min_price = v
        elif k == "history":
            p.history = str(v)
        else:
            raise HTTPException(status_code=400, detail=f"Поле '{k}' нельзя редактировать")
    db.commit()
    return {"ok": True}


@router.post("/pictures/{picture_id}/cancel_order")
async def picture_cancel_order(picture_id: int, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    """HIH-3: отмена заказа — картина возвращается в продажу."""
    p = db.query(Picture).filter(Picture.id == picture_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="Картина не найдена")
    if p.order_id is None:
        raise HTTPException(status_code=400, detail="У картины нет заказа (ручной sold — меняй статус списком)")
    order = db.query(Order).filter(Order.id == p.order_id).first()
    if order:
        order.cancelled_at = datetime.now()
    p.order_id = None
    p.sold_at = None
    p.status = "available"
    p.status_changed_at = datetime.now()
    db.commit()
    return {"ok": True}


@router.get("/pictures/upload", response_class=HTMLResponse)
def upload_form(login: str = Depends(current_admin)):
    body = """<h2>Загрузка рисунка</h2><div class="card">
    <form method="post" action="/admin/pictures/upload" enctype="multipart/form-data">
    <input type="file" name="file" accept="image/*" required><br>
    <input name="title" placeholder="Название" style="width:100%"><br>
    <input name="author" placeholder="Имя ребёнка" maxlength="100" required style="width:100%"><br>
    <input name="age" type="number" min="1" max="18" placeholder="Возраст" required style="width:100%"><br>
    <textarea name="history" placeholder="История рисунка" style="width:100%" rows="3"></textarea><br>
    <label>Минимальная цена, ₽<br><input name="min_price" type="number" min="0" step="0.01" value="500" required></label><br>
    <button>Сохранить</button></form></div>"""
    return page("Загрузка", body, login)


@router.post("/pictures/upload")
async def upload_save(
    file: UploadFile = File(...),
    title: str = Form(""),
    author: str = Form(...),
    age: int = Form(..., ge=1, le=18),
    history: str = Form(""),
    price: float = Form(0.0),
    min_price: float = Form(500.0),
    login: str = Depends(current_admin),
    db: Session = Depends(get_db),
):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        return HTMLResponse("Формат не поддерживается. <a href='/admin/pictures/upload'>назад</a>", status_code=400)
    
    file_data = await file.read()
    if len(file_data) > MAX_FILE_SIZE:
        return HTMLResponse(f"Файл слишком большой (макс {MAX_FILE_SIZE // (1024*1024)} МБ). <a href='/admin/pictures/upload'>назад</a>", status_code=400)
    
    base = uuid.uuid4().hex
    orig_name = f"{base}{ext}"
    orig_path = UPLOAD_DIR / orig_name
    orig_path.write_bytes(file_data)
    
    # Pillow: ориентация и версии
    orientation = "landscape"
    gallery = mail = mobile = ""
    try:
        with Image.open(orig_path) as img:
            img = Image.open(orig_path)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            w, h = img.size
            orientation = "portrait" if h > w else "landscape"
            
            def save_version(max_dim, suffix):
                ratio = min(max_dim / w, max_dim / h, 1.0)
                if ratio >= 1.0:
                    new = img.copy()
                else:
                    new = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
                vname = f"{base}_{suffix}.webp"
                new.save(UPLOAD_DIR / vname, "WEBP", quality=85)
                return f"/uploads/{vname}"
            
            gallery = save_version(800, "gallery")
            mail    = save_version(600, "mail")
            mobile  = save_version(480, "mobile")
    except Exception as e:
        print(f"[upload] Pillow failed: {e}; using original only")
    
    fields = {
        "image_path": f"/uploads/{orig_name}",
        "history": history,
        "price": price,
        "min_price": min_price,
        "author": author.strip(),
        "age": age,
        "orientation": orientation,
        "image_path_gallery": gallery,
        "image_path_mail": mail,
        "image_path_mobile": mobile,
    }
    if hasattr(Picture, "title"):
        fields["title"] = title
    db.add(Picture(**fields))
    db.commit()
    return RedirectResponse("/admin/pictures", status_code=302)


@router.post("/pictures/{picture_id}/status")
async def picture_status(picture_id: int, request: Request, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    """HIH-3: смена статуса через fetch (тосты в админке)."""
    form = await request.form()
    picture = db.get(Picture, picture_id)
    if not picture:
        raise HTTPException(status_code=404, detail="Картина не найдена")
    new_status = form.get("status", picture.status)
    if new_status not in ("available", "sold", "archive"):
        raise HTTPException(status_code=400, detail="Неизвестный статус")
    # HIH-1: реально проданную (с заказом) нельзя вернуть в продажу
    if picture.order_id is not None and new_status == "available":
        raise HTTPException(status_code=400, detail="Картина продана через заказ — используй «⤺ отмена заказа»")
    if new_status != picture.status:
        if new_status == "sold":
            picture.sold_at = datetime.now()
        if new_status == "available" and picture.status == "sold":
            picture.sold_at = None
        picture.status = new_status
        picture.status_changed_at = datetime.now()
        db.commit()
    return {"ok": True}


@router.post("/pictures/{picture_id}/delete")
def picture_delete(picture_id: int, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    picture = db.get(Picture, picture_id)
    if picture:
        db.delete(picture)
        db.commit()
    return RedirectResponse("/admin/pictures", status_code=302)


# ---------- заказы ----------
@router.get("/orders", response_class=HTMLResponse)
def orders(login: str = Depends(current_admin), db: Session = Depends(get_db)):
    rows = db.query(Order).order_by(Order.created_at.desc()).all()
    tr = ""
    for o in rows:
        tr += f"""<tr>
        <td>{o.created_at:%m-%d %H:%M}</td>
        <td>{html.escape(o.customer_name)}</td>
        <td>{html.escape(o.customer_email)}</td>
        <td>{html.escape(o.customer_phone) if o.customer_phone else '—'}</td>
        <td>{o.total} ₽</td>
        <td><span style="background:{'#dcfce7' if o.payment_status == 'paid' else '#fef3c7' if o.payment_status == 'pending' else '#fee2e2'};padding:2px 6px;border-radius:3px">{o.payment_status}</span></td>
        <td><span style="background:#{'#dcfce7' if o.email_status == 'sent' else '#fef3c7'};padding:2px 6px;border-radius:3px">{o.email_status}</span></td>
        <td style="color:#6b7280;font-size:12px">{html.escape(o.sber_order_id or '—')}</td>
        </tr>"""
    body = f"""<h2>Заказы</h2><div class="card"><table>
    <tr><th>Дата</th><th>Имя</th><th>Email</th><th>Телефон</th><th>Сумма</th><th>Оплата</th><th>Email</th><th>Номер в шлюзе</th></tr>{tr}</table></div>"""
    return page("Заказы", body, login)


# ---------- пожертвования ----------
@router.get("/donations", response_class=HTMLResponse)
def donations(login: str = Depends(current_admin), db: Session = Depends(get_db)):
    rows = db.query(Donation).order_by(Donation.time.desc()).all()
    tr = ""
    for d in rows:
        tr += f"""<tr><td>{d.date}</td><td>{html.escape(d.name)}</td><td>{d.price} ₽</td><td>{d.card}</td>
        <td><form method="post" action="/admin/donations/{d.id}/status" style="margin:0">
            <select name="status" onchange="this.form.submit()">
                <option {'selected' if d.status == 'pending' else ''}>pending</option>
                <option {'selected' if d.status == 'confirmed' else ''}>confirmed</option>
                <option {'selected' if d.status == 'rejected' else ''}>rejected</option>
            </select></form></td></tr>"""
    body = f"""<h2>Пожертвования</h2><div class="card"><table>
    <tr><th>Дата</th><th>Имя</th><th>Сумма</th><th>Карта</th><th>Статус</th></tr>{tr}</table></div>"""
    return page("Пожертвования", body, login)


@router.post("/donations/{donation_id}/status")
async def donation_status(donation_id: int, request: Request, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    form = await request.form()
    donation = db.get(Donation, donation_id)
    if donation:
        donation.status = form.get("status", donation.status)
        db.commit()
    return RedirectResponse("/admin/donations", status_code=302)


# ---------- лог ----------
@router.get("/logs", response_class=HTMLResponse)
def logs(login: str = Depends(current_admin), db: Session = Depends(get_db)):
    rows = db.query(Log).order_by(Log.time.desc()).limit(200).all()
    tr = "".join(
        f"<tr><td>{l.time:%m-%d %H:%M}</td><td>{html.escape(l.text)}</td><td>{html.escape(l.url)}</td></tr>"
        for l in rows
    )
    body = f"""<h2>Лог запросов</h2><div class="card"><table>
    <tr><th>Время</th><th>Запрос</th><th>URL</th></tr>{tr}</table></div>"""
    return page("Лог", body, login)


# ---------- обращения (HIH-8) ----------
@router.get("/contacts", response_class=HTMLResponse)
def contacts(login: str = Depends(current_admin), db: Session = Depends(get_db)):
    rows = db.query(ContactMessage).order_by(ContactMessage.created_at.desc()).all()
    tr = ""
    for c in rows:
        tr += f"""<tr>
        <td>{c.created_at:%m-%d %H:%M}</td>
        <td>{html.escape(c.name)}</td>
        <td>{html.escape(c.email)}</td>
        <td style="max-width:420px;white-space:pre-wrap">{html.escape(c.message)}</td>
        <td><form method="post" action="/admin/contacts/{c.id}/status" style="margin:0">
            <select name="status" onchange="this.form.submit()">
                <option {'selected' if c.status == 'new' else ''}>new</option>
                <option {'selected' if c.status == 'processed' else ''}>processed</option>
            </select></form></td></tr>"""
    body = f"""<h2>Обращения</h2><div class="card"><table>
    <tr><th>Дата</th><th>Имя</th><th>Email</th><th>Сообщение</th><th>Статус</th></tr>{tr}</table></div>"""
    return page("Обращения", body, login)


@router.post("/contacts/{contact_id}/status")
async def contact_status(contact_id: int, request: Request, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    form = await request.form()
    msg = db.get(ContactMessage, contact_id)
    if msg:
        msg.status = form.get("status", msg.status)
        db.commit()
    return RedirectResponse("/admin/contacts", status_code=302)


# ---------- настройки (HIH-9) ----------
TEXT_SETTINGS = (
    ("sber_user_name", "userName (API-логин)", "Отдельный для test и prod; обязателен в register.do и проверке статуса"),
    ("sber_merchant_login", "merchantLogin", "Для прямого протокола не передаётся; нужен только отдельным сервисам управления ключами"),
    ("sber_terminal", "Терминал", "Справочное поле; в запросы прямого протокола не отправляется"),
    ("sber_key_id", "Key ID", "Справочное поле для ключа подписи; register.do его не использует"),
)


def _env_hint(key: str) -> str:
    env_name = settings_store.ENV_FALLBACK.get(key)
    if env_name and os.getenv(env_name):
        return f"сейчас из env {env_name}"
    return ""


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    pay_on = settings_store.get_bool(db, "payments_enabled")
    mail_on = settings_store.get_bool(db, "email_after_purchase")
    configured = settings_store.is_configured(db)

    flag_pay = ("<span style='color:#16a34a'>ВКЛЮЧЕНА</span>" if pay_on
                else "<span style='color:#b91c1c'>выключена</span>")
    flag_mail = ("включено" if mail_on else "выключено")
    warn = ("" if configured or not pay_on else
            "<p style='color:#b91c1c'>Оплата включена, но userName/пароль шлюза не заданы — "
            "оформление заказа будет отвечать 503.</p>")

    rows = ""
    for key, label, hint in TEXT_SETTINGS:
        value, source = settings_store.resolve(db, key)
        rows += f"""<tr><td>{label}</td>
        <td><input name="{key}" value="{html.escape(value)}" style="width:100%"></td>
        <td style="color:#6b7280;font-size:12px">{html.escape(hint)} · работает значение: <b>{html.escape(source)}</b></td></tr>"""

    for key, label, hint in (
        ("sber_password", "Постоянный пароль userName", "Передаётся как password; транспортный пароль на prod сначала нужно сменить в СберБизнес"),
        ("sber_key", "API key / ключ подписи", "В прямом протоколе register.do не используется; не заменяет пароль userName"),
    ):
        secret, source = settings_store.resolve(db, key)
        secret_hint = (f"сохранено {settings_store.mask(secret)}" if secret else "не задан")
        rows += f"""<tr><td>{label}</td>
        <td><input name="{key}" type="password" value="" placeholder="{html.escape(secret_hint)}" style="width:100%"></td>
        <td style="color:#6b7280;font-size:12px">{html.escape(hint)}. {html.escape(secret_hint)} · работает значение: <b>{html.escape(source)}</b>. Пустое поле = оставить без изменений</td></tr>"""

    notes = settings_store.warnings(db)
    notes_html = ""
    if notes:
        items = "".join(f"<li>{html.escape(n)}</li>" for n in notes)
        notes_html = (f"<p style='margin:0 0 4px'><b style='color:#b45309'>На что похоже в конфигурации:</b></p>"
                      f"<ul style='margin:0 0 12px;color:#b45309;font-size:13px'>{items}</ul>")

    contour_name = sber_module.contour()
    contour_color = {"prod": "#166534", "test": "#1d4ed8"}.get(contour_name, "#6b7280")
    contour_line = (f"<p>Контур шлюза: <b style='color:{contour_color}'>{html.escape(contour_name.upper())}</b> "
                    f"— <code>{html.escape(sber_module.base_url())}</code>. "
                    f"Проверка TLS: <b>{html.escape(str(sber_module.verify_ssl()))}</b>.</p>")

    diag = request.query_params.get("diag") if request else None
    diag_kind = request.query_params.get("diag_kind") if request else None
    diag_html = ""
    if diag:
        auth_help = ""
        if diag_kind == "auth":
            auth_help = f"""
            <div style='margin-top:12px;padding:12px;background:#fff7ed;border-left:4px solid #ea580c'>
            <b>Что делать при FAIL_PASSWORD — инструкция для владельца кабинета СберБизнес</b>
            <p style='margin:8px 0'>Это должен выполнить руководитель организации или сотрудник, у которого есть
            права на интернет-эквайринг в СберБизнес. Доступ к сайту или серверу не нужен.</p>
            <ol style='margin:8px 0 8px 20px;padding:0'>
              <li>Откройте официальную инструкцию Сбера
                <a href='{html.escape(sber_module.PASSWORD_RESET_HELP_URL)}' target='_blank' rel='noopener'>
                «Сброс пароля от шлюза и генерация API-key»</a> и войдите в СберБизнес.</li>
              <li>Выберите организацию «Рука об руку» и подключённый <b>боевой</b> интернет-эквайринг.</li>
              <li>Откройте реквизиты подключения или настройки платёжного шлюза. Найдите
                <b>логин шлюза</b> (API-логин, в запросах он называется <code>userName</code>).
                Скопируйте его без пробелов.</li>
              <li>Выберите действие сброса/установки пароля шлюза и подтвердите операцию так, как
                попросит СберБизнес. Скопируйте показанный пароль сразу и без пробелов.</li>
              <li>Если Сбер выдал <b>временный</b> пароль, на той же странице инструкции замените
                его на постоянный. Если потребуется придумать пароль: не менее 18 символов,
                минимум одна заглавная латинская буква и одна цифра.</li>
              <li>Передайте техническому специалисту безопасным способом только две строки:
                <b>логин шлюза (userName)</b> и <b>постоянный пароль шлюза</b>. Не отправляйте
                пароль от входа в СберБизнес.</li>
              <li>Технический специалист сохранит эти две строки ниже и нажмёт
                «Проверить доступ к шлюзу». Ответ «заказ не найден» для служебного номера означает,
                что Сбер принял учётные данные.</li>
            </ol>
            <p style='margin:8px 0'><b>Если пункта сброса нет или не хватает прав:</b> ответьте
            поддержке Сбера в существующем обращении: «Просим сбросить пароль боевого платёжного
            шлюза и выдать временный пароль для API-логина организации». После получения временного
            пароля вернитесь к шагу 5.</p>
            <span style='color:#7c2d12;font-size:13px'>Тестовая и боевая учётки разные. Если пароль
            содержит <code>$</code>, кавычки или другие специальные символы, не изменяйте их.
            Технический специалист сохранит пароль здесь, в админке, а не в файле
            <code>.env</code>.</span>
            </div>"""
        diag_html = (f"<div class='card' style='background:#f8fafc;border:1px solid #cbd5e1'>"
                     f"<b>Проверка доступа к шлюзу</b><pre style='white-space:pre-wrap;margin:8px 0 0'>"
                     f"{html.escape(diag)}</pre>{auth_help}</div>")

    body = f"""<h2>Настройки</h2>
    {diag_html}
    <div class="card">
    {contour_line}
    <p>Оплата через Сбербанк: {flag_pay}. Письмо после покупки: {flag_mail}.</p>
    {notes_html}
    {warn}
    <form method="post" action="/admin/settings">
    <p><label><input type="checkbox" name="payments_enabled" {'checked' if pay_on else ''}> Оплата включена
    <span style="color:#6b7280;font-size:12px">(по умолчанию выкл: пока нет рисунков, чекаут работает по старой схеме)</span></label></p>
    <p><label><input type="checkbox" name="email_after_purchase" {'checked' if mail_on else ''}> Отправлять письмо после покупки</label></p>
    <table><tr><th style="width:220px">Параметр</th><th>Значение</th><th style="width:320px">Комментарий</th></tr>{rows}</table>
    <p><button type="submit">Сохранить</button></p>
    </form>
    <form method="post" action="/admin/settings/diagnose" style="margin-top:4px">
    <button type="submit" style="background:#334155">Проверить доступ к шлюзу</button>
    <span style="color:#6b7280;font-size:12px"> — POST getOrderStatusExtended.do со служебным UUID: платёж не создаётся,
    доступ подтверждается только явным ответом «заказ не найден», пароль в выводе не показывается</span>
    </form>
    </div>
    <div class="card" style="color:#6b7280;font-size:13px">
    Значения хранятся в таблице <code>settings</code>; при пустом значении используется переменная
    окружения (SBER_USER_NAME или алиас SBER_USERNAME, SBER_PASSWORD, SBER_KEY, SBER_TERMINAL,
    SBER_KEY_ID, EMAIL_AFTER_PURCHASE, SBER_PAYMENTS_ENABLED). Контур — env <code>SBER_BASE_URL</code>
    (или алиас SBER_API_URL), сейчас {html.escape(sber_module.base_url())}.
    TLS: <code>SBER_VERIFY_SSL</code> (false допустим только на тесте) и <code>SBER_CA_BUNDLE</code>
    — путь к своему корневому сертификату, если боевой шлюз выдан центром, которого нет в образе.
    Секреты в логах маскируются; в лог пишутся userName, merchantLogin, terminal, endpoint и источник
    каждого значения.
    </div>"""
    return page("Настройки", body, login)


@router.post("/settings")
async def settings_save(request: Request, login: str = Depends(current_admin), db: Session = Depends(get_db)):
    """Сохранение настроек. Пустые секретные поля не меняют сохранённые значения."""
    form = await request.form()
    settings_store.set_bool(db, "payments_enabled", form.get("payments_enabled") == "on", login)
    settings_store.set_bool(db, "email_after_purchase", form.get("email_after_purchase") == "on", login)
    for key, _label, _hint in TEXT_SETTINGS:
        settings_store.set_value(db, key, (form.get(key) or "").strip(), login)
    for key in ("sber_password", "sber_key"):
        new_secret = (form.get(key) or "").strip()
        if new_secret:
            settings_store.set_value(db, key, new_secret, login)
    db.add(Log(text="ADMIN settings обновлены", url="/admin/settings",
               request=f"payments={settings_store.get_value(db, 'payments_enabled')}, "
                       f"email={settings_store.get_value(db, 'email_after_purchase')}",
               response="ok"))
    db.commit()
    return RedirectResponse("/admin/settings", status_code=302)


@router.post("/settings/diagnose")
async def settings_diagnose(login: str = Depends(current_admin), db: Session = Depends(get_db)):
    """Диагностика доступа к шлюзу: TLS / сеть / учётные данные. Платёж не создаётся."""
    report = sber_module.diagnose(db)
    lines = [
        f"контур: {report['contour']} ({report['base_url']})",
        f"учётка задана: {'да' if report['configured'] else 'НЕТ'}",
        f"вывод: {report['kind']} — {report['detail'] or 'без деталей'}",
    ]
    if report.get("errorCode"):
        lines.append(f"errorCode шлюза: {report['errorCode']}")
    if report["warnings"]:
        lines.append("подозрительное в конфигурации:")
        lines += [f"  • {w}" for w in report["warnings"]]
    text = "\n".join(lines)

    db.add(Log(text=f"ADMIN диагностика шлюза → {report['kind']}", url="/admin/settings/diagnose",
               request=report["context"], response=text[:2000]))
    db.commit()
    # userName/terminal в строку запроса не кладём — только сам вердикт
    return RedirectResponse(
        f"/admin/settings?diag={quote(text)}&diag_kind={quote(report['kind'])}",
        status_code=302,
    )
