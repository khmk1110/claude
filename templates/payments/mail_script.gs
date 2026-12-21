{% autoescape off %}// 「請求書」が入ったメールを、社内管理システムの「会社の支払い › 確認待ち」に送る（1時間ごと）
// 最初に一度だけ「setup」を実行してください。送ったメールには「請求書_取り込み済み」のラベルが付きます。
var URL = "{{ url }}";
var TOKEN = "{{ token }}";
var DONE_LABEL = "請求書_取り込み済み";
function query(days) { return '請求書 newer_than:' + days + 'd -in:sent -label:' + DONE_LABEL; }  // 件名か本文に「請求書」

function sendInvoices() { send(query(3)); }

// 過去1か月ちょっと（35日）の請求書をまとめて取り込む。最初に一度だけ実行してください
function backfill() { for (var i = 0; i < 5; i++) { if (!send(query(35))) break; } }

function send(q) {
  var done = GmailApp.getUserLabelByName(DONE_LABEL) || GmailApp.createLabel(DONE_LABEL);
  var threads = GmailApp.search(q, 0, 20);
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
      var res = UrlFetchApp.fetch(URL, {method: "post", contentType: "application/json", muteHttpExceptions: true,
                                        headers: {"X-Inbox-Token": TOKEN}, payload: JSON.stringify(payload)});
      if (res.getResponseCode() !== 200) ok = false;
    });
    if (ok) thread.addLabel(done);  // うまく送れなかったメールは、次の回にもう一度送る
  });
  return threads.length > 0;
}

function setup() {
  ScriptApp.getProjectTriggers().forEach(function (t) { ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger("sendInvoices").timeBased().everyHours(1).create();
  sendInvoices();
}
{% endautoescape %}
