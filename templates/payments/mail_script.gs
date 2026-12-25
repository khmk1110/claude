{% autoescape off %}// 「請求書」が入ったメールを、社内管理システムの「会社の支払い › 確認待ち」に送る（1時間ごと）
// 最初に一度だけ「setup」を実行してください。送ったメールには「請求書_取り込み済み」のラベルが付きます。
// つながるか確かめる時は「test」を実行 → 設定の画面に「最後に届いた日時」が出ます。
var URL = "{{ url }}";
var TOKEN = "{{ token }}";
var DONE_LABEL = "請求書_取り込み済み";
function query(days) { return '請求書 newer_than:' + days + 'd -in:sent -label:' + DONE_LABEL; }  // 件名か本文に「請求書」

function sendInvoices() { send(query(7)); }

// 過去1か月ちょっと（35日）の請求書をまとめて取り込む。最初に一度だけ実行してください
function backfill() { for (var i = 0; i < 5; i++) { if (!send(query(35))) break; } }

// つながるかの確認（請求書は送りません）
function test() {
  wake();
  var res = post({ping: true});
  Logger.log(res === 200 ? "OK：システムにつながりました" : "NG：つながりませんでした（" + res + "）");
}

// サーバーが寝ている時（無料のサーバーはしばらく使わないと止まる）は、起きるまで待つ
function wake() {
  var health = URL.replace(/inbox\/invoices\/?$/, "healthz");
  for (var i = 0; i < 6; i++) {
    try {
      if (UrlFetchApp.fetch(health, {muteHttpExceptions: true}).getResponseCode() === 200) return true;
    } catch (e) {}
    Utilities.sleep(15000);
  }
  return false;
}

// 送る（失敗したら少し待って、もう一度）
function post(payload) {
  for (var i = 0; i < 3; i++) {
    try {
      var res = UrlFetchApp.fetch(URL, {method: "post", contentType: "application/json", muteHttpExceptions: true,
                                        headers: {"X-Inbox-Token": TOKEN}, payload: JSON.stringify(payload)});
      var code = res.getResponseCode();
      if (code === 200 || code === 403 || code === 400) return code;
    } catch (e) {}
    Utilities.sleep(10000);
  }
  return 0;
}

function send(q) {
  var done = GmailApp.getUserLabelByName(DONE_LABEL) || GmailApp.createLabel(DONE_LABEL);
  var threads = GmailApp.search(q, 0, 20);
  if (!threads.length) return false;
  wake();
  var sent = 0;
  threads.forEach(function (thread) {
    var ok = true;
    thread.getMessages().forEach(function (m) {
      var files = m.getAttachments({includeInlineImages: false}).filter(function (a) {
        return /\.(pdf|png|jpe?g)$/i.test(a.getName());
      }).map(function (a) {
        return {name: a.getName(), data: Utilities.base64Encode(a.getBytes())};
      });
      var payload = {message_id: m.getId(), subject: m.getSubject(), from: m.getFrom(), date: m.getDate().toISOString(),
                     body: files.length ? "" : m.getPlainBody().slice(0, 20000), attachments: files};
      if (post(payload) !== 200) ok = false;
    });
    if (ok) { thread.addLabel(done); sent++; }  // うまく送れなかったメールは、次の回にもう一度送る
  });
  Logger.log("送ったメール：" + sent + " / " + threads.length + "件");
  return true;
}

function setup() {
  ScriptApp.getProjectTriggers().forEach(function (t) { ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger("sendInvoices").timeBased().everyHours(1).create();
  test();
  sendInvoices();
}
{% endautoescape %}
