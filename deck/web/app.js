/* CompanionDeck 前端逻辑：状态拉取、WebSocket 实时推送、动作触发。 */
(function () {
  "use strict";

  var TOKEN_KEY = "companiondeck_token";
  var token = "";

  // 优先取 URL 上携带的口令（扫码/分享链接自带），其次用本地记住的口令
  var urlParams = new URLSearchParams(location.search);
  var urlToken = urlParams.get("token");
  if (urlToken) {
    token = urlToken;
    localStorage.setItem(TOKEN_KEY, token);
    // 口令落地后从地址栏移除，避免外泄与重复粘贴
    history.replaceState(null, "", location.pathname);
  } else {
    token = localStorage.getItem(TOKEN_KEY) || "";
  }
  var state = null;
  var tracks = [];
  var categories = [];
  var activeCatIdx = null;
  var ws = null;
  var wsRetry = 0;
  var connState = "connecting"; // connected | reconnecting | disconnected
  var fallbackTimer = null;
  var reconnectTimer = null;
  var seeking = false;
  var soundKeyword = "";

  // 收藏 / 最近播放（本地持久化，不经过服务端）
  var favs = loadJSON("cd_favs", []);
  var recent = loadJSON("cd_recent", []);

  var $ = function (id) { return document.getElementById(id); };

  function loadJSON(key, fallback) {
    try {
      var v = localStorage.getItem(key);
      return v ? JSON.parse(v) : fallback;
    } catch (e) { return fallback; }
  }

  function saveJSON(key, val) {
    try { localStorage.setItem(key, JSON.stringify(val)); } catch (e) { /* ignore */ }
  }

  function isFav(id) { return favs.indexOf(id) >= 0; }

  function toggleFav(id) {
    var i = favs.indexOf(id);
    if (i >= 0) favs.splice(i, 1); else favs.unshift(id);
    saveJSON("cd_favs", favs);
  }

  function pushRecent(id, name) {
    recent = recent.filter(function (r) { return r.id !== id; });
    recent.unshift({ id: id, name: name });
    if (recent.length > 12) recent = recent.slice(0, 12);
    saveJSON("cd_recent", recent);
  }

  /* ---------- 渲染去重：内容没变就不重建 DOM，消除高频快照导致的整块闪烁 ---------- */
  var lastSig = {};
  function changed(key, val) {
    var s = JSON.stringify(val);
    if (lastSig[key] === s) return false;
    lastSig[key] = s;
    return true;
  }

  function setText(el, txt) {
    if (el && el.textContent !== txt) el.textContent = txt;
  }

  function headers(extra) {
    var h = Object.assign({ "Content-Type": "application/json" }, extra || {});
    if (token) h["Authorization"] = "Bearer " + token;
    return h;
  }

  function api(path, opts) {
    opts = opts || {};
    opts.headers = headers(opts.headers);
    return fetch(path, opts).then(function (r) {
      if (r.status === 401) { showTokenModal(); throw new Error("unauthorized"); }
      if (!r.ok) {
        return r.json().then(function (j) {
          throw new Error(j.detail || ("HTTP " + r.status));
        }).catch(function () { throw new Error("HTTP " + r.status); });
      }
      var ct = r.headers.get("content-type") || "";
      return ct.indexOf("json") >= 0 ? r.json() : r.text();
    });
  }

  function fmtTime(ms) {
    if (!ms && ms !== 0) return "--:--";
    var s = Math.floor(ms / 1000);
    var m = Math.floor(s / 60), sec = s % 60;
    return m + ":" + (sec < 10 ? "0" : "") + sec;
  }

  /* ---------- 轻量提示 toast ---------- */
  function toast(message, kind) {
    var wrap = $("toastWrap");
    var el = document.createElement("div");
    el.className = "toast" + (kind ? " " + kind : "");
    el.textContent = message;
    wrap.appendChild(el);
    setTimeout(function () {
      el.classList.add("show");
    }, 10);
    setTimeout(function () {
      el.classList.remove("show");
      setTimeout(function () { el.remove(); }, 300);
    }, 2600);
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { toast("已复制"); });
    }
    return Promise.reject(new Error("当前浏览器不支持复制"));
  }

  /* ---------- 适配器 / 传输 / 音量 ---------- */
  function renderAdapterSelect() {
    if (!changed("adapters", [state.adapter, (state.adapters || []).map(function (a) {
      return a.name + "|" + a.available;
    })])) return;
    var sel = $("adapterSelect");
    sel.innerHTML = "";
    (state.adapters || []).forEach(function (a) {
      var opt = document.createElement("option");
      opt.value = a.name;
      opt.textContent = a.display_name + (a.available ? "" : "（离线）");
      sel.appendChild(opt);
    });
    sel.value = state.adapter || "";
    var active = (state.adapters || []).find(function (a) { return a.name === state.adapter; });
    setText($("adapterDesc"), active ? active.description : "");
  }

  function activeAdapter() {
    return (state.adapters || []).find(function (a) { return a.name === state.adapter; });
  }

  function activeCaps() {
    return activeAdapter() ? activeAdapter().capabilities || [] : [];
  }

  function renderTransport() {
    var card = $("transportCard");
    var actions = activeAdapter() ? activeAdapter().actions || [] : [];
    if (!actions.length) { card.classList.add("hidden"); return; }
    card.classList.remove("hidden");
    ["prev", "play_pause", "next", "stop"].forEach(function (act) {
      var btn = document.querySelector('[data-action="' + act + '"]');
      if (btn) btn.classList.toggle("hidden", actions.indexOf(act) < 0);
    });
    var caps = activeCaps();
    var showRandom = caps.indexOf("random") >= 0 && uiPref("show_random_button", true);
    $("btnRandom").classList.toggle("hidden", !showRandom);
  }

  function uiPref(key, fallback) {
    var ui = state && state.ui ? state.ui : {};
    return ui[key] === undefined ? fallback : ui[key];
  }

  function renderVolume() {
    var card = $("volumeCard");
    var actions = activeAdapter() ? activeAdapter().actions || [] : [];
    var hasVol = actions.indexOf("volume_up") >= 0 || actions.indexOf("volume_down") >= 0 || actions.indexOf("toggle_mute") >= 0;
    if (!hasVol) { card.classList.add("hidden"); return; }
    card.classList.remove("hidden");
    $("btnMute").classList.toggle("hidden", actions.indexOf("toggle_mute") < 0);
    $("btnVolDown").classList.toggle("hidden", actions.indexOf("volume_down") < 0);
    $("btnVolUp").classList.toggle("hidden", actions.indexOf("volume_up") < 0);
    var canRead = typeof state.volume === "number";
    $("volumeSlider").classList.toggle("hidden", !canRead);
    $("volumeLabel").classList.toggle("hidden", !canRead);
    if (canRead) {
      var slider = $("volumeSlider");
      // 拖动中不被全量刷新打断（与 renderVolumeLight 一致）
      if (document.activeElement !== slider) slider.value = state.volume;
      setText($("volumeLabel"), state.muted ? "静音" : state.volume + "%");
      setText($("btnMute"), state.muted ? "🔇" : "🔊");
    }
  }

  function renderNowPlaying() {
    var pb = state.playback || {};
    var hasInfo = pb.duration_ms > 0 || pb.status !== "stopped" || pb.track_name;
    $("npCard").classList.toggle("hidden", !hasInfo);
    if (!hasInfo) return;
    var statusText = { playing: "正在播放", paused: "已暂停", stopped: "已停止" }[pb.status] || pb.status;
    setText($("npStatus"), statusText);
    setText($("npTitle"), pb.track_name || (state.adapter_display || "") + " · " + statusText);
    var meta = [];
    if (pb.artist) meta.push(pb.artist);
    if (pb.title && pb.title !== pb.track_name) meta.push(pb.title);
    if (typeof pb.play_count === "number") meta.push("播放 " + pb.play_count + " 次");
    setText($("npMeta"), meta.join(" · "));
    var pct = pb.duration_ms > 0 ? Math.min(100, (pb.position_ms / pb.duration_ms) * 100) : 0;
    var w = pct.toFixed(2) + "%";
    if (!seeking && $("progressBar").style.width !== w) $("progressBar").style.width = w;
    setText($("timeInfo"), fmtTime(pb.position_ms) + " / " + fmtTime(pb.duration_ms));
    setText($("btnPlay"), pb.status === "playing" ? "⏸" : "▶");
    // 进度跳转能力门控
    var canSeek = activeCaps().indexOf("seek") >= 0;
    $("progressTrack").classList.toggle("no-seek", !canSeek);
  }

  function renderProfiles() {
    var row = $("profileRow");
    if (!state.profiles || !state.profiles.length) { row.classList.add("hidden"); row.innerHTML = ""; return; }
    row.classList.remove("hidden");
    if (!changed("profiles", [state.profile, state.profiles])) return;
    row.innerHTML = "";
    state.profiles.forEach(function (name) {
      var chip = document.createElement("button");
      chip.className = "chip" + (name === state.profile ? " active" : "");
      chip.textContent = name;
      chip.addEventListener("click", function () {
        api("/api/profile", { method: "POST", body: JSON.stringify({ profile: name }) })
          .then(refresh).catch(showError);
      });
      row.appendChild(chip);
    });
  }

  /* ---------- 分类 Tab ---------- */
  function renderCategories() {
    var card = $("categoryCard");
    var caps = activeCaps();
    if (caps.indexOf("categories") < 0) { card.classList.add("hidden"); return; }
    categories = state.categories || [];
    if (!categories.length) { card.classList.add("hidden"); return; }
    card.classList.remove("hidden");
    if (activeCatIdx === null || !categories.find(function (c) { return c.index === activeCatIdx; })) {
      var first = categories.find(function (c) { return !c.hidden; }) || categories[0];
      activeCatIdx = first ? first.index : null;
    }
    // Tab 内容没变就不重建，避免每次全量状态刷新时整排 Tab 闪烁
    if (!changed("cats", [activeCatIdx, categories.map(function (c) {
      return c.index + "|" + c.name + "|" + c.hidden + "|" + (c.sounds ? c.sounds.length : 0);
    })])) return;
    var tabsEl = $("catTabs");
    tabsEl.innerHTML = "";
    categories.forEach(function (c) {
      var tab = document.createElement("button");
      tab.className = "cat-tab" + (c.index === activeCatIdx ? " active" : "") + (c.hidden ? " hidden-cat" : "");
      tab.textContent = c.name + (c.sounds && c.sounds.length ? " (" + c.sounds.length + ")" : "");
      tab.addEventListener("click", function () {
        activeCatIdx = c.index;
        renderCategories();
        renderSounds();
        api("/api/category/select", { method: "POST", body: JSON.stringify({ index: c.index }) }).catch(showError);
      });
      tabsEl.appendChild(tab);
    });
  }

  /* ---------- 声音面板（按当前 Tab 分类 + 搜索过滤） ---------- */
  function currentCategory() {
    return categories.find(function (c) { return c.index === activeCatIdx; });
  }

  function matchSound(s) {
    if (!soundKeyword) return true;
    var name = (s.name || "").toLowerCase();
    var cat = (s.category || "").toLowerCase();
    return name.indexOf(soundKeyword) >= 0 || cat.indexOf(soundKeyword) >= 0;
  }

  function renderSounds() {
    var card = $("soundsCard");
    var caps = activeCaps();
    if (caps.indexOf("sounds") < 0 && caps.indexOf("categories") < 0) {
      card.classList.add("hidden"); return;
    }
    card.classList.remove("hidden");
    var sounds = state.sounds || [];
    var pbIdx = (state.playback || {}).index;

    // 先算出要展示的按钮数据，再决定是否重建 DOM
    var items = [];
    var cur = categories.length ? currentCategory() : null;
    if (cur) {
      var inCat = sounds.filter(function (s) {
        return s.category_index === cur.index || s.category === cur.name;
      });
      if (inCat.length) {
        items = inCat.filter(matchSound);
      } else if (cur.sounds && cur.sounds.length) {
        items = cur.sounds.map(function (t, i) {
          return {
            id: "cat" + cur.index + "-" + (t.index || i),
            name: t.title || t.name,
            category: cur.name,
            category_index: cur.index,
            position_in_category: i + 1,
            index: t.index,
            kind: "category_sound",
          };
        });
      }
    } else {
      items = sounds.filter(matchSound);
    }

    // 内容签名没变就跳过重建：0.5s 快照不再整块闪烁，按钮按压态/滚动位置也不丢
    if (!changed("sounds", [activeCatIdx, soundKeyword, pbIdx, favs,
      items.map(function (s) { return s.id + "|" + s.name + "|" + s.index; })])) return;

    var wrap = $("soundsWrap");
    wrap.innerHTML = "";
    if (!items.length) {
      var empty = document.createElement("div");
      empty.className = "hint";
      empty.textContent = soundKeyword ? "（没有匹配的声音）" : "（当前分类没有声音）";
      wrap.appendChild(empty);
      return;
    }
    items.forEach(function (s) { wrap.appendChild(makeSoundButton(s, pbIdx)); });
  }

  /* ---------- 收藏 / 最近播放快捷行 ---------- */
  function quickChip(id, name) {
    var b = document.createElement("button");
    b.className = "chip quick-chip";
    b.textContent = name;
    b.addEventListener("click", function () { playSound(id, name); });
    return b;
  }

  function renderQuickRows() {
    renderRecentRow();
    renderFavRow();
  }

  function renderRecentRow() {
    var wrap = $("recentRow");
    if (!recent.length) { wrap.classList.add("hidden"); wrap.innerHTML = ""; return; }
    wrap.classList.remove("hidden");
    if (!changed("recent", recent.map(function (r) { return r.id + "|" + r.name; }))) return;
    wrap.innerHTML = "";
    var label = document.createElement("span");
    label.className = "quick-label";
    label.textContent = "🕘 最近";
    wrap.appendChild(label);
    recent.forEach(function (r) { wrap.appendChild(quickChip(r.id, r.name)); });
  }

  function renderFavRow() {
    var wrap = $("favRow");
    if (!favs.length) { wrap.classList.add("hidden"); wrap.innerHTML = ""; return; }
    wrap.classList.remove("hidden");
    var all = (state && state.sounds) || [];
    var entries = favs.map(function (id) {
      var s = all.find(function (x) { return x.id === id; });
      return { id: id, name: s ? s.name : id };
    });
    if (!changed("favs", entries.map(function (e) { return e.id + "|" + e.name; }))) return;
    wrap.innerHTML = "";
    var label = document.createElement("span");
    label.className = "quick-label";
    label.textContent = "⭐ 收藏";
    wrap.appendChild(label);
    entries.forEach(function (e) { wrap.appendChild(quickChip(e.id, e.name)); });
  }

  /* ---------- 点播声音：乐观更新页头 + 滚动到顶部 ---------- */
  function playSound(id, name) {
    pushRecent(id, name);
    renderQuickRows();
    if (state) {
      state.playback = Object.assign({}, state.playback, {
        status: "playing",
        track_name: name,
        position_ms: 0,
      });
      renderNowPlaying();
      renderSounds();
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
    api("/api/sound/play", { method: "POST", body: JSON.stringify({ id: id }) })
      .then(refresh)
      .catch(showError);
  }

  function makeSoundButton(s, playingIdx) {
    var btn = document.createElement("button");
    btn.className = "sound-btn";
    if (s.index != null && s.index === playingIdx) btn.classList.add("playing");
    btn.textContent = s.name;
    if (s.category) btn.title = s.category;
    var star = document.createElement("span");
    star.className = "fav-star" + (isFav(s.id) ? " on" : "");
    star.textContent = "★";
    star.title = "收藏 / 取消收藏";
    star.addEventListener("click", function (ev) {
      ev.stopPropagation();
      toggleFav(s.id);
      star.classList.toggle("on");
      renderQuickRows();
    });
    btn.appendChild(star);
    btn.addEventListener("click", function () { playSound(s.id, s.name); });
    return btn;
  }

  function renderTracks() {
    var card = $("tracksCard");
    var caps = activeCaps();
    // 有分类能力的适配器以分类网格为主，扁平列表不再重复展示
    var canTracks = caps.indexOf("tracks") >= 0 && caps.indexOf("categories") < 0;
    card.classList.toggle("hidden", !canTracks);
    if (!canTracks) return;
    var kw = ($("trackFilter").value || "").trim().toLowerCase();
    var pbIdx = (state.playback || {}).index;
    if (!changed("tracks", [kw, pbIdx, tracks.map(function (t) { return t.index + "|" + t.name; })])) return;
    var list = $("trackList");
    list.innerHTML = "";
    var shown = 0;
    var filtered = tracks.filter(function (t) {
      return !kw || (t.name && t.name.toLowerCase().indexOf(kw) >= 0);
    });
    if (kw) {
      filtered.forEach(function (t) {
        if (shown >= 300) return;
        shown++;
        list.appendChild(makeTrackItem(t, pbIdx));
      });
    } else {
      groupItems(filtered, function (t) { return t.category || "未分类"; }).forEach(function (g) {
        if (shown >= 300) return;
        var body = document.createElement("div");
        body.className = "track-sublist group-body";
        g.items.slice(0, 300 - shown).forEach(function (t) { body.appendChild(makeTrackItem(t, pbIdx)); shown++; });
        list.appendChild(buildGroup(g, body));
      });
    }
  }

  function groupItems(arr, keyFn) {
    var groups = [], byKey = {};
    arr.forEach(function (it) {
      var k = keyFn(it) || "";
      if (!byKey[k]) { byKey[k] = []; groups.push({ key: k, items: byKey[k] }); }
      byKey[k].push(it);
    });
    return groups;
  }

  function buildGroup(group, bodyEl) {
    var g = document.createElement("div");
    g.className = "group";
    var head = document.createElement("button");
    head.type = "button";
    head.className = "group-head";
    var name = document.createElement("span");
    name.className = "group-name";
    name.textContent = group.key;
    var count = document.createElement("span");
    count.className = "group-count";
    count.textContent = group.items.length;
    var caret = document.createElement("span");
    caret.className = "group-caret";
    caret.textContent = "▾";
    head.appendChild(name); head.appendChild(count); head.appendChild(caret);
    head.addEventListener("click", function () { g.classList.toggle("collapsed"); });
    g.appendChild(head);
    g.appendChild(bodyEl);
    return g;
  }

  function makeTrackItem(t, playingIdx) {
    var li = document.createElement("div");
    li.className = "track-item";
    if (t.index != null && t.index === playingIdx) li.classList.add("playing");
    var idx = document.createElement("span");
    idx.className = "track-idx";
    idx.textContent = t.index || "";
    var name = document.createElement("span");
    name.className = "track-name";
    name.textContent = t.name;
    var meta = document.createElement("span");
    meta.className = "track-meta";
    if (t.artist || t.duration) meta.textContent = [t.artist, t.duration].filter(Boolean).join(" · ");
    var play = document.createElement("span");
    play.className = "track-play";
    play.textContent = "▶";
    li.appendChild(idx); li.appendChild(name);
    if (meta.textContent) li.appendChild(meta);
    li.appendChild(play);
    li.addEventListener("click", function () { playSound(String(t.index), t.name); });
    return li;
  }

  /* 目标软件离线引导卡：恢复在线自动消失（复用后端迟滞探测，不闪烁） */
  function renderOffline() {
    var card = $("offlineCard");
    if (!card || !state) return;
    var offline = state.adapter && !state.adapter_available;
    card.classList.toggle("hidden", !offline);
    if (offline) $("offlineName").textContent = state.adapter_display || state.adapter;
  }

  function render() {
    renderAdapterSelect();
    renderTransport();
    renderVolume();
    renderNowPlaying();
    renderProfiles();
    renderCategories();
    renderSounds();
    renderTracks();
    renderQuickRows();
    renderConn();
    renderOffline();
    $("verTag").textContent = state.version ? "v" + state.version : "";
    renderPttDot();
    $("btnQr").classList.toggle("hidden", !uiPref("show_qr_button", true));
  }

  /* 服务端连接状态：与「目标软件是否在线」分开显示，避免互相覆盖 */
  function renderConn() {
    var dot = $("statusDot");
    var txt = $("connText");
    if (connState === "connected") {
      dot.className = "dot ok";
      txt.textContent = "已连接";
    } else if (connState === "reconnecting") {
      dot.className = "dot warn";
      txt.textContent = "重连中…";
    } else {
      dot.className = "dot err";
      txt.textContent = "已断开";
    }
  }

  function renderLight() {
    renderPttDot();
    renderNowPlaying();
    renderVolumeLight();
    renderMeter();
    renderSounds();
    renderOffline();
  }

  function renderVolumeLight() {
    var canRead = typeof state.volume === "number";
    if (!canRead) return;
    var slider = $("volumeSlider");
    if (document.activeElement !== slider) {
      slider.value = state.volume;
      $("volumeLabel").textContent = state.muted ? "静音" : state.volume + "%";
      $("btnMute").textContent = state.muted ? "🔇" : "🔊";
    }
  }

  var shownPeak = 0;

  function renderMeter() {
    var bar = $("meterBar");
    if (!bar) return;
    var peak = typeof state.meter_peak === "number" ? state.meter_peak : null;
    // 读取失败时保持并缓慢衰减，避免电平条闪零；正常读数取「新值与余量」较大者，下落平滑
    if (peak === null) peak = shownPeak * 0.6;
    else peak = Math.max(peak, shownPeak * 0.5);
    shownPeak = peak;
    var pct = Math.max(0, Math.min(100, peak * 100));
    var w = pct.toFixed(1) + "%";
    if (bar.style.width !== w) bar.style.width = w;
  }

  var connAutoShown = false;

  function refresh(silent) {
    return api("/api/state").then(function (s) {
      state = s;
      render();
      // 电脑本机首次打开：自动弹出连接中心（扫码页），手机端不打扰
      if (!connAutoShown && !loadJSON("cd_conn_seen", false) &&
          /^(127\.0\.0\.1|localhost|\[::1\])$/.test(location.hostname)) {
        connAutoShown = true;
        saveJSON("cd_conn_seen", true);
        openQr();
      }
      return loadTracks();
    }).catch(function (e) {
      if (e.message !== "unauthorized" && !silent) showError(e);
    });
  }

  /* ---------- 进度条拖动跳转 ---------- */
  function bindProgressSeek() {
    var track = $("progressTrack");
    var bar = $("progressBar");
    function seekFromEvent(ev) {
      var rect = track.getBoundingClientRect();
      var x = (ev.clientX || (ev.touches && ev.touches[0].clientX) || 0) - rect.left;
      var pct = Math.max(0, Math.min(1, x / rect.width));
      var dur = (state.playback || {}).duration_ms || 0;
      if (dur > 0) {
        bar.style.width = (pct * 100) + "%";
        return Math.round(pct * dur);
      }
      return null;
    }
    var moved = false;
    track.addEventListener("pointerdown", function (ev) {
      if (track.classList.contains("no-seek")) return;
      seeking = true; moved = false;
      var pos = seekFromEvent(ev);
      if (pos != null) bar.style.width = ((pos / (state.playback || {}).duration_ms) * 100) + "%";
    });
    track.addEventListener("pointermove", function (ev) {
      if (!seeking) return;
      var pos = seekFromEvent(ev);
      if (pos != null) { bar.style.width = ((pos / (state.playback || {}).duration_ms) * 100) + "%"; moved = true; }
    });
    track.addEventListener("pointerup", function (ev) {
      if (!seeking) return;
      var pos = seekFromEvent(ev);
      if (pos != null && moved) {
        api("/api/seek", { method: "POST", body: JSON.stringify({ position_ms: pos }) }).catch(showError);
      }
      seeking = false;
    });
    track.addEventListener("pointercancel", function () { seeking = false; });
  }

  /* ---------- 动作绑定 ---------- */
  function bindActions() {
    document.querySelectorAll("[data-action]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var act = btn.getAttribute("data-action");
        api("/api/transport/" + act, { method: "POST" }).then(refresh).catch(showError);
      });
    });

    $("btnRandom").addEventListener("click", function () {
      api("/api/sound/random", { method: "POST" }).then(refresh).catch(showError);
    });

    $("btnCatRandom").addEventListener("click", function () {
      if (activeCatIdx == null) { showError(new Error("请先选择分类")); return; }
      api("/api/sound/random-from-category", { method: "POST", body: JSON.stringify({ category_index: activeCatIdx }) })
        .then(refresh).catch(showError);
    });

    $("btnReload").addEventListener("click", function () { refresh().then(function () { toast("声音列表已刷新"); }); });

    $("btnCatPrev").addEventListener("click", function () {
      api("/api/category/prev", { method: "POST" }).then(function (s) { state = s; render(); }).catch(showError);
    });
    $("btnCatNext").addEventListener("click", function () {
      api("/api/category/next", { method: "POST" }).then(function (s) { state = s; render(); }).catch(showError);
    });

    $("adapterSelect").addEventListener("change", function () {
      api("/api/adapter", { method: "POST", body: JSON.stringify({ adapter: this.value }) })
        .then(function (s) { state = s; return loadTracks(); })
        .then(render)
        .catch(showError);
    });

    $("audioDeviceSelect").addEventListener("change", function () {
      var devId = this.value || null;
      api("/api/audio-meter-device", { method: "POST", body: JSON.stringify({ device_id: devId }) })
        .then(function () { state.meter_device = devId; toast("监测端点已切换"); })
        .catch(showError);
    });

    var slider = $("volumeSlider");
    slider.addEventListener("input", function () {
      $("volumeLabel").textContent = this.value + "%";
    });
    slider.addEventListener("change", function () {
      api("/api/volume", { method: "POST", body: JSON.stringify({ volume: parseInt(this.value, 10) }) })
        .then(function (res) {
          if (res && typeof res.volume === "number") {
            state.volume = res.volume;
            state.muted = res.muted;
            renderVolumeLight();
          }
        })
        .catch(showError);
    });

    $("trackFilter").addEventListener("input", renderTracks);
    $("soundFilter").addEventListener("input", function () {
      soundKeyword = (this.value || "").trim().toLowerCase();
      renderSounds();
    });

    bindProgressSeek();

    // 连接中心弹窗
    $("btnQr").addEventListener("click", openQr);
    $("btnQrClose").addEventListener("click", function () { $("qrModal").classList.add("hidden"); });
    $("btnQrCopy").addEventListener("click", function () { copyText(qrUrl()).catch(showError); });
    $("btnConnCopyToken").addEventListener("click", function () {
      var t = connInfo && connInfo.token;
      if (t) copyText(t).catch(showError);
    });
    $("btnUsbRetry").addEventListener("click", function () {
      $("usbStatus").textContent = "正在重试…";
      api("/api/usb-bridge", { method: "POST" }).then(function (usb) {
        if (connInfo) connInfo.usb = usb;
        renderUsbStatus();
        if (usb.ok) {
          toast("USB 直连已就绪");
          api("/api/connection").then(function (info) { connInfo = info; renderConnChannels(); }).catch(function () {});
        }
      }).catch(function (e) { $("usbStatus").textContent = "重试失败：" + e.message; });
    });

    // 设置弹窗
    $("btnSettings").addEventListener("click", openSettings);
    $("btnSetClose").addEventListener("click", function () { $("setModal").classList.add("hidden"); });
    $("btnSetSave").addEventListener("click", saveSettings);
    $("pttModeHold").addEventListener("click", function () { pttMode = "hold"; renderPttMode(); });
    $("pttModeTap").addEventListener("click", function () { pttMode = "tap"; renderPttMode(); });
    [["pttLead", "pttLeadVal"], ["pttTap", "pttTapVal"], ["pttTail", "pttTailVal"]].forEach(function (pair) {
      $(pair[0]).addEventListener("input", function () { $(pair[1]).textContent = this.value + "ms"; });
    });
    $("btnPttTest").addEventListener("click", function () {
      var msg = $("pttTestMsg");
      msg.textContent = "正在试按…";
      api("/api/ptt/test", { method: "POST" }).then(function (r) {
        msg.textContent = "已按下并松开「" + r.key + "」，请确认游戏内语音是否被激活";
      }).catch(function (e) { msg.textContent = "试按失败：" + e.message; });
    });
  }

  /* ---------- 设置弹窗（PTT 自动按键 + 关于） ---------- */
  var pttMode = "hold";

  function renderPttMode() {
    $("pttModeHold").classList.toggle("active", pttMode === "hold");
    $("pttModeTap").classList.toggle("active", pttMode === "tap");
  }

  function renderAudioDevices() {
    var sel = $("audioDeviceSelect");
    if (!sel) return;
    var devices = state.audio_devices || [];
    sel.innerHTML = "";
    var auto = document.createElement("option");
    auto.value = "";
    auto.textContent = "自动（默认虚拟声卡 / 麦克风）";
    sel.appendChild(auto);
    devices.forEach(function (d) {
      var opt = document.createElement("option");
      opt.value = d.id;
      var prefix = d.flow === "capture" ? "🎙 " : "🔊 ";
      opt.textContent = prefix + d.name;
      sel.appendChild(opt);
    });
    sel.value = state.meter_device || "";
  }

  function openSettings() {
    $("setModal").classList.remove("hidden");
    $("pttTestMsg").textContent = "";
    if (state) renderAudioDevices();
    api("/api/ptt").then(function (p) {
      $("pttEnabled").checked = !!p.enabled;
      $("pttKey").value = p.key || "V";
      pttMode = p.mode === "tap" ? "tap" : "hold";
      renderPttMode();
      $("pttLead").value = p.lead_ms; $("pttLeadVal").textContent = p.lead_ms + "ms";
      $("pttTap").value = p.tap_ms; $("pttTapVal").textContent = p.tap_ms + "ms";
      $("pttTail").value = p.tail_ms; $("pttTailVal").textContent = p.tail_ms + "ms";
    }).catch(showError);
  }

  function saveSettings() {
    var payload = {
      enabled: $("pttEnabled").checked,
      key: $("pttKey").value.trim() || "V",
      mode: pttMode,
      lead_ms: parseInt($("pttLead").value, 10),
      tap_ms: parseInt($("pttTap").value, 10),
      tail_ms: parseInt($("pttTail").value, 10),
    };
    api("/api/ptt", { method: "POST", body: JSON.stringify(payload) })
      .then(function () {
        state.ptt_enabled = payload.enabled;
        renderPttDot();
        $("setModal").classList.add("hidden");
        toast("设置已保存");
      })
      .catch(showError);
  }

  /* ---------- PTT 状态点 ---------- */
  function renderPttDot() {
    var dot = $("pttDot");
    if (!state || !state.ptt_enabled) { dot.classList.add("hidden"); return; }
    dot.classList.remove("hidden");
    dot.classList.toggle("holding", !!state.ptt_holding);
    dot.title = state.ptt_holding ? "语音键按住中" : "自动按键已启用（未按住）";
  }

  function loadTracks() {
    var active = activeAdapter();
    if (!active || active.capabilities.indexOf("tracks") < 0) { tracks = []; return Promise.resolve(); }
    return api("/api/tracks").then(function (list) {
      tracks = list || [];
    }).catch(function () { tracks = []; });
  }

  /* ---------- 连接中心（扫码 + 通道地址 + USB 直连 + 口令） ---------- */
  var connInfo = null;

  function qrUrl() {
    if (connInfo && connInfo.qr_url) return connInfo.qr_url;
    var base = location.origin + location.pathname;
    return token ? base + "?token=" + encodeURIComponent(token) : base;
  }

  function renderConnChannels() {
    var wrap = $("connChannels");
    wrap.innerHTML = "";
    var channels = (connInfo && connInfo.channels) || [];
    if (!channels.length) {
      var hint = document.createElement("div");
      hint.className = "hint";
      hint.textContent = "未检测到局域网/热点地址，请检查电脑网络连接。";
      wrap.appendChild(hint);
      return;
    }
    channels.forEach(function (ch) {
      var row = document.createElement("div");
      row.className = "conn-channel";
      var head = document.createElement("div");
      head.className = "conn-ch-head";
      var name = document.createElement("span");
      name.className = "conn-ch-name";
      name.textContent = ch.channel + (connInfo.recommended === ch.channel ? " ★推荐" : "");
      var copy = document.createElement("button");
      copy.className = "chip";
      copy.textContent = "复制";
      copy.addEventListener("click", function () {
        var u = ch.url + (token ? "?token=" + encodeURIComponent(token) : "");
        copyText(u).catch(showError);
      });
      head.appendChild(name);
      head.appendChild(copy);
      var url = document.createElement("div");
      url.className = "conn-ch-url";
      url.textContent = ch.url;
      var hint = document.createElement("div");
      hint.className = "hint";
      hint.textContent = ch.hint || "";
      row.appendChild(head);
      row.appendChild(url);
      row.appendChild(hint);
      wrap.appendChild(row);
    });
  }

  function renderUsbStatus() {
    var el = $("usbStatus");
    var usb = (connInfo && connInfo.usb) || {};
    if (!usb.attempted) { el.textContent = "检测中…"; return; }
    el.textContent = (usb.ok ? "✔ " : "✘ ") + (usb.msg || "");
    el.className = "set-info" + (usb.ok ? " usb-ok" : "");
  }

  function openQr() {
    var modal = $("qrModal");
    var wrap = $("qrWrap");
    var addr = $("qrAddr");
    wrap.innerHTML = "正在生成…";
    addr.textContent = "";
    modal.classList.remove("hidden");
    api("/api/connection").then(function (info) {
      connInfo = info;
      renderConnChannels();
      renderUsbStatus();
      $("connToken").textContent = info.token || "（已关闭口令）";
      var url = qrUrl();
      var img = new Image();
      img.src = "/api/qr?url=" + encodeURIComponent(url);
      img.alt = "扫码连接二维码";
      img.style.maxWidth = "100%";
      img.onload = function () { wrap.innerHTML = ""; wrap.appendChild(img); };
      img.onerror = function () {
        wrap.innerHTML = '<p style="color:#0b0e13;font-size:13px;">二维码库未安装，请手动复制地址：</p>';
        var code = document.createElement("div");
        code.textContent = url;
        code.style.cssText = "color:#0b0e13;word-break:break-all;font-size:12px;margin-top:8px;";
        wrap.appendChild(code);
      };
      addr.textContent = "扫码地址：" + url;
    }).catch(function (e) {
      wrap.innerHTML = "";
      addr.textContent = "连接信息获取失败：" + e.message;
    });
  }

  /* ---------- WebSocket：自动重连 + 断线兜底轮询 ---------- */
  function connectWs() {
    if (!token) return;
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
    try { if (ws) ws.close(); } catch (e) { /* ignore */ }
    var proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(proto + "://" + location.host + "/ws?token=" + encodeURIComponent(token));
    ws.onopen = function () {
      wsRetry = 0;
      setConnState("connected");
      stopFallbackPoll();
      refresh(); // 重连成功后补一次全量同步，补齐列表/分类/偏好
    };
    ws.onmessage = function (ev) {
      try {
        var s = JSON.parse(ev.data);
        if (!state) { state = s; render(); return; }
        // 适配器/版本变化：全量刷新，避免残留旧列表（轻量快照不带这两个字段，跳过）
        if ((s.adapter || s.version) && (s.adapter !== state.adapter || s.version !== state.version)) {
          state = s;
          render();
          loadTracks();
          return;
        }
        state.adapter_available = s.adapter_available;
        state.playback = s.playback;
        state.volume = s.volume;
        state.muted = s.muted;
        state.meter_peak = s.meter_peak;
        state.profile = s.profile;
        state.profiles = s.profiles;
        state.adapters = s.adapters;
        state.ptt_enabled = s.ptt_enabled;
        state.ptt_holding = s.ptt_holding;
        if (s.categories) state.categories = s.categories;
        if (s.sounds) state.sounds = s.sounds;
        renderLight();
      } catch (e) { /* ignore */ }
    };
    ws.onerror = function () { /* onclose 会统一触发重连 */ };
    ws.onclose = function () {
      wsRetry++;
      scheduleReconnect();
      startFallbackPoll();
    };
  }

  function scheduleReconnect() {
    if (reconnectTimer) clearTimeout(reconnectTimer);
    setConnState("reconnecting");
    var backoff = Math.min(15000, 800 * Math.pow(2, Math.min(wsRetry, 5)));
    var jitter = Math.random() * 500;
    reconnectTimer = setTimeout(function () { connectWs(); }, backoff + jitter);
  }

  function startFallbackPoll() {
    if (fallbackTimer) return;
    fallbackTimer = setInterval(function () { refresh(true); }, 3000);
  }

  function stopFallbackPoll() {
    if (fallbackTimer) { clearInterval(fallbackTimer); fallbackTimer = null; }
  }

  function setConnState(next) {
    if (connState === next) return;
    connState = next;
    renderConn();
  }

  // 网络恢复 / 页面回到前台时主动重连
  window.addEventListener("online", function () { connectWs(); });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) connectWs();
  });

  /* ---------- 令牌与错误 ---------- */
  function showTokenModal() {
    var input = $("tokenInput");
    if (token && !input.value) input.value = token;
    $("tokenModal").classList.remove("hidden");
    input.focus();
  }

  function hideTokenModal() {
    $("tokenModal").classList.add("hidden");
  }

  function showError(err) {
    var msg = (err && err.message) ? err.message : "操作失败";
    toast(msg, "err");
    console.error("[CompanionDeck]", err);
  }

  $("btnTokenOk").addEventListener("click", function () {
    var t = $("tokenInput").value.trim();
    if (!t) return;
    token = t;
    localStorage.setItem(TOKEN_KEY, t);
    hideTokenModal();
    loadVersion();
    refresh();
    connectWs();
  });

  /* ---------- 版本信息 ---------- */
  function loadVersion() {
    api("/api/version").then(function (v) {
      var nowText = v.current ? "v" + v.current : "";
      var newHtml = "";
      if (v.update_available && v.latest) {
        newHtml = ' · <a href="' + (v.url || "#") + '" target="_blank" rel="noopener" style="color:#4ade80">🎉 有新版本 v' + v.latest + "</a>";
      } else if (v.checked && v.latest) {
        newHtml = " · 已是最新";
      }
      if (nowText) $("verNow").textContent = nowText;
      $("verNew").innerHTML = newHtml;
      $("setVerNow").textContent = nowText;
      $("setVerNew").innerHTML = newHtml;
    }).catch(function () { /* 离线时静默 */ });
  }

  /* ---------- 启动 ---------- */
  // 进度条本地平滑推进：后端快照间隔内按播放状态前移位置，避免条形图一跳一跳
  setInterval(function () {
    if (!state || seeking) return;
    var pb = state.playback;
    if (!pb || pb.status !== "playing" || pb.duration_ms <= 0) return;
    pb.position_ms = Math.min(pb.duration_ms, pb.position_ms + 250);
    renderNowPlaying();
  }, 250);

  bindActions();
  loadVersion();
  refresh();
  connectWs();
})();
