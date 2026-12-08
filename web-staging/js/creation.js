(function () {
  const api = window.AppAPI;
  const main = () => document.getElementById("main");
  const modalRoot = () => document.getElementById("modalRoot");
  const esc = value => String(value ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
  const encode = value => encodeURIComponent(String(value || ""));
  const date = value => {
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? "时间未知" : d.toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
  };

  let view = "";
  let project = null;
  let sources = [];
  let selected = 1;
  let busy = false;
  let pollTimer = null;
  let activeView = 0;
  let appending = false;
  let exportTarget = null;
  let pendingGeneration = null;
  let settingDraft = null;
  const modeNames = { A: "结果锚定 · 过程重设", B: "骨架原创", C: "海外本地化", faithful: "忠实增强" };
  const creationOptions = {
    "女频": {
      genres: ["现言脑洞", "豪门总裁", "青春甜宠", "都市日常", "宫斗宅斗", "古风世情", "幻想言情", "年代", "科幻末世", "西方奇幻", "玄幻仙侠", "现代言情", "古代言情"],
      tags: ["重生", "穿越", "快穿", "种田", "空间", "年代", "兽世", "清穿", "甜宠", "复仇", "萌宝", "团宠", "女强", "嫡女", "王妃", "皇后", "公主", "轻松流", "职场", "追妻火葬场"],
    },
    "男频": {
      genres: ["都市脑洞", "都市高武", "都市修真", "都市日常", "玄幻脑洞", "传统玄幻", "东方仙侠", "历史", "武侠", "悬疑脑洞", "科幻末世", "游戏竞技", "西方奇幻", "现实人生"],
      tags: ["重生", "穿越", "系统", "无限流", "诸天", "鉴宝", "神豪", "洪荒", "种田", "末世", "直播", "黑科技", "求生", "赘婿", "奶爸", "神医", "战神", "高手下山", "无女主", "多女主", "无敌", "逆袭", "搞笑流", "爽文"],
    },
  };
  const highlightOptions = ["掉马", "扮猪吃老虎", "下山", "真假千金", "重生虐渣", "打脸", "婆婆逆转", "闪婚替嫁", "先婚后爱"];
  const optionsFor = (audience, key) => audience && creationOptions[audience]
    ? creationOptions[audience][key] : [...new Set(Object.values(creationOptions).flatMap(item => item[key]))];
  let refreshBalance = () => {};
  const drafts = new Map();
  const outputDrafts = new Map();
  const disabledStates = new Map();
  const sidebarStorageKey = "jbb.creation.sidebarCollapsed";
  let sidebarCollapsed = false;
  try { sidebarCollapsed = window.localStorage?.getItem(sidebarStorageKey) === "true"; } catch (_) { /* Storage can be unavailable. */ }
  const icon = name => `<svg class="creation-button-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${{
    export: '<path d="M12 3v12m-4-4 4 4 4-4M5 16v4h14v-4"/>',
    arrow: '<path d="M5 12h14m-5-5 5 5-5 5"/>',
    projects: '<path d="M3 7h7l2 2h9v11H3zM3 7V4h7l2 3"/>',
    sidebar: '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16m7-11-3 3 3 3"/>',
  }[name] || ""}</svg>`;

  function toggleSidebar() {
    sidebarCollapsed = !sidebarCollapsed;
    const shell = main()?.querySelector(".creation-shell");
    shell?.classList.toggle("is-sidebar-collapsed", sidebarCollapsed);
    const button = shell?.querySelector('[data-creation="toggle-sidebar"]');
    button?.setAttribute("aria-expanded", String(!sidebarCollapsed));
    button?.setAttribute("aria-label", sidebarCollapsed ? "展开侧边栏" : "收起侧边栏");
    button?.setAttribute("title", sidebarCollapsed ? "展开侧边栏" : "收起侧边栏");
    try { window.localStorage?.setItem(sidebarStorageKey, String(sidebarCollapsed)); } catch (_) { /* Keep the current session usable. */ }
  }
  async function request(path = "", method = "GET", value) {
    const active = activeView;
    const result = await api.creation(path, method, value);
    if (active !== activeView) throw new Error("页面已切换");
    return result;
  }

  function shell(content) {
    return `<section class="studio-page creation-page"><div class="studio-shell creation-shell${sidebarCollapsed ? " is-sidebar-collapsed" : ""}">
      <aside class="studio-sidebar creation-sidebar" id="creationSidebar" aria-label="侧边导航"><button type="button" class="creation-sidebar-toggle" data-creation="toggle-sidebar" aria-controls="creationSidebarNavigation" aria-expanded="${!sidebarCollapsed}" aria-label="${sidebarCollapsed ? "展开侧边栏" : "收起侧边栏"}" title="${sidebarCollapsed ? "展开侧边栏" : "收起侧边栏"}">${icon("sidebar")}</button><div class="creation-sidebar-body" id="creationSidebarNavigation"><div class="creation-sidebar-inner"><div class="studio-nav-label">创作空间</div>
        <nav class="studio-nav" aria-label="创作工具">
          <a class="studio-nav-item" href="#/workspace" aria-label="工作台首页" title="工作台首页"><span aria-hidden="true">▦</span><span class="creation-nav-text">工作台首页</span></a>
          <a class="studio-nav-item active" href="#/creation" aria-label="自定义剧本创作" title="自定义剧本创作"><span aria-hidden="true">✦</span><span class="creation-nav-text">自定义剧本创作</span></a>
          <button class="studio-nav-item" data-action="create-standard" aria-label="视频转剧本" title="视频转剧本"><span aria-hidden="true">▣</span><span class="creation-nav-text">视频转剧本</span></button>
          <button type="button" class="studio-nav-item" data-action="show-coming-soon" aria-label="剧本优化改编" title="剧本优化改编"><span aria-hidden="true">✣</span><span class="creation-nav-text">剧本优化改编</span></button>
          <span class="studio-nav-divider" aria-hidden="true"></span>
          <a class="studio-nav-item" href="#/tasks" aria-label="全部任务" title="全部任务"><span aria-hidden="true">☷</span><span class="creation-nav-text">全部任务</span></a>
        </nav>
        <div class="studio-future-card"><span class="studio-future-orbit" aria-hidden="true">✦</span><small>CREATIVE STUDIO</small><strong>让灵感<br>成为新故事</strong><p>选择方向，逐集创作。</p></div>
      </div></div></aside><div class="studio-content">${content}</div></div></section>`;
  }

  function feedback(message, error = false) {
    const node = main()?.querySelector("[data-creation-feedback]");
    if (!node) return;
    node.textContent = message || "";
    node.className = `creation-feedback${error ? " is-error" : ""}`;
  }

  function setBusy(value) {
    busy = value;
    if (value) main()?.querySelectorAll('button:not([data-creation="toggle-sidebar"]), input, textarea, select').forEach(node => {
      disabledStates.set(node, node.disabled); node.disabled = true;
    });
    else { for (const [node, disabled] of disabledStates) if (node.isConnected) node.disabled = disabled; disabledStates.clear(); }
  }

  function projectList(items) {
    const rows = items.length ? items.map(item => `<article class="creation-project-row">
      <a href="#/creation/${encode(item.id)}"><strong>${esc(item.title)}</strong><span>${item.generatedCount}/${item.episodeCount} 集已生成 · ${Number(item.wordCount || 0).toLocaleString()} 字 · ${date(item.updatedAt)}</span></a><div class="creation-heading-actions"><button class="secondary-btn creation-toolbar-btn creation-export-btn" data-creation="export-project" data-id="${esc(item.id)}" ${!item.generatedCount ? "disabled" : ""}>${icon("export")}导出</button><a class="secondary-btn creation-toolbar-btn creation-open-btn" href="#/creation/${encode(item.id)}">继续创作${icon("arrow")}</a></div></article>`).join("")
      : `<div class="creation-empty"><strong>还没有自定义剧本项目</strong><p>粘贴或导入一份原稿，开始第一集创作。</p></div>`;
    return shell(`<div class="creation-heading"><div><span class="studio-eyebrow">自定义剧本创作</span><h1>从原稿出发，创作新故事</h1><p>生成前选择结果锚定、骨架原创或海外本地化，也可沿用忠实增强。</p></div><button class="primary-btn" data-creation="new">＋ 新建项目</button></div>
      <section class="creation-list-panel"><div class="creation-panel-head"><div><h2>我的创作项目</h2><p>每次生成或重新生成扣 20 积分，单项目最多 80 集。</p></div></div><div class="creation-project-list">${rows}</div></section>`);
  }

  function sourceTools() {
    const options = sources.length ? sources.map(item => `<option value="${esc(item.id)}">${esc(item.title || item.id)}${item.batch_index ? ` · 第${item.batch_index}集` : ""}</option>`).join("") : `<option value="">暂无已完成的系统剧本</option>`;
    return `<div class="creation-source-tools"><label class="secondary-btn creation-file-label">导入 DOCX / TXT<input type="file" accept=".docx,.txt" data-creation-file hidden></label><label class="creation-task-select">选择系统剧本<select data-creation-task><option value="">从已完成任务中选择</option>${options}</select></label><button class="text-btn" data-creation="clear-source">清空</button></div>`;
  }
  function newView() {
    return shell(`<div class="creation-heading"><div><span class="studio-eyebrow">自定义剧本创作 · 新项目</span><h1>输入你的原剧本</h1><p>支持直接粘贴，或导入一个 DOCX / TXT 文件。文件内可包含多集标题。</p></div><a class="secondary-btn" href="#/creation">返回项目栏</a></div>
      <section class="creation-input-panel"><div class="creation-panel-head"><div><h2>内容输入</h2><p>单项目最多 80 集，每次生成一集。生成前仍可编辑原稿。</p></div><span class="creation-limit">每集 20 积分</span></div>
        ${sourceTools()}
        <textarea class="creation-source-text" data-creation-source placeholder="粘贴内容或灵感素材……" maxlength="1600000">${esc(drafts.get("new") || "")}</textarea>
        <div class="creation-input-foot"><span data-creation-count>${(drafts.get("new") || "").length.toLocaleString()} 字</span><span>仅支持 DOCX、TXT；单文件最大 8MB</span></div>
        <div class="creation-feedback" data-creation-feedback role="status"></div>
        <div class="creation-actions"><button class="primary-btn" data-creation="create-generate">生成灵感内容 · 20 积分 <span>→</span></button></div>
      </section>`);
  }

  function episodeFor(number) { return project?.episodes?.find(item => Number(item.number) === Number(number)); }
  function episodeNav() {
    return (project.episodes || []).map(item => `<button class="creation-episode-tab ${Number(item.number) === Number(selected) ? "active" : ""}" data-creation="select-episode" data-episode="${item.number}" aria-pressed="${Number(item.number) === Number(selected)}"><span>第 ${item.number} 集</span><small>${item.output ? "已生成" : "待生成"}</small></button>`).join("");
  }
  function workspaceView() {
    const item = appending ? { number: selected, source: drafts.get(selected) || "", output: "" } : episodeFor(selected) || project.episodes?.[0];
    if (!item) return shell(`<div class="creation-empty"><strong>项目没有可处理的集数</strong></div>`);
    selected = Number(item.number);
    const source = drafts.has(selected) ? drafts.get(selected) : item.source || "";
    const locked = Boolean(item.output);
    const running = Number(project.job?.episode) === selected;
    const pending = Boolean(project.job);
    const canNext = locked && ((project.episodes || []).some(ep => Number(ep.number) > selected && !ep.output) || Math.max(...project.episodes.map(ep => ep.number)) < 80);
    const editing = outputDrafts.has(selected);
    const output = item.output ? `<textarea class="creation-output-text ${editing ? "is-editing" : ""}" data-creation-output maxlength="100000" ${editing ? "" : "readonly"} aria-label="第${item.number}集生成正文">${esc(editing ? outputDrafts.get(selected) : item.output)}</textarea>` : `<div class="creation-output-empty"><span aria-hidden="true">✦</span><p>${running ? "正在生成这一集的灵感内容……" : "生成后的单集正文会显示在这里。"}</p></div>`;
    return shell(`<div class="creation-heading creation-heading-compact"><div><span class="studio-eyebrow">自定义剧本创作 · 项目</span><div class="creation-title-line"><input class="creation-title" data-creation-title value="${esc(project.title)}" maxlength="100" aria-label="项目名称" /><button class="icon-btn" data-creation="save-title" title="保存项目名称" aria-label="保存项目名称">✓</button></div><p>${project.episodes?.some(ep => ep.output) ? `上次方向：${esc(modeNames[project.settings?.mode] || modeNames.faithful)} · 每次生成前可调整` : "生成前选择创作方向，确认后开始逐集创作。"}</p></div><div class="creation-heading-actions"><button class="secondary-btn creation-toolbar-btn creation-export-btn" data-creation="export">${icon("export")}导出</button><a class="secondary-btn creation-toolbar-btn creation-projects-btn" href="#/creation">${icon("projects")}项目栏</a></div></div>
      <div class="creation-episode-strip"><div><strong>处理进度</strong><span>${(project.episodes || []).filter(ep => ep.output).length}/${project.episodes.length} 集已生成</span></div><div class="creation-episode-tabs">${episodeNav()}</div></div>
      <div class="creation-workbench"><section class="creation-panel creation-input-panel"><div class="creation-panel-head"><div><h2>内容输入</h2><p>第 ${item.number} 集 · ${source.length.toLocaleString()} 字</p></div><span class="creation-limit">项目上限 80 集</span></div>
        ${appending ? sourceTools() : ""}<textarea class="creation-source-text" data-creation-source ${locked ? "readonly" : ""} placeholder="粘贴或编辑第${item.number}集原稿……" maxlength="${appending ? 1600000 : 60000}">${esc(source)}</textarea>
        <div class="creation-input-foot"><span>${locked ? "原稿已生成，左侧仅供查看" : "未生成前可以编辑原稿"}</span><span>${source.length.toLocaleString()} 字</span></div>
        <div class="creation-feedback" data-creation-feedback role="status"></div>
        <div class="creation-actions">${!locked && !appending ? `<button class="secondary-btn" data-creation="save-source" ${pending ? "disabled" : ""}>保存原稿</button>` : ""}<button class="primary-btn" data-creation="${locked ? "regenerate" : "generate"}" ${pending ? "disabled" : ""}>${locked ? "重新生成 · 20 积分" : "生成灵感内容 · 20 积分"} <span>→</span></button></div>
      </section><section class="creation-panel creation-output-panel"><div class="creation-panel-head"><div><h2>剧情生成</h2><p>第 ${item.number} 集 · ${locked ? `${item.output.length.toLocaleString()} 字` : "待生成"}</p></div>${item.fidelityNotes?.length ? `<span class="creation-warning">${item.fidelityNotes.length} 条待核对</span>` : ""}</div><div class="creation-output-box ${running ? "is-running" : ""}">${output}</div>
        ${item.design ? `<details class="creation-fidelity"><summary>本集创作设定</summary><p class="creation-design">${esc(item.design)}</p></details>` : ""}
        ${item.fidelityNotes?.length ? `<details class="creation-fidelity"><summary>需要核对的信息</summary>${item.fidelityNotes.map(note => `<p>${esc(note)}</p>`).join("")}</details>` : ""}
        <div class="creation-output-actions"><button class="secondary-btn" data-creation="${editing ? "save-output" : "edit-output"}" ${!locked || pending ? "disabled" : ""}>${editing ? "保存" : "编辑"}</button><button class="secondary-btn" data-creation="regenerate" ${!locked || pending || editing ? "disabled" : ""}>重新生成</button><button class="primary-btn" data-creation="next" ${!canNext || pending || editing ? "disabled" : ""}>生成下一集 <span>→</span></button></div>
      </section></div>`);
  }

  function render() {
    if (view === "new") main().innerHTML = newView();
    else if (project) main().innerHTML = workspaceView();
    else main().innerHTML = shell(`<div class="creation-loading" role="status">正在加载自定义剧本项目……</div>`);
    const source = main().querySelector("[data-creation-source]");
    source?.addEventListener("input", () => {
      drafts.set(view === "new" ? "new" : selected, source.value);
      const count = main().querySelector("[data-creation-count]");
      if (count) count.textContent = `${source.value.length.toLocaleString()} 字`;
    });
    main().querySelector("[data-creation-output]")?.addEventListener("input", event => outputDrafts.set(selected, event.target.value));
    if (project?.error) feedback(project.error, true);
    if (project?.job) main().querySelectorAll('button:not([data-creation="toggle-sidebar"]), input, select, textarea:not([readonly])').forEach(node => node.disabled = true);
  }

  async function loadSources() {
    sources = await request("/sources");
  }
  async function loadProject(id) {
    project = await request(`/${encode(id)}`);
    const first = project.episodes?.find(item => !item.output) || project.episodes?.[0];
    selected = Number(first?.number || 1);
    render();
    if (project.job) poll(id);
  }
  function poll(id) {
    clearTimeout(pollTimer);
    const active = activeView;
    pollTimer = setTimeout(async () => {
      if (view !== id || active !== activeView) return;
      try {
        const next = await request(`/${encode(id)}`);
        if (active !== activeView || view !== id) return;
        project = next;
        render();
        if (next.job) poll(id); else { await refreshBalance(); }
      } catch (error) { if (active === activeView && view === id) { feedback(error.message, true); if (![401, 403, 404].includes(error.status)) poll(id); } }
    }, 2500);
  }
  async function withBusy(work) {
    if (busy) return;
    const active = activeView;
    setBusy(true);
    try { await work(); } catch (error) { if (active === activeView) feedback(error.message || "操作失败，请稍后重试", true); }
    finally { if (active === activeView) setBusy(false); await refreshBalance(); }
  }

  function showRegenerate(item) {
    showSettings(Number(item.number), true);
  }

  function readSettings() {
    const root = modalRoot();
    const value = key => root.querySelector(`[data-setting="${key}"]`)?.value?.trim() || "";
    return { mode: settingDraft.mode, audience: settingDraft.audience || "", genre: value("genre"),
      tags: [...(settingDraft.tags || [])], highlights: [...(settingDraft.highlights || [])],
      country: value("country"), background: value("background"), direction: value("direction") };
  }
  function showSettings(episode, regenerate = false, preserve = false) {
    pendingGeneration = { episode, regenerate };
    if (!preserve) settingDraft = { ...(project.settings || {}), mode: project.episodes?.some(ep => ep.output) ? (project.settings?.mode || "faithful") : (settingDraft?.mode || "A") };
    const s = settingDraft;
    const scrollTop = preserve ? modalRoot().querySelector(".creation-settings-body")?.scrollTop || 0 : 0;
    const notes = preserve ? modalRoot().querySelector("[data-creation-note]")?.value || "" : "";
    const cards = [["A", "结果锚定，过程重设", "保留剧情结果与反转，更换人物背景和冲突的实现方式。"],
      ["B", "骨架原创", "借鉴冲突、情绪与节奏，创作新人物、新世界和新事件。"],
      ["C", "海外本地化", "按目标国家改写文化与生活细节，保持原集数，一集对应一集。"]];
    const input = (key, label, max, placeholder = "") => `<label>${label}<input data-setting="${key}" maxlength="${max}" value="${esc(Array.isArray(s[key]) ? s[key].join("，") : s[key] || "")}" placeholder="${esc(placeholder)}"></label>`;
    const genres = [...new Set([...optionsFor(s.audience, "genres"), ...(s.genre ? [s.genre] : [])])];
    const chips = (key, title, options) => {
      const values = s[key] || [];
      return `<fieldset class="creation-choice-group"><legend>${title}<span>选填 · 已选 ${values.length}/3</span></legend><div class="creation-choice-options">${[...new Set([...options, ...values])].map(value => `<button type="button" class="creation-choice-chip${values.includes(value) ? " active" : ""}" data-creation="toggle-preference" data-key="${key}" data-value="${esc(value)}" aria-pressed="${values.includes(value)}" ${values.length >= 3 && !values.includes(value) ? "disabled" : ""}>${esc(value)}</button>`).join("")}</div>${values.length ? `<button type="button" class="text-btn creation-choice-clear" data-creation="clear-preference" data-key="${key}">清空已选</button>` : ""}</fieldset>`;
    };
    modalRoot().innerHTML = `<div class="modal-mask"><section class="modal creation-settings-modal" role="dialog" aria-modal="true" aria-labelledby="creationSettingsTitle"><div class="modal-head"><div><span class="modal-kicker">第 ${episode} 集 · ${regenerate ? "重新生成" : "生成设置"}</span><h2 id="creationSettingsTitle" tabindex="-1">这一次，怎么写？</h2></div><button class="close-btn" data-creation="close-modal" aria-label="关闭">×</button></div><div class="creation-settings-body">
      <p class="creation-settings-intro">默认沿用上次设置，每次生成前均可调整。修改仅用于本次及后续生成，已生成剧集不会自动重写；切换方向时请留意人物与剧情衔接。</p>
      <fieldset class="creation-settings-fields"><legend class="sr-only">创作方向与全剧设置</legend><div class="creation-mode-grid">${cards.map(([id, title, detail]) => `<button type="button" class="creation-mode-card ${s.mode === id ? "active" : ""}" data-creation="choose-mode" data-mode="${id}" aria-pressed="${s.mode === id}"><strong><b>${id}</b>${title}</strong><span>${detail}</span></button>`).join("")}</div>
      <button type="button" class="creation-faithful-option ${s.mode === "faithful" ? "active" : ""}" data-creation="choose-mode" data-mode="faithful" aria-pressed="${s.mode === "faithful"}">忠实增强：沿用原稿姓名、事实与场次，增强对白和动作</button>
      <div class="creation-original-options" ${s.mode === "B" ? "" : "hidden"}><fieldset class="creation-choice-group creation-audience"><legend>频道<span>选填</span></legend><div class="creation-choice-options">${[["", "不限"], ["女频", "女频"], ["男频", "男频"]].map(([value, title]) => `<button type="button" class="creation-choice-chip${(s.audience || "") === value ? " active" : ""}" data-creation="choose-audience" data-value="${value}" aria-pressed="${(s.audience || "") === value}">${title}</button>`).join("")}</div></fieldset>
      <label class="creation-genre-label">题材（选填）<select data-setting="genre" aria-label="题材"><option value="">不指定</option>${genres.map(value => `<option value="${esc(value)}" ${s.genre === value ? "selected" : ""}>${esc(value)}</option>`).join("")}</select></label>
      <p class="creation-options-hint" role="status">${esc(s.optionNotice || "点击选中，再次点击取消；标签和爽点各最多选 3 个，不选则由模型结合原稿创作。")}</p>
      ${chips("tags", "内容标签", optionsFor(s.audience, "tags"))}${chips("highlights", "核心爽点", highlightOptions)}</div>
      <div class="creation-settings-grid" ${s.mode === "C" ? "" : "hidden"}>${input("country", "目标国家或地区（必填）", 80, "如美国、日本")}${input("background", "时代与背景（选填）", 200, "如当代纽约，职场背景")}</div>
      <p class="creation-options-hint" ${s.mode === "C" ? "" : "hidden"}>人物会改用目标国家的姓名，并在后续集沿用。切换国家后，已有剧集需重新生成才能统一姓名。</p>
      <label class="creation-direction-label">全剧创作要求（选填）<textarea data-setting="direction" maxlength="2000" placeholder="希望全剧采用的背景、风格和创作约束">${esc(s.direction || "")}</textarea></label></fieldset>
      <label class="creation-direction-label">${regenerate ? "本次修改要求（必填）" : "本集补充要求（选填）"}<textarea data-creation-note maxlength="4000" placeholder="如加强对峙和结尾悬念，减少说明性对白">${esc(notes)}</textarea></label></div>
      <div class="creation-settings-footer"><p class="creation-generation-quote">本次生成第 ${episode} 集 · <strong>20 积分</strong><span>生成失败自动退回积分，取消不扣分。</span></p><div class="creation-note-error" data-note-error role="alert"></div><div class="modal-actions"><button class="cancel-btn" data-creation="close-modal">取消</button><button class="primary-btn" data-creation="confirm-generation">确认并${regenerate ? "重新生成" : "生成"} · 20 积分</button></div></div></section></div>`;
    if (!preserve) modalRoot().querySelector("#creationSettingsTitle")?.focus({ preventScroll: true });
    const body = modalRoot().querySelector(".creation-settings-body");
    if (body) body.scrollTop = scrollTop;
  }
  function showExport(target = project, format = "") {
    exportTarget = target;
    const generated = (target.episodes || []).filter(item => item.output);
    if (!generated.length) { feedback("请先生成至少一集正文", true); return; }
    modalRoot().innerHTML = `<div class="modal-mask"><section class="modal creation-export-modal" data-export-format="${format}" role="dialog" aria-modal="true" aria-labelledby="creationExportTitle"><div class="modal-head"><div><span class="modal-kicker">${esc(target.title)} · 项目导出</span><h2 id="creationExportTitle">${format ? "选择要导出的剧集" : "选择导出格式"}</h2></div><button class="close-btn" data-creation="close-modal" aria-label="关闭">×</button></div>${format ? `<p>导出为 ${format.toUpperCase()}</p><div class="creation-episode-checks">${generated.map(item => `<label><input type="checkbox" value="${item.number}" checked />第 ${item.number} 集</label>`).join("")}</div><p class="creation-note-error" data-export-error role="alert"></p>` : `<div class="creation-format-grid"><button class="creation-format active" data-format="md"><strong>MD</strong><span>Markdown</span></button><button class="creation-format" data-format="txt"><strong>TXT</strong><span>纯文本</span></button><button class="creation-format" data-format="docx"><strong>DOCX</strong><span>Word 文档</span></button></div>`}<div class="modal-actions"><button class="cancel-btn" data-creation="close-modal">取消</button><button class="primary-btn" data-creation="export-next">${format ? "开始导出" : "下一步"}</button></div></section></div>`;
  }

  async function handle(action, node) {
    if (action === "toggle-sidebar") { toggleSidebar(); return; }
    if (action === "close-modal") { if (!busy) { pendingGeneration = null; modalRoot().innerHTML = ""; } return; }
    if (busy) return;
    if (action === "choose-mode") {
      if (!pendingGeneration) return;
      settingDraft = { ...readSettings(), mode: node.dataset.mode };
      showSettings(pendingGeneration.episode, pendingGeneration.regenerate, true); return;
    }
    if (["choose-audience", "toggle-preference", "clear-preference"].includes(action)) {
      if (!pendingGeneration) return;
      const next = readSettings();
      if (action === "choose-audience") {
        next.audience = node.dataset.value;
        if (!optionsFor(next.audience, "genres").includes(next.genre)) next.genre = "";
        next.tags = next.tags.filter(value => optionsFor(next.audience, "tags").includes(value));
        next.optionNotice = "已切换频道，不适用的题材和标签已清除，共用选项继续保留。";
      } else {
        const key = node.dataset.key;
        if (!["tags", "highlights"].includes(key)) return;
        const values = next[key];
        if (action === "clear-preference") next[key] = [];
        else if (values.includes(node.dataset.value)) next[key] = values.filter(value => value !== node.dataset.value);
        else if (values.length < 3) next[key] = [...values, node.dataset.value];
      }
      settingDraft = next;
      showSettings(pendingGeneration.episode, pendingGeneration.regenerate, true);
      const focusTarget = [...modalRoot().querySelectorAll(`[data-creation="${action}"]`)].find(item => item.dataset.key === node.dataset.key && item.dataset.value === node.dataset.value);
      focusTarget?.focus({ preventScroll: true });
      return;
    }
    if (action === "confirm-generation") {
      if (!project || !pendingGeneration || project.job) return;
      const { episode, regenerate } = pendingGeneration;
      const settings = readSettings();
      const notes = modalRoot().querySelector("[data-creation-note]").value.trim();
      const error = modalRoot().querySelector("[data-note-error]");
      if (regenerate && !notes) { error.textContent = "请填写本次修改要求后再提交"; return; }
      if (settings.mode === "C" && !settings.country) { error.textContent = "请填写目标国家或地区"; return; }
      if (settings.mode === "B" && (settings.tags.length > 3 || settings.highlights.length > 3)) { error.textContent = "内容标签和爽点偏好各最多 3 个"; return; }
      settingDraft = settings;
      const controls = [...modalRoot().querySelectorAll("button,input,textarea,select")];
      const previous = controls.map(control => control.disabled);
      controls.forEach(control => control.disabled = true);
      await withBusy(async () => {
        try {
          project = await request(`/${encode(project.id)}/generate`, "POST", { revision: project.revision, episode, notes, settings, expected_points: 20 });
          pendingGeneration = null; modalRoot().innerHTML = "";
          render(); if (project.job) poll(project.id);
        } catch (failure) {
          if (error.isConnected) error.textContent = failure.message || "提交失败，请稍后重试";
          controls.forEach((control, index) => control.disabled = previous[index]);
        }
      }); return;
    }
    if (action === "new") { window.location.hash = "#/creation/new"; return; }
    if (action === "clear-source") { const input = main().querySelector("[data-creation-source]"); if (input) { input.value = ""; drafts.delete("new"); input.dispatchEvent(new Event("input")); } return; }
    if (action === "select-episode") { selected = Number(node.dataset.episode); appending = false; render(); return; }
    if (action === "save-title") {
      if (!project) return;
      await withBusy(async () => { project = await request(`/${encode(project.id)}/title`, "PATCH", { revision: project.revision, title: main().querySelector("[data-creation-title]").value }); render(); }, node); return;
    }
    if (action === "save-source") {
      const item = episodeFor(selected); if (!item || !project) return;
      const value = main().querySelector("[data-creation-source]").value.trim();
      if (!value) { feedback("原稿不能为空", true); return; }
      await withBusy(async () => { project = await request(`/${encode(project.id)}/source`, "PATCH", { revision: project.revision, episode: selected, text: value }); drafts.delete(selected); render(); }, node); return;
    }
    if (action === "create-generate") {
      const source = main().querySelector("[data-creation-source]").value.trim();
      if (!source) { feedback("请粘贴原稿、导入文件，或选择一项已完成的系统剧本", true); return; }
      await withBusy(async () => {
        const created = await request("", "POST", { source_text: source });
        project = created; view = created.id; selected = Number(created.episodes?.[0]?.number || 1); render();
        window.history.replaceState(null, "", `#/creation/${encode(created.id)}`);
        showSettings(selected);
      }, node); return;
    }
    if (action === "next") {
      if (!project || project.job) return;
      if (outputDrafts.size) { feedback("请先保存正在编辑的生成稿", true); return; }
      const next = project.episodes.find(item => Number(item.number) > selected && !item.output);
      if (next) {
        selected = Number(next.number); appending = false; render();
        await withBusy(async () => {
          const source = drafts.get(selected) ?? next.source;
          if (source !== next.source) project = await request(`/${encode(project.id)}/source`, "PATCH", { revision: project.revision, episode: selected, text: source });
          drafts.delete(selected); render(); showSettings(selected);
        }, node);
      } else {
        selected = Math.max(...project.episodes.map(item => Number(item.number))) + 1;
        if (selected > 80) { feedback("单项目最多80集", true); return; }
        await withBusy(async () => { await loadSources(); appending = true; render(); });
      }
      return;
    }
    if (action === "generate") {
      if (!project) return;
      const item = appending ? null : episodeFor(selected);
      if (item?.output) { showRegenerate(item); return; }
      const field = main().querySelector("[data-creation-source]");
      const source = field.value.trim();
      if (!source) { feedback("请先填写这一集的原稿", true); return; }
      await withBusy(async () => {
        if (item && source !== item.source) { project = await request(`/${encode(project.id)}/source`, "PATCH", { revision: project.revision, episode: selected, text: source }); }
        if (appending) {
          const last = Math.max(...project.episodes.map(ep => Number(ep.number)));
          project = await request(`/${encode(project.id)}/episodes`, "POST", { revision: project.revision, source_text: source });
          appending = false;
          selected = Number(project.episodes.find(ep => Number(ep.number) > last).number);
        }
        drafts.delete(selected);
        render();
        showSettings(selected);
      }, node); return;
    }
    if (action === "edit-output") {
      const field = main().querySelector("[data-creation-output]"); if (!field) return;
      outputDrafts.set(selected, field.value); render(); return;
    }
    if (action === "save-output") {
      const field = main().querySelector("[data-creation-output]"); if (!field || !project) return;
      await withBusy(async () => { project = await request(`/${encode(project.id)}/episodes/${selected}`, "PUT", { revision: project.revision, content: field.value }); outputDrafts.delete(selected); render(); }, node); return;
    }
    if (action === "regenerate") { if (outputDrafts.size) { feedback("请先保存正在编辑的生成稿", true); return; } const item = episodeFor(selected); if (item) showRegenerate(item); return; }
    if (action === "export") { showExport(project); return; }
    if (action === "export-project") {
      const target = await request(`/${encode(node.dataset.id)}`); showExport(target); return;
    }
    if (action === "export-next") {
      const modal = modalRoot(); const format = modal.querySelector(".creation-format.active")?.dataset.format || "md";
      if (!modal.querySelector(".creation-export-modal").dataset.exportFormat) { showExport(exportTarget, format); return; }
      const episodes = [...modal.querySelectorAll(".creation-episode-checks input:checked")].map(item => item.value);
      if (!episodes.length) { modal.querySelector("[data-export-error]")?.replaceChildren(document.createTextNode("至少选择一集")); return; }
      const selectedFormat = modal.querySelector(".creation-export-modal")?.dataset.exportFormat || format;
      const link = document.createElement("a"); link.href = api.creationDownloadUrl(exportTarget.id, selectedFormat || "md", episodes); link.click(); modalRoot().innerHTML = ""; return;
    }
  }

  document.addEventListener("click", event => {
    const node = event.target.closest("[data-creation]");
    if (node) { event.preventDefault(); const active = activeView; handle(node.dataset.creation, node).catch(error => { if (active === activeView) feedback(error.message, true); }); }
    const format = event.target.closest("[data-format]");
    if (format) { modalRoot().querySelectorAll("[data-format]").forEach(item => item.classList.remove("active")); format.classList.add("active"); }
  });
  document.addEventListener("change", async event => {
    const file = event.target.closest("[data-creation-file]");
    if (file?.files?.[0]) await withBusy(async () => {
      const form = new FormData(); form.append("file", file.files[0]);
      const parsed = await request("/parse", "POST", form);
      const input = main().querySelector("[data-creation-source]"); if (input) { input.value = parsed.text; input.dispatchEvent(new Event("input")); }
      feedback(`已读取 ${parsed.episodes.length} 集原稿`, false); file.value = "";
    }, file);
    const task = event.target.closest("[data-creation-task]");
    if (task?.value) await withBusy(async () => {
      const input = main().querySelector("[data-creation-source]");
      const selectedSource = await request(`/sources/${encode(task.value)}`);
      if (input) { input.value = selectedSource.text || ""; input.dispatchEvent(new Event("input")); }
    }, task);
  });
  document.addEventListener("input", event => {
    if (!event.target.matches("[data-creation-note]")) return;
    const button = modalRoot().querySelector('[data-creation="submit-regenerate"]');
    if (button) button.disabled = !event.target.value.trim();
  });

  async function open(path = "") {
    clearTimeout(pollTimer); activeView += 1; busy = false; disabledStates.clear(); project = null; pendingGeneration = null; settingDraft = null; drafts.clear(); outputDrafts.clear(); appending = false;
    const active = activeView;
    const clean = path.replace(/^\//, "").split("/").filter(Boolean);
    view = clean[0] || "";
    try {
      render();
      if (view === "new") { await loadSources(); render(); return; }
      if (view) { await loadProject(view); return; }
      const items = await request("");
      if (!view) main().innerHTML = projectList(items);
    } catch (error) { if (active === activeView) main().innerHTML = shell(`<div class="creation-empty" role="alert">${esc(error.message)}<p><a href="#/creation/new">新建项目</a> · <a href="#/workspace">返回工作台</a></p></div>`); }
  }
  function leave() { clearTimeout(pollTimer); activeView += 1; view = "left"; pendingGeneration = null; modalRoot().querySelector(".creation-settings-modal, .creation-note-modal, .creation-export-modal")?.closest(".modal-mask")?.remove(); }
  window.CreationStudio = { open, leave, setBalanceRefresh(fn) { refreshBalance = fn || (() => {}); } };
})();
