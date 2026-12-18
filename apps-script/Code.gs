/**
 * Приём отчёта по штрафам WB от GitHub Actions.
 * Вставьте этот код в Google Таблице: Расширения → Apps Script.
 */

const SPREADSHEET_ID = '16ktHKrPpbN3uUD0jq1ET-Zr-NLkbn4OyCDPShKLuktY';
const TARGET_SHEET_GID = 201209414;

// Замените значение ниже на свой длинный случайный пароль.
// Тот же пароль добавьте в GitHub Secret GOOGLE_SCRIPT_TOKEN.
const SHARED_SECRET = 'PASTE_A_LONG_RANDOM_SECRET_HERE';

function doGet() {
  return jsonOutput({
    ok: true,
    message: 'WB fines receiver is running. Send POST requests from GitHub Actions.'
  });
}

function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      throw new Error('Пустой запрос');
    }

    const payload = JSON.parse(e.postData.contents);

    if (!SHARED_SECRET || SHARED_SECRET === 'PASTE_A_LONG_RANDOM_SECRET_HERE') {
      throw new Error('Сначала задайте SHARED_SECRET в коде Apps Script');
    }
    if (payload.token !== SHARED_SECRET) {
      throw new Error('Неверный секретный токен');
    }
    if (!Array.isArray(payload.values) || payload.values.length === 0) {
      throw new Error('В запросе отсутствуют строки отчёта');
    }

    const values = payload.values.map(function(row) {
      const normalized = Array.isArray(row) ? row.slice(0, 15) : [];
      while (normalized.length < 15) normalized.push('');
      return normalized;
    });

    const detailHeaderRow = Number(payload.detailHeaderRow || 0);
    const spreadsheet = SpreadsheetApp.openById(SPREADSHEET_ID);
    const sheet = spreadsheet.getSheets().filter(function(item) {
      return item.getSheetId() === TARGET_SHEET_GID;
    })[0];

    if (!sheet) {
      throw new Error('Не найден лист с gid=' + TARGET_SHEET_GID);
    }

    // Очищаем только значения в A:O выбранного листа, не трогая другие листы.
    sheet.getRange(1, 1, sheet.getMaxRows(), 15).clearContent();

    if (sheet.getMaxRows() < values.length) {
      sheet.insertRowsAfter(sheet.getMaxRows(), values.length - sheet.getMaxRows());
    }
    sheet.getRange(1, 1, values.length, 15).setValues(values);

    // Заголовок отчёта.
    sheet.getRange(1, 1, 1, 15)
      .setFontWeight('bold')
      .setFontSize(14);
    sheet.getRange(3, 1, 1, 6)
      .setFontWeight('bold')
      .setBackground('#d9e2f3');
    if (detailHeaderRow >= 1 && detailHeaderRow <= values.length) {
      sheet.getRange(detailHeaderRow, 1, 1, 15)
        .setFontWeight('bold')
        .setBackground('#d9e2f3')
        .setWrap(true);
    }

    // Отдельно и заметно оформляем блок ранних предупреждений.
    const warningTitle = 'РАННИЕ ПРЕДУПРЕЖДЕНИЯ — СКЛАДСКИЕ ЗАМЕРЫ С РАСХОЖДЕНИЯМИ';
    let warningTitleRow = 0;
    for (let i = 0; i < values.length; i++) {
      if (String(values[i][0] || '').trim() === warningTitle) {
        warningTitleRow = i + 1;
        break;
      }
    }

    if (warningTitleRow > 0) {
      // Заголовок раздела — насыщенный оранжевый фон.
      sheet.getRange(warningTitleRow, 1, 1, 15)
        .setBackground('#f4b183')
        .setFontColor('#7f2704')
        .setFontWeight('bold')
        .setFontSize(12);

      // Шапка предупреждений — тёмно-оранжевый фон с белым текстом.
      sheet.getRange(warningTitleRow + 1, 1, 1, 15)
        .setBackground('#c65911')
        .setFontColor('#ffffff')
        .setFontWeight('bold')
        .setWrap(true);

      // Каждая строка с превышением габаритов — светло-красная.
      for (let i = warningTitleRow + 2; i <= values.length; i++) {
        if (String(values[i - 1][9] || '').indexOf('ДА') === 0) {
          sheet.getRange(i, 1, 1, 15)
            .setBackground('#fce4d6')
            .setFontColor('#9c0006');
          sheet.getRange(i, 10).setFontWeight('bold');
        }
      }
    }

    sheet.setFrozenRows(3);
    SpreadsheetApp.flush();

    return jsonOutput({
      ok: true,
      sheetName: sheet.getName(),
      rowsWritten: values.length
    });
  } catch (error) {
    return jsonOutput({
      ok: false,
      error: String(error && error.message ? error.message : error)
    });
  }
}

function jsonOutput(data) {
  return ContentService
    .createTextOutput(JSON.stringify(data))
    .setMimeType(ContentService.MimeType.JSON);
}
