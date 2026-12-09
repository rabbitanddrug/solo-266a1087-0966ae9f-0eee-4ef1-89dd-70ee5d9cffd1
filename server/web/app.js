/* 双麦 BWF 同步合成 —— 前端逻辑（原生 JS，无依赖） */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };

  var leftInput = $("left-input");
  var rightInput = $("right-input");
  var leftDrop = $("left-drop");
  var rightDrop = $("right-drop");
  var form = $("merge-form");
  var mergeBtn = $("merge-btn");
  var btnLabel = mergeBtn.querySelector(".btn-label");
  var spinner = mergeBtn.querySelector(".spinner");
  var swapBtn = $("swap-btn");
  var clearBtn = $("clear-btn");
  var errorBox = $("error-box");
  var errorTitle = $("error-title");
  var errorDetail = $("error-detail");
  var successBox = $("success-box");
  var successDetail = $("success-detail");
  var formNote = $("form-note");
  var healthBadge = $("health-badge");

  var SIDE_LABEL = { left: "左轨（L）", right: "右轨（R）" };

  // ------------------------------------------------------------------
  // 客户端轻量头解析：仅用于选择后展示信息；权威校验在服务端。
  // ------------------------------------------------------------------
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
    return file.slice(0, 1 << 16).arrayBuffer().then(function (buf) {
      var view = new DataView(buf);
      var info = { ok: false };
      if (buf.byteLength < 12) { info.error = "文件不足 12 字节"; return info; }
      if (readString(view, 0, 4) !== "RIFF") {
        info.error = "缺少 RIFF 签名（偏移 0）"; return info;
      }
      if (readString(view, 8, 4) !== "WAVE") {
        info.error = "缺少 WAVE 签名（偏移 8）"; return info;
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
          try {
            info.timeReference = Number(view.getBigUint64(dataOff + 338, true));
          } catch (e) { /* 旧浏览器无 BigInt */ }
        }
        pos = dataOff + size + (size & 1);
        if (pos > buf.byteLength) break;
      }
      info.ok = true;
      return info;
    }).catch(function () { return { ok: false, error: "无法读取文件头" }; });
  }

  function formatBytes(n) {
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
    if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(2) + " MiB";
    return (n / (1024 * 1024 * 1024)).toFixed(2) + " GiB";
  }

  function formatDuration(frames, rate) {
    if (!rate) return "";
    var sec = frames / rate;
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = sec % 60;
    return (h ? h + ":" + String(m).padStart(2, "0") : m) +
      ":" + (s.toFixed(1).padStart(4, "0"));
  }

  function renderSlot(side, file, info) {
    var drop = side === "left" ? leftDrop : rightDrop;
    var empty = drop.querySelector(".dz-empty");
    var filled = drop.querySelector(".dz-file");
    var nameEl = filled.querySelector(".dz-name");
    var metaEl = filled.querySelector(".dz-meta");
    empty.hidden = true;
    filled.hidden = false;
    nameEl.textContent = file.name;
    var lines = [formatBytes(file.size)];
    if (info && info.ok) {
      if (info.rate) {
        lines.push(info.rate + " Hz · " + (info.channels === 1 ? "单声道" : info.channels + " 声道") +
          " · " + (info.bits || "?") + "-bit" +
          (info.format && info.format !== 1 ? " · fmt=" + info.format : ""));
      }
      if (typeof info.timeReference === "number") {
        lines.push("TimeReference = " + info.timeReference +
          " (0x" + info.timeReference.toString(16) + ")");
      }
    } else if (info && info.error) {
      lines.push("⚠ 头校验提示：" + info.error + "（服务端会做权威校验）");
    }
    metaEl.textContent = lines.join("\n");
  }

  function resetSlot(side) {
    var drop = side === "left" ? leftDrop : rightDrop;
    drop.querySelector(".dz-empty").hidden = false;
    drop.querySelector(".dz-file").hidden = true;
    drop.querySelector(".dz-name").textContent = "";
    drop.querySelector(".dz-meta").textContent = "";
  }

  function refreshSlot(side) {
    var input = side === "left" ? leftInput : rightInput;
    var file = input.files && input.files[0];
    if (!file) { resetSlot(side); return Promise.resolve(); }
    return parseWavInfo(file).then(function (info) { renderSlot(side, file, info); });
  }

  // ------------------------------------------------------------------
  // 拖拽 / 点击
  // ------------------------------------------------------------------
  function wireDropzone(drop, input, side) {
    drop.addEventListener("click", function () { input.click(); });
    drop.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        input.click();
      }
    });
    input.addEventListener("change", function () {
      hidePanels();
      refreshSlot(side);
      updateNote();
    });
    ["dragenter", "dragover"].forEach(function (evt) {
      drop.addEventListener(evt, function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        drop.classList.add("dragover");
      });
    });
    ["dragleave", "dragend"].forEach(function (evt) {
      drop.addEventListener(evt, function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        drop.classList.remove("dragover");
      });
    });
    drop.addEventListener("drop", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      drop.classList.remove("dragover");
      var files = ev.dataTransfer && ev.dataTransfer.files;
      if (!files || !files.length) return;
      var dt = new DataTransfer();
      dt.items.add(files[0]);
      input.files = dt.files;
      hidePanels();
      refreshSlot(side);
      updateNote();
    });
  }

  wireDropzone(leftDrop, leftInput, "left");
  wireDropzone(rightDrop, rightInput, "right");

  swapBtn.addEventListener("click", function () {
    var lf = leftInput.files && leftInput.files[0];
    var rf = rightInput.files && rightInput.files[0];
    var dtL = new DataTransfer();
    if (rf) dtL.items.add(rf);
    leftInput.files = dtL.files;
    var dtR = new DataTransfer();
    if (lf) dtR.items.add(lf);
    rightInput.files = dtR.files;
    hidePanels();
    refreshSlot("left");
    refreshSlot("right");
    updateNote();
  });

  clearBtn.addEventListener("click", function () {
    leftInput.value = "";
    rightInput.value = "";
    resetSlot("left");
    resetSlot("right");
    hidePanels();
    formNote.textContent = "";
  });

  function updateNote() {
    var l = leftInput.files && leftInput.files[0];
    var r = rightInput.files && rightInput.files[0];
    formNote.textContent = (l && r) ? "已选择左右两个文件，可以开始合成。" : "";
  }

  // ------------------------------------------------------------------
  // 结果面板
  // ------------------------------------------------------------------
  function hidePanels() {
    errorBox.hidden = true;
    successBox.hidden = true;
  }

  function showError(err) {
    hidePanels();
    errorTitle.textContent = "制作失败，本次不生成成片";
    errorDetail.innerHTML = "";

    var code = document.createElement("span");
    code.className = "error-code";
    code.textContent = err.code || "ERROR";
    errorDetail.appendChild(code);

    var meta = document.createElement("div");
    meta.className = "error-meta";
    if (err.file) {
      var f = document.createElement("span");
      f.innerHTML = "";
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
    errorDetail.appendChild(meta);

    var msg = document.createElement("div");
    msg.className = "error-message";
    msg.textContent = err.message || "未知错误";
    errorDetail.appendChild(msg);

    errorBox.hidden = false;
    if (typeof errorBox.scrollIntoView === "function") {
      errorBox.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  function showSuccess(info) {
    hidePanels();
    var lines = [];
    if (info.frames) lines.push("成片帧数：" + Number(info.frames).toLocaleString() +
      " 帧（" + formatDuration(info.frames, info.rate) + "）");
    if (info.timeReference != null) lines.push("成片 TimeReference：" + info.timeReference);
    if (info.bytes) lines.push("文件大小：" + formatBytes(info.bytes));
    if (info.leftOffset != null)
      lines.push("左轨起点偏移：" + info.leftOffset + " 帧；右轨起点偏移：" + info.rightOffset + " 帧");
    successDetail.innerHTML = "";
    lines.forEach(function (t) {
      var d = document.createElement("div");
      d.textContent = t;
      successDetail.appendChild(d);
    });
    successBox.hidden = false;
    if (typeof successBox.scrollIntoView === "function") {
      successBox.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  function setBusy(busy) {
    mergeBtn.disabled = busy;
    swapBtn.disabled = busy;
    clearBtn.disabled = busy;
    spinner.hidden = !busy;
    btnLabel.textContent = busy ? "正在合成，请稍候…" : "开始合成并下载双声道 BWF";
  }

  // ------------------------------------------------------------------
  // 提交
  // ------------------------------------------------------------------
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var lf = leftInput.files && leftInput.files[0];
    var rf = rightInput.files && rightInput.files[0];
    if (!lf || !rf) {
      showError({
        code: "MISSING_FILES",
        message: "请先分别在左轨、右轨选择一个 BWF 文件（可使用“交换左右”调整归属）。"
      });
      return;
    }

    hidePanels();
    setBusy(true);

    var fd = new FormData();
    fd.append("left", lf, lf.name);
    fd.append("right", rf, rf.name);

    fetch("/api/merge", { method: "POST", body: fd })
      .then(function (resp) {
        var ct = resp.headers.get("Content-Type") || "";
        if (!resp.ok || ct.indexOf("application/json") !== -1) {
          return resp.json().catch(function () {
            return { error: { code: "HTTP_" + resp.status,
              message: "服务器返回 HTTP " + resp.status + "，且错误信息不是 JSON。" } };
          }).then(function (body) {
            var err = (body && body.error) ? body.error : body;
            throw err;
          });
        }
        if (ct.indexOf("audio") === -1) {
          throw { code: "BAD_RESPONSE",
            message: "服务器返回了非音频内容（Content-Type: " + ct + "）。" };
        }
        var info = {
          frames: resp.headers.get("X-Output-Frames"),
          timeReference: resp.headers.get("X-Time-Reference"),
          bytes: Number(resp.headers.get("X-Output-Bytes") || 0),
          rate: resp.headers.get("X-Sample-Rate"),
          leftOffset: resp.headers.get("X-Left-Offset-Samples"),
          rightOffset: resp.headers.get("X-Right-Offset-Samples")
        };
        if (info.frames) info.frames = Number(info.frames);
        if (info.timeReference != null) info.timeReference = Number(info.timeReference);
        if (info.rate != null) info.rate = Number(info.rate);
        if (info.leftOffset != null) info.leftOffset = Number(info.leftOffset);
        if (info.rightOffset != null) info.rightOffset = Number(info.rightOffset);
        return resp.blob().then(function (blob) { return { blob: blob, info: info }; });
      })
      .then(function (out) {
        var url = URL.createObjectURL(out.blob);
        var a = document.createElement("a");
        a.href = url;
        a.download = "merged-stereo-bwf.wav";
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function () { URL.revokeObjectURL(url); }, 120000);
        showSuccess(out.info);
      })
      .catch(function (err) {
        if (err && typeof err === "object" && err.message) {
          showError(err);
        } else {
          showError({ code: "NETWORK_ERROR",
            message: "无法连接合成服务：" + (err && err.message ? err.message : String(err)) +
              "。请确认网页服务已启动（docker compose up 或 python3 server/server.py）。" });
        }
      })
      .finally(function () { setBusy(false); });
  });

  // ------------------------------------------------------------------
  // 健康检查
  // ------------------------------------------------------------------
  fetch("/healthz").then(function (r) {
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }).then(function () {
    healthBadge.textContent = "● 服务正常";
    healthBadge.classList.add("ok");
  }).catch(function () {
    healthBadge.textContent = "● 服务不可达";
    healthBadge.classList.add("bad");
  });
})();
