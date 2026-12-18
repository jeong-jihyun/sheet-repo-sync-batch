/**
 * 시트 ↔ GitHub Actions 연결용 웹앱 (무료)
 * - GET  : 시트 전체 행을 JSON으로 돌려줌
 * - POST : 배치가 보낸 결과(저장소 ID, 해시, 동기화 시각 등)를 시트에 적음
 *
 * 설정: 편집기에서 setupToken 함수를 한 번 실행 → 로그에 나온 값을 GitHub Secret SHEET_TOKEN에 넣기
 */
const SHEET_ID = '1Y8cRcvVHOuH5UUxpsonQGS4oXwR7UDyuxW7yO3SBJn8';
const SHEET_NAME = '시트1';

// 배치가 사용하는 추가 열 (Q~T). 없으면 자동으로 제목을 만든다. (2026-12 시트 구성: A~P가 기존 열)
const EXTRA_HEADERS = { 17: 'GitHub 저장소 ID', 18: '동기화 해시', 19: '마지막 동기화', 20: '동기화 결과' };

/** 처음 한 번 실행: 비밀 토큰을 자동으로 만들어 저장하고 실행 로그에 보여 준다. */
function setupToken() {
  const props = PropertiesService.getScriptProperties();
  let token = props.getProperty('SYNC_TOKEN');
  if (!token) {
    token = Utilities.getUuid().replace(/-/g, '') + Utilities.getUuid().replace(/-/g, '');
    props.setProperty('SYNC_TOKEN', token);
  }
  sheet_(); // 시트 접근 권한 확인 + O~R열 제목 생성
  Logger.log('SHEET_TOKEN 값 (GitHub Secret에 붙여 넣기): ' + token);
}

function checkToken_(token) {
  const saved = PropertiesService.getScriptProperties().getProperty('SYNC_TOKEN');
  if (!saved || token !== saved) throw new Error('토큰이 맞지 않습니다');
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function sheet_() {
  const sh = SpreadsheetApp.openById(SHEET_ID).getSheetByName(SHEET_NAME);
  Object.keys(EXTRA_HEADERS).forEach(function (c) {
    const cell = sh.getRange(1, Number(c));
    if (!cell.getValue()) cell.setValue(EXTRA_HEADERS[c]);
  });
  return sh;
}

function doGet(e) {
  try {
    checkToken_(e.parameter.token);
    const sh = sheet_();
    const lastRow = sh.getLastRow();
    const values = sh.getRange(1, 1, lastRow, 20).getDisplayValues();
    const rows = [];
    for (let i = 1; i < values.length; i++) rows.push({ row: i + 1, values: values[i] });
    return json_({ ok: true, header: values[0], rows: rows });
  } catch (err) {
    return json_({ ok: false, error: String(err) });
  }
}

function doPost(e) {
  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const body = JSON.parse(e.postData.contents);
    checkToken_(body.token);
    const sh = sheet_();
    (body.updates || []).forEach(function (u) {
      // u = { row: 5, col: 15, value: '123' }  (col은 1부터: A=1)
      if (u.row >= 2 && u.col >= 1 && u.col <= 20) sh.getRange(u.row, u.col).setValue(u.value);
    });
    return json_({ ok: true, written: (body.updates || []).length });
  } catch (err) {
    return json_({ ok: false, error: String(err) });
  } finally {
    lock.releaseLock();
  }
}
