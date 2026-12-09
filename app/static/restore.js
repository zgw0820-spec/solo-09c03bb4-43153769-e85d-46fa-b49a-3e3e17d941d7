/* 回刷包制备工位 —— 双包上传 / 校验比对 / 回刷包下载（原生 JS，无外部依赖） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const els = {
    backupZone: $("backupZone"),
    backupInput: $("backupInput"),
    backupSelected: $("backupSelected"),
    backupName: $("backupName"),
    backupSize: $("backupSize"),
    backupClear: $("backupClear"),
    trialZone: $("trialZone"),
    trialInput: $("trialInput"),
    trialSelected: $("trialSelected"),
    trialName: $("trialName"),
    trialSize: $("trialSize"),
    trialClear: $("trialClear"),
    loadOkSampleBtn: $("loadOkSampleBtn"),
    loadConflictSampleBtn: $("loadConflictSampleBtn"),
    buildBtn: $("buildBtn"),
    buildSpinner: $("buildSpinner"),
    submitHint: $("submitHint"),
    errorBox: $("errorBox"),
    errorTitle: $("errorTitle"),
    errorMessage: $("errorMessage"),
    errorDetail: $("errorDetail"),
    blockHit: $("blockHit"),
    resultCard: $("resultCard"),
    summaryGrid: $("summaryGrid"),
    dlFilename: $("dlFilename"),
    dlSub: $("dlSub"),
    downloadLink: $("downloadLink"),
    redownloadBtn: $("redownloadBtn"),
    newJobBtn: $("newJobBtn"),
    rangeChips: $("rangeChips"),
    rangeNote: $("rangeNote"),
    chunkStats: $("chunkStats"),
    verifyNote: $("verifyNote"),
    toast: $("toast"),
    healthBadge: $("healthBadge"),
    footerMeta: $("footerMeta"),
  };

  /** @type {{backup: File|null, trial: File|null}} */
  const state = { backup: null, trial: null };
  /** @type {any|null} */
  let currentJob = null;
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
    toastTimer = setTimeout(() => { els.toast.hidden = true; }, 3600);
  }

  function summaryItem(k, v, cls) {
    return `<div class="summary-item ${cls || ""}">
      <div class="k">${escapeHtml(k)}</div>
      <div class="v">${v}</div>
    </div>`;
  }

  // ---------- 错误展示 ----------
  const TITLE_MAP = {
    backup_dont_care: "存在备份无法恢复的块",
    layout_mismatch: "两份包块大小或逻辑长度不一致",
    crc_mismatch: "CRC32 校验失败",
    bad_magic: "不是有效的 Android sparse 包",
    unsupported_version: "不支持的 sparse 版本",
    unsupported_chunk_type: "包含不支持的块类型",
    truncated_header: "输入包头部被截断",
    truncated_chunk_header: "输入包块头被截断",
    truncated_chunk: "输入包内容被截断",
    bad_chunk_size: "块结构尺寸有误",
    bad_chunk_header_size: "块头长度有误",
    bad_header_size: "sparse 头部长度有误",
    bad_block_size: "块大小非法",
    block_overflow: "块地址越界",
    block_count_mismatch: "块数合计与头部不符",
    trailing_bytes: "文件存在多余字节",
    checksum_missing: "缺少头部 CRC32",
    missing_files: "未集齐两份上传包",
    missing_file: "缺少上传文件",
    empty_file: "上传文件为空",
    upload_too_large: "上传体积超过服务上限",
    unsupported_content_type: "上传格式不正确",
  };

  function clearError() {
    els.errorBox.hidden = true;
    els.errorDetail.hidden = true;
    els.errorDetail.textContent = "";
    els.blockHit.hidden = true;
    els.blockHit.innerHTML = "";
  }

  function showError(err) {
    const code = err && err.code ? err.code : "unknown";
    const message = err && err.message ? err.message : "未知错误。";
    const detail = err && err.detail ? err.detail : null;
    els.errorTitle.textContent = TITLE_MAP[code] || "无法生成回刷包";
    els.errorMessage.textContent = message;

    if (code === "backup_dont_care" && detail && detail.block_number != null) {
      const b0 = Number(detail.block_number);
      const b1 = detail.block_number_1based != null
        ? Number(detail.block_number_1based) : b0 + 1;
      els.blockHit.hidden = false;
      els.blockHit.innerHTML =
        `<span class="block-num">块 ${b0}</span>` +
        `<span class="block-desc">第一个无法恢复的块号（<strong>0 基编号 ${b0}</strong>；` +
        `工位 <strong>第 ${b1} 块</strong>，1 基编号）。试刷包要写该地址，` +
        `但刷前备份对应区间是 DONT_CARE，未记录原字节。本次不提供下载。</span>`;
    } else {
      els.blockHit.hidden = true;
      els.blockHit.innerHTML = "";
    }

    if (detail && typeof detail === "object" && Object.keys(detail).length) {
      els.errorDetail.hidden = false;
      els.errorDetail.textContent = JSON.stringify(detail, null, 2);
    } else {
      els.errorDetail.hidden = true;
      els.errorDetail.textContent = "";
    }
    els.errorBox.hidden = false;
    els.errorBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  // ---------- 文件选择 ----------
  function bindZone(zoneEl, inputEl, selectedEl, nameEl, sizeEl, clearBtn, role) {
    function setFile(file) {
      state[role] = file || null;
      if (file) {
        selectedEl.hidden = false;
        nameEl.textContent = file.name;
        sizeEl.textContent = `${humanBytes(file.size)}（${file.size.toLocaleString("zh-CN")} 字节）`;
      } else {
        selectedEl.hidden = true;
        nameEl.textContent = "";
        sizeEl.textContent = "";
        inputEl.value = "";
      }
      clearError();
      refreshSubmitState();
    }

    zoneEl.addEventListener("click", (e) => {
      if (e.target.closest(".link-btn")) return;
      inputEl.click();
    });
    zoneEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); inputEl.click(); }
    });
    inputEl.addEventListener("change", () => {
      setFile(inputEl.files && inputEl.files[0]);
    });
    clearBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      setFile(null);
    });
    ["dragenter", "dragover"].forEach((ev) =>
      zoneEl.addEventListener(ev, (e) => {
        e.preventDefault();
        zoneEl.classList.add("dragover");
      }));
    ["dragleave", "drop"].forEach((ev) =>
      zoneEl.addEventListener(ev, (e) => {
        e.preventDefault();
        zoneEl.classList.remove("dragover");
      }));
    zoneEl.addEventListener("drop", (e) => {
      const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) setFile(f);
    });
    return setFile;
  }

  const setBackupFile = bindZone(
    els.backupZone, els.backupInput, els.backupSelected,
    els.backupName, els.backupSize, els.backupClear, "backup");
  const setTrialFile = bindZone(
    els.trialZone, els.trialInput, els.trialSelected,
    els.trialName, els.trialSize, els.trialClear, "trial");

  function refreshSubmitState() {
    const ready = !!(state.backup && state.trial);
    els.buildBtn.disabled = !ready || busy;
    els.submitHint.classList.toggle("ready", ready);
    if (ready) {
      els.submitHint.textContent =
        `两份包已就绪：备份 ${humanBytes(state.backup.size)} + 试刷 ${humanBytes(state.trial.size)}，可以生成。`;
    } else if (state.backup || state.trial) {
      els.submitHint.textContent = state.backup
        ? "还需要选择「准备试刷的包」。"
        : "还需要选择「刷前备份」。";
    } else {
      els.submitHint.textContent = "请先分别选择刷前备份与试刷包。";
    }
  }

  let busy = false;
  function setBusy(on) {
    busy = on;
    els.buildBtn.disabled = on || !(state.backup && state.trial);
    els.buildSpinner.hidden = !on;
    els.buildBtn.querySelector(".btn-label").textContent =
      on ? "正在校验两份包并生成回刷包…" : "校验并生成回刷包";
    els.loadOkSampleBtn.disabled = on;
    els.loadConflictSampleBtn.disabled = on;
  }

  // ---------- 示例对 ----------
  async function fetchSample(role, caseName) {
    const res = await fetch(`/api/restore/sample/${role}?case=${encodeURIComponent(caseName)}`,
      { cache: "no-store" });
    if (!res.ok) throw new Error(`示例 ${role} 下载失败（HTTP ${res.status}）`);
    const blob = await res.blob();
    return new File([blob], `demo-${role}-${caseName}.sparse`,
      { type: "application/octet-stream" });
  }

  async function loadSamplePair(caseName, autoSubmit) {
    els.loadOkSampleBtn.disabled = true;
    els.loadConflictSampleBtn.disabled = true;
    try {
      const [b, t] = await Promise.all([
        fetchSample("backup", caseName),
        fetchSample("trial", caseName),
      ]);
      setBackupFile(b);
      setTrialFile(t);
      toast(`已载入${caseName === "conflict" ? " DONT_CARE 冲突" : "成功"}示例对（16 块 × 4 KiB）`);
      if (autoSubmit) await submit();
    } catch (e) {
      showError({ code: "sample_load_failed", message: e.message });
    } finally {
      els.loadOkSampleBtn.disabled = false;
      els.loadConflictSampleBtn.disabled = false;
      refreshSubmitState();
    }
  }

  els.loadOkSampleBtn.addEventListener("click", () => loadSamplePair("ok", true));
  els.loadConflictSampleBtn.addEventListener("click", () => loadSamplePair("conflict", true));

  // ---------- 提交 ----------
  async function submit() {
    clearError();
    if (!state.backup || !state.trial) {
      toast("请先上传刷前备份和试刷包两份文件", true);
      return;
    }
    setBusy(true);
    try {
      const fd = new FormData();
      fd.append("backup", state.backup, state.backup.name || "backup.sparse");
      fd.append("trial", state.trial, state.trial.name || "trial.sparse");
      const res = await fetch("/api/restore/jobs", { method: "POST", body: fd });
      let data = null;
      try { data = await res.json(); } catch (_) { /* 非 JSON */ }
      if (!res.ok || !data || !data.job_id) {
        const err = data && data.error ? data.error : {
          code: `http_${res.status}`,
          message: `服务返回 HTTP ${res.status}，且无法解析错误信息。`,
        };
        showError(err);
        els.resultCard.hidden = true;
        currentJob = null;
        return;
      }
      currentJob = data;
      renderResult(data);
      toast("回刷包生成成功，可下载");
    } catch (netErr) {
      showError({
        code: "network_error",
        message: `无法连接回刷服务：${netErr.message}。请确认应用已通过 Docker Compose 启动（或 python3 -m app.server）。`,
      });
      els.resultCard.hidden = true;
      currentJob = null;
    } finally {
      setBusy(false);
    }
  }

  els.buildBtn.addEventListener("click", submit);

  // ---------- 结果渲染 ----------
  function renderResult(j) {
    const b = j.backup;
    const t = j.trial;
    const r = j.restore;
    const counts = r.output_type_counts || {};
    const rawBlocks = r.block_size ? Math.round((r.copied_raw_bytes || 0) / r.block_size) : 0;

    els.summaryGrid.innerHTML = [
      summaryItem("刷前备份",
        `${escapeHtml(b.filename)}<br><span style="font-size:12px;color:var(--text-mute);font-family:var(--mono)">` +
        `${b.size.toLocaleString()} B · ${escapeHtml((b.sha256 || "").slice(0, 12))}…</span>`, "text"),
      summaryItem("备份布局 / CRC",
        `${b.version} · ${b.block_size.toLocaleString()} B/块<br>` +
        `<span style="font-size:12px;color:var(--text-mute)">${b.total_blocks.toLocaleString()} 块 · ` +
        `${b.logical_size_human}</span><br><span class="crc-ok" style="font-size:12px">✓ ${escapeHtml(b.image_checksum)}</span>`),
      summaryItem("试刷包",
        `${escapeHtml(t.filename)}<br><span style="font-size:12px;color:var(--text-mute);font-family:var(--mono)">` +
        `${t.size.toLocaleString()} B · ${escapeHtml((t.sha256 || "").slice(0, 12))}…</span>`, "text"),
      summaryItem("试刷布局 / CRC",
        `${t.version} · ${t.block_size.toLocaleString()} B/块<br>` +
        `<span style="font-size:12px;color:var(--text-mute)">${t.total_blocks.toLocaleString()} 块 · ` +
        `${t.logical_size_human}</span><br><span class="crc-ok" style="font-size:12px">✓ ${escapeHtml(t.image_checksum)}</span>`),
      summaryItem("回刷包文件",
        `<span class="big">${escapeHtml(r.filename)}</span><br>` +
        `<span style="font-size:12px;color:var(--text-mute)">${r.size.toLocaleString()} B · ${r.total_chunks} 个块</span>`,
        "accent-restore text"),
      summaryItem("写入地址范围",
        `${r.write_blocks.toLocaleString()} 块<br>` +
        `<span style="font-size:12px;color:var(--text-mute)">${(r.write_bytes || 0).toLocaleString()} B · ` +
        `${(r.trial_write_ranges || []).length} 个连续区间</span>`),
      summaryItem("块大小 / 逻辑长度（与输入相同）",
        `${r.block_size.toLocaleString()} B/块<br>` +
        `<span style="font-size:12px;color:var(--text-mute)">${r.total_blocks.toLocaleString()} 块 · ${r.logical_size_human}</span>`),
      summaryItem("回刷包 CRC32",
        `<span class="crc-ok">✓ ${escapeHtml(r.image_checksum)}</span><br>` +
        `<span style="font-size:11px;color:var(--text-mute);font-family:var(--mono)">${escapeHtml(r.crc32_scheme)}</span>`),
    ].join("");

    els.dlFilename.textContent = j.filename;
    els.dlSub.textContent =
      `${r.size.toLocaleString()} 字节 · block_size=${r.block_size} · total_blocks=${r.total_blocks}` +
      ` · CRC32 ${r.image_checksum}`;
    els.downloadLink.href = j.download_url;
    els.downloadLink.setAttribute("download", j.filename);

    // 区间 chips（最多展示 24 个）
    const ranges = r.trial_write_ranges || [];
    const MAX_CHIPS = 24;
    let chips = ranges.slice(0, MAX_CHIPS).map((rg) => {
      const [s, e] = rg;
      return `<span class="range-chip" title="块 [${s}, ${e})，共 ${e - s} 块">[${s}, ${e}) · ${e - s}块</span>`;
    }).join("");
    if (ranges.length > MAX_CHIPS) {
      chips += `<span class="range-chip more">其余 ${ranges.length - MAX_CHIPS} 个区间见接口 JSON</span>`;
    }
    els.rangeChips.innerHTML = chips || `<span class="range-chip more">试刷包没有 RAW/FILL 写块（整包 DONT_CARE）</span>`;
    els.rangeNote.textContent =
      `回刷包写入集合与试刷包 RAW/FILL 覆盖的块完全一致，共 ${r.write_blocks} 块；` +
      `试刷包 DONT_CARE 的 ${r.skipped_dont_care_blocks} 块在回刷包中同样跳过。`;

    els.chunkStats.innerHTML = [
      statCard("cs-raw", rawBlocks.toLocaleString(), "RAW 回写块（备份原字节）"),
      statCard("cs-fill", (r.fill_restored_blocks || 0).toLocaleString(), "FILL 还原块（备份模式）"),
      statCard("cs-dc", (r.skipped_dont_care_blocks || 0).toLocaleString(), "DONT_CARE 跳过块"),
      statCard("cs-blocks", (r.total_chunks || 0).toLocaleString(), "输出块头总数"),
    ].join("");

    els.verifyNote.innerHTML =
      `✔ 成品已由服务端用现有 sparse 校验（<code>app.sparse.parse_sparse</code> 同一套结构与 CRC32 规则）` +
      `独立复检通过：magic/版本 1.0、<code>block_size=${r.block_size}</code>、` +
      `<code>total_blocks=${r.total_blocks}</code>（逻辑长度 ${r.logical_size.toLocaleString()} B）与两份输入一致；` +
      `输出块类型计数 RAW×${counts.RAW || 0} / FILL×${counts.FILL || 0} / DONT_CARE×${counts.DONT_CARE || 0}。` +
      `下载地址可重复请求，字节完全一致。`;

    els.resultCard.hidden = false;
    els.resultCard.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function statCard(cls, num, label) {
    return `<div class="chunk-stat ${cls}"><div class="num">${num}</div><div class="lbl">${escapeHtml(label)}</div></div>`;
  }

  // 普通下载链接点击提示
  els.downloadLink.addEventListener("click", () => {
    if (currentJob) toast(`开始下载回刷包：${currentJob.filename}`);
  });

  // 重新下载：JS 拉取并保存，校验响应头
  els.redownloadBtn.addEventListener("click", async () => {
    if (!currentJob) return;
    const btn = els.redownloadBtn;
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = "重新下载中…";
    try {
      const res = await fetch(currentJob.download_url, { cache: "no-store" });
      if (!res.ok) {
        let msg = `HTTP ${res.status}`;
        try { const j = await res.json(); if (j && j.error) msg = j.error.message; } catch (_) {}
        throw new Error(msg);
      }
      const blob = await res.blob();
      const crc = res.headers.get("X-Restore-Crc32") || "";
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = currentJob.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      toast(`回刷包已重新下载：${humanBytes(blob.size)}${crc ? `，CRC32 ${crc}` : ""}`);
    } catch (e) {
      toast(`重新下载失败：${e.message}`, true);
    } finally {
      btn.disabled = false;
      btn.textContent = old;
    }
  });

  els.newJobBtn.addEventListener("click", () => {
    els.resultCard.hidden = true;
    currentJob = null;
    setBackupFile(null);
    setTrialFile(null);
    clearError();
    els.uploadCard.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  // ---------- 健康检查 ----------
  async function checkHealth() {
    try {
      const res = await fetch("/api/health", { cache: "no-store" });
      if (!res.ok) throw new Error(String(res.status));
      const j = await res.json();
      els.healthBadge.textContent = `服务在线 · 回刷作业 ${j.restore_job_count ?? 0}`;
      els.healthBadge.classList.remove("badge-err");
      els.healthBadge.classList.add("badge-ok");
      els.footerMeta.textContent = `API /api/restore/jobs · sparse v1.0 · RAW/FILL/DONT_CARE`;
    } catch (_) {
      els.healthBadge.textContent = "服务未连接";
      els.healthBadge.classList.remove("badge-ok");
      els.healthBadge.classList.add("badge-err");
      els.footerMeta.textContent = "无法连接 /api/health";
    }
  }

  refreshSubmitState();
  checkHealth();
  setInterval(checkHealth, 15000);
})();
