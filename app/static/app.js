/* Android sparse v1.0 分卷返修工具 —— 前端交互（原生 JS，无外部依赖） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const els = {
    dropzone: $("dropzone"),
    fileInput: $("fileInput"),
    selectedFile: $("selectedFile"),
    selectedName: $("selectedName"),
    selectedSize: $("selectedSize"),
    clearFile: $("clearFile"),
    limitInput: $("limitInput"),
    limitHint: $("limitHint"),
    presetRow: $("presetRow"),
    analyzeBtn: $("analyzeBtn"),
    analyzeSpinner: $("analyzeSpinner"),
    trySampleBtn: $("trySampleBtn"),
    errorBox: $("errorBox"),
    errorTitle: $("errorTitle"),
    errorMessage: $("errorMessage"),
    errorDetail: $("errorDetail"),
    resultCard: $("resultCard"),
    summaryGrid: $("summaryGrid"),
    volumeCount: $("volumeCount"),
    volumeTbody: $("volumeTbody"),
    downloadAllBtn: $("downloadAllBtn"),
    newBatchBtn: $("newBatchBtn"),
    storageNote: $("storageNote"),
    toast: $("toast"),
    healthBadge: $("healthBadge"),
    footerMeta: $("footerMeta"),
  };

  /** @type {File|null} */
  let selectedFile = null;
  /** @type {any|null} */
  let currentBatch = null;
  let toastTimer = null;

  // ---------- 工具 ----------
  function humanBytes(n) {
    if (n == null || Number.isNaN(n)) return "-";
    let v = Number(n);
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let u = 0;
    while (v >= 1024 && u < units.length - 1) { v /= 1024; u++; }
    return u === 0 ? `${v} B` : `${v.toFixed(2)} ${units[u]}`;
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function toast(msg, isErr) {
    els.toast.textContent = msg;
    els.toast.classList.toggle("toast-err", !!isErr);
    els.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { els.toast.hidden = true; }, 3200);
  }

  function showError(title, message, detail) {
    els.errorTitle.textContent = title || "分卷失败";
    els.errorMessage.textContent = message || "未知错误";
    if (detail && (typeof detail === "object" ? Object.keys(detail).length : String(detail))) {
      els.errorDetail.hidden = false;
      els.errorDetail.textContent = typeof detail === "string"
        ? detail : JSON.stringify(detail, null, 2);
    } else {
      els.errorDetail.hidden = true;
      els.errorDetail.textContent = "";
    }
    els.errorBox.hidden = false;
    els.errorBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function clearError() {
    els.errorBox.hidden = true;
    els.errorDetail.hidden = true;
  }

  function setAnalyzing(on) {
    els.analyzeBtn.disabled = on || !selectedFile || !readLimit();
    els.analyzeSpinner.hidden = !on;
    els.analyzeBtn.querySelector(".btn-label").textContent = on ? "正在校验与分卷…" : "上传并分卷";
    els.trySampleBtn.disabled = on;
  }

  function readLimit() {
    const raw = els.limitInput.value.trim();
    if (!raw) return null;
    const m = raw.match(/^(\d+)\s*(?:([KkMmGg])(?:[Ii]?[Bb])?|([Bb]))?$/);
    if (!m) return null;
    const num = parseInt(m[1], 10);
    const unit = (m[2] || m[3] || "").toUpperCase();
    const mult = { "": 1, B: 1, K: 1024, M: 1024 ** 2, G: 1024 ** 3 }[unit] || 1;
    return num * mult > 0 ? num * mult : null;
  }

  function updateLimitHint() {
    const v = readLimit();
    if (!els.limitInput.value.trim()) {
      els.limitHint.textContent = "输入纯字节数；也支持 64K / 1M 这类写法（接口兼容）。";
    } else if (v == null) {
      els.limitHint.textContent = "上限格式不正确，请输入正整数字节数，或如 64K、1M。";
      els.limitHint.style.color = "var(--err)";
    } else {
      els.limitHint.textContent = `即 ${v.toLocaleString("zh-CN")} 字节 ≈ ${humanBytes(v)}。`;
      els.limitHint.style.color = "var(--text-mute)";
    }
    document.querySelectorAll(".chip").forEach((c) => {
      c.classList.toggle("active", Number(c.dataset.limit) === v);
    });
    setAnalyzing(false);
  }

  // ---------- 文件选择 ----------
  function setFile(file) {
    selectedFile = file || null;
    if (file) {
      els.selectedFile.hidden = false;
      els.selectedName.textContent = file.name;
      els.selectedSize.textContent = `${humanBytes(file.size)}（${file.size.toLocaleString("zh-CN")} 字节）`;
    } else {
      els.selectedFile.hidden = true;
      els.fileInput.value = "";
    }
    clearError();
    setAnalyzing(false);
  }

  els.dropzone.addEventListener("click", (e) => {
    if (e.target.closest("#clearFile")) return;
    els.fileInput.click();
  });
  els.dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); els.fileInput.click(); }
  });
  els.fileInput.addEventListener("change", () => {
    setFile(els.fileInput.files && els.fileInput.files[0]);
  });
  els.clearFile.addEventListener("click", (e) => {
    e.stopPropagation();
    setFile(null);
  });

  ["dragenter", "dragover"].forEach((ev) =>
    els.dropzone.addEventListener(ev, (e) => {
      e.preventDefault();
      els.dropzone.classList.add("dragover");
    }));
  ["dragleave", "drop"].forEach((ev) =>
    els.dropzone.addEventListener(ev, (e) => {
      e.preventDefault();
      els.dropzone.classList.remove("dragover");
    }));
  els.dropzone.addEventListener("drop", (e) => {
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) setFile(f);
  });

  els.limitInput.addEventListener("input", updateLimitHint);
  els.presetRow.addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    els.limitInput.value = chip.dataset.limit;
    updateLimitHint();
    els.limitInput.focus();
  });

  // ---------- 上传分卷 ----------
  async function analyze(file, limit) {
    clearError();
    setAnalyzing(true);
    try {
      const fd = new FormData();
      fd.append("file", file, file.name || "upload.sparse");
      fd.append("limit", String(limit));
      const res = await fetch("/api/batches", { method: "POST", body: fd });
      let data = null;
      try { data = await res.json(); } catch (_) { /* 非 JSON */ }
      if (!res.ok || !data || !data.batch_id) {
        const err = data && data.error ? data.error : {
          code: `http_${res.status}`,
          message: `服务返回 ${res.status}，且无法解析错误信息。`,
        };
        const titleMap = {
          crc_mismatch: "CRC32 校验失败",
          bad_magic: "不是有效的 sparse 包",
          unsupported_chunk_type: "包含不支持的块类型",
          limit_too_small: "上限过小，无法分卷",
          truncated_header: "包已截断/损坏",
          truncated_chunk: "包已截断/损坏",
        };
        showError(titleMap[err.code] || "无法完成分卷", err.message, err.detail);
        els.resultCard.hidden = true;
        currentBatch = null;
        return false;
      }
      currentBatch = data;
      renderResult(data);
      toast(`分卷完成：共 ${data.volume_count} 卷，全部 ≤ ${humanBytes(data.limit_bytes)}`);
      return true;
    } catch (netErr) {
      showError("网络或服务异常", `无法连接分卷服务：${netErr.message}。请确认应用已通过 Docker Compose 启动。`);
      els.resultCard.hidden = true;
      currentBatch = null;
      return false;
    } finally {
      setAnalyzing(false);
    }
  }

  els.analyzeBtn.addEventListener("click", async () => {
    if (!selectedFile) { toast("请先选择 sparse 更新包", true); return; }
    const limit = readLimit();
    if (!limit) { toast("请填写正确的单卷字节上限", true); els.limitInput.focus(); return; }
    await analyze(selectedFile, limit);
  });

  // ---------- 样包试分卷 ----------
  els.trySampleBtn.addEventListener("click", async () => {
    els.trySampleBtn.disabled = true;
    try {
      const res = await fetch("/api/sample", { cache: "no-store" });
      if (!res.ok) throw new Error(`样包下载失败（HTTP ${res.status}）`);
      const blob = await res.blob();
      const sample = new File([blob], "sample-android-sparse-v1.sparse",
        { type: "application/octet-stream" });
      els.limitInput.value = String(5000);
      updateLimitHint();
      setFile(sample);
      const ok = await analyze(sample, 5000);
      if (ok) {
        els.resultCard.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    } catch (e) {
      showError("样包加载失败", e.message);
    } finally {
      els.trySampleBtn.disabled = false;
    }
  });

  // ---------- 结果渲染 ----------
  function summaryItem(k, v, opts) {
    return `<div class="summary-item">
      <div class="k">${escapeHtml(k)}</div>
      <div class="v ${opts && opts.text ? "text" : ""} ${opts && opts.cls ? opts.cls : ""}">${v}</div>
    </div>`;
  }

  function renderResult(b) {
    const s = b.sparse;
    const crcText = escapeHtml(s.image_checksum);
    els.summaryGrid.innerHTML = [
      summaryItem("原包文件", `${escapeHtml(b.source_name)}<br><span style="font-size:12px;color:var(--text-mute);font-family:var(--mono)">${b.source_size.toLocaleString()} B · ${escapeHtml(b.sha256.slice(0, 12))}…</span>`, { text: true }),
      summaryItem("版本 / 块大小", `${escapeHtml(s.version)} · ${s.block_size.toLocaleString()} B`, { text: true }),
      summaryItem("逻辑长度（与每卷一致）", `${s.logical_size.toLocaleString()} B<br><span style="font-size:12px;color:var(--text-mute)">${escapeHtml(s.logical_size_human)} · ${s.total_blocks} 块</span>`),
      summaryItem("原始块数", `${s.total_chunks}`, { text: true }),
      summaryItem("头部 CRC32", `<span class="crc-ok">✓ ${crcText}</span><br><span style="font-size:11px;color:var(--text-mute);font-family:var(--mono)">${escapeHtml(s.crc32_scheme)}</span>`),
      summaryItem("单卷上限", `${b.limit_bytes.toLocaleString()} B<br><span style="font-size:12px;color:var(--text-mute)">${escapeHtml(b.limit_human)}</span>`),
      summaryItem("分出卷数", `${b.volume_count} 卷`, { text: true }),
      summaryItem("本批额外落盘", `<span class="crc-ok">0 B</span><br><span style="font-size:11px;color:var(--text-mute)">仅保存上传包 ${b.source_size.toLocaleString()} B</span>`),
    ].join("");

    els.volumeCount.textContent = String(b.volume_count);

    els.volumeTbody.innerHTML = b.volumes.map((v) => {
      const pct = Math.min(100, (v.size / b.limit_bytes) * 100);
      const over90 = pct >= 90;
      const typeCounts = v.type_counts || {};
      const tags = ["RAW", "FILL", "DONT_CARE"]
        .filter((t) => typeCounts[t])
        .map((t) => `<span class="tag tag-${t}">${t}×${typeCounts[t]}</span>`)
        .join("");
      const gapText = [];
      if (v.lead_gap_blocks > 0) gapText.push(`首补齐 ${v.lead_gap_blocks} 块`);
      if (v.trail_gap_blocks > 0) gapText.push(`尾补齐 ${v.trail_gap_blocks} 块`);
      const rangeSub = gapText.length
        ? `<span class="range-sub">${gapText.join(" · ")}（DONT_CARE 跳过）</span>`
        : `<span class="range-sub">覆盖至原包完整逻辑地址</span>`;
      const safeName = encodeURIComponent(v.filename);
      return `<tr data-idx="${v.index}">
        <td class="col-idx"><span class="vol-index">${String(v.index + 1).padStart(2, "0")}</span></td>
        <td class="col-name"><div class="vol-filename" title="${escapeHtml(v.filename)}">${escapeHtml(v.filename)}</div></td>
        <td class="col-size"><span class="vol-size">${v.size.toLocaleString("zh-CN")} B</span><span class="human">${escapeHtml(v.size_human)}</span></td>
        <td class="col-bar">
          <div class="bar-track"><div class="bar-fill ${over90 ? "warn" : ""}" style="width:${pct.toFixed(2)}%"></div></div>
          <div class="bar-label">${pct.toFixed(1)}% / 上限</div>
        </td>
        <td class="col-range">
          <span class="range-text">块 [${v.assigned_block_start}, ${v.assigned_block_end})</span>
          ${rangeSub}
        </td>
        <td class="col-chunks">
          <div style="font-family:var(--mono);font-weight:700">${v.emitted_chunk_count}</div>
          <div class="chunk-tags">${tags}</div>
        </td>
        <td class="col-actions">
          <div class="row-actions">
            <a class="btn btn-primary btn-sm" href="${v.download_url}" download="${escapeHtml(v.filename)}"
               data-name="${escapeHtml(v.filename)}">下载</a>
            <button type="button" class="btn btn-secondary btn-sm re-download"
                    data-url="${v.download_url}?t=${Date.now()}" data-name="${escapeHtml(v.filename)}"
                    data-idx="${v.index}">重新下载</button>
          </div>
        </td>
      </tr>`;
    }).join("");

    els.downloadAllBtn.href = `/api/batches/${b.batch_id}/zip`;
    els.downloadAllBtn.setAttribute("download",
      `${(b.source_name || "sparse").replace(/\.[^.]+$/, "")}-volumes.zip`);

    els.storageNote.innerHTML =
      `每卷均为合法 sparse v1.0 文件：magic/版本/块大小与原包一致，<code>total_blocks=${s.total_blocks}</code>` +
      `（逻辑长度 ${s.logical_size.toLocaleString()} B）。本批服务端仅落盘上传包本身 ` +
      `<code>${b.source_name}</code>（${b.source_size.toLocaleString()} B），卷文件按需渲染、` +
      `额外落盘合计 <strong>0 B</strong>，受同一上限 ${b.limit_bytes.toLocaleString()} B 约束：` +
      `<span class="crc-ok">满足</span>。`;

    els.resultCard.hidden = false;
  }

  // 重新下载：JS 拉取同一卷并保存，保证拿到的是服务端当前渲染的完整字节
  els.volumeTbody.addEventListener("click", async (e) => {
    const btn = e.target.closest(".re-download");
    if (!btn || !currentBatch) return;
    const url = btn.dataset.url.replace(/[?&]t=\d+$/, "");
    const name = btn.dataset.name;
    const oldText = btn.textContent;
    btn.disabled = true;
    btn.textContent = "补发中…";
    try {
      const res = await fetch(url, { cache: "no-store" });
      if (!res.ok) {
        let msg = `HTTP ${res.status}`;
        try { const j = await res.json(); if (j && j.error) msg = j.error.message; } catch (_) {}
        throw new Error(msg);
      }
      const blob = await res.blob();
      const crc = res.headers.get("X-Volume-Crc32") || "";
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objUrl), 4000);
      toast(`第 ${Number(btn.dataset.idx) + 1} 卷已重新下载：${humanBytes(blob.size)}${crc ? `，卷 CRC32 ${crc}` : ""}`);
    } catch (err) {
      toast(`重新下载失败：${err.message}`, true);
    } finally {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  });

  // 普通“下载”链接点击后给一个轻提示（浏览器自身处理保存）
  els.volumeTbody.addEventListener("click", (e) => {
    const a = e.target.closest("a.btn-primary");
    if (a) toast(`开始下载 ${a.dataset.name || "卷文件"}`);
  });

  els.newBatchBtn.addEventListener("click", () => {
    els.resultCard.hidden = true;
    currentBatch = null;
    setFile(null);
    els.limitInput.value = "";
    updateLimitHint();
    els.uploadCard.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  // ---------- 健康检查 ----------
  async function checkHealth() {
    try {
      const res = await fetch("/api/health", { cache: "no-store" });
      if (!res.ok) throw new Error(String(res.status));
      const j = await res.json();
      els.healthBadge.textContent = `服务在线 · 批次 ${j.batch_count}`;
      els.healthBadge.classList.remove("badge-err");
      els.healthBadge.classList.add("badge-ok");
      els.footerMeta.textContent = `API /api/health · 允许块类型 ${j.block_types.join("/")}`;
    } catch (_) {
      els.healthBadge.textContent = "服务未连接";
      els.healthBadge.classList.remove("badge-ok");
      els.healthBadge.classList.add("badge-err");
      els.footerMeta.textContent = "无法连接 /api/health";
    }
  }

  updateLimitHint();
  checkHealth();
  setInterval(checkHealth, 15000);
})();
