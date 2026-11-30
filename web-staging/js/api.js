/**
 * Data access layer. Views only call AppAPI and never fetch directly.
 * MockApi mirrors the future FastAPI contract so switching environments does
 * not require changing page rendering or business states.
 */
(function (global) {
  const cfg = () => global.APP_CONFIG;
  const STORAGE_KEY = "jubianbian-mock-v2";

  const sampleScript = {
    version: "1.0",
    title: "雨夜来客",
    characters: [
      { id: "character_001", name: "管家", fallbackName: "人物A", confidence: 0.94 },
      { id: "character_002", name: "小女孩", fallbackName: "人物B", confidence: 0.91 },
    ],
    scenes: [
      {
        id: "scene_001",
        heading: "1-1 夜 外 老宅门廊",
        location: "傅家别墅门外",
        characters: ["管家", "小女孩"],
        environment: "密集雨声。石材台阶被雨水打湿，远处闪电映亮门廊。",
        blocks: [
          { type: "action", text: "门铃响起。管家撑伞快步走到铁门前，隔着栏杆望向门外。" },
          { type: "dialogue", speaker: "管家", emotion: "疑惑", text: "小朋友，你找谁？" },
          { type: "action", text: "小女孩抬起头，雨水顺着发梢落下。她攥紧手中的旧钥匙。" },
          { type: "dialogue", speaker: "小女孩", emotion: "紧张", text: "我找傅临川。" },
          { type: "dialogue", speaker: "管家", emotion: "震惊", text: "你怎么会有这把钥匙？" },
        ],
      },
      {
        id: "scene_002",
        heading: "1-2 夜 内 傅家客厅",
        location: "傅家客厅",
        characters: ["管家", "小女孩", "傅临川"],
        environment: "壁炉轻响。客厅暖光与窗外冷雨形成强烈反差。",
        blocks: [
          { type: "action", text: "管家领着小女孩进入客厅。傅临川放下手中的文件，目光停在她的钥匙上。" },
          { type: "dialogue", speaker: "傅临川", emotion: "克制", text: "这把钥匙是谁给你的？" },
          { type: "dialogue", speaker: "小女孩", emotion: "迟疑", text: "妈妈说，见到你就把它交给你。" },
        ],
      },
    ],
  };

  function delay(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function localBatchTime(iso) {
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return "未知时间";
    const parts = new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).formatToParts(date).reduce((result, item) => ({ ...result, [item.type]: item.value }), {});
    return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`;
  }

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function taskSummary(task) {
    const { result: _result, quality: _quality, evidence: _evidence, ...summary } = task;
    return clone(summary);
  }

  function episodeFromFileName(name) {
    const stem = String(name || "").replace(/\.[^.]+$/, "");
    if (/^(?:19|20)\d{6}(?:$|[\s_.-])/.test(stem)) return null;
    if (/^\d{1,4}$/.test(stem)) return Number(stem);
    let match = stem.match(/第\s*(\d{1,4})\s*(?:集|话|期)/i) || stem.match(/(?:^|[\s_.()（）\[\]【】-])(?:ep|e|episode)\s*(\d{1,4})(?=$|[\s_.()（）\[\]【】-])/i);
    if (!match) match = stem.match(/^0*(\d{1,4})(?=$|[\s_.()（）\[\]【】-])/);
    return match ? Number(match[1]) : null;
  }

  function titleWithEpisode(title, fileName) {
    const base = String(title || "").trim() || String(fileName || "").replace(/\.[^.]+$/, "") || "未命名视频";
    const episode = episodeFromFileName(fileName);
    const stem = String(fileName || "").replace(/\.[^.]+$/, "");
    if (!episode) return base;
    if (/第\s*\d+\s*(?:集|话|期)/.test(base)) return base.replace(/第\s*\d+\s*(集|话|期)/i, `第${episode}集`);
    return base === stem && /^\d+$/.test(stem) ? `第${episode}集` : `${base} 第${episode}集`;
  }

  function createDefaultStore() {
    return {
      profile: {
        id: "local-user",
        name: "测试账号",
        credits: cfg().billing.freeMinutes,
        plan: "体验版",
      },
      tasks: [
        {
          id: "demo-001",
          title: "雨夜来客 · 第 1 集",
          fileName: "雨夜来客_第01集.mp4",
          episodeNumber: 1,
          status: "done",
          stage: "done",
          progressPercent: 100,
          durationSec: 261,
          estimatedMinutes: 5,
          creditsUsed: 5,
          createdAt: new Date(Date.now() - 18 * 60 * 1000).toISOString(),
          completedAt: new Date(Date.now() - 9 * 60 * 1000).toISOString(),
          result: sampleScript,
          quality: { dialogueCoverage: 98, speakerConfidence: 95, warnings: 1 },
        },
      ],
    };
  }

  function loadStore() {
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY));
      if (saved && saved.profile && Array.isArray(saved.tasks)) return saved;
    } catch (_) {
      // A fresh mock store is enough when localStorage is unavailable or stale.
    }
    return createDefaultStore();
  }

  let mockStore = loadStore();

  function persist() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(mockStore));
    } catch (_) {}
  }

  function syncTask(task) {
    if (task.status !== "queued" && task.status !== "running") return task;
    const elapsed = Math.max(0, (Date.now() - new Date(task.createdAt).getTime()) / 1000);
    const states = [
      { until: 2, status: "queued", stage: "queued", progress: 4 },
      { until: 6, status: "running", stage: "probing", progress: 12 },
      { until: 12, status: "running", stage: "transcribing", progress: 34 },
      { until: 18, status: "running", stage: "vision", progress: 62 },
      { until: 23, status: "running", stage: "merging", progress: 82 },
      { until: 27, status: "running", stage: "exporting", progress: 94 },
    ];
    const current = states.find((item) => elapsed < item.until);
    if (current) {
      task.status = current.status;
      task.stage = current.stage;
      task.progressPercent = current.progress;
      return task;
    }
    task.status = "done";
    task.stage = "done";
    task.progressPercent = 100;
    task.completedAt = new Date().toISOString();
    // Batch credits are allocated when the tasks are created. Keep that
    // allocation instead of replacing it with the per-file queue estimate.
    task.result = clone(sampleScript);
    task.title = titleWithEpisode(task.title, task.fileName);
    task.result.title = task.title;
    task.quality = { dialogueCoverage: 98, speakerConfidence: 95, warnings: 1 };
    persist();
    return task;
  }

  function matchStatus(task, status) {
    return !status || status === "all" || task.status === status;
  }

  function scriptToMarkdown(task) {
    const script = task.result;
    const lines = [`# ${script.title}`, ""];
    script.scenes.forEach((scene) => {
      lines.push(`## ${scene.heading}`, "");
      scene.blocks.forEach((block) => {
        if (block.type === "dialogue") {
          lines.push(`${block.speaker}：${block.text}`);
        } else if (block.type === "vo" || block.type === "os") {
          const isOs = block.type === "os" || block.voKind === "os" || block.isInnerMonologue;
          const label = block.speaker && !["旁白", "未知说话人", "OS", "内心独白"].includes(block.speaker)
            ? `${block.speaker}（${isOs ? "OS" : "VO"}）`
            : (isOs ? "OS" : "VO");
          lines.push(`${label}${block.inferred ? "（推断）" : ""}：${block.text}`);
        } else if (block.type === "sound") {
          lines.push(`【${block.category || "音效"}】${block.text}`);
        } else if (block.type === "emotion") {
          lines.push(`▲ ${block.text}`);
        } else if (block.type === "screen_text") {
          lines.push(`【字幕：${block.text}】`);
        } else if (block.type === "transition") {
          lines.push(`【${block.transitionType || "转场"}：${block.text}】`);
        } else {
          lines.push(`▲ ${block.text}`);
        }
      });
      lines.push("");
    });
    return lines.join("\n");
  }

  const MockApi = {
    async getProfile() {
      await delay(90);
      return clone(mockStore.profile);
    },
    async requestCode(email, purpose = "register") {
      await delay(120);
      if (!email || !email.includes("@")) throw new Error("请输入正确的邮箱地址");
      if (purpose === "reset" && mockStore.profile.email !== email) throw new Error("该邮箱尚未注册");
      return { message: "开发验证码已生成", devCode: "123456", expiresIn: 600, resendAfter: 60 };
    },
    async login(email, password) {
      await delay(120);
      if (!email || !password) throw new Error("请输入邮箱和密码");
      mockStore.profile.email = email;
      mockStore.profile.name = email.split("@")[0];
      persist();
      return clone(mockStore.profile);
    },
    async register(payload) {
      await delay(160);
      if (payload.code !== "123456") throw new Error("验证码错误或已过期");
      mockStore.profile.email = payload.email;
      mockStore.profile.name = payload.name || payload.email.split("@")[0];
      persist();
      return clone(mockStore.profile);
    },
    async resetPassword(payload) {
      await delay(160);
      if (payload.code !== "123456") throw new Error("验证码错误或已过期");
      if (payload.password.length < 8 || !/[A-Za-z]/.test(payload.password) || !/\d/.test(payload.password)) {
        throw new Error("密码至少 8 位，且必须同时包含字母和数字");
      }
      if (!mockStore.profile.email || mockStore.profile.email !== payload.email) throw new Error("该邮箱尚未注册");
      return { message: "密码已重置，请使用新密码登录" };
    },
    async logout() { await delay(60); },

    async listTasks({ keyword = "", status = "all" } = {}) {
      await delay(120);
      mockStore.tasks.forEach(syncTask);
      const query = keyword.toLocaleLowerCase();
      return mockStore.tasks.filter((task) => {
        const haystack = `${task.title} ${task.fileName || ""}`.toLocaleLowerCase();
        return (!query || haystack.includes(query)) && matchStatus(task, status);
      }).sort((a, b) => {
        const at = Date.parse(String(a.createdAt || ""));
        const bt = Date.parse(String(b.createdAt || ""));
        if (Number.isFinite(at) && Number.isFinite(bt) && at !== bt) return bt - at;
        if (Number.isFinite(at) !== Number.isFinite(bt)) return Number.isFinite(bt) ? 1 : -1;
        return String(b.id || "").localeCompare(String(a.id || ""));
      }).map(taskSummary);
    },

    async getQueueSummary() {
      await delay(40);
      const active = mockStore.tasks.filter((task) => task.status === "queued" || task.status === "running");
      const workload = active.reduce((sum, task) => sum + Number(task.estimatedMinutes || 1), 0);
      const waitMinutes = Math.ceil(workload / 8);
      return { waitMinutes, waitHours: Math.round(waitMinutes / 60 * 10) / 10, blocked: waitMinutes > 600, thresholdMinutes: 600, workerConcurrency: 8, queuedCount: active.filter((task) => task.status === "queued").length, runningCount: active.filter((task) => task.status === "running").length };
    },

    async getTask(id) {
      await delay(100);
      const task = mockStore.tasks.find((item) => item.id === id);
      if (!task) throw new Error("任务不存在或已被删除");
      syncTask(task);
      return clone(task);
    },

    async createTask(payload) {
      await delay(180);
      const { title, files, estimatedMinutes, durationSec } = payload;
      if (!["zh", "en"].includes(payload.sourceLanguage)
          || !["zh", "en", "both"].includes(payload.outputLanguage)) {
        throw new Error("请先选择原剧语言和生成语言");
      }
      const selected = (files && files.length ? files : [payload.file]).filter(Boolean);
      const file = selected[0];
      if (!file) throw new Error("请选择视频文件");
      const batchId = "batch-" + Date.now();
      const createdAt = new Date().toISOString();
      const totalMinutes = Math.max(1, Math.ceil(Number(durationSec || 0) / 60), Number(estimatedMinutes || 0));
      const rate = payload.sourceLanguage === "en" || ["en", "both"].includes(payload.outputLanguage) ? 8 : 5;
      if (totalMinutes * rate > mockStore.profile.credits) {
        throw new Error(`额度不足，当前剩余 ${mockStore.profile.credits} 积分`);
      }
      const perFileMinutes = Math.max(1, Math.ceil(totalMinutes / selected.length));
      const baseBilling = Math.floor(totalMinutes / selected.length);
      const remainder = totalMinutes % selected.length;
      const tasks = selected.map((item, index) => ({
        id: `${batchId}-${index + 1}`,
        batchId,
        batchTitle: title || `短剧批次 ${localBatchTime(createdAt)}`,
        batchIndex: index + 1,
        batchTotal: selected.length,
        title: titleWithEpisode(title || item.name.replace(/\.[^.]+$/, ""), item.name),
        episodeNumber: episodeFromFileName(item.name),
        fileName: item.name,
        fileSize: item.size,
        status: "queued",
        stage: "queued",
        progressPercent: 4,
        durationSec: Math.round(Number(durationSec || 0) / selected.length),
        estimatedMinutes: perFileMinutes,
        creditsUsed: baseBilling + (index < remainder ? 1 : 0),
        pointsPerMinute: rate,
        pointsUsed: (baseBilling + (index < remainder ? 1 : 0)) * rate,
        sourceLanguage: payload.sourceLanguage,
        outputLanguage: payload.outputLanguage,
        createdAt,
        result: null,
      }));
      mockStore.profile.credits -= totalMinutes * rate;
      mockStore.tasks.unshift(...tasks.reverse());
      persist();
      return clone({ tasks, count: tasks.length });
    },

    async retryTask(id) {
      await delay(140);
      const task = mockStore.tasks.find((item) => item.id === id);
      if (!task) throw new Error("任务不存在");
      task.status = "queued";
      task.stage = "queued";
      task.progressPercent = 4;
      task.createdAt = new Date().toISOString();
      task.error = null;
      persist();
      return clone(task);
    },

    async deleteTask(id) {
      await delay(90);
      mockStore.tasks = mockStore.tasks.filter((item) => item.id !== id);
      persist();
    },

    async getExport(taskId, format) {
      await delay(80);
      const task = mockStore.tasks.find((item) => item.id === taskId);
      if (!task || task.status !== "done" || !task.result) throw new Error("剧本还不能下载");
      const markdown = scriptToMarkdown(task);
      const content = format === "txt"
        ? markdown.replace(/^#{1,6}\s+/gm, "").replace(/\*\*/g, "")
        : markdown;
      return {
        fileName: `${task.title}.${format}`,
        mimeType: format === "txt" ? "text/plain;charset=utf-8" : "text/markdown;charset=utf-8",
        content,
      };
    },
    async getExportAll(format) {
      const url = this.url("/export/tasks-all") + `?fmt=${encodeURIComponent(format)}`;
      const response = await fetch(url, { credentials: "include" });
      if (!response.ok) throw new Error("暂无可下载的已完成剧本");
      return { fileName: response.headers.get("X-Filename") || `all-scripts.${format}`, blob: await response.blob() };
    },
    async getExportBatch(batchId, format) {
      const url = this.url("/export/batch/:id", { id: batchId }) + `?fmt=${encodeURIComponent(format)}`;
      const response = await fetch(url, { credentials: "include" });
      if (!response.ok) throw new Error("该批次暂无可下载的剧本");
      return { fileName: response.headers.get("X-Filename") || `batch-scripts.${format}`, blob: await response.blob() };
    },

    async getExportBatch(batchId, format) {
      await delay(80);
      const tasks = mockStore.tasks.filter((task) => task.batchId === batchId && task.status === "done").sort((a, b) => (Number.isFinite(Number(a.episodeNumber)) ? Number(a.episodeNumber) : Infinity) - (Number.isFinite(Number(b.episodeNumber)) ? Number(b.episodeNumber) : Infinity) || Number(a.batchIndex || 0) - Number(b.batchIndex || 0));
      if (!tasks.length) throw new Error("该批次暂无可下载的剧本");
      const content = tasks.map((task) => scriptToMarkdown(task)).join("\n\n---\n\n");
      return { fileName: `${tasks[0].batchTitle || "批次剧本"}.${format}`, mimeType: format === "txt" ? "text/plain;charset=utf-8" : "text/markdown;charset=utf-8", content: format === "txt" ? content.replace(/^#{1,6}\s+/gm, "").replace(/\*\*/g, "") : content };
    },

    async resetDemo() {
      mockStore = createDefaultStore();
      persist();
      return clone(mockStore);
    },
  };

  const HttpApi = {
    url(path, params) {
      let value = cfg().api.baseUrl + path;
      Object.entries(params || {}).forEach(([key, item]) => {
        value = value.replace(":" + key, encodeURIComponent(item));
      });
      return value;
    },

    async request(path, options = {}) {
      const controller = new AbortController();
      const timeoutMs = Number(options.timeoutMs || cfg().api.timeoutMs);
      const { timeoutMs: _timeoutMs, ...fetchOptions } = options;
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const isFormData = typeof FormData !== "undefined" && fetchOptions.body instanceof FormData;
        const response = await fetch(path, {
          headers: isFormData ? { ...(fetchOptions.headers || {}) } : { "Content-Type": "application/json", ...(fetchOptions.headers || {}) },
          credentials: "include",
          signal: controller.signal,
          ...fetchOptions,
        });
        if (!response.ok) {
          const payload = await response.json().catch(() => ({}));
          const detail = Array.isArray(payload.detail) ? payload.detail[0]?.msg : payload.detail;
          const error = new Error(payload.message || detail || `请求失败（${response.status}）`);
          error.status = response.status;
          error.retryAfter = Number(response.headers.get("Retry-After") || payload.retryAfter || 0) || 0;
          throw error;
        }
        return response.status === 204 ? null : response.json();
      } catch (error) {
        if (error.name === "AbortError") throw new Error("请求超时，请稍后重试");
        throw error;
      } finally {
        clearTimeout(timer);
      }
    },

    getProfile() {
      return this.request(this.url(cfg().api.endpoints.me));
    },
    adaptation(path = "", method = "GET", value) {
      const body = value instanceof FormData ? value : value === undefined ? undefined : JSON.stringify(value);
      return this.request(this.url("/adaptations" + path), { method, body });
    },
    adaptationDownloadUrl(id, format = "md") {
      return this.url("/adaptations/:id/download", { id }) + `?fmt=${encodeURIComponent(format)}`;
    },
    creation(path = "", method = "GET", value) {
      const body = value instanceof FormData ? value : value === undefined ? undefined : JSON.stringify(value);
      return this.request(this.url("/creations" + path), { method, body });
    },
    creationDownloadUrl(id, format = "md", episodes = []) {
      const params = new URLSearchParams({ fmt: format });
      if (episodes.length) params.set("episodes", episodes.join(","));
      return this.url(`/creations/${encodeURIComponent(id)}/download`) + `?${params}`;
    },
    getCreditLedger() { return this.request(this.url("/me/ledger")); },
    getAdminOverview() { return this.request(this.url("/admin/overview")); },
    getAdminUsers(query) { const search = new URLSearchParams(query || {}).toString(); return this.request(this.url("/admin/users") + (search ? "?" + search : "")); },
    getAdminUserDetail(id, query) { return this.request(this.url("/admin/users/" + encodeURIComponent(id)) + "?" + new URLSearchParams(query || {})); },
    getAdminTasks(query) { const search = new URLSearchParams(query || {}).toString(); return this.request(this.url("/admin/tasks") + (search ? "?" + search : "")); },
    getAdminAdaptations(query) { const search = new URLSearchParams(query || {}).toString(); return this.request(this.url("/admin/adaptations") + (search ? "?" + search : "")); },
    getAdminTask(id) { return this.request(this.url("/admin/tasks/:id", { id })); },
    controlAdminTaskGroup(id, action) {
      return this.request(this.url(`/admin/task-groups/:id/${action}`, { id }), { method: "POST" });
    },
    approveTask(id) { return this.request(this.url("/tasks/:id/approve", { id }), { method: "POST" }); },
    approveTasks(taskIds) { return this.request(this.url("/tasks/approve-batch"), { method: "POST", body: JSON.stringify({ taskIds }) }); },
    approveAdminTask(id) { return this.request(this.url("/admin/tasks/:id/approve", { id }), { method: "POST" }); },
    restoreAdminTaskRecheck(id) { return this.request(this.url("/admin/tasks/:id/restore-recheck", { id }), { method: "POST" }); },
    getAdminRecharges(query) { const search = new URLSearchParams(query || {}).toString(); return this.request(this.url("/admin/recharges") + (search ? "?" + search : "")); },
    adjustAdminCredits(id, payload) { return this.request(this.url("/admin/users/:id/credits", { id }), { method: "POST", body: JSON.stringify(payload) }); },
    setAdminUserStatus(id, isActive) { return this.request(this.url("/admin/users/:id/status", { id }), { method: "PATCH", body: JSON.stringify({ isActive }) }); },
    retryAdminTask(id) { return this.request(this.url("/admin/tasks/:id/retry", { id }), { method: "POST" }); },
    requestCode(email, purpose = "register") {
      return this.request(this.url(cfg().api.endpoints.authCode), { method: "POST", body: JSON.stringify({ email, purpose }) });
    },
    login(email, password) {
      return this.request(this.url(cfg().api.endpoints.login), { method: "POST", body: JSON.stringify({ email, password }) });
    },
    register(payload) {
      return this.request(this.url(cfg().api.endpoints.register), { method: "POST", body: JSON.stringify(payload) });
    },
    resetPassword(payload) {
      return this.request(this.url(cfg().api.endpoints.resetPassword), { method: "POST", body: JSON.stringify(payload) });
    },
    logout() {
      return this.request(this.url(cfg().api.endpoints.logout), { method: "POST" });
    },
    listTasks(query) {
      const search = new URLSearchParams(query || {}).toString();
      return this.request(this.url(cfg().api.endpoints.tasks) + (search ? "?" + search : ""));
    },
    getQueueSummary() { return this.request(this.url("/queue/summary")); },
    getTask(id) {
      return this.request(this.url(cfg().api.endpoints.task, { id }));
    },
    async createTask(payload) {
      if (!payload || !["zh", "en"].includes(payload.sourceLanguage)
          || !["zh", "en", "both"].includes(payload.outputLanguage)) {
        throw new Error("请先选择原剧语言和生成语言");
      }
      const files = (payload.files || [payload.file]).filter(Boolean);
      const durations = Array.isArray(payload.durations) ? payload.durations : [];
      const reservation = await this.request(this.url("/uploads/batch"), {
        method: "POST",
        body: JSON.stringify({
          title: payload.title || "",
          sourceLanguage: payload.sourceLanguage,
          outputLanguage: payload.outputLanguage,
          files: files.map((file, index) => ({
            name: file.name,
            size: file.size,
            durationSec: Number(durations[index] || (files.length === 1 ? payload.durationSec : 0)),
          })),
        }),
        timeoutMs: cfg().api.timeoutMs,
      });
      const targets = Array.isArray(reservation.uploads) ? reservation.uploads : [];
      let cursor = 0;
      let completed = 0;
      const errors = [];
      const retryDelay = (error, attempt) => {
        const serverDelay = Number(error && error.retryAfter || 0) * 1000;
        return Math.min(15000, Math.max(serverDelay, attempt * 800));
      };
      const retryable = (error) => {
        const status = Number(error && error.status || 0);
        return !status || status === 408 || status === 425 || status === 429 || status >= 500
          || (status === 409 && Number(error.retryAfter) > 0);
      };
      const waitBeforeRetry = async (error, attempt) => {
        if (attempt < 3 && retryable(error)) {
          await new Promise((resolve) => setTimeout(resolve, retryDelay(error, attempt)));
          return true;
        }
        return false;
      };
      const uploadOne = async (target) => {
        const file = files[Number(target.inputIndex) || 0];
        if (!file) throw new Error(`${target.fileName || "视频"} 未找到本地文件`);
        try {
          // Keep the object-storage PUT separate from completion confirmation.
          // A transient 429/503 or lost response from /complete must not upload
          // the whole episode again.
          let putError;
          for (let attempt = 1; attempt <= 3; attempt += 1) {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), cfg().api.batchTimeoutMs);
            try {
              const response = await fetch(target.url, {
                method: target.method || "PUT",
                headers: target.headers || { "Content-Type": file.type || "video/mp4" },
                body: file,
                credentials: target.mode === "object" ? "omit" : "include",
                signal: controller.signal,
              });
              if (!response.ok) {
                const detail = await response.json().catch(() => ({}));
                const error = new Error(detail.detail || `${file.name} 上传失败（${response.status}）`);
                error.status = response.status;
                error.retryAfter = Number(response.headers.get("Retry-After") || detail.retryAfter || 0) || 0;
                throw error;
              }
              putError = null;
              break;
            } catch (error) {
              putError = error.name === "AbortError" ? new Error(`${file.name} 上传超时`) : error;
              if (!(await waitBeforeRetry(putError, attempt))) throw putError;
            } finally {
              clearTimeout(timer);
            }
          }
          if (putError) throw putError;
          if (target.completeUrl) {
            let completeError;
            for (let attempt = 1; attempt <= 3; attempt += 1) {
              try {
                await this.request(target.completeUrl, { method: "POST", timeoutMs: cfg().api.timeoutMs });
                completeError = null;
                break;
              } catch (error) {
                completeError = error;
                if (!(await waitBeforeRetry(error, attempt))) throw error;
              }
            }
            if (completeError) throw completeError;
          }
          completed += 1;
          if (typeof payload.onProgress === "function") payload.onProgress(completed, files.length, file.name);
        } catch (error) {
          if (target.abortUrl) {
            await this.request(target.abortUrl, { method: "POST" }).catch(() => null);
          }
          throw error;
        }
      };
      const worker = async () => {
        while (cursor < targets.length) {
          const target = targets[cursor];
          cursor += 1;
          try { await uploadOne.call(this, target); }
          catch (error) { errors.push(error); }
        }
      };
      await Promise.all(Array.from({ length: Math.min(cfg().upload.parallelUploads || 4, targets.length) }, worker));
      if (errors.length) {
        const failure = new Error(`${errors.length} 个视频上传失败，已自动退回对应积分；${errors[0].message}`);
        failure.partialSuccess = completed > 0;
        failure.failedCount = errors.length;
        throw failure;
      }
      return reservation;
    },
    retryTask(id) {
      return this.request(this.url(cfg().api.endpoints.task, { id }) + "/retry", { method: "POST" });
    },
    deleteTask(id) {
      return this.request(this.url(cfg().api.endpoints.task, { id }), { method: "DELETE" });
    },
    async getExport(taskId, format) {
      const url = this.url(cfg().api.endpoints.download, { id: taskId });
      const response = await fetch(`${url}?fmt=${encodeURIComponent(format)}`);
      if (!response.ok) throw new Error("下载失败，请重试");
      const rawName = response.headers.get("X-Filename") || `script.${format}`;
      let fileName = rawName;
      try { fileName = decodeURIComponent(rawName); } catch (_) {}
      return { fileName, blob: await response.blob() };
    },
    async getExportAll(format) {
      const url = this.url("/export/tasks-all") + `?fmt=${encodeURIComponent(format)}`;
      const response = await fetch(url, { credentials: "include" });
      if (!response.ok) throw new Error("暂无可下载的已完成剧本");
      return { fileName: response.headers.get("X-Filename") || `all-scripts.${format}`, blob: await response.blob() };
    },
    async getExportBatch(batchId, format) {
      const url = this.url("/export/batch/:id", { id: batchId }) + `?fmt=${encodeURIComponent(format)}`;
      const response = await fetch(url, { credentials: "include" });
      if (!response.ok) throw new Error("\u8be5\u6279\u6b21\u6682\u65e0\u53ef\u4e0b\u8f7d\u7684\u5267\u672c");
      const rawName = response.headers.get("X-Filename") || `batch-scripts.${format}`;
      let fileName = rawName;
      try { fileName = decodeURIComponent(rawName); } catch (_) {}
      return { fileName, blob: await response.blob() };
    },
  };

  global.AppAPI = cfg().api.useMock ? MockApi : HttpApi;
})(window);
