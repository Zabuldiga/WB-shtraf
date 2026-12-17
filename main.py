import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession

WB_URL = "https://seller-analytics-api.wildberries.ru/api/analytics/v1/measurement-penalties"
SHEET_ID = "16ktHKrPpbN3uUD0jq1ET-Zr-NLkbn4OyCDPShKLuktY"
SHEET_GID = 201209414
PAGE_LIMIT = 1000
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def log(message):
    print(message, flush=True)


def get_stores():
    raw = os.environ.get("WB_STORES_JSON", "").strip()
    if not raw:
        raise RuntimeError("Не задан GitHub Secret WB_STORES_JSON")
    data = json.loads(raw)
    stores = data.get("stores") if isinstance(data, dict) else data
    if not isinstance(stores, list) or len(stores) != 5:
        raise RuntimeError("WB_STORES_JSON должен содержать ровно 5 магазинов в массиве stores")
    result = []
    for i, store in enumerate(stores, 1):
        name = str(store.get("name", f"Магазин {i}")).strip()
        token = str(store.get("token", "")).strip()
        if not token:
            raise RuntimeError(f"У магазина «{name}» не заполнено поле token")
        result.append({"name": name, "token": token})
    return result


def month_window():
    # Последние 30 дней, включая текущий момент. WB accepts RFC3339 timestamps.
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=30)
    return start, end


def wb_get_all(store, start, end):
    headers = {"Authorization": store["token"]}
    params = {
        "dateFrom": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "dateTo": end.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "limit": PAGE_LIMIT,
        "offset": 0,
    }
    collected = []
    while True:
        response = requests.get(WB_URL, headers=headers, params=params, timeout=90)
        if response.status_code == 401:
            raise RuntimeError("401: токен не принят — проверьте API-токен и категорию «Аналитика»")
        if response.status_code == 403:
            raise RuntimeError("403: у токена нет доступа к отчёту")
        if response.status_code == 402:
            raise RuntimeError("402: Wildberries сообщил о необходимости оплаты")
        if response.status_code == 429:
            raise RuntimeError("429: превышен лимит запросов Wildberries")
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") or {}
        reports = data.get("reports") or []
        total = int(data.get("total") or 0)
        if not isinstance(reports, list):
            raise RuntimeError("Неожиданный формат ответа WB: data.reports не является списком")
        collected.extend(reports)
        log(f"  {store['name']}: загружено {len(collected)} из {total or len(collected)}")
        if not reports or len(collected) >= total or len(reports) < PAGE_LIMIT:
            break
        params["offset"] += len(reports)
        # WB limit for this endpoint: 1 request/minute per seller profile.
        log(f"  {store['name']}: достигнут лимит страницы; ожидание 60 секунд")
        time.sleep(60)
    return collected


def google_session():
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        raise RuntimeError("Не задан GitHub Secret GOOGLE_SERVICE_ACCOUNT_JSON")
    info = json.loads(raw)
    credentials = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return AuthorizedSession(credentials)


def google_request(session, method, url, **kwargs):
    response = session.request(method, url, timeout=60, **kwargs)
    if not response.ok:
        raise RuntimeError(f"Google Sheets API {response.status_code}: {response.text[:1200]}")
    return response.json() if response.text else {}


def find_tab_title(session):
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}"
    metadata = google_request(session, "GET", url, params={"fields": "sheets.properties"})
    for sheet in metadata.get("sheets", []):
        props = sheet.get("properties", {})
        if int(props.get("sheetId", -1)) == SHEET_GID:
            return props["title"]
    raise RuntimeError(f"В таблице не найден лист с gid={SHEET_GID}")


def safe_cell(value):
    if value is None:
        return ""
    if isinstance(value, (int, float, bool)):
        return value
    return str(value)


def write_sheet(results, start, end):
    session = google_session()
    tab = find_tab_title(session)
    # Summary rows followed by the full list of individual measurements.
    summary = [
        ["ОТЧЁТ WILDBERRIES — УДЕРЖАНИЯ ЗА ЗАНИЖЕНИЕ ГАБАРИТОВ"],
        [f"Период: {start.strftime('%d.%m.%Y %H:%M UTC')} — {end.strftime('%d.%m.%Y %H:%M UTC')} (последние 30 дней)"],
        ["Магазин", "Количество начислений", "Начислено, ₽", "Отменено, ₽", "К удержанию, ₽", "Статус"],
    ]
    for item in results:
        summary.append([
            item["name"], len(item["reports"]), round(item["gross"], 2),
            round(item["reversed"], 2), round(item["net"], 2), item["status"]
        ])
    summary.append([
        "ИТОГО",
        sum(len(x["reports"]) for x in results),
        round(sum(x["gross"] for x in results), 2),
        round(sum(x["reversed"] for x in results), 2),
        round(sum(x["net"] for x in results), 2),
        "Сводка по пяти магазинам",
    ])
    detail_header_row = len(summary) + 2
    details = [[
        "Магазин", "Дата начисления", "Артикул WB (nmId)", "Предмет",
        "ID замера", "Начислено, ₽", "Отменено, ₽", "К удержанию, ₽",
        "Габариты карточки Ш×Д×В, см", "Замеры WB Ш×Д×В, см",
        "Объём карточки, л", "Объём по замерам, л",
        "Замер признан корректным", "Дата проверки замера", "Фотографии замеров"
    ]]
    for item in results:
        for r in item["reports"]:
            gross = float(r.get("penaltyAmount") or 0)
            reversed_amount = float(r.get("reversalAmount") or 0)
            details.append([
                item["name"], r.get("dtBonus", ""), r.get("nmId", ""),
                r.get("subjectName", ""), r.get("dimId", ""),
                gross, reversed_amount, round(gross - reversed_amount, 2),
                " × ".join(str(r.get(k, "")) for k in ("width", "length", "height")),
                " × ".join(str(r.get(k + "Sup", "")) for k in ("width", "length", "height")),
                r.get("volume", ""), r.get("volumeSup", ""),
                "Да" if r.get("isValid") is True else ("Нет" if r.get("isValid") is False else ""),
                r.get("isValidDt", ""), "\n".join(r.get("photoUrls") or [])
            ])
    values = summary + [[""]] + details
    # Clear only the designated empty report tab, then write the fresh report.
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values"
    quoted_tab = "'" + tab.replace("'", "''") + "'"
    clear_url = f"{base}/{quote(quoted_tab + '!A:O', safe='')}:clear"
    google_request(session, "POST", clear_url, json={})
    update_url = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values:batchUpdate"
    google_request(session, "POST", update_url, json={
        "valueInputOption": "USER_ENTERED",
        "data": [{
            "range": f"{quoted_tab}!A1",
            "majorDimension": "ROWS",
            "values": [[safe_cell(v) for v in row] for row in values],
        }],
    })
    # Format headings and freeze the detailed header.
    sheet_meta_url = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}:batchUpdate"
    google_request(session, "POST", sheet_meta_url, json={"requests": [
        {"repeatCell": {
            "range": {"sheetId": SHEET_GID, "startRowIndex": 0, "endRowIndex": 1},
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 14}}},
            "fields": "userEnteredFormat.textFormat"
        }},
        {"repeatCell": {
            "range": {"sheetId": SHEET_GID, "startRowIndex": 2, "endRowIndex": 3},
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.85, "green": 0.9, "blue": 0.98}}},
            "fields": "userEnteredFormat(textFormat,backgroundColor)"
        }},
        {"repeatCell": {
            "range": {"sheetId": SHEET_GID, "startRowIndex": detail_header_row - 1, "endRowIndex": detail_header_row},
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}, "backgroundColor": {"red": 0.85, "green": 0.9, "blue": 0.98}, "wrapStrategy": "WRAP"}},
            "fields": "userEnteredFormat(textFormat,backgroundColor,wrapStrategy)"
        }},
        {"updateSheetProperties": {
            "properties": {"sheetId": SHEET_GID, "gridProperties": {"frozenRowCount": 3}},
            "fields": "gridProperties.frozenRowCount"
        }}
    ]})
    log(f"Google-таблица обновлена: лист «{tab}»")


def main():
    stores = get_stores()
    start, end = month_window()
    log(f"Проверка штрафов за последние 30 дней: {start.isoformat()} — {end.isoformat()}")
    results = []
    errors = []
    for store in stores:
        log(f"Проверяю магазин: {store['name']}")
        try:
            reports = wb_get_all(store, start, end)
            gross = sum(float(r.get("penaltyAmount") or 0) for r in reports)
            reversed_amount = sum(float(r.get("reversalAmount") or 0) for r in reports)
            results.append({
                "name": store["name"], "reports": reports, "gross": gross,
                "reversed": reversed_amount, "net": gross - reversed_amount,
                "status": "OK",
            })
        except Exception as exc:
            message = str(exc)
            log(f"ОШИБКА {store['name']}: {message}")
            errors.append(f"{store['name']}: {message}")
            results.append({
                "name": store["name"], "reports": [], "gross": 0.0,
                "reversed": 0.0, "net": 0.0, "status": "ОШИБКА: " + message,
            })
    write_sheet(results, start, end)
    if errors:
        raise RuntimeError("Не все магазины проверены успешно:\n" + "\n".join(errors))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"КРИТИЧЕСКАЯ ОШИБКА: {exc}")
        sys.exit(1)
