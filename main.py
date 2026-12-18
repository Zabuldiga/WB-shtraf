import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

WB_URL = "https://seller-analytics-api.wildberries.ru/api/analytics/v1/measurement-penalties"
PAGE_LIMIT = 1000


def format_wb_date(value):
    """Преобразует ISO-дату WB в читаемый формат ДД.ММ.ГГГГ."""
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        raw = value.strip()
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            # Не сдвигаем дату по часовому поясу: показываем дату/время,
            # как их вернул WB. Время добавляем только если оно не полночь.
            if parsed.hour or parsed.minute or parsed.second:
                return parsed.strftime("%d.%m.%Y %H:%M")
            return parsed.strftime("%d.%m.%Y")
        except ValueError:
            return value
    return value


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


def request_wb_page(store, params):
    """Запрос к WB с корректной обработкой лимита конкретного метода."""
    headers = {"Authorization": store["token"]}
    response = requests.get(WB_URL, headers=headers, params=params, timeout=90)

    if response.status_code == 429:
        retry_value = response.headers.get("X-Ratelimit-Retry", "").strip()
        reset_value = response.headers.get("X-Ratelimit-Reset", "").strip()
        detail = ""
        try:
            body = response.json()
            detail = str(body.get("detail") or body.get("title") or "")
        except ValueError:
            detail = response.text[:500]

        try:
            retry_seconds = int(float(retry_value))
        except (TypeError, ValueError):
            retry_seconds = None

        if retry_seconds is not None:
            retry_minutes = max(1, (retry_seconds + 59) // 60)
            raise RuntimeError(
                f"429: Wildberries разрешит следующий запрос через примерно "
                f"{retry_minutes} мин. (X-Ratelimit-Retry={retry_value} сек.). "
                f"Не запускайте проверку повторно до истечения этого времени. "
                f"{detail}"
            )

        # Документированный лимит этого метода для базового токена — 1 запрос за 6 часов.
        # Если WB не прислал Retry-заголовок, не делаем бессмысленные повторы.
        raise RuntimeError(
            "429: WB не прислал X-Ratelimit-Retry. Для базового токена метод "
            "«Удержания за занижение габаритов» ограничен 1 запросом за 6 часов. "
            "Подождите до 6 часов с момента предыдущего запроса и запустите проверку снова. "
            f"{detail}"
        )

    if response.status_code == 401:
        raise RuntimeError("401: токен не принят — проверьте API-токен и категорию «Аналитика»")
    if response.status_code == 403:
        raise RuntimeError("403: у токена нет доступа к отчёту")
    if response.status_code == 402:
        raise RuntimeError("402: Wildberries сообщил о необходимости оплаты")

    response.raise_for_status()
    return response

def wb_get_all(store, start, end):
    params = {
        "dateFrom": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "dateTo": end.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "limit": PAGE_LIMIT,
        "offset": 0,
    }
    collected = []
    while True:
        response = request_wb_page(store, params)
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
        # Для базового токена метод ограничен одним запросом за 6 часов.
        # Не пытаемся обходить лимит пагинацией: сообщаем о нём явно.
        log(f"  {store['name']}: требуется следующая страница; WB применяет лимит метода к базовому токену")
        raise RuntimeError(
            "Для базового токена WB разрешает только 1 запрос за 6 часов к этому методу; "
            "получить следующую страницу в рамках текущего запуска нельзя. "
            "Используйте персональный/сервисный/базовый токен с секретом либо запрашивайте "
            "отчёт в пределах доступного лимита."
        )
    return collected



WAREHOUSE_MEASUREMENTS_URL = (
    "https://seller-analytics-api.wildberries.ru/api/analytics/v1/warehouse-measurements"
)


def wb_get_warehouse_measurements(store, start, end):
    """Получает складские замеры для раннего выявления расхождений с карточкой."""
    params = {
        "dateFrom": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "dateTo": end.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "limit": 1000,
        "offset": 0,
    }
    headers = {"Authorization": store["token"]}
    response = requests.get(
        WAREHOUSE_MEASUREMENTS_URL, headers=headers, params=params, timeout=90
    )
    if response.status_code == 429:
        retry = response.headers.get("X-Ratelimit-Retry", "").strip()
        suffix = f" Повторить через {retry} сек." if retry else " Для базового токена лимит — 1 запрос за 6 часов."
        raise RuntimeError("429 при получении «Замеров склада»." + suffix)
    if response.status_code in (401, 403, 402):
        raise RuntimeError(
            f"{response.status_code} при получении «Замеров склада»: проверьте токен и доступ."
        )
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") or {}
    reports = data.get("reports") or []
    if not isinstance(reports, list):
        raise RuntimeError("Неожиданный формат «Замеров склада»: data.reports не является списком")
    log(f"  {store['name']}: складских замеров получено {len(reports)}")
    if len(reports) >= 1000:
        log(f"  {store['name']}: получен максимум 1000 замеров; для базового токена пагинация ограничена лимитом API")
    return reports


def is_dimension_mismatch(measurement):
    """True, если хотя бы один складской размер больше соответствующего размера карточки."""
    for key in ("width", "length", "height"):
        # По фактическому отображению в отчёте: без Sup — карточка,
        # с Sup — замеры склада.
        actual = measurement.get(key + "Sup")
        card = measurement.get(key)
        try:
            if actual not in (None, "") and card not in (None, ""):
                if float(actual) > float(card):
                    return True
        except (TypeError, ValueError):
            continue
    try:
        actual_volume = float(measurement.get("volume") or 0)
        card_volume = float(measurement.get("volumeSup") or 0)
        return actual_volume > card_volume
    except (TypeError, ValueError):
        return False

def write_sheet(results, start, end):
    url = os.environ.get("GOOGLE_SCRIPT_URL", "").strip()
    token = os.environ.get("GOOGLE_SCRIPT_TOKEN", "").strip()
    if not url:
        raise RuntimeError("Не задан GitHub Secret GOOGLE_SCRIPT_URL")
    if not token:
        raise RuntimeError("Не задан GitHub Secret GOOGLE_SCRIPT_TOKEN")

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
                item["name"], format_wb_date(r.get("dtBonus", "")), r.get("nmId", ""),
                r.get("subjectName", ""), r.get("dimId", ""),
                gross, reversed_amount, round(gross - reversed_amount, 2),
                " × ".join(str(r.get(k, "")) for k in ("width", "length", "height")),
                " × ".join(str(r.get(k + "Sup", "")) for k in ("width", "length", "height")),
                r.get("volumeSup", ""), r.get("volume", ""),
                "Да" if r.get("isValid") is True else ("Нет" if r.get("isValid") is False else ""),
                format_wb_date(r.get("isValidDt", "")), "\n".join(r.get("photoUrls") or [])
            ])
    warnings = [[
        "РАННИЕ ПРЕДУПРЕЖДЕНИЯ — СКЛАДСКИЕ ЗАМЕРЫ С РАСХОЖДЕНИЯМИ",
        "", "", "", "", "", "", "", "", "", "", "", "", "", ""
    ], [
        "Магазин", "Дата замера", "Артикул WB (nmId)", "Предмет", "ID замера",
        "Габариты карточки Ш×Д×В, см", "Замеры склада Ш×Д×В, см",
        "Объём карточки, л", "Объём склада, л", "Есть превышение",
        "Статус замера", "Дата статуса", "Фотографии", "", ""
    ]]
    for item in results:
        for r in item.get("warehouse_measurements", []):
            if not is_dimension_mismatch(r):
                continue
            warnings.append([
                item["name"], format_wb_date(r.get("dt", r.get("date", r.get("measurementDate", "")))),
                r.get("nmId", ""), r.get("subjectName", ""), r.get("dimId", ""),
                " × ".join(str(r.get(k + "Sup", "")) for k in ("width", "length", "height")),
                " × ".join(str(r.get(k, "")) for k in ("width", "length", "height")),
                r.get("volumeSup", ""), r.get("volume", ""), "ДА — проверить карточку",
                "Подтверждён" if r.get("isValid") is True else ("Отменён" if r.get("isValid") is False else "Не указан"),
                format_wb_date(r.get("isValidDt", "")), "\n".join(r.get("photoUrls") or []), "", ""
            ])

    values = summary + [[""]] + details + [[""]] + warnings
    # Apps Script setValues requires a rectangular matrix: pad all rows to 15 columns.
    values = [list(row) + [""] * (15 - len(row)) for row in values]

    log("Отправляю отчёт в Google Sheets через Apps Script")
    response = requests.post(
        url,
        json={"token": token, "values": values, "detailHeaderRow": detail_header_row},
        timeout=120,
    )
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        raise RuntimeError(f"Apps Script вернул не JSON: {response.text[:1000]}")
    if not result.get("ok"):
        raise RuntimeError("Apps Script: " + str(result.get("error", "неизвестная ошибка")))
    log(f"Google-таблица обновлена: {result.get('sheetName', 'целевой лист')}")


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
            warehouse_measurements = wb_get_warehouse_measurements(store, start, end)
            gross = sum(float(r.get("penaltyAmount") or 0) for r in reports)
            reversed_amount = sum(float(r.get("reversalAmount") or 0) for r in reports)
            results.append({
                "name": store["name"], "reports": reports, "gross": gross,
                "reversed": reversed_amount, "net": gross - reversed_amount,
                "status": "OK",
                "warehouse_measurements": warehouse_measurements,
            })
        except Exception as exc:
            message = str(exc)
            log(f"ОШИБКА {store['name']}: {message}")
            errors.append(f"{store['name']}: {message}")
            results.append({
                "name": store["name"], "reports": [], "gross": 0.0,
                "reversed": 0.0, "net": 0.0, "status": "ОШИБКА: " + message,
            })
    if errors:
        raise RuntimeError(
            "Не все магазины проверены успешно. Google Таблица не изменена:\n"
            + "\n".join(errors)
        )

    write_sheet(results, start, end)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"КРИТИЧЕСКАЯ ОШИБКА: {exc}")
        sys.exit(1)
