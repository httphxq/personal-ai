import os
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Depends, Security, APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from telegram import Update

from config import APP_SECRET, TELEGRAM_BOT_TOKEN, ADMIN_TELEGRAM_ID, WEBHOOK_SECRET
from memory import contacts_db as cdb
from memory.database import init_db, get_facts, save_fact, delete_fact, get_drafts, resolve_draft, update_draft, get_messages
from ai.agent import process_message
from telegram_integration.bot import create_application

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

def verify_api_key(api_key: str | None = Security(api_key_header)):
    if not APP_SECRET:
        raise HTTPException(status_code=503, detail="APP_SECRET не настроен")
    if not api_key or not secrets.compare_digest(api_key, APP_SECRET):
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий API-ключ")

@asynccontextmanager
async def lifespan(api_app: FastAPI):
    init_db()

    telegram_app = None
    initialized = False
    started = False

    public_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

    try:
        if public_url:
            if not TELEGRAM_BOT_TOKEN or not ADMIN_TELEGRAM_ID:
                raise RuntimeError(
                    "На Render нужны TELEGRAM_BOT_TOKEN и ADMIN_TELEGRAM_ID"
                )

            if not WEBHOOK_SECRET:
                raise RuntimeError(
                    "На Render не настроен WEBHOOK_SECRET"
                )

            telegram_app = create_application()
            await telegram_app.initialize()
            initialized = True

            await telegram_app.start()
            started = True

            await telegram_app.bot.set_webhook(
                url=f"{public_url}/telegram/webhook",
                secret_token=WEBHOOK_SECRET,
                allowed_updates=Update.ALL_TYPES,
            )

        api_app.state.telegram_app = telegram_app
        yield

    finally:
        if telegram_app is not None:
            if started:
                await telegram_app.stop()
            if initialized:
                await telegram_app.shutdown()


app = FastAPI(
    title="Personal AI",
    version="1.3.0",
    lifespan=lifespan,
)

api = APIRouter(dependencies=[Depends(verify_api_key)])


@app.post("/telegram/webhook", include_in_schema=False)
async def telegram_webhook(request: Request):
    if not WEBHOOK_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Webhook не настроен",
        )

    received_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token",
        "",
    )

    if not received_secret or not secrets.compare_digest(
        received_secret,
        WEBHOOK_SECRET,
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")

    telegram_app = getattr(request.app.state, "telegram_app", None)

    if telegram_app is None:
        raise HTTPException(
            status_code=503,
            detail="Telegram application недоступен",
        )

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid update")

    update = Update.de_json(payload, telegram_app.bot)
    # В очередь, а не inline: долгие операции (импорт, профиль, паузы «печатает…») не должны
    # держать HTTP-ответ, иначе Telegram решит, что вебхук завис, и пришлёт апдейт повторно.
    await telegram_app.update_queue.put(update)

    return {"ok": True}

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    return HTMLResponse(DASHBOARD_HTML)

class MessageRequest(BaseModel):
    chat_id: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=10000)

class FactRequest(BaseModel):
    category: str = Field(min_length=1, max_length=80)
    fact: str = Field(min_length=1, max_length=1000)

class DraftUpdateRequest(BaseModel):
    draft: str = Field(min_length=1, max_length=10000)

@api.post("/draft")
def create_draft(request: MessageRequest):
    try:
        return process_message(request.chat_id, request.message)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=503, detail="Не удалось создать черновик. Проверь настройки модели и логи сервера.")

@api.get("/facts")
def list_facts():
    return get_facts()

@api.post("/facts")
def add_fact(request: FactRequest):
    try:
        save_fact(request.category, request.fact)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "saved"}

@api.delete("/facts/{fact_id}")
def remove_fact(fact_id: int):
    if not delete_fact(fact_id):
        raise HTTPException(status_code=404, detail="Факт не найден")
    return {"status": "deleted"}

@api.get("/drafts")
def list_drafts(status: str | None = None, limit: int = 50):
    if status not in {None, "pending", "approved", "rejected"}:
        raise HTTPException(status_code=400, detail="Недопустимый статус")
    return get_drafts(limit=limit, status=status)

@api.patch("/drafts/{draft_id}")
def edit_draft(draft_id: int, request: DraftUpdateRequest):
    if not update_draft(draft_id, request.draft):
        raise HTTPException(status_code=409, detail="Черновик не найден или уже обработан")
    return {"status": "updated"}

def _resolve(draft_id: int, status: str):
    result = resolve_draft(draft_id, status)
    if result["result"] == "not_found":
        raise HTTPException(status_code=404, detail="Черновик не найден")
    if result["result"] == "already_resolved":
        raise HTTPException(status_code=409, detail="Черновик уже обработан")
    note = "Сохранён в историю. Отправка в Telegram не выполнялась." if status == "approved" else "Черновик отклонён."
    return {"status": status, "note": note}

@api.post("/drafts/{draft_id}/approve")
def approve_draft(draft_id: int):
    return _resolve(draft_id, "approved")

@api.post("/drafts/{draft_id}/reject")
def reject_draft(draft_id: int):
    return _resolve(draft_id, "rejected")

@api.get("/history/{chat_id}")
def chat_history(chat_id: str, limit: int = 50):
    return get_messages(chat_id, limit)

class MomentRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@api.get("/moments")
def list_moments():
    return [
        {"contact_id": c["id"], "name": c["name"], "facts": cdb.get_facts_for(c["id"])}
        for c in cdb.list_contacts()
    ]


@api.patch("/moments/{contact_id}/{fact_id}")
def edit_moment(contact_id: int, fact_id: int, request: MomentRequest):
    try:
        found = cdb.update_fact(contact_id, fact_id, request.text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not found:
        raise HTTPException(status_code=404, detail="Момент не найден")
    return {"status": "updated"}


@api.delete("/moments/{contact_id}/{fact_id}")
def remove_moment(contact_id: int, fact_id: int):
    if not cdb.delete_fact_for(contact_id, fact_id):
        raise HTTPException(status_code=404, detail="Момент не найден")
    return {"status": "deleted"}


app.include_router(api)

DASHBOARD_HTML = r"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Personal AI</title>
<style>
:root{color-scheme:dark;--bg:#111216;--panel:#1b1d24;--line:#30333d;--muted:#a5a8b3;--text:#f4f4f6;--accent:#d6b5ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,Segoe UI,sans-serif}
main{max-width:1100px;margin:auto;padding:28px 18px 60px}.top{display:flex;justify-content:space-between;gap:16px;align-items:center;margin-bottom:22px}
h1{font-size:26px;margin:0}h2{font-size:18px;margin:0 0 14px}.muted,.hint{color:var(--muted)}.layout{display:grid;grid-template-columns:1.3fr .7fr;gap:16px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:18px;margin-bottom:16px}
input,textarea{width:100%;background:#111319;color:var(--text);border:1px solid var(--line);border-radius:10px;padding:11px;font:inherit;margin:5px 0 10px}
textarea{min-height:100px;resize:vertical}button{border:0;border-radius:10px;padding:10px 14px;font:inherit;font-weight:600;cursor:pointer;background:var(--accent);color:#17121e;margin:4px 5px 4px 0}
button.secondary{background:#343743;color:var(--text)}button.danger{background:#633c43;color:white}
.row{display:flex;gap:8px;flex-wrap:wrap}.row>*{flex:1}.item{border:1px solid var(--line);border-radius:12px;padding:13px;margin:10px 0;overflow-wrap:anywhere}
.item p{white-space:pre-wrap;margin:8px 0}.tag{font-size:12px;color:var(--muted)}.status{margin:8px 0;color:var(--accent);white-space:pre-wrap}
@media(max-width:760px){.layout{grid-template-columns:1fr}.top{align-items:flex-start;flex-direction:column}}
</style></head><body><main>
<div class="top"><div><h1>Personal AI</h1><div class="muted">Черновики, память и контекст — под твоим контролем</div></div><div id="connection" class="tag">Не подключено</div></div>
<section class="panel"><h2>Подключение</h2><label class="hint" for="key">API-ключ (APP_SECRET)</label>
<div class="row"><input id="key" type="password" autocomplete="off" placeholder="Вставь свой API-ключ"><button onclick="connect()">Подключить</button><button class="secondary" onclick="disconnect()">Отключить</button></div>
<div class="hint">Ключ хранится только в памяти этой вкладки.</div><div id="message" class="status"></div></section>
<div class="row"><button class="secondary" onclick="tab(false)">Главная</button><button class="secondary" onclick="tab(true)">Моменты</button></div>
<section class="panel" id="momentsTab" hidden><h2>Важные моменты</h2><input id="search" placeholder="Поиск по имени или тексту" oninput="drawMoments()"><button class="secondary" onclick="loadMoments()">Обновить</button><div id="moments"></div></section>
<div class="layout" id="mainTab"><div>
<section class="panel"><h2>Создать черновик</h2><label class="hint">ID диалога</label><input id="chat" value="vlad">
<label class="hint">Входящее сообщение</label><textarea id="incoming" placeholder="Вставь сообщение"></textarea>
<button onclick="createDraft()">Сгенерировать ответ</button><div id="generation" class="status"></div></section>
<section class="panel"><div class="row"><h2>Черновики</h2><button class="secondary" onclick="loadDrafts()">Обновить</button></div><div id="drafts"></div></section>
</div><div>
<section class="panel"><h2>Память</h2><label class="hint">Категория</label><input id="category" placeholder="Например: стиль общения">
<label class="hint">Факт</label><textarea id="fact" placeholder="Подтверждённый факт"></textarea><button onclick="addFact()">Сохранить факт</button><div id="facts"></div></section>
<section class="panel"><h2>История диалога</h2><input id="historyChat" value="vlad"><button class="secondary" onclick="loadHistory()">Показать историю</button><div id="history"></div></section>
</div></div></main>
<script>
let apiKey="";const $=id=>document.getElementById(id);
function say(t){$("message").textContent=t}
async function api(path,options={}){if(!apiKey)throw Error("Сначала подключи API-ключ");
 const response=await fetch(path,{...options,headers:{"Content-Type":"application/json","X-API-Key":apiKey,...(options.headers||{})}});
 const data=await response.json().catch(()=>({detail:"Некорректный ответ сервера"}));if(!response.ok)throw Error(data.detail||("HTTP "+response.status));return data}
async function connect(){apiKey=$("key").value.trim();if(!apiKey){say("Вставь API-ключ.");return}
 try{await api("/facts");$("connection").textContent="Подключено";say("Соединение установлено.");await refreshAll()}catch(e){apiKey="";$("connection").textContent="Не подключено";say(e.message)}}
function disconnect(){apiKey="";$("key").value="";$("connection").textContent="Не подключено";say("Ключ очищен из вкладки")}
async function createDraft(){try{const r=await api("/draft",{method:"POST",body:JSON.stringify({chat_id:$("chat").value.trim(),message:$("incoming").value.trim()})});
 $("generation").textContent=r.status==="needs_review"?"Нужно твоё решение: "+r.category:r.draft;await loadDrafts()}catch(e){$("generation").textContent=e.message}}
async function loadDrafts(){try{const rows=await api("/drafts?status=pending");$("drafts").innerHTML="";if(!rows.length){$("drafts").textContent="Ожидающих черновиков пока нет.";return}
 rows.forEach(d=>{const el=document.createElement("div");el.className="item";const title=document.createElement("div");title.className="tag";title.textContent="Черновик №"+d.id+" · "+d.chat_id;
 const incoming=document.createElement("p");incoming.textContent="Входящее: "+d.incoming;const area=document.createElement("textarea");area.value=d.draft;
 const edit=document.createElement("button");edit.className="secondary";edit.textContent="Сохранить правки";edit.onclick=async()=>{try{await api("/drafts/"+d.id,{method:"PATCH",body:JSON.stringify({draft:area.value})});say("Черновик обновлён")}catch(e){say(e.message)}};
 const approve=document.createElement("button");approve.textContent="Подтвердить";approve.onclick=async()=>{try{await api("/drafts/"+d.id+"/approve",{method:"POST"});say("Сохранено в историю. Самостоятельно отправь сообщение, если согласна.");await loadDrafts()}catch(e){say(e.message)}};
 const reject=document.createElement("button");reject.className="danger";reject.textContent="Отклонить";reject.onclick=async()=>{try{await api("/drafts/"+d.id+"/reject",{method:"POST"});say("Черновик отклонён");await loadDrafts()}catch(e){say(e.message)}};
 el.append(title,incoming,area,edit,approve,reject);$("drafts").append(el)})}catch(e){$("drafts").textContent=e.message}}
async function addFact(){try{await api("/facts",{method:"POST",body:JSON.stringify({category:$("category").value,fact:$("fact").value})});$("fact").value="";say("Факт сохранён");await loadFacts()}catch(e){say(e.message)}}
async function loadFacts(){try{const rows=await api("/facts");$("facts").innerHTML="";rows.forEach(f=>{const el=document.createElement("div");el.className="item";const p=document.createElement("p");p.textContent="["+f.category+"] "+f.fact;const b=document.createElement("button");b.className="danger";b.textContent="Удалить";b.onclick=async()=>{try{await api("/facts/"+f.id,{method:"DELETE"});await loadFacts()}catch(e){say(e.message)}};el.append(p,b);$("facts").append(el)});if(!rows.length)$("facts").textContent="Память пока пуста."}catch(e){$("facts").textContent=e.message}}
async function loadHistory(){try{const id=encodeURIComponent($("historyChat").value.trim());const rows=await api("/history/"+id);$("history").innerHTML="";rows.forEach(m=>{const el=document.createElement("div");el.className="item";const p=document.createElement("p");p.textContent=(m.role==="user"?"Собеседник: ":"Подтверждённый ответ: ")+m.content;el.append(p);$("history").append(el)});if(!rows.length)$("history").textContent="История пуста."}catch(e){$("history").textContent=e.message}}
let moments=[];
function tab(m){$("momentsTab").hidden=!m;$("mainTab").style.display=m?"none":"";if(m)loadMoments()}
async function loadMoments(){try{moments=await api("/moments");drawMoments()}catch(e){$("moments").textContent=e.message}}
function drawMoments(){const q=$("search").value.trim().toLowerCase(),box=$("moments");box.innerHTML="";
 moments.forEach(c=>c.facts.forEach(f=>{if(q&&!(c.name+" "+f.fact).toLowerCase().includes(q))return;
 const el=document.createElement("div");el.className="item";const t=document.createElement("div");t.className="tag";t.textContent=c.name+" · "+f.category;
 const a=document.createElement("textarea");a.value=f.fact;a.maxLength=1000;a.style.minHeight="60px";
 const path="/moments/"+c.contact_id+"/"+f.id,note=document.createElement("span");note.className="tag";
 const s=document.createElement("button");s.textContent="Сохранить";s.onclick=async()=>{try{await api(path,{method:"PATCH",body:JSON.stringify({text:a.value})});f.fact=a.value.trim();note.textContent="Сохранено"}catch(e){note.textContent=e.message}};
 const d=document.createElement("button");d.className="danger";d.textContent="Удалить";d.onclick=async()=>{if(!confirm("Удалить этот момент?"))return;try{await api(path,{method:"DELETE"});c.facts=c.facts.filter(x=>x!==f);el.remove()}catch(e){note.textContent=e.message}};
 el.append(t,a,s,d,note);box.append(el)}));
 if(!box.children.length)box.textContent="Ничего нет."}
async function refreshAll(){await Promise.all([loadDrafts(),loadFacts()])}
</script></body></html>"""
