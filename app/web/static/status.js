/* PulseWatch — публичная статус-страница. Данные: GET /api/status. Вывод только через textContent. */
(function () {
  "use strict";

  var REFRESH_MS = 30000;

  var OVERALL = {
    operational: { title: "Все системы работают", sub: "Все сервисы доступны", icon: "✓" },
    degraded: { title: "Частичный сбой", sub: "Некоторые сервисы недоступны", icon: "!" },
    outage: { title: "Серьёзный сбой", sub: "Все сервисы недоступны", icon: "✕" },
    unknown: { title: "Статус неизвестен", sub: "Нет данных о проверках", icon: "?" },
  };
  var ITEM_LABEL = { up: "Работает", down: "Недоступен", pending: "Ожидает проверки" };

  function $(id) { return document.getElementById(id); }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function parseDate(s) {
    if (!s) return null;
    var str = String(s);
    if (!/[zZ]$|[+-]\d\d:?\d\d$/.test(str)) str += "Z";
    var d = new Date(str);
    return isNaN(d.getTime()) ? null : d;
  }

  function ago(d) {
    if (!d) return "—";
    var sec = Math.max(0, Math.round((Date.now() - d.getTime()) / 1000));
    if (sec < 60) return sec + " сек назад";
    var min = Math.floor(sec / 60);
    if (min < 60) return min + " мин назад";
    var h = Math.floor(min / 60);
    if (h < 24) return h + " ч назад";
    return Math.floor(h / 24) + " дн назад";
  }

  function fmtMs(v) { return v === null || v === undefined ? "—" : Math.round(v) + " мс"; }

  function setBanner(kind, subOverride) {
    var info = OVERALL[kind] || OVERALL.unknown;
    $("banner").className = "banner " + (OVERALL[kind] ? kind : "unknown");
    $("banner-icon").textContent = info.icon;
    $("banner-title").textContent = info.title;
    $("banner-sub").textContent = subOverride || info.sub;
  }

  function render(data) {
    var monitors = Array.isArray(data.monitors) ? data.monitors : [];
    var down = monitors.filter(function (m) { return m.status === "down"; }).length;
    var sub = null;
    if (data.overall === "degraded") sub = "Недоступно сервисов: " + down + " из " + monitors.length;
    setBanner(data.overall, sub);

    var rows = $("status-rows");
    while (rows.firstChild) rows.removeChild(rows.firstChild);
    if (!monitors.length) {
      var empty = el("div", "status-row muted", "Нет публичных сервисов для отображения");
      empty.style.display = "block";
      rows.appendChild(empty);
    }
    monitors.forEach(function (m) {
      var status = ITEM_LABEL[m.status] ? m.status : "pending";
      var row = el("div", "status-row");
      row.appendChild(el("span", "dot " + status));

      var nameBox = el("div");
      nameBox.style.minWidth = "0";
      var name = el("div", "sr-name", m.name);
      name.title = m.name;
      nameBox.appendChild(name);
      nameBox.appendChild(el("div", "sr-label " + status, ITEM_LABEL[status]));
      row.appendChild(nameBox);

      var up = m.uptime_24h;
      var upCls = up === null || up === undefined ? "" : up >= 99 ? "uptime-good" : up >= 95 ? "uptime-mid" : "uptime-bad";
      var upCell = el("div", "sr-num " + upCls, up === null || up === undefined ? "—" : up.toFixed(2) + " %");
      row.appendChild(upCell);
      row.appendChild(el("div", "sr-num sr-hide-sm", fmtMs(m.last_response_ms)));
      var checked = parseDate(m.last_checked_at);
      var upd = el("div", "sr-num sr-hide-sm", ago(checked));
      if (checked) upd.title = checked.toLocaleString("ru-RU");
      row.appendChild(upd);
      rows.appendChild(row);
    });

    var gen = parseDate(data.generated_at);
    $("generated-at").textContent = "данные на " + (gen ? gen.toLocaleTimeString("ru-RU") : "—");
    document.title = (data.overall === "operational" ? "✓ " : data.overall === "unknown" ? "" : "⚠ ") + "Статус сервисов — PulseWatch";
  }

  function load() {
    fetch("/api/status", { headers: { Accept: "application/json" } })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(render)
      .catch(function (err) {
        setBanner("unknown", "Не удалось получить статус (" + err.message + "). Повторим через 30 секунд.");
      });
  }

  load();
  setInterval(function () { if (!document.hidden) load(); }, REFRESH_MS);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) load(); });
})();
