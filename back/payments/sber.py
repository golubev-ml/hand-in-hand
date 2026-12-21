"""HIH-9: адаптер универсального платёжного шлюза Сбербанка (SberBank ecomm).

Контур по умолчанию — тестовый:  https://ecomtest.sberbank.ru/ecomm/gw/partner/api/v1/
Боевой:                            https://epay.sberbank.ru/ecomm/gw/partner/api/v1/
Переключается одной переменной SBER_BASE_URL (она же подменяется моком в тестах).

Соглашения, заложенные в ТЗ и здесь:
  * сумма в register.do — в КОПЕЙКАХ, orderNumber = внутренний id заказа;
  * статус оплаты решает ТОЛЬКО getOrderStatus.do, а не данные из браузера;
  * учётные данные берутся из таблицы settings (админка), env — только фолбэк;
  * каждый запрос/ответ шлюза уходит в таблицу Log, секреты маскируются.

Перед боевым включением флага «Оплата включена» подтвердить с инженером интеграции
Сбера (каркас правильный, правки — несколько строк/значений env):
  1. точные имена атрибутов способов оплаты в jsonParams — переопределяются через
     SBER_METHOD_ATTRS_JSON без правки кода;
  2. куда кладётся номер терминала (sber_terminal сейчас только хранится и
     показывается в админке, в шлюз не отправляется);
   3. нужен ли контроль подписи ответов по «key ID» + ключу (sber_key_id хранится,
      подпись сейчас не проверяется: статус заказа решается только по
      getOrderStatus.do на сервере, поэтому подпись браузера не влияет на оплату).
"""
import json
import os
import re
import ssl
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import certifi
import httpx

import settings_store

TEST_BASE_URL = "https://ecomtest.sberbank.ru/ecomm/gw/partner/api/v1/"
PROD_BASE_URL = "https://epay.sberbank.ru/ecomm/gw/partner/api/v1/"
PASSWORD_RESET_HELP_URL = "https://www.sberbank.ru/help/business/sbbol/acquiring/work/100667"
RUSSIAN_TRUSTED_ROOT_CA = Path(__file__).resolve().parents[1] / "certs" / "russian_trusted_root_ca.pem"

CURRENCY_RUB = 643
TIMEOUT_SECONDS = float(os.getenv("SBER_TIMEOUT_SECONDS", "15"))
RETRIES = int(os.getenv("SBER_RETRIES", "3"))


def verify_ssl():
    """Куда httpx смотреть на сертификат шлюза.

    true (по умолчанию) — системный bundle; false — только для тестового контура;
    SBER_CA_BUNDLE=/path/ca.pem — свой bundle (например, корневой сертификат,
    который требует Сбер на бою, если его нет в системном хранилище контейнера).
    """
    raw = os.getenv("SBER_VERIFY_SSL", "true").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    bundle = os.getenv("SBER_CA_BUNDLE", "").strip()
    if bundle and os.path.exists(bundle):
        return bundle
    return True


def contour() -> str:
    """'prod' | 'test' | 'custom' — по хосту базового URL."""
    host = urlparse(base_url()).hostname or ""
    if host.startswith(("securepay.", "epay.")):
        return "prod"
    if host.startswith("ecomtest."):
        return "test"
    return "custom"

# Способы оплаты, которые умеем регистрировать (WEB-канал).
METHODS = ("card", "sbp", "sberpay", "mirpay")

# Атрибуты register.do по способам оплаты. Для SberPay блок
# jsonParams.sberbankOnlineAttributes ОБЯЗАТЕЛЕН по требованиям шлюза.
DEFAULT_METHOD_ATTRS = {
    "card": {},
    # Актуальный e-commerce API ждёт параметры СБП непосредственно в jsonParams.
    "sbp": {"jsonParams": {"qrType": "DYNAMIC_QR_SBP", "sbp.scenario": "C2B"}},
    "mirpay": {"jsonParams": {"mirPayAttributes": {"mirpay.enabled": "true"}}},
    "sberpay": {"jsonParams": {"sberbankOnlineAttributes": {"sberpay.enabled": "true"}}},
}

# Поля, которые никогда не должны попасть в лог или ответ наружу.
SECRET_FIELD = re.compile(r"(password|secret|token|authorization|key)", re.I)

# Точка подмены транспорта в тестах: sber._transport = httpx.MockTransport(handler)
_transport = None


class SberError(Exception):
    """Ошибка шлюза или транспорта. endpoint/code — для разбора вызывающим кодом.

    tls=True — не прошёл контроль сертификата: это не «неверный пароль», и чинится
    установкой корневого сертификата, а не перебором учётных данных.
    """

    def __init__(self, message, code=None, endpoint=None, status=None, tls=False):
        super().__init__(message)
        self.code = code
        self.endpoint = endpoint
        self.status = status
        self.tls = tls


# ─── конфигурация и учётные данные ────────────────────────────────────────────

def base_url() -> str:
    """Базовый URL шлюза.

    Читаем и SBER_BASE_URL (наше штатное имя), и SBER_API_URL — в документации Сбера
    и в чужих .env чаще встречается второе; молча его игнорировать означало бы
    уходить на тестовый контур, думая, что выбран боевой.
    """
    return (os.getenv("SBER_BASE_URL") or os.getenv("SBER_API_URL") or TEST_BASE_URL).strip()


def credentials(db=None) -> dict:
    return settings_store.credentials(db)


def is_configured(db=None) -> bool:
    return settings_store.is_configured(db)


def describe(db=None, creds=None) -> str:
    """Контекст запроса для лога и админки: куда идём и под кем. Пароля здесь нет."""
    creds = creds or credentials(db)
    verify = verify_ssl()
    verify_note = ("false — только для тестового контура" if verify is False
                   else f"свой bundle: {verify}" if isinstance(verify, str) else "системный bundle")
    src = settings_store.sources(db)
    return (f"contour={contour()} endpoint={base_url()} userName={creds['user_name'] or '—'} "
            f"merchantLogin={creds['merchant_login'] or '—'} terminal={creds['terminal'] or '—'} "
            f"keyId={creds['key_id'] or '—'} verify_ssl={verify_note} "
            f"userName из={src.get('sber_user_name', '?')} password из={src.get('sber_password', '?')}")


# Признаки того, что шлюз ругается именно на учётные данные (а не на несуществующий заказ).
AUTH_HINTS = ("парол", "password", "аутент", "не авториз", "unauthoriz",
              "incorrect", "invalid user", "неверн")
AUTH_ERROR_CODES = {"FAIL_PASSWORD"}
ACCESS_HINTS = ("доступ запрещ", "access denied", "forbidden")
ORDER_NOT_FOUND_HINTS = ("заказ не найден", "заказ с таким номером не найден", "order not found")


def is_auth_error(code="", message="") -> bool:
    """Ошибка относится к учётке, даже если шлюз не прислал понятный текст."""
    normalized_code = str(code or "").strip().upper()
    normalized_message = str(message or "").lower()
    return normalized_code in AUTH_ERROR_CODES or any(h in normalized_message for h in AUTH_HINTS)


def has_hint(message="", hints=()) -> bool:
    normalized_message = str(message or "").lower()
    return any(h in normalized_message for h in hints)


def diagnose(db=None) -> dict:
    """Проверка доступа к шлюзу БЕЗ создания платежа.

    Дёргаем актуальный getOrderStatusExtended.do через POST JSON с заведомо
    несуществующим UUID. Доступ подтверждаем только явным «заказ не найден» или
    успешным ответом; произвольная системная ошибка больше не считается успехом.
    """
    creds = credentials(db)
    info = {
        "contour": contour(), "base_url": base_url(), "context": describe(db, creds),
        "configured": bool(creds["user_name"] and creds["password"]),
        "ok": False, "kind": "", "detail": "", "warnings": settings_store.warnings(db),
    }
    if not info["configured"]:
        info.update(kind="no_credentials", detail="userName или password не заданы ни в БД, ни в env")
        return info

    probe = str(uuid.uuid4())
    try:
        data = call("getOrderStatusExtended.do", {"orderId": probe}, db=db, no_retry=True)
    except SberError as exc:
        text = str(exc).lower()
        info["detail"] = str(exc)[:500]
        info["kind"] = ("tls" if exc.tls
                        else "auth" if any(h in text for h in AUTH_HINTS)
                        else "access" if any(h in text for h in ACCESS_HINTS)
                        else "transport")
        return info

    err = biz_error(data, "getOrderStatus.do")
    code = (err or {}).get("code", "")
    message = (err or {}).get("message", "")
    info["errorCode"] = code
    info["detail"] = f"errorCode={code or '—'} {message or 'без сообщения'}"[:500]
    if not err:
        info.update(ok=True, kind="answered", detail="шлюз ответил без ошибки — доступ есть")
    elif is_auth_error(code, message):
        info["kind"] = "auth"
        info["detail"] += " — шлюз отклонил userName или пароль этого контура"
        info["help_url"] = PASSWORD_RESET_HELP_URL
    elif has_hint(message, ACCESS_HINTS):
        info["kind"] = "access"
        info["detail"] += " — шлюз запретил операцию; проверьте активацию и права боевого API-логина"
    elif has_hint(message, ORDER_NOT_FOUND_HINTS):
        info.update(ok=True, kind="answered",
                    detail=info["detail"] + " — учётные данные приняты, служебный заказ ожидаемо не найден")
    else:
        info.update(kind="gateway_error",
                    detail=info["detail"] + " — ответ шлюза не подтверждает доступ по учётной записи")
    return info


def method_attributes(method: str) -> dict:
    """Атрибуты способа оплаты; переопределяются env SBER_METHOD_ATTRS_JSON без релиза."""
    table = dict(DEFAULT_METHOD_ATTRS)
    raw = os.getenv("SBER_METHOD_ATTRS_JSON")
    if raw:
        try:
            for key, value in json.loads(raw).items():
                table[key] = value
        except (ValueError, AttributeError):
            pass  # не разобрали — работаем на дефолтах
    attrs = dict(table.get(method) or {})
    if method == "sberpay" and "jsonParams" not in attrs:
        # страховка от пустого переопределения: обязательный блок не должен пропасть
        attrs = dict(DEFAULT_METHOD_ATTRS["sberpay"])
    return attrs


# ─── маскирование и логирование ───────────────────────────────────────────────

def redact(value):
    """Рекурсивно заменяет секретные поля на *** — для Лога и любых ответов наружу."""
    if isinstance(value, dict):
        return {k: ("***" if SECRET_FIELD.search(str(k)) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def dump_for_log(payload) -> str:
    return json.dumps(redact(payload), ensure_ascii=False, default=str)[:2000]


def log_exchange(text: str, url: str, request: str, response: str) -> None:
    """Пишет обмен с шлюзом в таблицу Log. Не бросает исключений — лог не должен ронять оплату."""
    try:
        from database import SessionLocal
        from models import Log

        db = SessionLocal()
        try:
            db.add(Log(text=text[:500], url=url[:500], request=request, response=response))
            db.commit()
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001 — только в stdout, секретов тут нет
        print(f">>> sber: не удалось записать в Log: {exc}")


# ─── транспорт ────────────────────────────────────────────────────────────────

def _client() -> httpx.Client:
    if _transport is not None:
        return httpx.Client(transport=_transport, timeout=TIMEOUT_SECONDS)
    verify = verify_ssl()
    if verify is False:
        return httpx.Client(timeout=TIMEOUT_SECONDS, verify=False)
    context = ssl.create_default_context(cafile=certifi.where())
    if isinstance(verify, str):
        context.load_verify_locations(cafile=verify)
    if RUSSIAN_TRUSTED_ROOT_CA.exists():
        context.load_verify_locations(cafile=RUSSIAN_TRUSTED_ROOT_CA)
    return httpx.Client(timeout=TIMEOUT_SECONDS, verify=context)


TLS_MARKERS = ("certificate verify failed", "unable to get local issuer certificate",
               "cert_verify_failed", "sslcertverificationerror", "certificate_expired",
               "self signed certificate", "ssl certificate")


def tls_details(exc: BaseException) -> str:
    """Текст ошибки всей цепочки причин (OpenSSL ругательство живёт в __cause__/context)."""
    parts, seen = [], 0
    while exc is not None and seen < 6:
        parts.append(f"{type(exc).__name__}: {exc}")
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return " <- ".join(parts)


def looks_like_tls_failure(exc: BaseException) -> bool:
    return any(marker in tls_details(exc).lower() for marker in TLS_MARKERS)


def tls_error(endpoint: str, exc: BaseException) -> SberError:
    return SberError(
        f"{endpoint}: TLS-рукопожатие не прошло ({tls_details(exc)[:300]}). "
        "Обычно это значит, что в контейнере api нет корневого сертификата, которым выдан "
        "сертификат шлюза. Варианты: положить корневой сертификат в образ "
        "(deploy/certs + update-ca-certificates), указать файл через SBER_CA_BUNDLE, "
        "либо отключить проверку ТОЛЬКО на тестовом контуре (SBER_VERIFY_SSL=false).",
        endpoint=endpoint, tls=True,
    )


def _decode(data: bytes, endpoint: str):
    if not data:
        return {}
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {
            "errorCode": "PARSE",
            "errorMessage": f"{endpoint}: ответ не JSON",
            "_raw": data[:400].decode("utf-8", errors="ignore"),
        }


def _request(client, http_method: str, url: str, body: dict, endpoint: str, no_retry: bool):
    """GET/POST с ретраями только на безопасные сбои (сеть/5xx/408/429)."""
    attempts = 0
    while True:
        try:
            if http_method == "GET":
                resp = client.get(url, params=body)
            else:
                resp = client.post(url, json=body)
        except httpx.RequestError as exc:
            # Сертификат сам собой не появится: ретраить бессмысленно, а 3 повтора
            # превращают диагностику в минуту молчания.
            if looks_like_tls_failure(exc):
                raise tls_error(endpoint, exc) from exc
            if not no_retry and attempts < RETRIES:
                attempts += 1
                time.sleep(min(0.5 * 2 ** attempts, 4))
                continue
            raise SberError(f"{endpoint}: сетевая ошибка {type(exc).__name__}: {exc}",
                            endpoint=endpoint) from exc

        if resp.status_code in (408, 429) or resp.status_code >= 500:
            if not no_retry and attempts < RETRIES:
                attempts += 1
                time.sleep(min(0.5 * 2 ** attempts, 4))
                continue
            raise SberError(
                f"{endpoint}: HTTP {resp.status_code}",
                endpoint=endpoint, status=resp.status_code,
            )
        return resp


def call(endpoint: str, payload: dict, db=None, http_method: str = "POST", no_retry: bool = False) -> dict:
    """Единственная точка выхода наружу: подставляет учётку, логирует с маскированием."""
    creds = credentials(db)
    body = {"userName": creds["user_name"], "password": creds["password"]}
    body.update(payload)

    url = f"{base_url()}{endpoint}"
    safe_request = dump_for_log(body)
    started = time.monotonic()
    context = describe(db, creds)

    try:
        with _client() as client:
            resp = _request(client, http_method, url, body, endpoint, no_retry)
    except SberError as exc:
        # Неудачу тоже пишем в Log: иначе «оплата не работает» невозможно разобрать
        # по истории, и остаётся только воспроизводить вслепую.
        log_exchange(
            text=f"SBER {exc.endpoint or endpoint} → СБОЙ {type(exc).__name__}",
            url=url,
            request=context,
            response=str(exc)[:2000],
        )
        raise

    data = _decode(resp.content, endpoint)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    log_exchange(
        text=f"SBER {endpoint} → HTTP {resp.status_code} ({elapsed_ms} мс)",
        url=url,
        request=f"{context} || body={safe_request}",
        response=dump_for_log(data),
    )
    return data


def biz_error(data: dict, endpoint: str):
    """errorCode шлюза: «нет ошибки» = отсутствует|null|''|'0' (Сбер присылает его по-разному)."""
    code = data.get("errorCode")
    if code in (None, "", 0, "0"):
        return None
    return {"code": str(code), "message": str(data.get("errorMessage") or f"{endpoint}: errorCode {code}")}


# ─── методы API ───────────────────────────────────────────────────────────────

def to_kopecks(amount_rub) -> int:
    try:
        kop = int(round(float(amount_rub) * 100))
    except (TypeError, ValueError):
        raise SberError(f"Некорректная сумма: {amount_rub!r}") from None
    if kop <= 0:
        raise SberError("Сумма заказа должна быть больше нуля")
    return kop


def create_payment(order_number, amount_rub, method: str = "card", db=None,
                   return_url: str | None = None, fail_url: str | None = None,
                   description: str = "") -> dict:
    """register.do: регистрирует платёж, возвращает order_id шлюза и url платёжной формы."""
    if str(method).lower() not in METHODS:
        raise SberError(f"Неизвестный способ оплаты: {method}")
    order_number = str(order_number)
    if not order_number:
        raise SberError("orderNumber обязателен")

    base = os.getenv("BASE_URL", "https://hand-in-hand.ru").rstrip("/")
    payload = {
        "orderNumber": order_number,
        "amount": to_kopecks(amount_rub),
        "returnUrl": return_url or f"{base}/payment/return",
        "features": "FORCE_SSL",
        "description": (description or "Оплата рисунков").replace("—", "-").replace("«", "").replace("»", "")[:60],
    }
    payload.update(method_attributes(str(method).lower()))

    data = call("register.do", payload, db=db)
    err = biz_error(data, "register.do")
    if err:
        # 115 — «заказ с таким номером уже зарегистрирован»: это повтор, а не сбой.
        if err["code"] != "115" and "уже зарегистрир" not in err["message"].lower():
            raise SberError(err["message"], code=err["code"], endpoint="register.do")

    form_url = data.get("formUrl") or data.get("pageViewUrl") or ""
    if not form_url:
        raise SberError("Шлюз не вернул ссылку на платёжную форму", endpoint="register.do")
    return {"order_id": data.get("orderId"), "payment_url": form_url, "raw": data}


def map_status(order_status) -> str:
    """orderStatus шлюза → статус заказа. paid — только значение 2 (по ТЗ).

    Числовые коды — основная контракта; строковые синонимы поддерживаются на случай,
    если шлюз в конкретной версии отдаёт человекочитаемый статус.
    """
    s = str(order_status if order_status is not None else "").strip()
    code = s.split(".")[0] if re.fullmatch(r"-?\d+(\.\d+)?", s) else s.upper()
    if code == "2":
        return "paid"
    if code in ("3", "4", "5") or code in ("CANCELED", "CANCELLED", "ABORTED", "FAILED",
                                            "DECLINED", "REVERSED", "REFUNDED"):
        return "failed"
    # 0/6, известные «в процессе» и любой незнакомый код — консервативно: не paid.
    return "pending"


def get_status(order_id, db=None) -> dict:
    """Подтверждает оплату через JSON-метод getOrderStatusExtended.do.

    Для текущего API Сбера нужен ``orderId`` — UUID, полученный в ``register.do``
    и возвращаемый платёжной формой как ``mdOrder``. Числовой ``orderNumber``
    оставлен как безопасный запасной вариант для заказов, созданных до этого поля.
    """
    value = str(order_id)
    key = "orderId" if re.fullmatch(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", value) else "orderNumber"
    data = call("getOrderStatusExtended.do", {key: value}, db=db)
    err = biz_error(data, "getOrderStatusExtended.do")
    if err:
        raise SberError(err["message"], code=err["code"], endpoint="getOrderStatusExtended.do")
    return {
        "status": map_status(data.get("orderStatus")),
        "order_status": data.get("orderStatus"),
        "order_id": data.get("orderId"),
        "order_number": data.get("orderNumber"),
        "amount": data.get("amount"),
        "raw": data,
    }


def refund(order_number, amount_rub, new_order_number=None, db=None) -> dict:
    """refund.do — возврат. Без ретраев: повтор мог бы задвоить возврат."""
    payload = {
        "orderNumber": str(order_number),
        "newOrderNumber": str(new_order_number or f"R{order_number}"),
        "amount": to_kopecks(amount_rub),
        "currencyCode": str(CURRENCY_RUB),
    }
    data = call("refund.do", payload, db=db, no_retry=True)
    err = biz_error(data, "refund.do")
    if err:
        raise SberError(err["message"], code=err["code"], endpoint="refund.do")
    return data
