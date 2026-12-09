/* 持久母带工作卷 —— 前端逻辑（原生 JS，无依赖；与单次合成 app.js 并存） */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };

  var state = { volumeId: "", punchToken: "", punchSide: "left",
                punchFile: null, punchPreview: null, busy: false };

  function formatBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KiB";
    if (n < 1073741824) return (n / 1048576).toFixed(2) + " MiB";
    return (n / 1073741824).toFixed(2) + " GiB";
  }

  function formatNumber(n) {
    return Number(n).toLocaleString("zh-CN");
  }

  function readString(view, offset, length) {
    var s = "";
    for (var i = 0; i < length; i++) {
      var c = view.getUint8(offset + i);
      if (c === 0) break;
      s += String.fromCharCode(c);
    }
    return s;
  }

  function parseWavInfo(file) {
    return file.slice(0, 65536).arrayBuffer().then(function (buf) {
      var view = new DataView(buf);
      var info = { ok: false };
      if (buf.byteLength < 12) { info.error = "文件不足 12 字节"; return info; }
      if (readString(view, 0, 4) !== "RIFF" ||
          readString(view, 8, 4) !== "WAVE") {
        info.error = "缺少 RIFF/WAVE 签名"; return info;
      }
      var pos = 12;
      while (pos + 8 <= buf.byteLength) {
        var id = readString(view, pos, 4);
        var size = view.getUint32(pos + 4, true);
        var dataOff = pos + 8;
        if (id === "fmt " && size >= 16 && dataOff + 16 <= buf.byteLength) {
          info.format = view.getUint16(dataOff, true);
          info.channels = view.getUint16(dataOff + 2, true);
          info.rate = view.getUint32(dataOff + 4, true);
          info.bits = view.getUint16(dataOff + 14, true);
        } else if (id === "bext" && size >= 346 && dataOff + 346 <= buf.byteLength) {
          try { info.timeReference = Number(view.getBigUint64(dataOff + 338, true)); }
          catch (e) { /* 旧浏览器无 BigInt */ }
        }
        pos = dataOff + size + (size & 1);
        if (pos > buf.byteLength) break;
      }
      info.ok = true;
      return info;
    }).catch(function () { return { ok: false, error: "无法读取文件头" }; });
  }

  function renderMiniSlot(drop, file, info) {
    var empty = drop.querySelector(".dz-empty");
    var filled = drop.querySelector(".dz-file");
    if (!file) {
      if (filled) filled.hidden = true;
      empty.hidden = false;
      return;
    }
    var nameEl = filled.querySelector(".dz-name");
    var metaEl = filled.querySelector(".dz-meta");
    empty.hidden = true;
    filled.hidden = false;
    nameEl.textContent = file.name;
    var lines = [formatBytes(file.size)];
    if (info && info.ok) {
      if (info.rate) lines.push(info.rate + " Hz · " +
        (info.channels === 1 ? "单声道" : info.channels + " 声道") +
        " · " + (info.bits || "?") + "-bit");
      if (typeof info.timeReference === "number")
        lines.push("TimeReference = " + info.timeReference);
    } else if (info && info.error) {
      lines.push("⚠ 预览提示：" + info.error + "（服务端权威校验）");
    }
    metaEl.textContent = lines.join("\n");
  }

  function wireDrop(dropId, inputId, onPick) {
    var drop = $(dropId), input = $(inputId);
    drop.addEventListener("click", function () { input.click(); });
    drop.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); input.click(); }
    });
    input.addEventListener("change", function () {
      var f = input.files && input.files[0];
      if (f) parseWavInfo(f).then(function (info) { onPick(f, info); });
    });
    ["dragenter", "dragover"].forEach(function (evt) {
      drop.addEventListener(evt, function (ev) {
        ev.preventDefault(); ev.stopPropagation(); drop.classList.add("dragover");
      });
    });
    ["dragleave", "dragend"].forEach(function (evt) {
      drop.addEventListener(evt, function (ev) {
        ev.preventDefault(); ev.stopPropagation(); drop.classList.remove("dragover");
      });
    });
    drop.addEventListener("drop", function (ev) {
      ev.preventDefault(); ev.stopPropagation(); drop.classList.remove("dragover");
      var files = ev.dataTransfer && ev.dataTransfer.files;
      if (!files || !files.length) return;
      var dt = new DataTransfer();
      dt.items.add(files[0]);
      input.files = dt.files;
      parseWavInfo(files[0]).then(function (info) { onPick(files[0], info); });
    });
  }

  // --- build-form slots ----------------------------------------------------
  var buildFiles = { left: null, right: null };
  wireDrop("vleft-drop", "vleft-input", function (f, info) {
    buildFiles.left = f; renderMiniSlot($("vleft-drop"), f, info);
  });
  wireDrop("vright-drop", "vright-input", function (f, info) {
    buildFiles.right = f; renderMiniSlot($("vright-drop"), f, info);
  });
  wireDrop("punch-drop", "punch-input", function (f, info) {
    state.punchFile = f;
    $("punch-file-name").textContent = f.name + " · " + formatBytes(f.size) +
      (info && info.ok && info.rate ? " · " + info.rate + " Hz" : "");
    resetStagedPunch();
  });

  // --- panels --------------------------------------------------------------
  function hideVolPanels() {
    $("vol-error-box").hidden = true;
    $("vol-success-box").hidden = true;
  }

  function showVolError(err, title) {
    hideVolPanels();
    $("vol-error-title").textContent = title || "操作失败，现行版本未改变";
    var detail = $("vol-error-detail");
    detail.innerHTML = "";
    var code = document.createElement("span");
    code.className = "error-code";
    code.textContent = err.code || "ERROR";
    detail.appendChild(code);
    var meta = document.createElement("div");
    meta.className = "error-meta";
    if (err.file) {
      var f = document.createElement("span");
      var fb = document.createElement("b");
      fb.textContent = "文件：";
      f.appendChild(fb);
      f.appendChild(document.createTextNode(err.file));
      meta.appendChild(f);
    }
    if (typeof err.offset === "number") {
      var o = document.createElement("span");
      var ob = document.createElement("b");
      ob.textContent = "出错偏移：";
      o.appendChild(ob);
      o.appendChild(document.createTextNode(
        err.offset + " (0x" + err.offset.toString(16) + ")"));
      meta.appendChild(o);
    }
    detail.appendChild(meta);
    var msg = document.createElement("div");
    msg.className = "error-message";
    msg.textContent = err.message || "未知错误";
    detail.appendChild(msg);
    $("vol-error-box").hidden = false;
    $("vol-error-box").scrollIntoView({ behavior: "smooth", block: "center" });
  }

  function showVolSuccess(title, lines) {
    hideVolPanels();
    $("vol-success-title").textContent = title;
    var box = $("vol-success-detail");
    box.innerHTML = "";
    (lines || []).forEach(function (t) {
      var d = document.createElement("div");
      d.textContent = t;
      box.appendChild(d);
    });
    $("vol-success-box").hidden = false;
    $("vol-success-box").scrollIntoView({ behavior: "smooth", block: "center" });
  }

  function setBusy(busy) {
    state.busy = busy;
    ["vol-create-btn", "punch-stage-btn", "vol-compact-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) {
        btn.disabled = busy;
        var sp = btn.querySelector(".spinner");
        if (sp) sp.hidden = !busy;
      }
    });
    $("vol-load-btn").disabled = busy;
    $("vol-list-btn").disabled = busy;
    $("vol-download-btn").disabled = busy;
    $("vol-download-old-btn").disabled = busy;
    $("vol-refresh-btn").disabled = busy;
  }

  function api(method, url, formData) {
    return fetch(url, { method: method, body: formData || undefined })
      .then(function (resp) {
        var ct = resp.headers.get("Content-Type") || "";
        if (ct.indexOf("application/json") !== -1) {
          return resp.json().then(function (body) {
            if (!resp.ok) {
              var err = (body && body.error) ? body.error : body;
              throw err;
            }
            return body;
          });
        }
        if (!resp.ok) {
          throw { code: "HTTP_" + resp.status,
                  message: "服务器返回 HTTP " + resp.status };
        }
        return resp;
      });
  }

  // --- status rendering ----------------------------------------------------
  function trackLine(t) {
    if (!t) return "—";
    return (t.source || "?") + " · " + formatNumber(t.frames) +
      " 帧 · TimeReference=" + formatNumber(t.time_reference);
  }

  function renderStatus(st) {
    state.volumeId = st.id;
    $("vol-id-input").value = st.id;
    $("vol-work").hidden = false;
    $("stat-version").textContent = "v" + st.current_version;
    $("stat-frames").textContent = formatNumber(st.frames);
    $("stat-tr").textContent = st.time_reference == null ? "—"
      : formatNumber(st.time_reference);
    $("stat-disk").textContent = formatBytes(st.disk_bytes);
    $("stat-render").textContent = formatBytes(st.render_bytes);
    $("stat-versions").textContent = String(st.versions_on_disk);
    $("line-left").textContent = trackLine(st.tracks && st.tracks.left);
    $("line-right").textContent = trackLine(st.tracks && st.tracks.right);
    $("vol-old-version").max = st.current_version;
    $("vol-old-version").placeholder = "1 .. " + st.current_version;
  }

  function refresh() {
    if (!state.volumeId) return Promise.resolve();
    return api("GET", "/api/volumes/" + state.volumeId)
      .then(function (body) { renderStatus(body.status); })
      .catch(function (err) { showVolError(err, "状态刷新失败"); });
  }

  // --- create volume -------------------------------------------------------
  $("vol-create-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    if (!buildFiles.left || !buildFiles.right) {
      showVolError({ code: "MISSING_FILES",
        message: "建卷需要分别选择左、右两个 BWF 文件。" });
      return;
    }
    hideVolPanels();
    setBusy(true);
    var fd = new FormData();
    fd.append("left", buildFiles.left, buildFiles.left.name);
    fd.append("right", buildFiles.right, buildFiles.right.name);
    api("POST", "/api/volumes", fd)
      .then(function (body) {
        resetStagedPunch();
        renderStatus(body.status);
        showVolSuccess("工作卷已建立（第 1 版）", [
          "工作卷 ID：" + body.volume_id,
          "总帧数：" + formatNumber(body.status.frames),
          "卷磁盘占用：" + formatBytes(body.status.disk_bytes),
          "请妥善保存 ID，用于后续补录、下载与整理。",
        ]);
      })
      .catch(function (err) { showVolError(err, "建卷失败，未创建任何工作卷"); })
      .finally(function () { setBusy(false); });
  });

  // --- load / list ---------------------------------------------------------
  $("vol-load-btn").addEventListener("click", function () {
    var id = $("vol-id-input").value.trim().toLowerCase();
    if (!/^[0-9a-f]{32}$/.test(id)) {
      showVolError({ code: "BAD_VOLUME_ID",
        message: "工作卷 ID 应为 32 位十六进制字符串。" });
      return;
    }
    hideVolPanels();
    setBusy(true);
    api("GET", "/api/volumes/" + id)
      .then(function (body) { resetStagedPunch(); renderStatus(body.status); })
      .catch(function (err) { showVolError(err, "工作卷载入失败"); })
      .finally(function () { setBusy(false); });
  });

  $("vol-list-btn").addEventListener("click", function () {
    hideVolPanels();
    setBusy(true);
    api("GET", "/api/volumes")
      .then(function (body) {
        var pick = $("vol-pick");
        pick.innerHTML = "";
        pick.hidden = false;
        if (!body.volumes.length) {
          pick.textContent = "当前还没有工作卷。";
          return;
        }
        body.volumes.forEach(function (st) {
          var b = document.createElement("button");
          b.type = "button";
          b.className = "btn btn-ghost btn-sm vol-pick-btn";
          b.textContent = st.id.slice(0, 8) + "… v" + st.current_version +
            " · " + formatBytes(st.disk_bytes);
          b.addEventListener("click", function () {
            $("vol-id-input").value = st.id;
            $("vol-load-btn").click();
          });
          pick.appendChild(b);
        });
      })
      .catch(function (err) { showVolError(err, "列出工作卷失败"); })
      .finally(function () { setBusy(false); });
  });

  // --- punch staging / confirm / cancel -----------------------------------
  function resetStagedPunch() {
    state.punchToken = "";
    state.punchPreview = null;
    $("punch-confirm-btn").disabled = true;
    $("punch-cancel-btn").disabled = true;
    $("punch-preview").hidden = true;
    $("punch-preview").innerHTML = "";
    $("punch-note").textContent = "";
  }

  document.querySelectorAll('input[name="punch-side"]').forEach(function (r) {
    r.addEventListener("change", function () {
      state.punchSide = document.querySelector(
        'input[name="punch-side"]:checked').value;
      resetStagedPunch();
    });
  });

  $("vol-punch-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    if (!state.volumeId) {
      showVolError({ code: "NO_VOLUME", message: "请先建立或载入工作卷。" });
      return;
    }
    if (!state.punchFile) {
      showVolError({ code: "MISSING_FILES",
        message: "请先选择补录 BWF 文件。" });
      return;
    }
    hideVolPanels();
    resetStagedPunch();
    setBusy(true);
    var fd = new FormData();
    fd.append("side", state.punchSide);
    fd.append("file", state.punchFile, state.punchFile.name);
    api("POST", "/api/volumes/" + state.volumeId + "/punches", fd)
      .then(function (body) {
        state.punchToken = body.punch_token;
        state.punchPreview = body;
        $("punch-confirm-btn").disabled = false;
        $("punch-cancel-btn").disabled = false;
        var pv = $("punch-preview");
        pv.hidden = false;
        pv.innerHTML = "";
        [
          "暂存成功（现行版未改变）：补录 " +
            (body.side === "left" ? "左轨" : "右轨") + " · 来源 " + body.source,
          "基准版 v" + body.base_version + " → 确认后生成 v" +
            body.planned_version,
          "预计成片总帧数 " + formatNumber(body.planned_frames) +
            " · TimeReference=" + formatNumber(body.planned_time_reference) +
            " · 成片 " + formatBytes(body.planned_render_bytes),
        ].forEach(function (t) {
          var d = document.createElement("div");
          d.textContent = t;
          pv.appendChild(d);
        });
        showVolSuccess("补录件已暂存，等待确认", [
          "确认后才会覆写对应轨道并返回递增版号；取消或关闭页面均不影响现行版。",
        ]);
      })
      .catch(function (err) { showVolError(err, "补录校验失败，现行版本未改变"); })
      .finally(function () { setBusy(false); });
  });

  $("punch-confirm-btn").addEventListener("click", function () {
    if (!state.punchToken) return;
    hideVolPanels();
    setBusy(true);
    api("POST", "/api/volumes/" + state.volumeId + "/punches/" + state.punchToken)
      .then(function (body) {
        resetStagedPunch();
        renderStatus(body.status);
        showVolSuccess("补录已确认，新版本已生成", [
          "当前版号：v" + body.version,
          "总帧数：" + formatNumber(body.status.frames),
          "卷磁盘占用：" + formatBytes(body.status.disk_bytes),
        ]);
      })
      .catch(function (err) { showVolError(err, "确认补录失败，现行版本未改变"); })
      .finally(function () { setBusy(false); });
  });

  $("punch-cancel-btn").addEventListener("click", function () {
    if (!state.punchToken) return;
    setBusy(true);
    api("DELETE", "/api/volumes/" + state.volumeId + "/punches/" + state.punchToken)
      .then(function (body) {
        resetStagedPunch();
        renderStatus(body.status);
        showVolSuccess("已放弃暂存补录", ["现行版本未改变。"]);
      })
      .catch(function (err) { showVolError(err, "取消暂存失败"); })
      .finally(function () { setBusy(false); });
  });

  // --- downloads -----------------------------------------------------------
  function triggerDownload(version) {
    var url = "/api/volumes/" + state.volumeId + "/download" +
      (version ? "/" + version : "");
    setBusy(true);
    // A plain navigation lets the browser stream the attachment without
    // buffering the whole master in page memory; the server keeps this
    // exact version pinned until the transfer finishes.
    var a = document.createElement("a");
    a.href = url;
    a.download = "master-v" + (version || "current") + ".wav";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { setBusy(false); }, 1500);
  }

  $("vol-download-btn").addEventListener("click", function () {
    if (!state.volumeId) {
      showVolError({ code: "NO_VOLUME", message: "请先建立或载入工作卷。" });
      return;
    }
    triggerDownload(0);
  });

  $("vol-download-old-btn").addEventListener("click", function () {
    if (!state.volumeId) return;
    var v = parseInt($("vol-old-version").value, 10);
    if (!v || v < 1) {
      showVolError({ code: "BAD_VERSION", message: "请输入有效的版号。" });
      return;
    }
    triggerDownload(v);
  });

  // --- compaction ----------------------------------------------------------
  $("vol-compact-btn").addEventListener("click", function () {
    if (!state.volumeId) return;
    hideVolPanels();
    setBusy(true);
    api("POST", "/api/volumes/" + state.volumeId + "/compact")
      .then(function (body) {
        renderStatus(body.status);
        showVolSuccess("空间整理完成", [
          "释放：" + formatBytes(body.compact.freed_bytes),
          "整理后卷占用：" + formatBytes(body.compact.after_bytes),
          "保留版本：" + body.compact.kept_versions.map(function (v) {
            return "v" + v;
          }).join("、"),
        ]);
      })
      .catch(function (err) { showVolError(err, "空间整理失败"); })
      .finally(function () { setBusy(false); });
  });

  $("vol-refresh-btn").addEventListener("click", function () {
    hideVolPanels();
    refresh();
  });
})();
