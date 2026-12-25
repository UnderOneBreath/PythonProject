/* PulseWatch — SPA-дашборд на чистом JavaScript (без сборки и внешних зависимостей).
 *
 * Безопасность: все данные пользователя (названия, URL, ошибки) выводятся ТОЛЬКО через
 * textContent / setAttribute — innerHTML с пользовательскими данными не используется (защита от XSS).
 */
(function () {
  "use strict";

  var TOKEN_KEY = "pulsewatch_token";
  var REFRESH_MS = 10000;

  var state = {
    token: localStorage.getItem(TOKEN_KEY),
    user: null,
    monitors: [],
    selectedId: null,
    checks: [],
    stats: null,
    incidents: [],
    refreshTimer: null,
    tickTimer: null,
    loading: false,
  };

  // ------------------------------------------------------------------ helpers
  function $(id) { return document.getElementById(id); }

  /** Создать элемент: el("div", {class: "x", text: "..."}, [children]). Текст — только через textContent. */
  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "text") node.textContent = String(v);
        else if (k === "class") node.className = v;
        else if (k === "onclick") node.addEventListener("click", v);
        else if (k === "title") node.title = String(v);
        else node.setAttribute(k, v === true ? "" : String(v));
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined) return;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return node;
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  /** Экранирование для случаев, когда нужна строка (на всякий случай; в коде используем textContent). */
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  window.PulseWatchEscape = escapeHtml;

  /** Даты из API могут прийти без часового пояса (SQLite) — считаем их UTC. */
  function parseDate(s) {
    if (!s) return null;
    var str = String(s);
    if (!/[zZ]$|[+-]\d\d:?\d\d$/.test(str)) str += "Z";
    var d = new Date(str);
    return isNaN(d.getTime()) ? null : d;
  }

  function ago(date) {
    if (!date) return "ещё не проверялся";
    var sec = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
    if (sec < 60) return sec + " сек назад";
    var min = Math.floor(sec / 60);
    if (min < 60) return min + " мин назад";
    var h = Math.floor(min / 60);
    if (h < 24) return h + " ч назад";
    return Math.floor(h / 24) + " дн назад";
  }

  function fmtDateTime(date) {
    if (!date) return "—";
    return date.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function fmtTime(date) {
    if (!date) return "—";
    return date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  }

  function fmtMs(v) {
    if (v === null || v === undefined) return "—";
    return (v >= 100 ? Math.round(v) : Math.round(v * 10) / 10) + " мс";
  }

  function fmtPct(v) {
    if (v === null || v === undefined) return "—";
    return (Math.round(v * 100) / 100).toFixed(2) + " %";
  }

  function duration(from, to) {
    var sec = Math.max(0, Math.round(((to || new Date()).getTime() - from.getTime()) / 1000));
    if (sec < 60) return sec + " сек";
    var min = Math.floor(sec / 60);
    if (min < 60) return min + " мин " + (sec % 60) + " сек";
    var h = Math.floor(min / 60);
    if (h < 24) return h + " ч " + (min % 60) + " мин";
    return Math.floor(h / 24) + " дн " + (h % 24) + " ч";
  }

  var STATUS_LABEL = { up: "работает", down: "недоступен", pending: "ожидает" };

  // ------------------------------------------------------------------ API
  function ApiError(status, detail) {
    this.status = status;
    this.detail = detail;
    this.message = typeof detail === "string" ? detail : "Ошибка API (" + status + ")";
  }
  ApiError.prototype = Object.create(Error.prototype);

  var FIELD_NAMES = {
    name: "Название", url: "Адрес", check_type: "Тип проверки", method: "Метод", expected_status: "Ожидаемый код",
    keyword: "Ключевое слово", interval_seconds: "Интервал", timeout_seconds: "Таймаут",
    email: "Email", password: "Пароль", username: "Email", is_public: "Публичный", is_active: "Активен",
  };

  /** detail из FastAPI: строка, либо список ошибок pydantic (422), либо объект. → массив строк. */
  function detailToLines(detail) {
    if (detail === null || detail === undefined) return ["Неизвестная ошибка"];
    if (typeof detail === "string") return [detail];
    if (Array.isArray(detail)) {
      return detail.map(function (e) {
        if (e && typeof e === "object") {
          var loc = Array.isArray(e.loc) ? e.loc.filter(function (p) { return p !== "body" && p !== "query" && p !== "path"; }) : [];
          var field = loc.length ? loc.map(function (p) { return FIELD_NAMES[p] || p; }).join(".") : "";
          var msg = e.msg || JSON.stringify(e);
          return field ? field + ": " + msg : msg;
        }
        return String(e);
      });
    }
    if (typeof detail === "object") {
      if (detail.detail !== undefined) return detailToLines(detail.detail);
      return [JSON.stringify(detail)];
    }
    return [String(detail)];
  }

  function api(path, opts) {
    opts = opts || {};
    var headers = { Accept: "application/json" };
    var body;
    if (opts.form) {
      headers["Content-Type"] = "application/x-www-form-urlencoded";
      body = new URLSearchParams(opts.form).toString();
    } else if (opts.json !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(opts.json);
    }
    var useAuth = opts.auth !== false;
    if (useAuth && state.token) headers.Authorization = "Bearer " + state.token;

    return fetch(path, { method: opts.method || "GET", headers: headers, body: body })
      .catch(function () { throw new ApiError(0, "Сервер недоступен. Проверьте подключение."); })
      .then(function (resp) {
        if (resp.status === 204) return null;
        return resp.text().then(function (text) {
          var data = null;
          if (text) {
            try { data = JSON.parse(text); } catch (e) { data = text; }
          }
          if (!resp.ok) {
            if (resp.status === 401 && useAuth) {
              handleUnauthorized();
              throw new ApiError(401, "Сессия истекла — войдите снова.");
            }
            var detail = data && typeof data === "object" && "detail" in data ? data.detail : (data || resp.statusText);
            throw new ApiError(resp.status, detail);
          }
          return data;
        });
      });
  }

  // ------------------------------------------------------------------ UI feedback
  function linesNode(lines) {
    if (lines.length === 1) return document.createTextNode(lines[0]);
    var frag = document.createDocumentFragment();
    frag.appendChild(document.createTextNode("Проверьте данные:"));
    var ul = el("ul");
    lines.forEach(function (l) { ul.appendChild(el("li", { text: l })); });
    frag.appendChild(ul);
    return frag;
  }

  function toast(message, kind) {
    var lines = Array.isArray(message) ? message : [String(message)];
    var t = el("div", { class: "toast " + (kind || "") });
    t.appendChild(linesNode(lines));
    $("toast-container").appendChild(t);
    setTimeout(function () { t.remove(); }, kind === "error" ? 7000 : 3500);
  }

  function errorLines(err) {
    if (err instanceof ApiError) return detailToLines(err.detail);
    return [err && err.message ? err.message : String(err)];
  }

  function showError(err) {
    if (err instanceof ApiError && err.status === 401) return; // уже обработано
    toast(errorLines(err), "error");
  }

  function setFormError(form, err) {
    var box = form.querySelector('[data-role="error"]');
    if (!box) return;
    clear(box);
    if (!err) { box.classList.add("hidden"); return; }
    box.appendChild(linesNode(Array.isArray(err) ? err : errorLines(err)));
    box.classList.remove("hidden");
  }

  function withBusy(button, promise) {
    if (button) button.disabled = true;
    return promise.finally(function () { if (button) button.disabled = false; });
  }

  // ------------------------------------------------------------------ auth
  function setToken(token) {
    state.token = token;
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  }

  function handleUnauthorized() {
    setToken(null);
    state.user = null;
    showAuth();
  }

  function showAuth() {
    stopTimers();
    state.monitors = [];
    state.selectedId = null;
    $("app-view").classList.add("hidden");
    $("auth-view").classList.remove("hidden");
    $("logout-btn").classList.add("hidden");
    $("user-email").classList.add("hidden");
  }

  function showApp() {
    $("auth-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
    $("logout-btn").classList.remove("hidden");
    if (state.user) {
      $("user-email").textContent = state.user.email;
      $("user-email").classList.remove("hidden");
    }
    startTimers();
    refreshAll();
  }

  function switchTab(name) {
    document.querySelectorAll(".tab").forEach(function (t) {
      t.classList.toggle("active", t.getAttribute("data-tab") === name);
    });
    $("login-form").classList.toggle("hidden", name !== "login");
    $("register-form").classList.toggle("hidden", name !== "register");
  }

  function login(email, password) {
    return api("/api/auth/login", { method: "POST", form: { username: email, password: password }, auth: false })
      .then(function (tok) {
        setToken(tok.access_token);
        return api("/api/auth/me");
      })
      .then(function (user) {
        state.user = user;
        showApp();
      });
  }

  function onLoginSubmit(ev) {
    ev.preventDefault();
    var form = ev.target;
    var email = form.elements["username"].value.trim();
    var password = form.elements["password"].value;
    if (!email || !password) { setFormError(form, ["Введите email и пароль"]); return; }
    setFormError(form, null);
    withBusy(form.querySelector("button[type=submit]"),
      login(email, password).then(function () { form.reset(); })
        .catch(function (err) {
          if (err instanceof ApiError && err.status === 401) setFormError(form, ["Неверный email или пароль"]);
          else setFormError(form, err);
        }));
  }

  function onRegisterSubmit(ev) {
    ev.preventDefault();
    var form = ev.target;
    var email = form.elements["email"].value.trim();
    var password = form.elements["password"].value;
    if (!email) { setFormError(form, ["Введите email"]); return; }
    if (password.length < 8) { setFormError(form, ["Пароль должен быть не короче 8 символов"]); return; }
    if (password !== form.elements["password2"].value) { setFormError(form, ["Пароли не совпадают"]); return; }
    setFormError(form, null);
    withBusy(form.querySelector("button[type=submit]"),
      api("/api/auth/register", { method: "POST", json: { email: email, password: password }, auth: false })
        .then(function () { return login(email, password); })
        .then(function () { form.reset(); toast("Аккаунт создан. Добро пожаловать!", "success"); })
        .catch(function (err) {
          if (err instanceof ApiError && err.status === 409) setFormError(form, ["Пользователь с таким email уже существует"]);
          else setFormError(form, err);
        }));
  }

  function logout() {
    setToken(null);
    state.user = null;
    closeDetail();
    showAuth();
    toast("Вы вышли из аккаунта");
  }

  // ------------------------------------------------------------------ timers
  function startTimers() {
    stopTimers();
    state.refreshTimer = setInterval(function () {
      if (!document.hidden) refreshAll();
    }, REFRESH_MS);
    state.tickTimer = setInterval(updateRelativeTimes, 1000);
  }

  function stopTimers() {
    if (state.refreshTimer) clearInterval(state.refreshTimer);
    if (state.tickTimer) clearInterval(state.tickTimer);
    state.refreshTimer = state.tickTimer = null;
  }

  function updateRelativeTimes() {
    document.querySelectorAll("[data-ago]").forEach(function (node) {
      var v = node.getAttribute("data-ago");
      node.textContent = ago(v ? new Date(Number(v)) : null);
    });
  }

  // ------------------------------------------------------------------ data refresh
  function refreshAll() {
    if (!state.token || state.loading) return Promise.resolve();
    state.loading = true;
    return api("/api/monitors")
      .then(function (list) {
        state.monitors = Array.isArray(list) ? list : [];
        if (state.selectedId !== null && !findMonitor(state.selectedId)) closeDetail();
        renderMonitors();
        $("last-refresh").textContent = "обновлено в " + new Date().toLocaleTimeString("ru-RU");
        if (state.selectedId !== null) return refreshDetail();
      })
      .catch(showError)
      .finally(function () { state.loading = false; });
  }

  function findMonitor(id) {
    for (var i = 0; i < state.monitors.length; i++) if (state.monitors[i].id === id) return state.monitors[i];
    return null;
  }

  // ------------------------------------------------------------------ monitors list
  function renderMonitors() {
    var list = $("monitors-list");
    clear(list);
    var counts = { up: 0, down: 0, pending: 0 };
    state.monitors.forEach(function (m) {
      counts[m.last_status] = (counts[m.last_status] || 0) + 1;
      list.appendChild(monitorCard(m));
    });
    $("sum-total").textContent = String(state.monitors.length);
    $("sum-up").textContent = String(counts.up);
    $("sum-down").textContent = String(counts.down);
    $("sum-pending").textContent = String(counts.pending);
    $("monitors-empty").classList.toggle("hidden", state.monitors.length > 0);
    document.title = (counts.down ? "(" + counts.down + " ↓) " : "") + "PulseWatch — мониторинг доступности";
  }

  function monitorCard(m) {
    var status = m.last_status || "pending";
    var checked = parseDate(m.last_checked_at);
    var card = el("article", {
      class: "monitor-card st-" + status + (m.is_active ? "" : " inactive") + (m.id === state.selectedId ? " selected" : ""),
      tabindex: "0",
      "data-id": m.id,
    });

    var badges = el("div", { class: "mc-badges" }, [
      el("span", { class: "badge " + status, text: STATUS_LABEL[status] || status }),
      m.is_active ? null : el("span", { class: "badge paused", text: "пауза" }),
    ]);
    card.appendChild(el("div", { class: "mc-head" }, [
      el("span", { class: "dot " + status, title: STATUS_LABEL[status] }),
      el("span", { class: "mc-name", text: m.name, title: m.name }),
      badges,
    ]));
    card.appendChild(el("div", { class: "mc-url", text: targetLabel(m), title: m.url }));

    var agoSpan = el("b", { text: ago(checked), "data-ago": checked ? checked.getTime() : "" });
    card.appendChild(el("div", { class: "mc-meta" }, [
      el("span", null, ["ответ: ", el("b", { text: fmtMs(m.last_response_ms) })]),
      el("span", null, ["проверен: ", agoSpan]),
      el("span", null, ["каждые ", el("b", { text: m.interval_seconds + " с" })]),
    ]));

    var actions = el("div", { class: "mc-actions" });
    actions.appendChild(el("button", {
      type: "button", class: "btn btn-sm", text: "Проверить сейчас",
      onclick: function (e) { e.stopPropagation(); checkNow(m, e.currentTarget); },
    }));
    actions.appendChild(el("button", {
      type: "button", class: "btn btn-ghost btn-sm", text: m.is_active ? "Пауза" : "Включить",
      onclick: function (e) { e.stopPropagation(); toggleActive(m, e.currentTarget); },
    }));
    actions.appendChild(el("button", {
      type: "button", class: "btn btn-danger btn-sm", text: "Удалить",
      onclick: function (e) { e.stopPropagation(); deleteMonitor(m, e.currentTarget); },
    }));
    card.appendChild(actions);

    card.addEventListener("click", function () { openDetail(m.id); });
    card.addEventListener("keydown", function (e) {
      if ((e.key === "Enter" || e.key === " ") && e.target === card) { e.preventDefault(); openDetail(m.id); }
    });
    return card;
  }

  function checkNow(m, btn) {
    btn.textContent = "Проверяю…";
    withBusy(btn, api("/api/monitors/" + m.id + "/check-now", { method: "POST" })
      .then(function (res) {
        if (res && res.is_up) toast("«" + m.name + "» доступен — " + fmtMs(res.response_ms) + (res.status_code ? ", HTTP " + res.status_code : ""), "success");
        else toast("«" + m.name + "» недоступен: " + ((res && (res.error || (res.status_code && "HTTP " + res.status_code))) || "ошибка"), "error");
        return refreshAll();
      })
      .catch(showError)
      .finally(function () { btn.textContent = "Проверить сейчас"; }));
  }

  function toggleActive(m, btn) {
    withBusy(btn, api("/api/monitors/" + m.id, { method: "PATCH", json: { is_active: !m.is_active } })
      .then(function (upd) {
        toast("«" + m.name + "» " + (upd && upd.is_active ? "включён" : "поставлен на паузу"));
        return refreshAll();
      })
      .catch(showError));
  }

  function deleteMonitor(m, btn) {
    if (!window.confirm("Удалить монитор «" + m.name + "»?\nВся история проверок и инцидентов будет удалена.")) return;
    withBusy(btn, api("/api/monitors/" + m.id, { method: "DELETE" })
      .then(function () {
        if (state.selectedId === m.id) closeDetail();
        toast("Монитор «" + m.name + "» удалён", "success");
        return refreshAll();
      })
      .catch(showError));
  }

  // ------------------------------------------------------------------ add form
  /** Подпись цели: «GET https://…» для HTTP, «TCP 1.2.3.4:22» для TCP. */
  function targetLabel(m) {
    return m.check_type === "tcp" ? "TCP " + m.url : m.method + " " + m.url;
  }

  var TCP_TARGET_RE = /^(tcp:\/\/)?(\[[0-9a-f:.]+\]|[^\s:\/\[\]]+):\d{1,5}\/?$/i;

  /** Переключение формы между HTTP и TCP: прячем HTTP-поля, меняем подсказки. */
  function applyCheckType() {
    var f = $("add-form");
    var tcp = f.elements["check_type"].value === "tcp";
    Array.prototype.forEach.call(f.querySelectorAll(".http-only"), function (n) {
      n.classList.toggle("hidden", tcp);
    });
    $("url-label").textContent = tcp ? "Адрес (хост:порт)" : "URL";
    $("url-hint").textContent = tcp
      ? "Например 203.0.113.10:22 (SSH), vps.example.com:443, [2001:db8::1]:22"
      : "Полный адрес страницы или API-эндпоинта";
    f.elements["url"].setAttribute("placeholder", tcp ? "203.0.113.10:22" : "https://example.com/health");
  }

  function toggleAddForm(show) {
    var sec = $("add-section");
    var visible = show === undefined ? sec.classList.contains("hidden") : show;
    sec.classList.toggle("hidden", !visible);
    if (visible) $("add-form").elements["name"].focus();
  }

  function onAddSubmit(ev) {
    ev.preventDefault();
    var f = ev.target;
    var errors = [];
    var name = f.elements["name"].value.trim();
    var url = f.elements["url"].value.trim();
    if (!name) errors.push("Укажите название");
    var checkType = f.elements["check_type"].value;
    if (checkType === "tcp") {
      if (!TCP_TARGET_RE.test(url)) errors.push("Адрес укажите как хост:порт, например 203.0.113.10:22");
    } else if (!/^https?:\/\//i.test(url)) {
      errors.push("URL должен начинаться с http:// или https:// (для IP:порт выберите тип «TCP-порт»)");
    }
    var payload = {
      name: name,
      check_type: checkType,
      url: url,
      method: f.elements["method"].value,
      expected_status: parseInt(f.elements["expected_status"].value, 10),
      keyword: f.elements["keyword"].value.trim() || null,
      interval_seconds: parseInt(f.elements["interval_seconds"].value, 10),
      timeout_seconds: parseFloat(f.elements["timeout_seconds"].value),
      is_public: f.elements["is_public"].checked,
      is_active: true,
    };
    if (isNaN(payload.expected_status)) errors.push("Ожидаемый код должен быть числом");
    if (isNaN(payload.interval_seconds)) errors.push("Интервал должен быть числом");
    if (isNaN(payload.timeout_seconds)) errors.push("Таймаут должен быть числом");
    if (errors.length) { setFormError(f, errors); return; }
    setFormError(f, null);
    withBusy(f.querySelector("button[type=submit]"),
      api("/api/monitors", { method: "POST", json: payload })
        .then(function (m) {
          toast("Монитор «" + m.name + "» создан", "success");
          f.reset();
          applyCheckType();
          toggleAddForm(false);
          return refreshAll().then(function () { openDetail(m.id); });
        })
        .catch(function (err) { if (!(err instanceof ApiError && err.status === 401)) setFormError(f, err); }));
  }

  // ------------------------------------------------------------------ detail panel
  function openDetail(id) {
    var changed = state.selectedId !== id;
    state.selectedId = id;
    if (changed) { state.checks = []; state.stats = null; state.incidents = []; }
    $("detail-panel").classList.remove("hidden");
    document.querySelector(".layout").classList.add("with-detail");
    document.querySelectorAll(".monitor-card").forEach(function (c) {
      c.classList.toggle("selected", Number(c.getAttribute("data-id")) === id);
    });
    renderDetailHeader();
    if (changed) renderDetailData();
    refreshDetail();
    if (window.innerWidth <= 1000) $("detail-panel").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function closeDetail() {
    state.selectedId = null;
    $("detail-panel").classList.add("hidden");
    document.querySelector(".layout").classList.remove("with-detail");
    document.querySelectorAll(".monitor-card.selected").forEach(function (c) { c.classList.remove("selected"); });
  }

  function refreshDetail() {
    var id = state.selectedId;
    if (id === null) return Promise.resolve();
    var base = "/api/monitors/" + id;
    return Promise.all([
      api(base + "/stats?hours=24"),
      api(base + "/checks?limit=100"),
      api(base + "/incidents"),
    ]).then(function (res) {
      if (state.selectedId !== id) return; // пользователь уже выбрал другой монитор
      state.stats = res[0];
      state.checks = Array.isArray(res[1]) ? res[1] : [];
      state.incidents = Array.isArray(res[2]) ? res[2] : [];
      renderDetailHeader();
      renderDetailData();
    }).catch(function (err) {
      if (err instanceof ApiError && err.status === 404) { closeDetail(); return; }
      showError(err);
    });
  }

  function renderDetailHeader() {
    var m = findMonitor(state.selectedId);
    if (!m) return;
    $("detail-name").textContent = m.name;
    var link = $("detail-url");
    link.textContent = targetLabel(m);
    // href только для http(s) — защита от javascript: URL
    if (/^https?:\/\//i.test(m.url)) link.setAttribute("href", m.url); else link.removeAttribute("href");
    $("detail-dot").className = "dot " + (m.last_status || "pending");
  }

  function renderDetailData() {
    var s = state.stats;
    $("stat-uptime").textContent = s ? fmtPct(s.uptime_percent) : "—";
    $("stat-avg").textContent = s ? fmtMs(s.avg_response_ms) : "—";
    $("stat-p95").textContent = s ? fmtMs(s.p95_response_ms) : "—";
    $("stat-total").textContent = s ? s.up_checks + " / " + s.total_checks : "—";
    var up = $("stat-uptime");
    up.style.color = !s || s.uptime_percent === null ? "" : s.uptime_percent >= 99 ? "var(--up)" : s.uptime_percent >= 95 ? "var(--warn)" : "var(--down)";
    renderIncidents();
    renderChecksTable();
    drawChart();
  }

  function renderIncidents() {
    var ul = $("incidents-list");
    clear(ul);
    if (!state.incidents.length) {
      ul.appendChild(el("li", { class: "inc-empty", text: "Инцидентов не было 🎉" }));
      return;
    }
    state.incidents.slice(0, 20).forEach(function (inc) {
      var start = parseDate(inc.started_at);
      var end = parseDate(inc.resolved_at);
      var li = el("li", { class: end ? "resolved" : "" });
      li.appendChild(el("div", null, [
        el("b", { text: end ? "Решён" : "Продолжается" }),
        " · начало " + fmtDateTime(start) + (start ? " · длительность " + duration(start, end) : ""),
      ]));
      if (inc.cause) li.appendChild(el("div", { class: "inc-cause", text: inc.cause }));
      ul.appendChild(li);
    });
  }

  function renderChecksTable() {
    var tb = $("checks-tbody");
    clear(tb);
    if (!state.checks.length) {
      tb.appendChild(el("tr", null, [el("td", { colspan: "5", class: "muted", text: "Проверок пока нет" })]));
      return;
    }
    state.checks.slice(0, 15).forEach(function (c) {
      tb.appendChild(el("tr", null, [
        el("td", { text: fmtDateTime(parseDate(c.checked_at)) }),
        el("td", null, [el("span", { class: "badge " + (c.is_up ? "up" : "down"), text: c.is_up ? "UP" : "DOWN" })]),
        el("td", { text: c.status_code === null || c.status_code === undefined ? "—" : String(c.status_code) }),
        el("td", { text: fmtMs(c.response_ms) }),
        el("td", { class: "err", text: c.error || "" }),
      ]));
    });
  }

  // ------------------------------------------------------------------ canvas chart
  var chartPoints = []; // для тултипа: {x, y, check}

  function niceMax(v) {
    if (v <= 0) return 100;
    var exp = Math.pow(10, Math.floor(Math.log10(v)));
    var f = v / exp;
    var nice = f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10;
    return nice * exp;
  }

  function drawChart() {
    var canvas = $("chart");
    if (!canvas || $("detail-panel").classList.contains("hidden")) return;
    var dpr = window.devicePixelRatio || 1;
    var cssW = canvas.clientWidth || 600;
    var cssH = canvas.clientHeight || 220;
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);
    var ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    var styles = getComputedStyle(document.documentElement);
    var cText = styles.getPropertyValue("--muted").trim() || "#8b93b8";
    var cGrid = styles.getPropertyValue("--border").trim() || "#26315f";
    var cLine = styles.getPropertyValue("--primary-2").trim() || "#818cf8";
    var cDown = styles.getPropertyValue("--down").trim() || "#ef4444";

    // старые → новые
    var data = state.checks.slice().reverse().map(function (c) {
      return { t: parseDate(c.checked_at), v: c.response_ms, up: c.is_up, c: c };
    }).filter(function (d) { return d.t; });

    chartPoints = [];
    ctx.font = "12px " + (styles.getPropertyValue("--font").trim() || "sans-serif");
    if (!data.length) {
      ctx.fillStyle = cText;
      ctx.textAlign = "center";
      ctx.fillText("Нет данных — запустите проверку", cssW / 2, cssH / 2);
      return;
    }

    var pad = { l: 52, r: 14, t: 12, b: 26 };
    var w = cssW - pad.l - pad.r;
    var h = cssH - pad.t - pad.b;
    var maxV = 0;
    data.forEach(function (d) { if (d.v !== null && d.v !== undefined && d.v > maxV) maxV = d.v; });
    var yMax = niceMax(maxV * 1.1);
    var t0 = data[0].t.getTime();
    var t1 = data[data.length - 1].t.getTime();
    var span = t1 - t0;

    function xOf(d, i) {
      if (span <= 0) return pad.l + (data.length === 1 ? w / 2 : (i / (data.length - 1)) * w);
      return pad.l + ((d.t.getTime() - t0) / span) * w;
    }
    function yOf(v) { return pad.t + h - (v / yMax) * h; }

    // сетка и подписи оси Y
    ctx.strokeStyle = cGrid;
    ctx.lineWidth = 1;
    ctx.fillStyle = cText;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    var ticks = 4;
    for (var k = 0; k <= ticks; k++) {
      var val = (yMax / ticks) * k;
      var y = Math.round(yOf(val)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(pad.l + w, y);
      ctx.stroke();
      // дробные подписи при маленьком масштабе (TCP-рукопожатие ≈ 1 мс), иначе «2, 2, 1, 1»
      var step = yMax / ticks;
      var label = step >= 1 ? String(Math.round(val)) : String(Math.round(val * 100) / 100);
      ctx.fillText(label + " мс", pad.l - 6, y);
    }
    // подписи оси X: начало, середина, конец
    ctx.textBaseline = "top";
    // одна точка — одна подпись по центру; две — без средней (иначе подписи накладываются)
    var xLabels = data.length === 1 ? [0]
      : data.length === 2 ? [0, 1]
      : [0, Math.floor((data.length - 1) / 2), data.length - 1];
    xLabels.forEach(function (idx, j) {
      var last = j === xLabels.length - 1;
      ctx.textAlign = xLabels.length === 1 ? "center" : j === 0 ? "left" : last ? "right" : "center";
      ctx.fillText(fmtTime(data[idx].t), xOf(data[idx], idx), pad.t + h + 8);
    });

    // заливка под линией и линия (разрывается на проверках без времени ответа)
    var grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + h);
    grad.addColorStop(0, "rgba(129, 140, 248, 0.35)");
    grad.addColorStop(1, "rgba(129, 140, 248, 0)");

    var segments = [];
    var cur = [];
    data.forEach(function (d, i) {
      var x = xOf(d, i);
      if (d.v !== null && d.v !== undefined) {
        var pt = { x: x, y: yOf(d.v) };
        cur.push(pt);
        chartPoints.push({ x: pt.x, y: pt.y, d: d });
      } else {
        if (cur.length) segments.push(cur);
        cur = [];
        chartPoints.push({ x: x, y: pad.t + h, d: d });
      }
    });
    if (cur.length) segments.push(cur);

    segments.forEach(function (seg) {
      if (seg.length > 1) {
        ctx.beginPath();
        ctx.moveTo(seg[0].x, pad.t + h);
        seg.forEach(function (p) { ctx.lineTo(p.x, p.y); });
        ctx.lineTo(seg[seg.length - 1].x, pad.t + h);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
      }
      ctx.beginPath();
      seg.forEach(function (p, i) { if (i === 0) ctx.moveTo(p.x, p.y); else ctx.lineTo(p.x, p.y); });
      ctx.strokeStyle = cLine;
      ctx.lineWidth = 2;
      ctx.lineJoin = "round";
      ctx.stroke();
      if (seg.length === 1) {
        ctx.beginPath();
        ctx.arc(seg[0].x, seg[0].y, 2.5, 0, Math.PI * 2);
        ctx.fillStyle = cLine;
        ctx.fill();
      }
    });

    // красные маркеры неуспешных проверок
    chartPoints.forEach(function (p) {
      if (p.d.up) return;
      ctx.beginPath();
      ctx.arc(p.x, p.y, 4.5, 0, Math.PI * 2);
      ctx.fillStyle = cDown;
      ctx.fill();
      ctx.strokeStyle = "rgba(0,0,0,0.5)";
      ctx.lineWidth = 1;
      ctx.stroke();
    });
  }

  function onChartMove(ev) {
    var tip = $("chart-tooltip");
    if (!chartPoints.length) { tip.classList.add("hidden"); return; }
    var canvas = $("chart");
    var rect = canvas.getBoundingClientRect();
    var mx = ev.clientX - rect.left;
    var best = null;
    var bestDist = Infinity;
    chartPoints.forEach(function (p) {
      var dist = Math.abs(p.x - mx);
      if (dist < bestDist) { bestDist = dist; best = p; }
    });
    if (!best || bestDist > 30) { tip.classList.add("hidden"); return; }
    var d = best.d;
    clear(tip);
    tip.appendChild(el("div", null, [el("b", { text: d.up ? "UP" : "DOWN", style: "color:" + (d.up ? "var(--up)" : "var(--down)") }), " · " + fmtDateTime(d.t)]));
    tip.appendChild(el("div", { text: "Ответ: " + fmtMs(d.v) + (d.c.status_code ? " · HTTP " + d.c.status_code : "") }));
    if (d.c.error) tip.appendChild(el("div", { class: "muted", text: String(d.c.error).slice(0, 80) }));
    tip.style.left = (best.x + canvas.offsetLeft) + "px";
    tip.style.top = (best.y + canvas.offsetTop) + "px";
    tip.classList.remove("hidden");
  }

  // ------------------------------------------------------------------ init
  function init() {
    document.querySelectorAll(".tab").forEach(function (t) {
      t.addEventListener("click", function () { switchTab(t.getAttribute("data-tab")); });
    });
    $("login-form").addEventListener("submit", onLoginSubmit);
    $("register-form").addEventListener("submit", onRegisterSubmit);
    $("logout-btn").addEventListener("click", logout);
    $("refresh-btn").addEventListener("click", function () { refreshAll(); });
    $("toggle-add-btn").addEventListener("click", function () { toggleAddForm(); });
    $("cancel-add-btn").addEventListener("click", function () { toggleAddForm(false); });
    $("check-type-select").addEventListener("change", applyCheckType);
    $("add-form").addEventListener("submit", onAddSubmit);
    $("detail-close").addEventListener("click", closeDetail);
    $("chart").addEventListener("mousemove", onChartMove);
    $("chart").addEventListener("mouseleave", function () { $("chart-tooltip").classList.add("hidden"); });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeDetail(); });

    var resizeTimer = null;
    window.addEventListener("resize", function () {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(drawChart, 120);
    });
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && state.token) refreshAll();
    });

    if (!state.token) { showAuth(); return; }
    api("/api/auth/me")
      .then(function (user) { state.user = user; showApp(); })
      .catch(function (err) {
        if (!(err instanceof ApiError && err.status === 401)) { showError(err); showAuth(); }
      });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
