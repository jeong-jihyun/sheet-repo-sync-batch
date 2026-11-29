/**
 * G열 '생성' 자동 표시 (시트에 붙여 넣는 앱스 스크립트, 무료)
 *
 * 배치 저장소의 공개 기록 state.json을 읽어서,
 * GitHub 저장소가 만들어진 행(프로젝트 ID 기준)의 G열에 '생성'을 적는다.
 * 토큰이 필요 없다 (state.json은 공개 저장소의 파일).
 *
 * 설정: 시트 > 확장 프로그램 > Apps Script 에 붙여 넣고
 *       installTrigger 를 한 번 실행 → 권한 허용 → 끝 (매시간 자동 실행)
 */
const STATE_URL = 'https://raw.githubusercontent.com/jeong-jihyun/sheet-repo-sync-batch/main/state.json';
const TARGET_SHEET = '시트1';
const COL_PRJ = 2;      // B열: 프로젝트 ID
const COL_CREATED = 7;  // G열: 레파지토리 생성여부

function markCreated() {
  const res = UrlFetchApp.fetch(STATE_URL, { muteHttpExceptions: true });
  if (res.getResponseCode() !== 200) {
    Logger.log('state.json 읽기 실패: ' + res.getResponseCode());
    return;
  }
  const state = JSON.parse(res.getContentText());
  const sh = SpreadsheetApp.getActiveSpreadsheet().getSheetByName(TARGET_SHEET);
  const last = sh.getLastRow();
  if (last < 2) return;

  const prj = sh.getRange(2, COL_PRJ, last - 1, 1).getDisplayValues();
  const gRange = sh.getRange(2, COL_CREATED, last - 1, 1);
  const g = gRange.getDisplayValues();
  let changed = 0;
  for (let i = 0; i < prj.length; i++) {
    const s = state[String(prj[i][0]).trim()];
    if (s && s.id && String(g[i][0]).trim() !== '생성') {
      g[i][0] = '생성';
      changed++;
    }
  }
  if (changed) gRange.setValues(g);  // 바뀐 것이 있을 때만 한 번에 기록
  Logger.log('G열 생성 표시 ' + changed + '건 추가');
}

/** 한 번만 실행: 매시간 markCreated 가 돌도록 예약 (중복 예약 방지) */
function installTrigger() {
  ScriptApp.getProjectTriggers()
    .filter(function (t) { return t.getHandlerFunction() === 'markCreated'; })
    .forEach(function (t) { ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger('markCreated').timeBased().everyHours(1).create();
  markCreated();
}
