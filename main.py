import asyncio
import hashlib
import ipaddress
import inspect
import json
import os
import secrets
import socket
import sys
import uuid
import re
import time
import random
import base64
import urllib.request
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

class NoiseFilter(logging.Filter):
    """
    Служебные запросы не засоряют консоль. Итог генерации пишет сам generate_content.
    Ключ из адреса (?key=...) в лог не попадает: консоль и логи pm2 часто
    пересылают целиком, когда просят помощи.
    """
    QUIET = ("GET /health", "GET /api/ext/poll", "POST /api/ext/callback",
             "OPTIONS ", ":generateContent")
    KEY_RE = re.compile(r"((?:^|[?&])key=)[^&\s\"]*", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if any(q in msg for q in self.QUIET):
            return False
        if "key=" in msg.lower():
            record.msg, record.args = self.KEY_RE.sub(r"\1***", msg), ()
        return True

logging.getLogger("uvicorn.access").addFilter(NoiseFilter())

_MODEL_NAME = r"(?:2 Lite|2\.1|3|Pro)"
_MODEL_RE = re.compile(rf"Nano Banana {_MODEL_NAME}(?:(?:, | и | или ){_MODEL_NAME})*")


def paint_models(text: str) -> str:
    """Названия моделей — жёлтым. Только в окне консоли: в логах pm2 escape-коды мешают."""
    if not sys.stdout.isatty():
        return text
    return _MODEL_RE.sub(lambda m: f"\033[33m{m.group(0)}\033[0m", text)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(bridge.watchdog())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)

_cors_options = dict(
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Новые версии Starlette сами отклоняют запрос к 127.0.0.1 с публичного сайта
# (таверна на хостинге), пока это явно не разрешено. В старых такого
# параметра нет — там заголовок ставит local_guard ниже.
if "allow_private_network" in inspect.signature(CORSMiddleware.__init__).parameters:
    _cors_options["allow_private_network"] = True
app.add_middleware(CORSMiddleware, **_cors_options)

EXTENSION_ORIGINS = ("chrome-extension://", "moz-extension://")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
LOOPBACK_CLIENTS = ("127.0.0.1", "::1")

# Домашняя сеть: SillyTavern на телефоне, Flow и расширение на компьютере.
# Включается запуском `python main.py --lan` или переменной FLOW_LAN=1.
LAN_MODE = "--lan" in sys.argv[1:] or os.environ.get("FLOW_LAN", "").strip().lower() in ("1", "true", "yes", "on")
LAN_PORT = 8001


def _is_lan_ip(host: str) -> bool:
    """Адрес из домашней сети, записанный цифрами (192.168.x.x, 10.x.x.x, 172.16–31.x.x)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.version == 4 and ip.is_private and not ip.is_loopback


def lan_addresses() -> list[str]:
    """IPv4-адреса компьютера в домашней сети; 192.168.* — первыми (обычно это Wi-Fi роутера)."""
    found = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if _is_lan_ip(info[4][0]):
                found.add(info[4][0])
    except OSError:
        pass
    return sorted(found, key=lambda a: (not a.startswith("192.168."), a))
# Свой заголовок расширения. Сайт не может отправить его «вслепую» (no-cors), а
# в режиме cors браузер сначала шлёт preflight с Origin, и его отклоняет проверка ниже.
EXTENSION_HEADER = "x-flow-extension"


def _host_name(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):
        return host.split("]", 1)[0] + "]"
    return host.split(":", 1)[0]


@app.middleware("http")
async def local_guard(request: Request, call_next):
    # DNS rebinding: чужой домен, который вдруг указывает на 127.0.0.1, для
    # браузера «свой» — его страница читает ответы прокси без всякого CORS.
    # Отличить его можно только по Host: к настоящему прокси ходят по 127.0.0.1.
    # В домашней сети к прокси ходят по IP компьютера. Пускаем только адрес,
    # записанный цифрами: у чужого домена в Host было бы имя, а не IP.
    host = _host_name(request.headers.get("host", ""))
    if host not in LOCAL_HOSTS and not (LAN_MODE and _is_lan_ip(host)):
        return JSONResponse({"error": "forbidden"}, status_code=403)

    # Из сети ключ — единственная защита, а попытки ничем не ограничены.
    # Короткий (или пустой) ключ соседи по Wi-Fi подберут перебором, поэтому
    # тогда пускаем только с этого компьютера. Проверка здесь, а не при
    # запуске: так она действует и при запуске в обход python main.py.
    # Preflight (OPTIONS) пропускаем: в нём нет ключа и он ничего не раскрывает,
    # а без него браузер не отправит сам запрос и не покажет причину отказа.
    client = request.client.host if request.client else ""
    if (client not in LOOPBACK_CLIENTS and request.method != "OPTIONS"
            and (not PROXY_KEY or len(PROXY_KEY) < MIN_KEY_LENGTH)):
        problem = ("не задан" if not PROXY_KEY else f"короче {MIN_KEY_LENGTH} символов")
        # Этот ответ уходит мимо CORSMiddleware — без заголовка браузер не отдаст
        # его sillyimages, и вместо подсказки будет «Failed to fetch»
        return JSONResponse({"error": {
            "code": 403,
            "message": f"Ключ прокси {problem} — из сети прокси не отвечает. "
                       f"Задайте ключ командой «новый ключ» в окне прокси.",
        }}, status_code=403, headers={"Access-Control-Allow-Origin": "*"})

    # sillyimages ходит к прокси прямо из браузера, поэтому CORS открыт. Но
    # тогда и любой открытый сайт мог бы читать /api/ext/poll — промпты и
    # референсы из очереди — или забирать задачи вслепую через no-cors, а по
    # /health узнавать, что прокси у вас запущен. Эти адреса — только для
    # расширения: страница всегда присылает свой Origin (в preflight тоже),
    # а свой заголовок без preflight отправить не может.
    path = request.url.path
    if path.startswith("/api/ext/") or path == "/health":
        # Расширение всегда на этом же компьютере. Заголовок ниже защищает
        # только от сайтов в браузере: программа из сети прислала бы его сама
        # и читала бы очередь задач — поэтому сюда только с этого компьютера.
        client = request.client.host if request.client else ""
        if client not in LOOPBACK_CLIENTS:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and not origin.startswith(EXTENSION_ORIGINS):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if request.method != "OPTIONS" and request.headers.get(EXTENSION_HEADER) != "1":
            return JSONResponse({"error": "forbidden"}, status_code=403)

    response = await call_next(request)

    # Chromium спрашивает явное разрешение, когда сайт с чужого сервера
    # (например, таверна на хостинге) обращается к 127.0.0.1
    if request.headers.get("access-control-request-private-network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


def write_file_atomic(path: str, text: str):
    """
    Записывает файл целиком или не трогает вовсе. Сначала пишем во временный
    файл рядом, потом подменяем им старый одной операцией. Если процесс упадёт
    посреди записи, старый файл останется целым, а не обрезанным.
    """
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows: файл на долю секунды держит антивирус или индексатор
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


# ─── Ключ доступа к прокси ────────────────────────────────────
# Работает как пароль: без него любой сайт, открытый в том же браузере, мог
# бы генерировать картинки на вашем аккаунте Google.

KEY_FILE = "proxy_key.txt"
MIN_KEY_LENGTH = 12


def load_proxy_key() -> str | None:
    key = os.environ.get("FLOW_PROXY_KEY", "").strip()
    if key:
        return key
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def ask_proxy_key() -> str | None:
    """Первый запуск: просим придумать ключ. Без терминала (pm2 и т.п.) не спрашиваем."""
    if not sys.stdin.isatty():
        return None
    print("\n[КЛЮЧ] Придумайте ключ доступа к прокси — он работает как пароль.")
    print("[КЛЮЧ] Его нужно будет вписать в SillyTavern в поле «API ключ».")
    while True:
        try:
            entered = input("[КЛЮЧ] Ваш ключ (Enter — сгенерировать случайный): ").strip()
        except (EOFError, OSError):
            # На Windows stdin из NUL притворяется терминалом, но читать из него нечего
            print()
            return None
        # Те же правила, что у команды «новый ключ»: короткий подбирается перебором
        if entered and (len(entered) < MIN_KEY_LENGTH or any(c.isspace() for c in entered)):
            print(f"[КЛЮЧ] Нужно не короче {MIN_KEY_LENGTH} символов и без пробелов. "
                  f"Попробуйте ещё раз или нажмите Enter.")
            continue
        break
    key = entered or secrets.token_urlsafe(24)
    write_file_atomic(KEY_FILE, key)
    print(f"[КЛЮЧ] Сохранён в {KEY_FILE}: {key}\n")
    return key


PROXY_KEY = load_proxy_key()


def check_proxy_key(request: Request) -> JSONResponse | None:
    """None — ключ подходит, иначе готовый ответ 401."""
    if not PROXY_KEY:
        # Ключ создаётся при запуске `python main.py`. Если сервер подняли
        # иначе (uvicorn main:app) и ключа нет — не пускаем никого, а не всех.
        print(f"[КЛЮЧ] Ключ доступа не задан — запрос отклонён. "
              f"Запустите прокси командой python main.py, чтобы создать ключ.")
        return JSONResponse({"error": {
            "code": 401,
            "status": "UNAUTHENTICATED",
            "message": "У прокси Flow не задан ключ доступа. Запустите его командой "
                       "python main.py — он предложит создать ключ.",
        }}, status_code=401)
    auth = request.headers.get("authorization", "")
    provided = (
        request.headers.get("x-goog-api-key")
        or (auth[7:] if auth.lower().startswith("bearer ") else "")
        or request.query_params.get("key")
        or ""
    ).strip()
    if secrets.compare_digest(provided.encode(), PROXY_KEY.encode()):
        return None
    # Подсказка, где взять верный: команда работает только в окне прокси
    where = ("посмотреть ключ — команда «ключ» в этом окне" if sys.stdin.isatty()
             else f"верный ключ — в файле {os.path.abspath(KEY_FILE)}")
    print(f"[КЛЮЧ] Отклонён запрос с неверным ключом ({where})")
    return JSONResponse({"error": {
        "code": 401,
        "status": "UNAUTHENTICATED",
        "message": f"Неверный ключ прокси Flow. Впишите в SillyTavern ключ из {KEY_FILE}.",
    }}, status_code=401)

# ─────────────────────────────────────────────────────────────
#  Google переехал с labs.google/fx/tools/flow на flow.google.com и сменил
#  протокол: вместо обычного REST JSON (aisandbox-pa.googleapis.com) теперь
#  используется batchexecute — тот же RPC-протокол, что у Docs/Photos/Bard.
#
#  Тело запроса — не JSON, а form-urlencoded с полями f.req (вложенный
#  JSON-массив вида [[[rpcid, "аргументы-строкой", null, "generic"]]]) и at
#  (анти-CSRF токен страницы). Ответ — тоже не чистый JSON: префикс )]}',
#  затем чанки вида "<длина>\n<JSON-массив>".
#
#  Авторизация больше не через Bearer-токен (капture из заголовков), а через
#  обычные cookies сессии Google — поэтому сам fetch должен выполняться
#  ИЗ КОНТЕКСТА страницы flow.google.com (расширение делает это через
#  injected.js), а не напрямую из background.js расширения. URL и тело
#  batchexecute-запроса поэтому собирает само расширение (background.js) —
#  оно же знает актуальные bl/f.sid/at, пойманные из трафика страницы;
#  main.py передаёт только rpcid и аргументы вызова.
# ─────────────────────────────────────────────────────────────

# Внутренние ID RPC-вызовов Google Flow (найдены разбором HAR-лога реальной сессии)
RPC_CREATE_PROJECT = "jHPbke"
RPC_GENERATE_IMAGE = "ogiZ0b"
RPC_UPLOAD_IMAGE = "maseQ"
RPC_UPSCALE_IMAGE = "SPrCad"

# Метка, вместо которой расширение подставит токен reCAPTCHA. Случайная на
# каждый запуск: с постоянной «__CAPTCHA__» промпт из одного этого слова
# тоже заменился бы на токен и ушёл бы в Google.
CAPTCHA_PLACEHOLDER = f"__CAPTCHA_{secrets.token_hex(16)}__"

# Коды ошибок gRPC, которые Google кладёт в wrb.fr вместо результата
GRPC_CODES = {
    1: "CANCELLED", 2: "UNKNOWN", 3: "INVALID_ARGUMENT", 4: "DEADLINE_EXCEEDED",
    5: "NOT_FOUND", 6: "ALREADY_EXISTS", 7: "PERMISSION_DENIED", 8: "RESOURCE_EXHAUSTED",
    9: "FAILED_PRECONDITION", 10: "ABORTED", 11: "OUT_OF_RANGE", 12: "UNIMPLEMENTED",
    13: "INTERNAL", 14: "UNAVAILABLE", 15: "DATA_LOSS", 16: "UNAUTHENTICATED",
}


class RpcError(Exception):
    """Google ответил на RPC ошибкой: в wrb.fr вместо результата null, а код — в поле 5."""

    def __init__(self, code, details: list[str], raw=None):
        self.code = code
        if code is None:
            text = "Google вернул ошибку без кода"
        else:
            text = f"Google вернул ошибку {GRPC_CODES.get(code, 'UNKNOWN')} ({code})"
        if details:
            text += ": " + ", ".join(details)
        elif raw is not None:
            # Деталей нет — показываем сырой статус, чтобы было за что зацепиться
            text += " [" + json.dumps(raw, ensure_ascii=False)[:200] + "]"
        super().__init__(text)


def _collect_strings(obj, out: list[str]):
    if isinstance(obj, str):
        if obj and not obj.startswith("type.googleapis.com/") and obj not in out:
            out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            _collect_strings(item, out)
    return out


def parse_batchexecute_response(text: str, rpcid: str):
    """
    Разбирает чанкованный ответ batchexecute.

    Формат: )]}'\\n\\n<длина>\\n<JSON-массив>\\n<длина>\\n<JSON-массив>...
    Каждый JSON-массив — это либо содержательный чанк вида
    ["wrb.fr", rpcid, "<JSON-строка-с-результатом>", ...], либо служебный
    (["di", ...], ["e", ...], ["af.httprm", ...]) — их пропускаем.
    """
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.isdigit():
            i += 1
            if i >= len(lines):
                break
            try:
                chunk = json.loads(lines[i])
            except Exception:
                i += 1
                continue
            for entry in chunk:
                if isinstance(entry, list) and len(entry) >= 3 and entry[0] == "wrb.fr" and entry[1] == rpcid:
                    if entry[2] is None:
                        # Ошибка метода: ["wrb.fr", rpcid, null, null, null, [код, null, [детали]], ...]
                        status = entry[5] if len(entry) > 5 and isinstance(entry[5], list) else []
                        code = status[0] if status and isinstance(status[0], int) else None
                        raise RpcError(code, _collect_strings(status[1:], [])[:5], status)
                    return json.loads(entry[2])
        i += 1
    raise ValueError(f"Не нашли wrb.fr для {rpcid} в ответе batchexecute")


def sniff_image_mime(b64: str, default: str = "image/jpeg") -> str:
    """Настоящий тип картинки по первым байтам. Nano Banana 3 умеет PNG с
    прозрачностью — и апскейл отдаёт его тоже PNG, а не JPEG."""
    try:
        head = base64.b64decode(b64[:24] + "=" * (-len(b64[:24]) % 4))
    except Exception:
        return default
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return default


def _find_string_containing(obj, needle: str):
    """Рекурсивно ищет первую строку, содержащую needle, в произвольно вложенной структуре."""
    if isinstance(obj, str):
        return obj if needle in obj else None
    if isinstance(obj, list):
        for item in obj:
            found = _find_string_containing(item, needle)
            if found:
                return found
    return None


async def batch_execute(rpcid: str, args, source_path: str, captcha_action: str = "",
                        timeout: int = 180, meta: dict | None = None) -> dict:
    """
    Отправляет один batchexecute RPC через расширение и разбирает ответ.
    meta — подписи для журнала в попапе расширения (модель, формат, размер);
    в Google не уходят.
    """
    body_str = json.dumps(args)
    params = {
        "rpcid": rpcid,
        "argsJson": body_str,
        "sourcePath": source_path,
        "captchaAction": captcha_action,
        "captchaPlaceholder": CAPTCHA_PLACEHOLDER,
    }
    if meta:
        params["meta"] = meta
    res = await send_to_extension("batch_execute", params, timeout=timeout)

    if res.get("error"):
        return res

    captcha_source = res.get("captchaSource")
    status = res.get("status")
    if isinstance(status, int) and status >= 400:
        return {"error": f"HTTP {status}: {str(res.get('data'))[:500]}", "status": status,
                "captchaSource": captcha_source}

    raw_text = res.get("data") or ""
    try:
        parsed = parse_batchexecute_response(raw_text, rpcid)
    except RpcError as e:
        return {"error": str(e), "rpc_code": e.code, "captchaSource": captcha_source}
    except Exception as e:
        return {"error": f"Не смогли разобрать ответ Google: {e}", "captchaSource": captcha_source}

    return {"result": parsed, "captchaSource": captcha_source}

# Какое внутреннее имя модели сработало в этой сессии (см. _generate_content)
working_models: dict[str, str] = {}

# Храним project_id на диске, чтобы не создавать новые проекты при каждом рестарте
PROJECT_FILE = "active_project.json"

# ─────────────────────────────────────────────────────────────
#  Мост до расширения
#
#  На Android держать постоянный WebSocket невозможно: система замораживает
#  и убивает Service Worker расширения каждый раз, когда пользователь уходит
#  из браузера. Поэтому основной транспорт — очередь задач + long-poll:
#
#    1. Запрос из SillyTavern кладётся в очередь и ЖДЁТ расширение.
#    2. Расширение висит на GET /api/ext/poll (до 25 секунд) и забирает задачу.
#    3. Расширение сразу шлёт ack, потом результат на POST /api/ext/callback.
#
#  Если расширение умерло между выдачей задачи и ack — задача возвращается
#  в очередь и уедет следующему поллеру. Ничего не теряется, SillyTavern
#  просто ждёт чуть дольше вместо ошибки "расширение не подключено".
# ─────────────────────────────────────────────────────────────

POLL_WAIT_MAX = 25.0      # сколько держим long-poll открытым
ACK_TIMEOUT = 15.0        # нет ack за это время — расширение умерло, отдаём задачу заново
ONLINE_WINDOW = 60.0      # столько секунд после последнего контакта считаем расширение живым
MAX_ATTEMPTS = 3          # сколько раз повторно выдаём одну задачу


class ExtensionBridge:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.pending: dict[str, asyncio.Future] = {}
        self.jobs: dict[str, dict] = {}
        self.delivered: dict[str, float] = {}
        self.acked: set[str] = set()
        self.attempts: dict[str, int] = {}
        self.last_seen = 0.0
        self._online = False

    # ── состояние ────────────────────────────────────────────
    def is_online(self) -> bool:
        return (time.time() - self.last_seen) < ONLINE_WINDOW

    def touch(self, source: str = "poll"):
        self.last_seen = time.time()
        if not self._online:
            self._online = True
            print(f"[МОСТ] Расширение подключено ({source})")

    def mark_offline(self):
        if self._online:
            self._online = False
            print("[МОСТ] Расширение пропало со связи (ждём возвращения)")

    async def wait_online(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        warned = False
        while time.monotonic() < deadline:
            if self.is_online():
                return True
            if not warned:
                warned = True
                print("[МОСТ] Расширение сейчас не на связи — ждём, пока браузер проснётся...")
            await asyncio.sleep(0.5)
        return self.is_online()

    # ── отправка задачи ──────────────────────────────────────
    async def call(self, method: str, params: dict, timeout: float = 180) -> dict:
        req_id = str(uuid.uuid4())
        self.jobs[req_id] = {"id": req_id, "method": method, "params": params}
        self.attempts[req_id] = 0
        future = asyncio.get_running_loop().create_future()
        self.pending[req_id] = future
        await self.queue.put(req_id)

        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except asyncio.TimeoutError:
            return {"error": "Таймаут ожидания ответа от расширения"}
        finally:
            self._forget(req_id)

    def _forget(self, req_id: str):
        self.pending.pop(req_id, None)
        self.jobs.pop(req_id, None)
        self.delivered.pop(req_id, None)
        self.attempts.pop(req_id, None)
        self.acked.discard(req_id)

    # ── получение задачи расширением ─────────────────────────
    async def take(self, wait: float) -> dict | None:
        deadline = time.monotonic() + wait
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                req_id = await asyncio.wait_for(self.queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                return None

            job = self.jobs.get(req_id)
            # Запрос уже успел завершиться или отвалиться по таймауту — пропускаем
            if job is None or req_id not in self.pending:
                continue

            self.delivered[req_id] = time.time()
            self.attempts[req_id] = self.attempts.get(req_id, 0) + 1
            return job

    # ── ответ от расширения ──────────────────────────────────
    def resolve(self, msg: dict) -> bool:
        req_id = msg.get("id")
        if not req_id:
            return False
        if msg.get("ack"):
            # Расширение взяло задачу в работу — повторно её не выдаём,
            # иначе можно два раза сгенерировать картинку и сжечь квоту.
            self.acked.add(req_id)
            return True
        future = self.pending.get(req_id)
        if future and not future.done():
            future.set_result(msg)
        return True

    # ── возврат потерянных задач в очередь ───────────────────
    async def watchdog(self):
        while True:
            await asyncio.sleep(5)
            now = time.time()

            if self._online and not self.is_online():
                self.mark_offline()

            for req_id, sent_at in list(self.delivered.items()):
                if req_id in self.acked or req_id not in self.pending:
                    continue
                if now - sent_at < ACK_TIMEOUT:
                    continue
                if self.attempts.get(req_id, 0) >= MAX_ATTEMPTS:
                    continue
                # Задачу выдали, но подтверждения нет. Обычно это значит, что
                # браузер усыпили ровно в этот момент и к Google ничего не ушло.
                # Но мог потеряться и сам ack, а задача уже выполняется — такую
                # копию расширение узнаёт по id и пропускает (пока жив воркер).
                self.delivered.pop(req_id, None)
                print("[МОСТ] Расширение уснуло, не забрав задачу — возвращаем её в очередь")
                await self.queue.put(req_id)


bridge = ExtensionBridge()


@app.get("/health")
async def health():
    return JSONResponse({"ok": True, "extension": bridge.is_online()})


# ─── Long-poll транспорт (основной для Android) ──────────────

@app.get("/api/ext/poll")
async def ext_poll(wait: float = POLL_WAIT_MAX):
    bridge.touch("long-poll")
    job = await bridge.take(min(max(wait, 1.0), POLL_WAIT_MAX))
    bridge.touch("long-poll")
    return JSONResponse({"jobs": [job] if job else []})


@app.post("/api/ext/callback")
async def ext_callback(request: Request):
    bridge.touch("callback")
    try:
        msg = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    bridge.resolve(msg)
    return JSONResponse({"ok": True})


# ─── Загрузка / сохранение проекта ───────────────────────────

def load_project_state() -> dict:
    try:
        with open(PROJECT_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("не объект")
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        # Битый файл не теряем молча: откладываем в сторону, ID проекта из
        # него можно достать руками и вернуть
        broken = PROJECT_FILE + ".broken"
        try:
            os.replace(PROJECT_FILE, broken)
            where = f"отложен в {broken}"
        except OSError:
            where = "отложить не удалось"
        print(f"[API] ВНИМАНИЕ: {PROJECT_FILE} повреждён ({e}), {where}. "
              f"Будет создан новый проект.")
        return {}

def save_project_state():
    try:
        write_file_atomic(PROJECT_FILE, json.dumps({
            "project_id": active_project_id,
            "refs_workflow_id": refs_workflow_id,
            "refs_cache": refs_cache,
        }))
    except OSError as e:
        print(f"[API] Не удалось сохранить {PROJECT_FILE}: {e}")

def forget_references():
    """Плитку с референсами удалили — ни она, ни загруженные в неё картинки больше не действуют."""
    global refs_workflow_id
    refs_workflow_id = None
    refs_cache.clear()
    save_project_state()

_project_state = load_project_state()
active_project_id = _project_state.get("project_id")
# Workflow (плитка в проекте), внутрь которого скрыто складываются референсы
refs_workflow_id = _project_state.get("refs_workflow_id")
# sha256 картинки -> mediaId: уже загруженный в этот проект референс не грузим заново
refs_cache: dict[str, str] = _project_state.get("refs_cache") or {}
if active_project_id:
    print(f"[API] Загрузили сохраненный проект: {active_project_id}")


async def send_to_extension(method: str, params: dict, timeout: int = 180) -> dict:
    if not await bridge.wait_online(40):
        return {"error": "Расширение не подключено к прокси (откройте браузер с расширением)"}
    return await bridge.call(method, params, timeout=timeout)


class ReferenceUploadError(Exception):
    """Референс не загрузился. Генерировать без него нельзя — получится картинка без персонажа."""


# Создание проекта и загрузка референсов меняют общее состояние (id проекта,
# плитку-контейнер, кэш референсов) и ждут ответа Google посередине. Без
# блокировки два одновременных первых запроса создали бы два проекта, а две
# первые загрузки — две плитки.
project_lock = asyncio.Lock()


async def upload_reference_image(image_base64: str, project_id: str, filename: str, quiet: bool = False) -> str:
    """
    Загружает референсную картинку (rpcid=maseQ) и возвращает её mediaId.

    Каждая загрузка без workflowId заводит в проекте новую плитку, и флаг
    isHidden это не отменяет: он скрывает картинку только внутри своего
    workflow. Поэтому первый референс в проекте загружается обычным способом,
    а все следующие — скрытыми внутрь его workflow, как сайт делает со своими
    служебными загрузками. На весь проект остаётся одна плитка.
    """
    global refs_workflow_id
    if not quiet:
        print("[API] Загрузка референса...")

    for attempt in range(2):
        container = refs_workflow_id
        # clientContext по коду сайта: 2 инструмент (22 = PINHOLE), 5 workflowId,
        # 6 projectId, 11 reCAPTCHA
        client_ctx = [None, 22, None, None, container, project_id, None, None, None, None, [CAPTCHA_PLACEHOLDER, 1]]
        # UploadImage: 1 clientContext, 2 байты, 3 mimeType, 4 флаг (у сайта
        # всегда true), 8 isHidden, 9 имя файла, 11/12 id
        args = [client_ctx, image_base64, "image/jpeg", 1, None, None, None, 1 if container else None,
                filename, None, str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()]

        res = await batch_execute(
            RPC_UPLOAD_IMAGE, args,
            source_path=f"/project/{project_id}",
            captcha_action="UPLOAD_IMAGE",
        )

        status = res.get("status")
        rejected = (isinstance(status, int) and 400 <= status < 500) or res.get("rpc_code") in (3, 5) \
            or "разобрать ответ" in str(res.get("error"))
        if container and attempt == 0 and rejected:
            # Скорее всего, плитку-контейнер удалили из проекта вручную
            print("\n[API] Плитка для референсов недоступна — заводим новую")
            forget_references()
            continue
        break

    if res.get("error"):
        err = res["error"]
        user_msg = describe_google_error(str(err), res.get("captchaSource"))
        print(paint_models(f"\n[API] Ошибка загрузки референса: {with_explanation(err, user_msg)}"))
        raise ReferenceUploadError(user_msg)

    try:
        media_id = res["result"][0][0]
    except Exception as e:
        print(f"\n[API] Не удалось найти mediaId в ответе загрузки: {e}")
        raise ReferenceUploadError("Google не вернул id загруженной картинки")

    if not container:
        workflow_id = res["result"][0][2] if len(res["result"][0]) > 2 else None
        if isinstance(workflow_id, str) and workflow_id:
            refs_workflow_id = workflow_id
            save_project_state()

    if not quiet:
        print(f"[API] Референс загружен! mediaId: {media_id}")
    return media_id


async def resolve_references(image_base64_list: list[str]) -> tuple[list[str], bool]:
    """mediaId для каждого референса: из кэша проекта или свежей загрузкой. Второе значение — был ли кэш."""
    media_ids = []
    cached_count = 0
    uploaded = 0
    total = len(image_base64_list)

    for i, img_b64 in enumerate(image_base64_list):
        key = hashlib.sha256(img_b64.encode()).hexdigest()
        cached = refs_cache.get(key)
        if cached:
            media_ids.append(cached)
            cached_count += 1
            continue

        print(f"\r[API] Загрузка референсов {i+1}/{total}... ", end="", flush=True)
        if uploaded:
            await asyncio.sleep(random.uniform(0.5, 1.5))
        try:
            mid = await upload_reference_image(img_b64, active_project_id, f"ref_{int(time.time())}_{i}.jpg", quiet=True)
        except ReferenceUploadError as e:
            raise ReferenceUploadError(
                f"Не удалось загрузить референс {i+1} из {total}: {e}") from None
        uploaded += 1
        refs_cache[key] = mid
        save_project_state()
        media_ids.append(mid)

    if uploaded:
        print()
        # Пауза перед генерацией (имитация живого пользователя)
        await asyncio.sleep(random.uniform(1.0, 2.5))
    if cached_count:
        print(f"[API] Референсов уже в проекте: {cached_count} из {total} — загрузку пропускаем")
    return media_ids, cached_count > 0


# Форматы Google Flow: строка -> (отношение сторон, число для request_item).
# Формат передаётся числом — позиция сразу после seed в request_item.
# Базовые пять подтверждены живыми HAR-запросами: 1->1024x1024(1:1),
# 2->768x1376(9:16), 3->1376x768(16:9), 4->896x1200(3:4), 5->1200x896(4:3).
SUPPORTED_RATIOS = {
    "16:9": (16 / 9, 3),
    "4:3":  (4 / 3,  5),
    "1:1":  (1.0,    1),
    "3:4":  (3 / 4,  4),
    "9:16": (9 / 16, 2),
}

# Новые форматы (декабрь 2026) — в интерфейсе Flow есть только у Nano Banana
# 2.1 и 3. Числа взяты из функции фронтенда Flow, переводящей формат в число
# (case _.pu.SF: return 14 ...); в ней же базовые пять совпали с HAR выше.
EXTENDED_RATIOS = {
    "8:1":  (8.0,     14),
    "4:1":  (4.0,     12),
    "21:9": (21 / 9,  10),
    "3:2":  (3 / 2,   7),
    "5:4":  (5 / 4,   9),
    "4:5":  (4 / 5,   8),
    "2:3":  (2 / 3,   6),
    "1:4":  (1 / 4,   11),
    "1:8":  (1 / 8,   13),
}

# Модели (model_key), которым можно отправлять EXTENDED_RATIOS
EXTENDED_RATIO_MODELS = {"2", "3"}

# Модели, которые рисуют 2K сразу при генерации (остальным — апскейл SPrCad)
NATIVE_2K_MODELS = {"3"}

# Уровень рассуждений — поле сразу после двух UUID в request_item. По живым
# запросам Flow: Низкий -> 2, Средний -> 3, Высокий -> 4 (2.1 и тройка).
# Есть только у этих внутренних моделей (у старой NARWHAL настройки не было).
THINKING_LEVELS = {"низкий": 2, "средний": 3, "высокий": 4}
THINKING_MODELS = {"BELUGA", "BELUGA_THINKING_MED"}
THINKING_ALIASES = {
    "1": "низкий", "low": "низкий", "низкий": "низкий",
    "2": "средний", "medium": "средний", "med": "средний", "средний": "средний",
    "3": "высокий", "high": "высокий", "высокий": "высокий",
}
SETTINGS_FILE = "settings.json"


def load_settings() -> dict:
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def save_settings(**changes):
    data = load_settings()
    data.update(changes)
    try:
        write_file_atomic(SETTINGS_FILE, json.dumps(data, ensure_ascii=False, indent=2))
    except OSError as e:
        print(f"[НАСТРОЙКИ] Не удалось сохранить {SETTINGS_FILE}: {e}")


# Уровень при запуске: FLOW_THINKING > сохранённый в settings.json > средний
thinking_level = (
    THINKING_ALIASES.get(os.environ.get("FLOW_THINKING", "").strip().lower())
    or THINKING_ALIASES.get(str(load_settings().get("thinking", "")).strip().lower())
    or "средний"
)

# Как Nano Banana 3 делает 2K: «апскейл» — генерация в 1K и апскейл SPrCad
# (как у остальных моделей), «сразу» — 2K прямо при генерации (заметно дороже).
TWO_K_ALIASES = {
    "апскейл": "апскейл", "upscale": "апскейл",
    "сразу": "сразу", "native": "сразу",
}
two_k_mode = TWO_K_ALIASES.get(str(load_settings().get("nb3_2k", "")).strip().lower(), "апскейл")

CONSOLE_HELP = ("рассуждения: низкий / средний / высокий (или 1 / 2 / 3); "
                "2K у Nano Banana 3: 2k апскейл / 2k сразу; "
                "ключ — показать ключ доступа, новый ключ [свой] — сменить его")
KEY_WORDS = {"ключ", "key"}
NEW_KEY_WORDS = {"новый ключ", "new key"}


def _reset_proxy_key(custom: str):
    """Меняет ключ доступа на лету: случайный или свой. Старый сразу перестаёт работать."""
    global PROXY_KEY
    if os.environ.get("FLOW_PROXY_KEY", "").strip():
        print("[КЛЮЧ] Ключ задан переменной FLOW_PROXY_KEY — меняйте его там, "
              "иначе после перезапуска вернётся старый.")
        return
    if custom and (len(custom) < MIN_KEY_LENGTH or any(c.isspace() for c in custom)):
        print(f"[КЛЮЧ] Свой ключ должен быть без пробелов и не короче {MIN_KEY_LENGTH} символов. "
              f"Ключ не изменён.")
        return
    key = custom or secrets.token_urlsafe(24)
    try:
        write_file_atomic(KEY_FILE, key)
    except OSError as e:
        print(f"[КЛЮЧ] Не удалось сохранить {KEY_FILE}: {e}. Ключ не изменён.")
        return
    PROXY_KEY = key
    print(f"[КЛЮЧ] Новый ключ: {key} — сохранён в {os.path.abspath(KEY_FILE)}. "
          f"Старый больше не работает, впишите новый в SillyTavern в поле «API ключ».")


def _console_commands():
    """Читает команды из окна прокси: смена настроек на лету."""
    global thinking_level, two_k_mode
    while True:
        try:
            line = input()
        except (EOFError, OSError):
            return  # нет терминала (pm2, автозапуск) — команд не будет
        # «/высокий» — привычка из чатов, понимаем и со слешем
        raw = line.strip().lstrip("/").split()
        word = " ".join(raw).lower().replace("2к", "2k")
        if not word:
            continue
        mode_word = word[2:].strip() if word.startswith("2k") else word
        if " ".join(raw[:2]).lower() in NEW_KEY_WORDS:
            # Свой ключ берём из исходной строки: регистр в нём важен
            _reset_proxy_key(" ".join(raw[2:]))
        elif word in KEY_WORDS:
            # Только в окне прокси: по сети эту команду не послать, а сидящий
            # за компьютером и так может открыть proxy_key.txt
            source = ("из переменной FLOW_PROXY_KEY" if os.environ.get("FLOW_PROXY_KEY", "").strip()
                      else f"из {os.path.abspath(KEY_FILE)}")
            print(f"[КЛЮЧ] {PROXY_KEY} ({source})" if PROXY_KEY else "[КЛЮЧ] Ключ не задан")
        elif word in THINKING_ALIASES:
            thinking_level = THINKING_ALIASES[word]
            save_settings(thinking=thinking_level)
            print(paint_models(f"[НАСТРОЙКИ] Рассуждения: {thinking_level} (для Nano Banana 2.1 и 3) — сохранено"))
        elif mode_word in TWO_K_ALIASES:
            two_k_mode = TWO_K_ALIASES[mode_word]
            save_settings(nb3_2k=two_k_mode)
            how = "сразу при генерации (дороже)" if two_k_mode == "сразу" else "через апскейл"
            print(paint_models(f"[НАСТРОЙКИ] 2K у Nano Banana 3: {how} — сохранено"))
        else:
            print(paint_models(f"[НАСТРОЙКИ] Не понял. Команды — {CONSOLE_HELP}"))

DEFAULT_RATIO = "3:4"

RATIO_RE = re.compile(r'\b(\d{1,2})\s*[:/]\s*(\d{1,2})\b')


def _map_ratio(w: float, h: float, extended: bool):
    """Подбирает ближайший формат, доступный модели. Возвращает (число, подпись)."""
    if h <= 0:
        return None
    ratios = {**SUPPORTED_RATIOS, **EXTENDED_RATIOS} if extended else SUPPORTED_RATIOS
    value = w / h
    closest = min(ratios, key=lambda k: abs(ratios[k][0] - value))
    asked = f"{int(w)}:{int(h)}"
    label = closest if asked == closest else f"{closest} (ближайший к {asked})"
    return ratios[closest][1], label


def extract_aspect_ratio(req_data: dict, prompt: str, extended: bool = False):
    """
    Определяет формат картинки.

    ВАЖНО: раньше формат искали регуляркой по str(req_data), то есть по всему
    запросу целиком — вместе с base64 референсных картинок. В мегабайтах base64
    почти всегда попадается что-нибудь вроде "/123/456/", и формат брался
    оттуда. Из-за этого при генерации С РЕФЕРЕНСАМИ вместо запрошенного 16:9
    прилетал случайный формат — чаще всего 3:4. Теперь смотрим только на
    явные поля запроса и на текст промпта.
    """
    generation_config = req_data.get("generationConfig") or {}
    image_config = generation_config.get("imageConfig") or {}

    # 1. Явное поле — самый надёжный источник
    for candidate in (
        image_config.get("aspectRatio"), image_config.get("aspect_ratio"),
        generation_config.get("aspectRatio"), generation_config.get("aspect_ratio"),
        req_data.get("aspectRatio"), req_data.get("aspect_ratio"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            m = RATIO_RE.search(candidate)
            if m:
                mapped = _map_ratio(float(m.group(1)), float(m.group(2)), extended)
                if mapped:
                    return mapped[0], f"{mapped[1]} — из поля запроса"

    # 2. Формат, записанный в самом промпте
    if prompt:
        m = RATIO_RE.search(prompt)
        if m:
            mapped = _map_ratio(float(m.group(1)), float(m.group(2)), extended)
            if mapped:
                return mapped[0], f"{mapped[1]} — из текста промпта"

        # 3. Словами
        low = prompt.lower()
        if "landscape" in low or "widescreen" in low or "horizontal" in low:
            return SUPPORTED_RATIOS["16:9"][1], "16:9 — по слову в промпте"
        if "square" in low:
            return SUPPORTED_RATIOS["1:1"][1], "1:1 — по слову в промпте"
        if "portrait" in low or "vertical" in low:
            return SUPPORTED_RATIOS["3:4"][1], "3:4 — по слову в промпте"

    return SUPPORTED_RATIOS[DEFAULT_RATIO][1], f"{DEFAULT_RATIO} — по умолчанию"


def model_key_and_candidates(model: str):
    """
    Внутренние названия моделей Google Flow для модели из SillyTavern.
    Google иногда заменяет модель новой версией и старое имя начинает отвечать
    NOT_FOUND (так NARWHAL заменили на Nano Banana 2.1), поэтому у модели
    бывает несколько кандидатов: пробуем по порядку и запоминаем сработавший.
    """
    m_str = model.lower()
    if "lite" in m_str:
        return "lite", ["HARBOR_SEAL"]  # Nano Banana 2 Lite
    # Только явное «banana 3»: в именах вроде gemini-3-pro-image тройка — не модель
    if re.search(r"banana[\s_-]*3", m_str):
        return "3", ["BELUGA_THINKING_MED"]  # Nano Banana 3 (декабрь 2026)
    if "2" in m_str:
        return "2", ["BELUGA", "NARWHAL"]  # Nano Banana 2.1 / 2
    return "pro", ["GEM_PIX_2"]  # Nano Banana Pro


# Название модели для лога — по ключу из model_key_and_candidates
MODEL_TITLES = {"lite": "Nano Banana 2 Lite", "3": "Nano Banana 3",
                "2": "Nano Banana 2.1", "pro": "Nano Banana Pro"}


def with_explanation(err, explanation: str) -> str:
    """Исходная ошибка и, если она известна, её пояснение — одной строкой для консоли."""
    err = str(err)
    if explanation == err:
        return err
    return f"{err.rstrip('.')}. {explanation}"


def describe_google_error(err_str: str, captcha_source: str | None = None) -> str:
    """
    Человекочитаемая ошибка для SillyTavern.

    Про формулировки. reCAPTCHA у Flow невидимая (Enterprise в score-режиме):
    картинок и чекбокса не существует, страница просто молча выдаёт токен, а
    Google выставляет ему оценку у себя. Решать пользователю нечего, поэтому
    «капча не решилась» — неверная формулировка в любом из случаев ниже.
    Расширение делает ровно то же, что и сам сайт: просит у страницы токен.

    Отсюда три разных исхода, которые раньше сливались в один:

    1. `UNUSUAL_ACTIVITY` — антифрод Google. Токен получен и принят, забракован
       IP, браузер или темп запросов. Ни капча, ни авторизация тут ни при чём.
    2. `reCAPTCHA evaluation failed` без unusual activity — Google не принял
       токен: оценка низкая или протухла сессия страницы.
    3. `CAPTCHA_TIMEOUT` / `CAPTCHA_FAILED` — до Google дело вообще не дошло,
       токен не удалось получить со страницы Labs (вкладка спит на Android).

    UNUSUAL_ACTIVITY проверяется первым, потому что Google часто отдаёт его
    внутри 403 с текстом про reCAPTCHA — и раньше срабатывала ветка про капчу.
    """
    low = err_str.lower()
    from_iframe = bool(captcha_source) and "iframe" in captcha_source

    if "unusual_activity" in low or "unusual activity" in low:
        return ("Google отклонил запрос: подозрительная активность (UNUSUAL_ACTIVITY). "
                "Это антифрод, а не поломка прокси: смените сервер VPN или выключите его, "
                "подождите 10–15 минут и генерируйте реже.")

    if "recaptcha evaluation failed" in low:
        msg = ("Google не принял токен reCAPTCHA. Откройте вкладку "
               "flow.google.com и убедитесь, что вы залогинены.")
        if from_iframe:
            msg += (" Токен выдал скрытый iframe — из настоящей вкладки Flow "
                    "проверка проходит надёжнее.")
        return msg

    if "failed to fetch" in low or "networkerror" in low:
        return ("Браузер оборвал запрос к Google: вкладку Flow увели в фон или пропала сеть "
                "(на телефоне — переключение между приложениями, блокировка экрана, смена "
                "Wi-Fi или VPN). Генерация могла всё же пройти — проверьте проект на "
                "flow.google.com. Пока идёт генерация, не сворачивайте браузер.")
    if "job_deadline" in low:
        return ("Браузер слишком долго готовил запрос (вкладка Flow спала или долго "
                "выдавала токен), и расширение не стало его отправлять — в Google "
                "ничего не ушло. Повторите запрос.")
    if "content_timeout" in low or "fetch_timeout" in low:
        return ("Google не ответил вовремя. Генерация могла всё же пройти — "
                "проверьте проект на flow.google.com, прежде чем повторять.")
    if "recaptcha_needs_reload" in low:
        return ("Вкладка Flow открыта со старой версией расширения. Обновите её (F5) "
                "и повторите запрос.")
    if "captcha_timeout" in low:
        return ("Страница Flow не успела выдать токен reCAPTCHA — вкладка спит. "
                "Попробуйте ещё раз.")
    if "captcha_failed" in low:
        return ("Не удалось получить токен reCAPTCHA со страницы Flow. "
                "Попробуйте ещё раз.")
    if "permission_denied" in low:
        return ("Google не дал доступ (PERMISSION_DENIED). Проверьте, что во "
                "вкладке flow.google.com вы залогинены тем аккаунтом, у которого "
                "есть доступ к Flow.")
    # 429 — только как HTTP-статус ("HTTP 429: ..."), а не любые цифры 429
    # где-нибудь внутри id или страницы ошибки
    if ("resource_exhausted" in low or "public_error_high_traffic" in low
            or re.match(r"\s*http 429\b", low) or "too many requests" in low):
        return "Серверы Google перегружены (слишком много запросов). Подождите немного и повторите."
    if "no_flow_tab" in low:
        return "Нет открытой вкладки Google Flow. Откройте flow.google.com в браузере."
    if "batch_config" in low:
        return ("Расширение ещё не поймало служебные параметры страницы Flow "
                "(bl/f.sid/at). Откройте вкладку flow.google.com, дайте ей "
                "полностью загрузиться, и повторите запрос.")
    if "не подключено" in err_str or "not connected" in low:
        return "Расширение не подключено. Откройте браузер с вкладкой Google Flow."
    if "unauthenticated" in low:
        return ("Google не видит вход в аккаунт (UNAUTHENTICATED). Откройте "
                "flow.google.com, залогиньтесь и обновите вкладку.")
    if "invalid_argument" in low:
        return ("Google не принял запрос (INVALID_ARGUMENT). Если повторяется на "
                "любом промпте — Google поменял формат запроса, прокси нужно обновить.")
    if "not_found" in low:
        return ("Google не нашёл проект, референс или модель (NOT_FOUND). Если вы "
                "удаляли проект на flow.google.com — удалите файл active_project.json "
                "и перезапустите прокси. Если не удаляли — Google мог снять модель, "
                "попробуйте другую или обновите прокси.")

    return err_str


@app.get("/v1/models")
@app.get("/v1beta/models")
async def get_models(request: Request):
    if denied := check_proxy_key(request):
        return denied
    models = [
        {"id": "nano-banana-2.1", "name": "models/nano-banana-2.1", "displayName": "Nano Banana 2.1", "object": "model", "owned_by": "google"},
        {"id": "nano-banana-2-lite", "name": "models/nano-banana-2-lite", "displayName": "Nano Banana 2 Lite", "object": "model", "owned_by": "google"},
        {"id": "nano-banana-3", "name": "models/nano-banana-3", "displayName": "Nano Banana 3", "object": "model", "owned_by": "google"},
    ]
    return {
        "object": "list",
        "data": models,
        "models": models
    }


def _format_duration(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} с"
    return f"{seconds // 60} мин {seconds % 60:02d} с"


@app.post("/v1beta/models/{model}:generateContent")
async def generate_content(model: str, request: Request):
    started = time.monotonic()
    response = await _generate_content(model, request)

    status = response.status_code if isinstance(response, JSONResponse) else 200
    elapsed = _format_duration(time.monotonic() - started)
    if status < 400:
        line, color = f"УСПЕШНО · генерация заняла {elapsed}", "\033[32m"
    else:
        # Ту же причину, что ушла в таверну, пишем и в консоль
        try:
            reason = json.loads(response.body)["error"]["message"]
        except Exception:
            reason = ""
        line = f"ОШИБКА {status}: {reason} (через {elapsed})" if reason else f"ОШИБКА {status} · через {elapsed}"
        color = "\033[31m"
    print(f"{color}{line}\033[0m" if sys.stdout.isatty() else line)
    return response


async def _generate_content(model: str, request: Request):
    if denied := check_proxy_key(request):
        return denied
    prompt = ""
    image_base64_list = []
    image_size_val = None
    model_key, model_candidates = model_key_and_candidates(model)
    native_2k = False  # 2K прямо при генерации (только Nano Banana 3)

    print(f"\n{'='*60}")
    print(paint_models(f"[API] Получен запрос: {MODEL_TITLES[model_key]}"))
    try:
        req_data = await request.json()
        if not isinstance(req_data, dict):
            raise TypeError("тело запроса — не объект")

        # Парсим imageSize (например, "2K")
        if "generationConfig" in req_data and "imageConfig" in req_data["generationConfig"]:
            image_size_val = req_data["generationConfig"]["imageConfig"].get("imageSize")
        native_2k = (image_size_val == "2K" and model_key in NATIVE_2K_MODELS
                     and two_k_mode == "сразу")

        # Сначала достаём промпт и референсы...
        parts = req_data["contents"][0]["parts"]
        for part in parts:
            if not isinstance(part, dict):
                raise TypeError("part — не объект")
            if "text" in part:
                prompt = str(part["text"])
            elif "inlineData" in part:
                data = part["inlineData"]["data"]
                if not isinstance(data, str) or not data:
                    raise TypeError("inlineData.data — не строка")
                image_base64_list.append(data)

        # ...и только потом определяем формат — по полям запроса и тексту
        # промпта, но НИКОГДА не по base64 референсов.
        ratio_enum, format_log = extract_aspect_ratio(
            req_data, prompt, extended=model_key in EXTENDED_RATIO_MODELS)
        thinking_log = f", рассуждения: {thinking_level}" if model_key in ("2", "3") else ""
        print(f"[API] Запрошен размер: {image_size_val or '1K'}, формат: {format_log}{thinking_log}")
        # Подписи для журнала в попапе расширения (в Google не уходят)
        log_meta = {
            "model": MODEL_TITLES[model_key],
            "ratio": format_log.split(" — ")[0],
            "size": "2K" if native_2k else "1K",
            "refs": len(image_base64_list),
        }
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        # Не JSON, пустой contents, part без data и т.п. Раньше часть таких
        # запросов роняла обработчик: голый 500 без строки в консоли.
        print(f"[API] Запрос не в формате Gemini: {type(e).__name__}: {e}")
        return JSONResponse({"error": {"message": "Invalid Gemini format"}}, status_code=400)

    # Ждём расширение до 40 секунд вместо мгновенной ошибки: на Android
    # браузер мог просто уснуть и вот-вот вернётся.
    if not await bridge.wait_online(40):
        return JSONResponse({"error": {"message": "Расширение не подключено к прокси. Откройте браузер с расширением и вкладкой Flow."}}, status_code=500)

    print(f"Промпт: {prompt[:150]}...")

    global active_project_id
    async with project_lock:
        # Проверяем уже под блокировкой: параллельный запрос мог только что создать проект
        if not active_project_id:
            print("[API] Создание нового проекта...")
            create_res = await batch_execute(
                RPC_CREATE_PROJECT,
                ["projects/*", [None, ["SillyTavern Auto"]], [None, 22]],
                source_path="/",
            )
            if create_res.get("error"):
                print(f"[API] Ошибка создания проекта: {create_res['error']}")
                user_msg = describe_google_error(str(create_res['error']))
                return JSONResponse({"error": {"message": user_msg}}, status_code=500)

            try:
                active_project_id = create_res["result"][0]
            except Exception as e:
                print(f"[API] Ошибка парсинга проекта: {e}, ответ: {str(create_res)[:300]}")
                return JSONResponse({"error": {"message": "Failed to create project"}}, status_code=500)

            print(f"[API] Проект создан! ID: {active_project_id}")
            # Плитка и загруженные референсы принадлежали старому проекту
            forget_references()

    # Модель уже выбрана в начале (model_key_and_candidates): сначала пробуем
    # внутреннее имя, которое сработало в прошлый раз
    if working_models.get(model_key) in model_candidates:
        preferred = working_models[model_key]
        model_candidates = [preferred] + [m for m in model_candidates if m != preferred]

    # clientContext в новом протоколе — позиционный массив вместо именованных
    # полей: [null, tool=22(PINHOLE), null, null, null, projectId, null, null,
    #         null, null, [recaptchaToken, applicationType=1(WEB)]]
    # Плейсхолдер токена капчи подставляет расширение — сам токен через
    # background.js в main.py никогда не попадает.
    client_ctx = [None, 22, None, None, None, active_project_id, None, None, None, None, [CAPTCHA_PLACEHOLDER, 1]]

    for model_idx, internal_model in enumerate(model_candidates):
        for attempt in range(2):
            # Референсы (консистентность персонажей): уже загруженные в проект
            # берутся из кэша, новые — загружаются
            # Если хоть один не загрузился — не генерируем: таверна получила бы
            # картинку без персонажа и не узнала бы почему.
            try:
                async with project_lock:
                    character_media_ids, used_cache = await resolve_references(image_base64_list)
            except ReferenceUploadError as e:
                return JSONResponse({"error": {"message": str(e), "code": 500}}, status_code=500)

            seed = random.randint(100_000_000, 999_999_999)
            # Третья позиция request_item — референсы: [[mediaId, null, null, null, 1], ...] или null
            image_inputs = [[mid, None, None, None, 1] for mid in character_media_ids] or None
            request_item = [None, None, image_inputs, seed, ratio_enum, internal_model, None, client_ctx, [[[prompt]]], None, None, None,
                             str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()]
            if internal_model in THINKING_MODELS:
                # Уровень рассуждений. У тройки за ним ещё [null, null, размер]:
                # Средний+1K -> [3,_,_,1], Низкий+2K -> [2,_,_,2] — 2K она
                # рисует сразу, без апскейла. У 2.1 только уровень: Высокий -> [4].
                request_item.append(THINKING_LEVELS[thinking_level])
                if model_key == "3":
                    request_item += [None, None, 2 if native_2k else 1]
            gen_args = [None, [request_item], 1, client_ctx, [str(uuid.uuid4()).upper()]]

            print("[API] Отправляем промпт на генерацию...")
            gen_res = await batch_execute(
                RPC_GENERATE_IMAGE,
                gen_args,
                source_path=f"/project/{active_project_id}",
                captcha_action="IMAGE_GENERATION",
                meta=log_meta,
            )

            # Сохранённые референсы могли пропасть (плитку с ними удалили вручную).
            # Google тогда отклоняет запрос, ничего не генерируя, — забываем кэш и
            # пробуем один раз со свежей загрузкой. Антифрод и капчу так не
            # повторяем: лишний запрос только ухудшит дело.
            err = str(gen_res.get("error") or "")
            if gen_res.get("rpc_code") == 5 and model_idx < len(model_candidates) - 1:
                break  # скорее всего, модель снята — сначала пробуем следующую, а не перезагружаем референсы
            stale_refs = (gen_res.get("status") == 400 or gen_res.get("rpc_code") in (3, 5)
                          or "разобрать ответ" in err) and not any(
                s in err.lower() for s in ("unusual", "recaptcha", "captcha", "permission"))
            if used_cache and attempt == 0 and stale_refs:
                print("[API] Google не принял сохранённые референсы — загружаем их заново")
                forget_references()
                continue
            break

        if gen_res.get("rpc_code") == 5 and model_idx < len(model_candidates) - 1:
            print("[API] Новая версия модели не найдена — пробуем предыдущую")
            continue
        break

    if not gen_res.get("error"):
        working_models[model_key] = internal_model

    if gen_res.get("error"):
        err = gen_res["error"]
        src = gen_res.get("captchaSource")
        user_msg = describe_google_error(str(err), src)
        if model_key == "pro" and "permission_denied" in str(err).lower():
            # Декабрь 2026: Pro пропала из меню Flow, генерация в ней отвечает
            # PERMISSION_DENIED, хотя другие модели работают — дело не во входе
            user_msg = ("Nano Banana Pro во Flow больше недоступна. "
                        "Выберите в sillyimages Nano Banana 3, 2.1 или 2 Lite.")
        print(paint_models(f"[API] Ошибка генерации: {with_explanation(err, user_msg)}"))
        if src:
            print(f"[API] Токен reCAPTCHA выдал: {src}")
        return JSONResponse({"error": {"message": user_msg, "code": 500}}, status_code=500)

    result = gen_res.get("result")
    # До декабря 2026 ссылка была вида flow-content.google/image/<mediaId>.
    # Теперь Flow отдаёт подписанную ссылку lh3.googleusercontent.com/asb/...,
    # а mediaId — первым элементом записи о картинке. Понимаем оба варианта.
    image_url = (_find_string_containing(result, "flow-content.google/image/")
                 or _find_string_containing(result, "googleusercontent.com/"))
    if not image_url:
        print(f"[API-DEBUG] Картинка не найдена в ответе: {json.dumps(result, ensure_ascii=False)[:500]}")
        return JSONResponse({"error": {"message": "Картинка не вернулась. Возможно, промпт заблокирован фильтром."}}, status_code=500)

    if "/image/" in image_url:
        gen_media_id = image_url.split("/image/", 1)[1].split("?", 1)[0]
    else:
        try:
            gen_media_id = result[0][0][0]
        except Exception:
            gen_media_id = None

    # Если просят 2K — делаем второй запрос на апскейл. Апскейл возвращает
    # картинку сразу как base64 в самом ответе, без отдельного скачивания.
    image_log = "[API] Картинка: получена"
    if native_2k:
        image_log = "[API] Картинка: получена сразу в 2K"
    elif image_size_val == "2K" and isinstance(gen_media_id, str) and gen_media_id:
        # Пауза перед апскейлом (имитация живого пользователя)
        await asyncio.sleep(random.uniform(1.5, 3.0))
        print(f"{image_log} · апскейл 2K...", end="", flush=True)
        upscale_ctx = [None, 22, None, None, None, None, None, None, None, None, [CAPTCHA_PLACEHOLDER, 1]]
        upscale_res = await batch_execute(
            RPC_UPSCALE_IMAGE,
            [gen_media_id, 1, upscale_ctx],
            source_path=f"/project/{active_project_id}",
            captcha_action="IMAGE_GENERATION",
            meta={**log_meta, "size": "2K"},
        )
        upscale_b64 = None
        if upscale_res.get("error"):
            failure = f"апскейл не удался ({upscale_res['error']})"
        else:
            try:
                upscale_b64 = upscale_res["result"][1]
                failure = "апскейл без картинки"
            except Exception as e:
                failure = f"ответ апскейла не разобрался ({e})"
        if isinstance(upscale_b64, str) and upscale_b64:
            print(f"\r{image_log} · апскейл 2K · отправлена в SillyTavern")
            return {
                "candidates": [{
                    "content": {
                        "parts": [{"inlineData": {"mimeType": sniff_image_mime(upscale_b64), "data": upscale_b64}}],
                        "role": "model"
                    }
                }]
            }
        # Апскейл не вышел — отдаём базовую картинку
        print(f"\r{image_log} · {failure}")
        image_log = "[API] Картинка: в 1K"

    print(f"{image_log} · скачивается...", end="", flush=True)
    mime = "image/jpeg"
    try:
        if "googleusercontent.com/" in image_url:
            # Новые ссылки открываются только со входом в аккаунт Google —
            # скачивает расширение. Без суффикса Google отдаёт превью 512 px,
            # =s0 — исходный размер.
            # =s0-d — исходный файл без пережатия; если Google его не отдаст,
            # берём =s0 (тот же размер, но пережатый JPEG).
            base_url = image_url.split("=", 1)[0] if "=" in image_url.rsplit("/", 1)[-1] else image_url
            for suffix in ("=s0-d", "=s0"):
                res = await send_to_extension("fetch_image", {"url": base_url + suffix}, timeout=90)
                if not res.get("error") or "UNKNOWN_METHOD" in str(res["error"]):
                    break
            if not res.get("error"):
                kind = "исходник" if suffix == "=s0-d" else "пережатая копия"
                size_kb = len(res.get("data") or "") * 3 // 4 // 1024
                image_log += f" ({kind}, {res.get('mime') or '?'}, {size_kb} КБ)"
            if res.get("error"):
                err = str(res["error"])
                if "UNKNOWN_METHOD" in err:
                    err = "расширение старой версии, перезагрузите его в chrome://extensions"
                raise RuntimeError(err)
            enc = res.get("data") or ""
            mime = res.get("mime") or mime
            if not enc:
                raise RuntimeError("расширение вернуло пустую картинку")
        else:
            def _download(u):
                req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=60) as response:
                    return response.read()

            img_data = await asyncio.to_thread(_download, image_url)
            enc = base64.b64encode(img_data).decode('utf-8')
            mime = sniff_image_mime(enc)
        print(f"\r{image_log} · скачана · отправлена в SillyTavern")
        return {
            "candidates": [{
                "content": {
                    "parts": [{"inlineData": {"mimeType": mime, "data": enc}}],
                    "role": "model"
                }
            }]
        }
    except Exception as e:
        # Раньше здесь таверне уходила ссылка текстом со статусом «успех». Новые
        # ссылки без входа в аккаунт не открываются — честнее вернуть ошибку.
        print(f"\r{image_log} · не скачалась ({e})")
        reason = str(e)
        if "IMAGE_HTTP_401" in reason or "IMAGE_HTTP_403" in reason:
            reason = "Google не пустил — проверьте вход в аккаунт на flow.google.com"
        elif "IMAGE_HTTP_" in reason:
            reason = f"Google ответил ошибкой {reason.split('IMAGE_HTTP_', 1)[1][:3]}"
        elif "IMAGE_TIMEOUT" in reason or "Таймаут" in reason:
            reason = "Google слишком долго отдавал файл"
        elif "IMAGE_NOT_IMAGE" in reason:
            reason = "вместо картинки пришла страница — вероятно, нет входа в аккаунт Google"
        user_msg = (f"Картинка сгенерирована, но не скачалась ({reason}). "
                    "Она есть в проекте на flow.google.com — повторять генерацию не обязательно.")
        return JSONResponse({"error": {"message": user_msg, "code": 502}}, status_code=502)

if __name__ == "__main__":
    import uvicorn

    if not PROXY_KEY:
        PROXY_KEY = ask_proxy_key()
    if not PROXY_KEY:
        # Без терминала (pm2, автозапуск) спросить некого. Работать без пароля
        # нельзя — любой сайт в браузере генерировал бы на вашем аккаунте, —
        # поэтому создаём случайный ключ сами. В консоль (и логи pm2) его не пишем.
        PROXY_KEY = secrets.token_urlsafe(24)
        write_file_atomic(KEY_FILE, PROXY_KEY)
        print(f"[КЛЮЧ] Ключ доступа сгенерирован и сохранён в {os.path.abspath(KEY_FILE)} — "
              f"впишите его в SillyTavern в поле «API ключ».")
    elif len(PROXY_KEY) < MIN_KEY_LENGTH:
        print(f"[КЛЮЧ] Ключ короче {MIN_KEY_LENGTH} символов — его легко подобрать, лучше сменить "
              f"(команда «новый ключ» в этом окне).")
        if LAN_MODE:
            # В сети ключ — единственная защита, а попытки ничем не ограничены:
            # короткий соседи по Wi-Fi подберут перебором
            LAN_MODE = False
            print(f"[СЕТЬ] Домашняя сеть НЕ включена: с ключом короче {MIN_KEY_LENGTH} символов "
                  f"открывать прокси в сеть опасно. Смените ключ командой «новый ключ» "
                  f"и перезапустите с --lan. Пока прокси работает только на этом компьютере.")

    if sys.stdin.isatty():
        import threading
        threading.Thread(target=_console_commands, daemon=True).start()
        print(paint_models(f"[НАСТРОЙКИ] Рассуждения (Nano Banana 2.1 и 3): {thinking_level}; "
                           f"2K у Nano Banana 3: {two_k_mode}"))
        print(paint_models(f"[НАСТРОЙКИ] Сменить — введите в этом окне: {CONSOLE_HELP}"))
    print(f"[СЕРВЕР] Слушаем http://127.0.0.1:{LAN_PORT} — ждём расширение...")
    if LAN_MODE:
        addrs = lan_addresses()
        if addrs:
            print("[СЕТЬ] Домашняя сеть включена. В sillyimages на телефоне впишите адрес "
                  "(подойдёт тот, что от вашего Wi-Fi, обычно 192.168.…):")
            for a in addrs:
                print(f"[СЕТЬ]   http://{a}:{LAN_PORT}")
        else:
            print("[СЕТЬ] Домашняя сеть включена, но адрес компьютера в сети не нашёлся — "
                  "посмотрите его командой ipconfig (IPv4-адрес).")
        print("[СЕТЬ] Если Windows спросит про доступ к сети — разрешите для частных сетей.")
    uvicorn.run(
        app,
        # Обычно — только это устройство: и расширение, и SillyTavern (даже на
        # чужом сервере — запросы sillyimages идут из браузера) ходят сюда
        # локально. С --lan — ещё и с телефона в той же сети (по ключу).
        host="0.0.0.0" if LAN_MODE else "127.0.0.1",
        port=LAN_PORT,
        # keep-alive должен переживать 25-секундный long-poll расширения
        timeout_keep_alive=75,
    )
