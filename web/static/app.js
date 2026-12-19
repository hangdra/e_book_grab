(() => {
  "use strict";

  const STATUS_LABELS = {
    queued: "排队中",
    crawling: "爬取中",
    paused: "已暂停",
    completed: "已完成",
    partial: "部分完成",
    failed: "失败",
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const BROWSE_SELECT_LIMIT = 100;
  const CHAPTER_PAGE_SIZE = 20;
  const CHAPTER_FILE_LIMIT = 2 * 1024 * 1024;
  const NOTIFICATION_STORAGE_KEY = "ebook-crawler-notifications-v1";
  const NOTIFICATION_LIMIT = 200;
  const NOTIFICATION_TYPES = new Set(["info", "success", "warning", "error"]);
  const NOTIFICATION_TYPE_LABELS = {
    info: "提示",
    success: "成功",
    warning: "注意",
    error: "错误",
  };

  function createEmptyBrowseState(overrides = {}) {
    return {
      mode: "category",
      categories: [],
      categoriesLoading: false,
      activeCategoryId: null,
      page: 1,
      totalPages: 0,
      books: [],
      loadingBooks: false,
      selected: new Map(),
      error: "",
      errorScope: "",
      submitting: false,
      requestId: 0,
      ...overrides,
    };
  }

  function createEmptyChaptersState() {
    return {
      book: null,
      chapters: [],
      failedCount: 0,
      downloadedCount: 0,
      tab: "failed",
      query: "",
      page: 1,
      loading: false,
      loaded: false,
      error: "",
      successNotice: "",
      editor: null,
      requestId: 0,
    };
  }

  function createEmptyKeywordState() {
    return {
      keywords: [],
      downloadEnabled: false,
      appliedBooks: 0,
      appliedChapters: 0,
      loading: false,
      loaded: false,
      busy: false,
      applying: false,
      error: "",
      applyResult: "",
      applyWarning: false,
      requestId: 0,
    };
  }

  function createEmptyRateLimitState() {
    return {
      loaded: false,
      loading: false,
      saving: false,
      defaultSeconds: "3",
      rows: [],
      requestId: 0,
    };
  }

  function createEmptySearchState() {
    return {
      query: "",
      books: [],
      loading: false,
      loaded: false,
      error: "",
      queued: new Set(),
      downloading: new Set(),
      requestId: 0,
    };
  }

  const els = {
    urlForm: $("#crawlForm"),
    urlInput: $("#urlInput"),
    urlField: $("#urlField"),
    startBtn: $("#startBtn"),
    sitePicker: $("#sitePicker"),
    urlPanel: $("#urlPanel"),
    searchPanel: $("#searchPanel"),
    bookSearchInput: $("#bookSearchInput"),
    bookSearchField: $("#bookSearchField"),
    bookSearchBtn: $("#bookSearchBtn"),
    quickLinks: $("#quickLinks"),
    urlHint: $("#urlHint"),
    searchModal: $("#searchModal"),
    searchModalForm: $("#searchModalForm"),
    searchModalField: $("#searchModalField"),
    searchModalInput: $("#searchModalInput"),
    searchModalBtn: $("#searchModalBtn"),
    searchSummary: $("#searchSummary"),
    searchResults: $("#searchResults"),
    searchError: $("#searchError"),
    loadingState: $("#loadingState"),
    taskSection: $("#taskSection"),
    taskSummary: $("#taskSummary"),
    taskList: $("#taskList"),
    bookList: $("#bookList"),
    emptyState: $("#emptyState"),
    noResults: $("#noResults"),
    searchInput: $("#searchInput"),
    clearSearchBtn: $("#clearSearchBtn"),
    emptyStartBtn: $("#emptyStartBtn"),
    libraryCount: $("#libraryCount"),
    statBooks: $("#statBooks"),
    statBooksNote: $("#statBooksNote"),
    statChapters: $("#statChapters"),
    statWords: $("#statWords"),
    statSimplified: $("#statSimplified"),
    navTaskCount: $("#navTaskCount"),
    connectionChip: $("#connectionChip"),
    connectionText: $("#connectionText"),
    sidebarDot: $("#sidebarDot"),
    sidebarStatus: $("#sidebarStatus"),
    rankingModal: $("#rankingModal"),
    rankingSummary: $("#rankingSummary"),
    rankList: $("#rankList"),
    rankSelectAll: $("#rankSelectAll"),
    rankingSelectedNote: $("#rankingSelectedNote"),
    rankingSubmitBtn: $("#rankingSubmitBtn"),
    rankingError: $("#rankingError"),
    browseModal: $("#browseModal"),
    browseNavBtn: $("#browseNavBtn"),
    browseHeroBtn: $("#browseHeroBtn"),
    rankNavBtn: $("#rankNavBtn"),
    rankHeroBtn: $("#rankHeroBtn"),
    browseKicker: $("#browseKicker"),
    browseTitle: $("#browseTitle"),
    browseRail: $("#browseRail"),
    browseRailTitle: $("#browseRailTitle"),
    browseCategories: $("#browseCategories"),
    browseCategoryCount: $("#browseCategoryCount"),
    browseMain: $("#browseMain"),
    browseSubmitError: $("#browseSubmitError"),
    browseFootNote: $("#browseFootNote"),
    browseClearBtn: $("#browseClearBtn"),
    browseCrawlBtn: $("#browseCrawlBtn"),
    chaptersModal: $("#chaptersModal"),
    chaptersSummary: $("#chaptersSummary"),
    chapterFailedTab: $("#chapterFailedTab"),
    chapterDownloadedTab: $("#chapterDownloadedTab"),
    chapterFailedCount: $("#chapterFailedCount"),
    chapterDownloadedCount: $("#chapterDownloadedCount"),
    chaptersToolbar: $("#chaptersToolbar"),
    chaptersNotice: $("#chaptersNotice"),
    chaptersList: $("#chaptersList"),
    chapterSearch: $("#chapterSearch"),
    chapterEditor: $("#chapterEditor"),
    chapterEditorKicker: $("#chapterEditorKicker"),
    chapterEditorTitle: $("#chapterEditorTitle"),
    chapterEditorMeta: $("#chapterEditorMeta"),
    chapterPastePane: $("#chapterPastePane"),
    chapterFilePane: $("#chapterFilePane"),
    chapterTextInput: $("#chapterTextInput"),
    chapterFileInput: $("#chapterFileInput"),
    chapterFileNote: $("#chapterFileNote"),
    chapterEditorError: $("#chapterEditorError"),
    chapterEditorTip: $("#chapterEditorTip"),
    chapterEditorCancelBtn: $("#chapterEditorCancelBtn"),
    chapterEditorSaveBtn: $("#chapterEditorSaveBtn"),
    chaptersFootNote: $("#chaptersFootNote"),
    chaptersCloseBtn: $("#chaptersCloseBtn"),
    keywordTopBtn: $("#keywordTopBtn"),
    keywordModal: $("#keywordModal"),
    keywordForm: $("#keywordForm"),
    keywordInput: $("#keywordInput"),
    keywordAddBtn: $("#keywordAddBtn"),
    keywordDownloadToggle: $("#keywordDownloadToggle"),
    keywordError: $("#keywordError"),
    keywordCount: $("#keywordCount"),
    keywordList: $("#keywordList"),
    keywordApplyStats: $("#keywordApplyStats"),
    keywordApplyBtn: $("#keywordApplyBtn"),
    keywordApplyResult: $("#keywordApplyResult"),
    translationEngineSelect: $("#translationEngineSelect"),
    rateLimitTopBtn: $("#rateLimitTopBtn"),
    rateLimitModal: $("#rateLimitModal"),
    rateLimitDefaultInput: $("#rateLimitDefaultInput"),
    rateLimitCount: $("#rateLimitCount"),
    rateLimitList: $("#rateLimitList"),
    rateLimitAddForm: $("#rateLimitAddForm"),
    rateLimitDomainInput: $("#rateLimitDomainInput"),
    rateLimitAddSeconds: $("#rateLimitAddSeconds"),
    rateLimitAddBtn: $("#rateLimitAddBtn"),
    rateLimitError: $("#rateLimitError"),
    rateLimitSaveBtn: $("#rateLimitSaveBtn"),
    confirmModal: $("#confirmModal"),
    confirmBookTitle: $("#confirmBookTitle"),
    confirmError: $("#confirmError"),
    confirmCancelBtn: $("#confirmCancelBtn"),
    confirmDeleteBtn: $("#confirmDeleteBtn"),
    stopTaskModal: $("#stopTaskModal"),
    stopTaskDetail: $("#stopTaskDetail"),
    stopTaskError: $("#stopTaskError"),
    stopTaskCancelBtn: $("#stopTaskCancelBtn"),
    stopTaskConfirmBtn: $("#stopTaskConfirmBtn"),
    notificationTopBtn: $("#notificationTopBtn"),
    notificationBadge: $("#notificationBadge"),
    notificationModal: $("#notificationModal"),
    notificationCount: $("#notificationCount"),
    notificationList: $("#notificationList"),
    notificationEmpty: $("#notificationEmpty"),
    notificationClearBtn: $("#notificationClearBtn"),
    toastRegion: $("#toastRegion"),
  };

  const state = {
    loaded: false,
    offline: false,
    offlineToastShown: false,
    notifications: loadNotifications(),
    books: [],
    tasks: [],
    stats: {},
    query: "",
    snapshot: new Map(),
    noticeIds: new Set(),
    refreshPromise: null,
    refreshQueued: false,
    pollTimer: null,
    startBusy: false,
    searchBusy: false,
    activeSite: "b111",
    ranking: null,
    search: createEmptySearchState(),
    browse: createEmptyBrowseState(),
    chapters: createEmptyChaptersState(),
    keywords: createEmptyKeywordState(),
    rateLimits: null,
    translation: {
      defaultProvider: "baidu",
      providers: [],
      saving: false,
      loaded: false,
    },
    confirm: null,
    stopTask: null,
    taskBusy: new Set(),
    actionBusy: new Set(),
    lastFocused: null,
  };

  // ------------------------------------------------------------------ 工具
  function icon(name, extraClass = "") {
    return `<svg class="icon ${extraClass}" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><use href="#i-${name}"></use></svg>`;
  }

  function solidIcon(name, extraClass = "") {
    return `<svg class="icon ${extraClass}" fill="currentColor" stroke="none" aria-hidden="true"><use href="#i-${name}"></use></svg>`;
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (character) => {
      switch (character) {
        case "&": return "&amp;";
        case "<": return "&lt;";
        case ">": return "&gt;";
        case '"': return "&quot;";
        case "'": return "&#39;";
        default: return character;
      }
    });
  }

  function safeHttpUrl(value) {
    if (!value) return null;
    try {
      const url = new URL(value, window.location.origin);
      return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
    } catch (error) {
      return null;
    }
  }

  function clamp(value, min = 0, max = 1) {
    const number = Number(value);
    if (!Number.isFinite(number)) return min;
    return Math.min(max, Math.max(min, number));
  }

  function formatNumber(value) {
    return Number(value || 0).toLocaleString("zh-CN");
  }

  function trimmedDecimal(value) {
    return value.replace(/\.0$/, "");
  }

  function formatWordCount(value) {
    const number = Number(value || 0);
    if (number >= 100000000) return `${trimmedDecimal((number / 100000000).toFixed(1))} 亿`;
    if (number >= 10000) return `${trimmedDecimal((number / 10000).toFixed(1))} 万`;
    return formatNumber(number);
  }

  function formatWordsLabel(value) {
    const number = Number(value || 0);
    if (number >= 100000000) return `${trimmedDecimal((number / 100000000).toFixed(1))} 亿字`;
    if (number >= 10000) return `${trimmedDecimal((number / 10000).toFixed(1))} 万字`;
    return `${formatNumber(number)} 字`;
  }

  function formatFileSize(value) {
    const bytes = Math.max(0, Number(value || 0));
    if (bytes >= 1024 * 1024) {
      return `${trimmedDecimal((bytes / (1024 * 1024)).toFixed(1))} MB`;
    }
    if (bytes >= 1024) {
      return `${trimmedDecimal((bytes / 1024).toFixed(1))} KB`;
    }
    return `${formatNumber(bytes)} B`;
  }

  function formatDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }

  function percent(value, digits = 0) {
    return Math.round(clamp(value) * 100 * (digits ? 10 ** digits : 1)) / (digits ? 10 ** digits : 1);
  }

  function titleGlyph(title) {
    const first = Array.from(String(title || "").trim())[0] || "书";
    return first.toUpperCase();
  }

  function coverClass(title) {
    let hash = 0;
    for (const character of String(title || "")) {
      hash = (hash * 31 + character.codePointAt(0)) >>> 0;
    }
    return `cover-${hash % 6}`;
  }

  class ApiRequestError extends Error {
    constructor(message, status = 0) {
      super(message);
      this.name = "ApiRequestError";
      this.status = status;
    }
  }

  async function requestJson(url, options = {}) {
    let response;
    try {
      response = await fetch(url, {
        cache: "no-store",
        ...options,
        headers: {
          Accept: "application/json",
          ...(options.body ? { "Content-Type": "application/json" } : {}),
          ...(options.headers || {}),
        },
      });
    } catch (error) {
      throw new ApiRequestError("无法连接后台服务，请确认服务仍在运行。", 0);
    }

    let payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      payload = null;
    }
    if (!response.ok) {
      throw new ApiRequestError(
        payload && payload.error ? payload.error : `请求失败（HTTP ${response.status}）`,
        response.status
      );
    }
    return payload || {};
  }

  // ------------------------------------------------------------------ 提示
  function formatNotificationTime(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    const pad = (part) => String(part).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  function notificationIconName(type) {
    return type === "error" || type === "warning" ? "alert" : type === "success" ? "check" : "sparkles";
  }

  function makeNotificationId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return `notification-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }

  function loadNotifications() {
    try {
      const stored = window.localStorage.getItem(NOTIFICATION_STORAGE_KEY);
      if (!stored) return [];
      const parsed = JSON.parse(stored);
      if (!Array.isArray(parsed)) return [];
      const notifications = [];
      for (const item of parsed) {
        if (!item || typeof item.message !== "string" || !item.message) continue;
        notifications.push({
          id: typeof item.id === "string" && item.id ? item.id : makeNotificationId(),
          type: NOTIFICATION_TYPES.has(item.type) ? item.type : "info",
          title: typeof item.title === "string" ? item.title : "",
          message: item.message,
          createdAt: typeof item.createdAt === "string" ? item.createdAt : new Date().toISOString(),
          read: Boolean(item.read),
        });
        if (notifications.length >= NOTIFICATION_LIMIT) break;
      }
      return notifications;
    } catch (error) {
      return [];
    }
  }

  function saveNotifications() {
    try {
      window.localStorage.setItem(
        NOTIFICATION_STORAGE_KEY,
        JSON.stringify(state.notifications)
      );
    } catch (error) {
      // 本地存储不可用时仍然保留当前页面里的通知。
    }
  }

  function addNotification(message, options = {}) {
    if (!message) return null;
    const type = NOTIFICATION_TYPES.has(options.type) ? options.type : "info";
    const item = {
      id: makeNotificationId(),
      type,
      title: typeof options.title === "string" ? options.title : "",
      message: String(message),
      createdAt: new Date().toISOString(),
      read: Boolean(els.notificationModal && !els.notificationModal.hidden),
    };
    state.notifications.unshift(item);
    if (state.notifications.length > NOTIFICATION_LIMIT) {
      state.notifications.length = NOTIFICATION_LIMIT;
    }
    saveNotifications();
    renderNotifications();
    return item;
  }

  function renderNotificationItem(item) {
    const title = item.title || NOTIFICATION_TYPE_LABELS[item.type] || "提示";
    const time = formatNotificationTime(item.createdAt);
    return `
      <article class="notification-item notification-item--${item.type}" role="listitem">
        <span class="notification-icon">${icon(notificationIconName(item.type))}</span>
        <div class="notification-content">
          <div class="notification-item-head">
            <strong class="notification-item-title">${escapeHtml(title)}</strong>
            <time class="notification-time" datetime="${escapeHtml(item.createdAt)}">${escapeHtml(time)}</time>
          </div>
          <p class="notification-message">${escapeHtml(item.message)}</p>
        </div>
        <button type="button" class="icon-btn notification-delete" data-notification-delete="${escapeHtml(item.id)}" aria-label="删除通知" title="删除通知">
          ${icon("trash")}
        </button>
      </article>
    `;
  }

  function renderNotifications() {
    const notifications = state.notifications;
    const unread = notifications.filter((item) => !item.read).length;
    if (els.notificationBadge) {
      els.notificationBadge.textContent = unread > 99 ? "99+" : String(unread);
      els.notificationBadge.hidden = unread === 0;
    }
    if (els.notificationTopBtn) {
      els.notificationTopBtn.setAttribute(
        "aria-label",
        unread ? `通知消息，${unread} 条未读` : "通知消息"
      );
      els.notificationTopBtn.title = unread ? `通知消息（${unread} 条未读）` : "通知消息";
    }
    if (els.notificationCount) {
      els.notificationCount.textContent = `共 ${notifications.length} 条`;
    }
    if (els.notificationClearBtn) {
      els.notificationClearBtn.disabled = notifications.length === 0;
    }
    if (els.notificationEmpty) {
      els.notificationEmpty.hidden = notifications.length > 0;
    }
    if (els.notificationList) {
      els.notificationList.innerHTML = notifications.map(renderNotificationItem).join("");
    }
  }

  function markNotificationsRead() {
    let changed = false;
    for (const item of state.notifications) {
      if (!item.read) {
        item.read = true;
        changed = true;
      }
    }
    if (changed) {
      saveNotifications();
      renderNotifications();
    }
  }

  function openNotificationModal() {
    markNotificationsRead();
    renderNotifications();
    openModal(els.notificationModal, $("[data-close-modal]", els.notificationModal));
  }

  function handleNotificationListClick(event) {
    const button = event.target.closest("[data-notification-delete]");
    if (!button) return;
    const id = button.dataset.notificationDelete;
    const next = state.notifications.filter((item) => item.id !== id);
    if (next.length === state.notifications.length) return;
    state.notifications = next;
    saveNotifications();
    renderNotifications();
  }

  function clearNotifications() {
    if (state.notifications.length === 0) return;
    state.notifications = [];
    saveNotifications();
    renderNotifications();
  }

  function showToast(message, options = {}) {
    if (!message) return;
    const { type = "info", title = "", timeout = 4800, record = true } = options;
    if (record) addNotification(message, { type, title });
    const region = els.toastRegion;

    while (region.children.length >= 4) {
      region.firstElementChild.remove();
    }

    const iconName = type === "error" ? "alert" : type === "success" ? "check" : type === "warning" ? "alert" : "sparkles";
    const toast = document.createElement("div");
    toast.className = `toast toast--${type}`;
    toast.setAttribute("role", type === "error" ? "alert" : "status");
    toast.innerHTML = `
      <span class="toast-icon">${icon(iconName)}</span>
      <div class="toast-content">
        ${title ? `<div class="toast-title">${escapeHtml(title)}</div>` : ""}
        <div class="toast-message">${escapeHtml(message)}</div>
      </div>
      <button type="button" class="toast-close" aria-label="关闭提示">${icon("x")}</button>
    `;

    let closed = false;
    const remove = () => {
      if (closed) return;
      closed = true;
      toast.classList.add("is-leaving");
      window.setTimeout(() => toast.remove(), 220);
    };
    $(".toast-close", toast).addEventListener("click", remove);
    region.appendChild(toast);
    if (timeout > 0) window.setTimeout(remove, timeout);
  }

  function showModalError(element, message) {
    if (!element) return;
    element.textContent = message || "";
    element.hidden = !message;
  }

  function setConnection(online) {
    state.offline = !online;
    els.connectionChip.classList.remove("is-connecting", "is-online", "is-offline");
    els.connectionChip.classList.add(online ? "is-online" : "is-offline");
    els.connectionText.textContent = online ? "服务已连接" : "服务未连接";
    els.sidebarDot.classList.remove("is-connecting", "is-online", "is-offline");
    els.sidebarDot.classList.add(online ? "is-online" : "is-offline");
    els.sidebarStatus.textContent = online ? "后台服务运行中" : "无法连接后台服务";
    if (online) {
      state.offlineToastShown = false;
    } else if (!state.offlineToastShown) {
      state.offlineToastShown = true;
      showToast("无法连接后台服务，请确认应用仍在运行。页面会自动重试。", {
        type: "error",
        title: "连接中断",
        timeout: 6500,
      });
    }
  }

  // ------------------------------------------------------------------ 仪表盘刷新
  function applyDashboard(data) {
    const firstLoad = !state.loaded;
    const nextBooks = Array.isArray(data.books) ? data.books : [];
    const nextTasks = Array.isArray(data.tasks) ? data.tasks : [];
    const failedNotices = nextTasks.filter((task) => task.status === "failed");
    const newNoticeToasts = firstLoad
      ? []
      : failedNotices.filter((task) => !state.noticeIds.has(task.id));
    const events = firstLoad ? [] : detectBookEvents(state.snapshot, nextBooks);

    state.books = nextBooks;
    state.tasks = nextTasks;
    state.stats = data.stats || {};
    if (data.translation) applyTranslationSettings(data.translation);
    state.loaded = true;
    state.snapshot = new Map(
      nextBooks.map((book) => [
        book.id,
        {
          title: book.title,
          status: book.status,
          simplified_status: book.simplified_status,
          // 需要记住上一次的错误，否则轮询时同一个错误会被当成新事件反复弹出提示。
          error: book.error,
        },
      ])
    );
    state.noticeIds = new Set(failedNotices.map((task) => task.id));

    els.loadingState.hidden = true;
    renderStats();
    renderTasks();
    renderBooks();
    if (!firstLoad) notifyUpdates(events, newNoticeToasts);
  }

  // ------------------------------------------------------------------ 默认翻译接口
  function applyTranslationSettings(data) {
    const translation = state.translation;
    if (!translation || !data || !els.translationEngineSelect) return;
    if (Array.isArray(data.providers) && data.providers.length > 0) {
      translation.providers = data.providers;
      const select = els.translationEngineSelect;
      const wanted = data.providers
        .map((provider) => `${provider.id}:${provider.label}`)
        .join("|");
      const current = Array.from(select.options)
        .map((option) => `${option.value}:${option.textContent}`)
        .join("|");
      if (wanted !== current) {
        select.innerHTML = data.providers
          .map(
            (provider) =>
              `<option value="${escapeHtml(provider.id)}">${escapeHtml(provider.label)}</option>`
          )
          .join("");
      }
    }
    if (typeof data.default_provider === "string") {
      translation.defaultProvider = data.default_provider;
    }
    translation.loaded = true;
    els.translationEngineSelect.disabled = translation.saving;
    if (!translation.saving) {
      els.translationEngineSelect.value = translation.defaultProvider;
    }
  }

  async function changeTranslationProvider() {
    const translation = state.translation;
    const select = els.translationEngineSelect;
    if (!translation || !select) return;
    const previous = translation.defaultProvider;
    const selected = select.value;
    if (translation.saving || selected === previous) {
      select.value = previous;
      return;
    }
    const provider = (translation.providers || []).find((item) => item.id === selected);
    const labelText =
      (provider && provider.label) ||
      (select.selectedOptions && select.selectedOptions[0]
        ? select.selectedOptions[0].textContent
        : selected);
    translation.saving = true;
    select.disabled = true;
    translation.defaultProvider = selected;
    try {
      const data = await requestJson("/api/translation/settings", {
        method: "POST",
        body: JSON.stringify({ default_provider: selected }),
      });
      translation.saving = false;
      applyTranslationSettings(data);
      showToast(
        `之后所有「转为简体」会优先使用${labelText}，失败时自动切换其他接口。`,
        { type: "success", title: "默认翻译已切换" }
      );
    } catch (error) {
      translation.saving = false;
      translation.defaultProvider = previous;
      select.disabled = false;
      select.value = previous;
      showToast(error.message || "保存默认翻译失败，请稍后重试。", {
        type: "error",
        title: "保存失败",
        timeout: 6500,
      });
    }
  }

  function detectBookEvents(previous, books) {
    const events = [];
    for (const book of books) {
      const old = previous.get(book.id);
      if (!old) continue;
      if (old.status !== book.status) {
        if (book.status === "completed") {
          events.push({
            type: "success",
            title: "爬取完成",
            message: `《${book.title}》已完成，共 ${formatNumber(book.total_chapters)} 章，${formatWordsLabel(book.word_count)}。`,
          });
        } else if (
          (old.status === "crawling" || old.status === "queued") &&
          (book.status === "partial" || book.status === "failed")
        ) {
          events.push({
            type: "error",
            title: "爬取未完成",
            message: `《${book.title}》${book.error || "部分章节未能爬取，可继续爬取。"}`,
          });
        }
      }
      if (
        book.status === "completed" &&
        book.error &&
        old.error !== book.error
      ) {
        events.push({
          type: "error",
          title: "检查更新失败",
          message: `《${book.title}》：${book.error}`,
        });
      }
      if (old.simplified_status !== book.simplified_status) {
        if (book.simplified_status === "done") {
          events.push({
            type: "success",
            title: "简体版已完成",
            message: `《${book.title}》的简体 TXT 已生成，可以下载了。`,
          });
        } else if (book.simplified_status === "failed") {
          events.push({
            type: "error",
            title: "简体转换失败",
            message: `《${book.title}》：${book.simplified_error || "请稍后重试。"}`,
          });
        }
      }
    }
    return events;
  }

  function notifyUpdates(events, notices) {
    const toasts = [];
    for (const task of notices) {
      toasts.push({
        type: "error",
        title: "任务未完成",
        message: task.error || task.message || "任务执行失败。",
      });
    }
    toasts.push(...events);
    // 通知中心要保留全部事件，页面气泡只展示前三条，避免同时刷屏。
    for (const toast of toasts) {
      addNotification(toast.message, { type: toast.type, title: toast.title });
    }
    toasts.sort((a, b) => (a.type === "error" ? 0 : 1) - (b.type === "error" ? 0 : 1));
    const visible = toasts.slice(0, 3);
    for (const toast of visible) {
      showToast(toast.message, { type: toast.type, title: toast.title, timeout: toast.type === "error" ? 6500 : 5000, record: false });
    }
    if (toasts.length > visible.length) {
      showToast(`另有 ${toasts.length - visible.length} 个任务有新进展，请查看书库。`, {
        type: "info",
        title: "更多更新",
        record: false,
      });
    }
  }

  function schedulePoll() {
    if (state.pollTimer) window.clearTimeout(state.pollTimer);
    const active =
      state.tasks.some((task) => task.status === "queued" || task.status === "running") ||
      state.books.some(
        (book) =>
          book.active_task_kind ||
          book.status === "crawling" ||
          book.simplified_status === "converting"
      );
    let delay = state.offline ? 3000 : active ? 1000 : 4500;
    if (document.hidden) delay = Math.max(delay, 12000);
    state.pollTimer = window.setTimeout(() => {
      state.pollTimer = null;
      refreshDashboard();
    }, delay);
  }

  function refreshDashboard() {
    if (state.refreshPromise) {
      state.refreshQueued = true;
      return state.refreshPromise;
    }
    if (state.pollTimer) {
      window.clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    state.refreshPromise = (async () => {
      try {
        const data = await requestJson("/api/dashboard");
        applyDashboard(data);
        setConnection(true);
      } catch (error) {
        setConnection(false);
      } finally {
        state.refreshPromise = null;
        if (state.refreshQueued) {
          state.refreshQueued = false;
          window.setTimeout(() => refreshDashboard(), 0);
        } else {
          schedulePoll();
        }
      }
    })();
    return state.refreshPromise;
  }

  // ------------------------------------------------------------------ 顶栏与统计
  function renderStats() {
    const stats = state.stats || {};
    const bookCount = Number(stats.book_count || 0);
    const completed = Number(stats.completed || 0);
    const processing = Number(stats.processing || 0);

    els.statBooks.textContent = formatNumber(bookCount);
    els.statChapters.textContent = formatNumber(stats.chapters || 0);
    els.statWords.textContent = formatWordCount(stats.words || 0);
    els.statSimplified.textContent = formatNumber(stats.simplified || 0);
    if (processing > 0) {
      els.statBooksNote.textContent = `${completed} 本已完成 · ${processing} 本进行中`;
    } else if (bookCount > 0) {
      els.statBooksNote.textContent = `${completed} 本已完成`;
    } else {
      els.statBooksNote.textContent = "等待第一本书";
    }
  }

  // ------------------------------------------------------------------ 任务动态
  function taskCounts() {
    let running = 0;
    let paused = 0;
    for (const task of state.tasks) {
      if (task.status === "queued" || task.status === "running") running += 1;
      else if (task.status === "paused") paused += 1;
    }
    return { running, paused, open: running + paused };
  }

  function taskCardHtml(task) {
    const failed = task.status === "failed";
    const queued = task.status === "queued";
    const paused = task.status === "paused";
    const open = queued || task.status === "running" || paused;
    const kindLabel =
      task.kind === "convert"
        ? "转换为简体"
        : task.book_id
          ? "爬取电子书"
          : "解析目录并爬取";
    const stateIcon = failed
      ? icon("alert")
      : paused
        ? icon("pause")
        : queued
          ? icon("clock")
          : icon("loader", "spin");
    const statusChip = failed
      ? "任务失败"
      : paused
        ? "已暂停"
        : queued
          ? "排队中"
          : "进行中";

    if (failed) {
      return `
        <article class="task-card is-failed">
          <span class="task-state-icon">${stateIcon}</span>
          <div class="task-main">
            <div class="task-topline">
              <span class="task-kind">${kindLabel}</span>
              <span class="task-status-chip">${statusChip}</span>
            </div>
            ${task.source_url ? `<p class="task-message">${escapeHtml(task.source_url)}</p>` : ""}
            <p class="task-error">${escapeHtml(task.error || task.message || "任务执行失败。")}</p>
          </div>
        </article>
      `;
    }

    const progress = percent(task.progress || 0);
    const progressClass = task.kind === "convert" ? " is-amber" : "";
    let actions = "";
    if (open) {
      const toggleAction = paused ? "resume" : "pause";
      const toggleBusy = state.taskBusy.has(`${task.id}:${toggleAction}`);
      const stopBusy = state.taskBusy.has(`${task.id}:stop`);
      const locked = toggleBusy || stopBusy;
      actions = `
        <div class="task-actions">
          <button type="button" class="btn btn-secondary btn-sm" data-task-action="${toggleAction}" data-task-id="${escapeHtml(task.id)}" ${locked ? "disabled" : ""}>
            ${toggleBusy ? icon("loader", "spin") : icon(paused ? "play" : "pause")}<span>${toggleBusy ? "处理中…" : paused ? "继续" : "暂停"}</span>
          </button>
          <button type="button" class="btn btn-secondary btn-sm task-stop-btn" data-task-action="stop" data-task-id="${escapeHtml(task.id)}" ${locked ? "disabled" : ""}>
            ${stopBusy ? icon("loader", "spin") : icon("stop")}<span>${stopBusy ? "停止中…" : "停止"}</span>
          </button>
        </div>
      `;
    }
    return `
      <article class="task-card${paused ? " is-paused" : ""}" data-task-id="${escapeHtml(task.id)}">
        <span class="task-state-icon">${stateIcon}</span>
        <div class="task-main">
          <div class="task-topline">
            <span class="task-kind">${kindLabel}</span>
            <span class="task-status-chip">${statusChip}</span>
          </div>
          <p class="task-message">${escapeHtml(task.message || "准备中…")}</p>
          <div class="task-progress">
            <div class="progress-track">
              <div class="progress-fill${progressClass}" style="width: ${progress}%"></div>
            </div>
            <span class="progress-label">${progress}%</span>
          </div>
          ${actions}
        </div>
      </article>
    `;
  }

  function renderTasks() {
    const counts = taskCounts();
    const hasTasks = state.tasks.length > 0;
    els.taskSection.hidden = !hasTasks;
    if (counts.running > 0) {
      els.taskSummary.textContent = `${counts.running} 个任务进行中${
        counts.paused > 0 ? ` · ${counts.paused} 个已暂停` : ""
      }`;
    } else if (counts.paused > 0) {
      els.taskSummary.textContent = `${counts.paused} 个任务已暂停`;
    } else {
      els.taskSummary.textContent = "最近没有新任务";
    }
    els.taskList.innerHTML = state.tasks.map(taskCardHtml).join("");
    if (counts.open > 0) {
      els.navTaskCount.textContent = String(counts.open);
      els.navTaskCount.hidden = false;
    } else {
      els.navTaskCount.hidden = true;
      els.navTaskCount.textContent = "";
    }
  }

  async function handleTaskAction(action, task) {
    if (!task) return;
    if (action === "stop") {
      openStopTaskModal(task);
      return;
    }
    const key = `${task.id}:${action}`;
    if (state.taskBusy.has(key)) return;
    state.taskBusy.add(key);
    renderTasks();
    try {
      await requestJson(`/api/tasks/${encodeURIComponent(task.id)}/${action}`, {
        method: "POST",
        body: "{}",
      });
      showToast(
        action === "pause"
          ? "已请求暂停，当前章节或转换分块处理完后会停下。"
          : "任务已继续，进度会自动刷新。",
        {
          type: "success",
          title: action === "pause" ? "正在暂停" : "已继续",
        }
      );
      await refreshDashboard();
    } catch (error) {
      showToast(error.message || "任务操作失败，请稍后重试。", {
        type: "error",
        title: "操作失败",
        timeout: 6500,
      });
    } finally {
      state.taskBusy.delete(key);
      renderTasks();
    }
  }

  function setStopTaskBusy(busy) {
    if (!state.stopTask) return;
    state.stopTask.busy = busy;
    els.stopTaskCancelBtn.disabled = busy;
    $$("[data-close-modal]", els.stopTaskModal).forEach((button) => {
      button.disabled = busy;
    });
    els.stopTaskConfirmBtn.disabled = busy;
    els.stopTaskConfirmBtn.innerHTML = busy
      ? `${icon("loader", "spin")}<span>正在停止…</span>`
      : `${icon("stop")}<span>停止</span>`;
  }

  function openStopTaskModal(task) {
    state.stopTask = { task, busy: false };
    els.stopTaskDetail.textContent =
      task.kind === "convert"
        ? "停止后本次转换会取消，已转换的部分不会保存，之后可以重新转换。"
        : "停止后不会删除已经爬取的章节，之后可以在书库中点击「继续爬取」补齐。";
    showModalError(els.stopTaskError, "");
    setStopTaskBusy(false);
    openModal(els.stopTaskModal, els.stopTaskCancelBtn);
  }

  async function confirmStopTask() {
    if (!state.stopTask || state.stopTask.busy) return;
    const task = state.stopTask.task;
    showModalError(els.stopTaskError, "");
    setStopTaskBusy(true);
    state.taskBusy.add(`${task.id}:stop`);
    try {
      await requestJson(`/api/tasks/${encodeURIComponent(task.id)}/stop`, {
        method: "POST",
        body: "{}",
      });
      closeModal("stopTaskModal", true);
      showToast("任务已停止。", { type: "success", title: "已停止" });
      await refreshDashboard();
    } catch (error) {
      setStopTaskBusy(false);
      showModalError(els.stopTaskError, error.message || "停止失败，请稍后重试。");
    } finally {
      state.taskBusy.delete(`${task.id}:stop`);
      renderTasks();
    }
  }

  // ------------------------------------------------------------------ 书库
  function progressMarkup(book) {
    let html = "";
    const total = Number(book.total_chapters || 0);
    const crawled = Number(book.crawled_chapters || 0);
    const crawlBusy =
      book.active_task_kind === "crawl" ||
      book.status === "crawling" ||
      book.status === "queued" ||
      book.status === "paused";
    const convertBusy =
      book.active_task_kind === "convert" ||
      book.simplified_status === "converting" ||
      book.simplified_status === "paused";
    const crawlPaused =
      book.status === "paused" ||
      (book.active_task_kind === "crawl" && book.active_task_status === "paused");
    const convertPaused =
      book.simplified_status === "paused" ||
      (book.active_task_kind === "convert" && book.active_task_status === "paused");

    if (crawlBusy && total > 0) {
      const value = percent(crawled / total);
      const label =
        book.status === "queued"
          ? "排队中…"
          : crawlPaused
            ? `已暂停 · ${value}%`
            : `正在爬取 · ${value}%`;
      html += `
        <div class="book-progress">
          <div class="progress-track"><div class="progress-fill" style="width: ${value}%"></div></div>
          <span class="book-progress-label">${label}</span>
        </div>
      `;
    }
    if (convertBusy) {
      const value = percent(book.simplified_progress || 0);
      const label = convertPaused
        ? `转换已暂停 · ${value}%`
        : `正在转换 · ${value}%`;
      html += `
        <div class="book-progress">
          <div class="progress-track"><div class="progress-fill is-amber" style="width: ${value}%"></div></div>
          <span class="book-progress-label is-convert">${label}</span>
        </div>
      `;
    }
    return html;
  }

  function bookCardHtml(book) {
    const status = book.status || "failed";
    const statusLabel = STATUS_LABELS[status] || status;
    const statusClass =
      status === "completed"
        ? "status-completed"
        : status === "partial"
          ? "status-partial"
          : status === "failed"
            ? "status-failed"
            : status === "paused"
              ? "status-paused"
              : status === "queued"
                ? "status-queued"
                : "status-crawling";
    const sourceUrl = safeHttpUrl(book.source_url);
    const titleHtml = sourceUrl
      ? `<a href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(book.title)}${icon("external", "title-external")}</a>`
      : escapeHtml(book.title);
    const total = Number(book.total_chapters || 0);
    const crawled = Number(book.crawled_chapters || 0);
    const crawlBusy =
      book.active_task_kind === "crawl" ||
      status === "crawling" ||
      status === "queued" ||
      status === "paused";
    const convertBusy =
      book.active_task_kind === "convert" ||
      book.simplified_status === "converting" ||
      book.simplified_status === "paused";
    const convertPaused =
      book.simplified_status === "paused" ||
      (book.active_task_kind === "convert" && book.active_task_status === "paused");
    const activeTaskBusy = crawlBusy || convertBusy;
    const actionBusy = (action) => state.actionBusy.has(`${book.id}:${action}`);

    const flags = [];
    if (book.simplified_status === "done" && book.has_simplified) {
      flags.push(`<span class="badge-flag">简体版</span>`);
    }

    const chapterLabel =
      total > 0
        ? status === "completed"
          ? `共 ${formatNumber(total)} 章`
          : `已爬取 ${formatNumber(crawled)} / ${formatNumber(total)} 章`
        : `已爬取 ${formatNumber(crawled)} 章`;
    const authorLabel = book.author ? escapeHtml(book.author) : "佚名";
    const meta = `
      <div class="book-meta">
        <span class="meta-strong">${authorLabel}</span>
        <span class="meta-sep">·</span>
        <span>${chapterLabel}</span>
        <span class="meta-sep">·</span>
        <span>${formatWordsLabel(book.word_count || 0)}</span>
        <span class="meta-sep">·</span>
        <span>加入于 ${formatDate(book.created_at)}</span>
      </div>
    `;

    const notes = [];
    if ((status === "partial" || status === "failed") && book.error) {
      notes.push(
        `<p class="book-note is-error"><span class="note-label">${status === "partial" ? "爬取提示" : "失败原因"}</span>${escapeHtml(book.error)}</p>`
      );
    }
    if (status === "completed" && book.error) {
      notes.push(
        `<p class="book-note is-error"><span class="note-label">更新失败</span>${escapeHtml(book.error)}</p>`
      );
    }
    if (book.simplified_status === "failed" && book.simplified_error) {
      notes.push(
        `<p class="book-note is-error"><span class="note-label">转换失败</span>${escapeHtml(book.simplified_error)}</p>`
      );
    }

    const actions = [];
    if (crawled > 0) {
      const busy = actionBusy("download-original");
      actions.push(
        `<button type="button" class="btn btn-secondary btn-sm" data-action="download-original" ${busy ? "disabled" : ""}>${busy ? icon("loader", "spin") : icon("download")}${busy ? "准备下载…" : "下载原文"}</button>`
      );
    }

    if (
      book.simplified_status === "converting" ||
      book.simplified_status === "paused" ||
      (convertBusy && book.simplified_status !== "done")
    ) {
      actions.push(
        `<button type="button" class="btn btn-secondary btn-sm" disabled>${
          convertPaused ? icon("pause") : icon("loader", "spin")
        }${convertPaused ? "转换已暂停" : "转换中"} ${percent(book.simplified_progress || 0)}%</button>`
      );
    } else if (book.simplified_status === "done" && book.has_simplified) {
      const busy = actionBusy("download-simplified");
      const reconverting = actionBusy("reconvert");
      actions.push(
        `<button type="button" class="btn btn-primary btn-sm" data-action="download-simplified" ${busy ? "disabled" : ""}>${busy ? icon("loader", "spin") : icon("download")}${busy ? "准备下载…" : "下载简体"}</button>`
      );
      actions.push(
        `<button type="button" class="link-action" data-action="reconvert" ${reconverting || crawlBusy ? "disabled" : ""}>${reconverting ? "正在提交…" : "重新转换"}</button>`
      );
    } else if (book.simplified_status === "done" && !book.has_simplified) {
      const busy = actionBusy("reconvert");
      actions.push(
        `<button type="button" class="btn btn-primary btn-sm" data-action="reconvert" ${busy || crawlBusy ? "disabled" : ""}>${busy ? icon("loader", "spin") : icon("refresh")}${busy ? "正在提交…" : "重新生成简体"}</button>`
      );
    } else {
      const busy = actionBusy("convert");
      const canConvert = crawled > 0 && !crawlBusy && !convertBusy;
      const label = book.simplified_status === "failed" ? "重试转换" : "转为简体";
      const disabled = !canConvert || busy;
      const titleAttr = !canConvert && crawled > 0 && crawlBusy ? ` title="爬取完成后可转换"` : "";
      actions.push(
        `<button type="button" class="btn btn-primary btn-sm" data-action="convert" ${disabled ? "disabled" : ""}${titleAttr}>${busy ? icon("loader", "spin") : icon("sparkles")}${busy ? "正在提交…" : label}</button>`
      );
    }

    if (total > 0) {
      const failed = (status === "partial" || status === "failed") && crawled < total;
      const chapterTitle = activeTaskBusy
        ? "任务进行中，暂时不能替换章节"
        : failed
          ? "查看失败章节并手动补救"
          : "查看章节并替换已下载的正文";
      actions.push(
        `<button type="button" class="btn btn-secondary btn-sm" data-action="chapters" ${activeTaskBusy ? "disabled" : ""} title="${chapterTitle}">${icon("edit")}<span>${failed ? "补救章节" : "章节"}</span></button>`
      );
    }

    if ((status === "completed" || status === "partial" || status === "failed") && total > 0 && !activeTaskBusy) {
      const updateCheck = status === "completed";
      const busy = actionBusy("resume");
      actions.push(
        `<button type="button" class="btn btn-secondary btn-sm" data-action="resume" ${busy ? "disabled" : ""} title="${updateCheck ? "检查是否有新章节，已有章节不会重新抓取" : "继续爬取未完成的章节"}">${busy ? icon("loader", "spin") : icon("refresh")}${busy ? "正在加入…" : updateCheck ? "检查更新" : "继续爬取"}</button>`
      );
    }

    actions.push(
      `<button type="button" class="icon-btn is-danger delete-action" data-action="delete" ${activeTaskBusy ? "disabled" : ""} title="${activeTaskBusy ? "任务进行中，暂时不能删除" : "删除这本电子书"}" aria-label="删除《${escapeHtml(book.title)}》">${icon("trash")}</button>`
    );

    return `
      <article class="book-card" data-id="${escapeHtml(book.id)}">
        <div class="book-cover ${coverClass(book.title)}" aria-hidden="true"><span>${escapeHtml(titleGlyph(book.title))}</span></div>
        <div class="book-info">
          <div class="book-head">
            <h3 class="book-title">${titleHtml}</h3>
            <span class="status-badge ${statusClass}">${statusLabel}</span>
            ${flags.join("")}
          </div>
          ${meta}
          ${progressMarkup(book)}
          ${notes.join("")}
        </div>
        <div class="book-actions">${actions.join("")}</div>
      </article>
    `;
  }

  function renderBooks() {
    if (!state.loaded) return;
    const allBooks = state.books;
    const query = state.query.trim().toLowerCase();
    const filtered = query
      ? allBooks.filter((book) => `${book.title || ""} ${book.author || ""}`.toLowerCase().includes(query))
      : allBooks;

    els.libraryCount.textContent = query
      ? `${formatNumber(filtered.length)} / ${formatNumber(allBooks.length)} 本`
      : `${formatNumber(allBooks.length)} 本`;

    if (allBooks.length === 0) {
      els.bookList.innerHTML = "";
      els.emptyState.hidden = false;
      els.noResults.hidden = true;
      return;
    }
    if (filtered.length === 0) {
      els.bookList.innerHTML = "";
      els.emptyState.hidden = true;
      els.noResults.hidden = false;
      return;
    }
    els.emptyState.hidden = true;
    els.noResults.hidden = true;
    els.bookList.innerHTML = filtered.map(bookCardHtml).join("");
  }

  // ------------------------------------------------------------------ 采集
  function setStartBusy(busy) {
    state.startBusy = busy;
    els.startBtn.disabled = busy;
    els.startBtn.innerHTML = busy
      ? `${icon("loader", "btn-play spin")}<span>解析中…</span>`
      : `${solidIcon("play", "btn-play")}<span>开始爬取</span>`;
  }

  function setActiveSite(site, { focus = false } = {}) {
    const nextSite = site === "hjwzw" ? "hjwzw" : "b111";
    state.activeSite = nextSite;
    $$(".site-option", els.sitePicker).forEach((button) => {
      const active = button.dataset.site === nextSite;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const isHjwzw = nextSite === "hjwzw";
    els.urlPanel.hidden = isHjwzw;
    els.searchPanel.hidden = !isHjwzw;
    els.quickLinks.hidden = isHjwzw;
    els.urlHint.textContent = isHjwzw
      ? "输入书名搜索，点击搜索结果中的「下载」开始采集"
      : "支持作品详情页和章节目录页";
    els.urlField.classList.remove("is-error");
    els.bookSearchField.classList.remove("is-error");
    if (focus) {
      (isHjwzw ? els.bookSearchInput : els.urlInput).focus();
    }
  }

  function setSiteSearchBusy(busy) {
    state.searchBusy = busy;
    els.bookSearchBtn.disabled = busy;
    els.bookSearchBtn.innerHTML = busy
      ? `${icon("loader", "spin")}<span>搜索中…</span>`
      : `${icon("search")}<span>搜索</span>`;
  }

  async function handleSiteSearchSubmit(event) {
    event.preventDefault();
    if (state.searchBusy) return;
    const query = els.bookSearchInput.value.trim();
    els.bookSearchField.classList.remove("is-error");
    if (!query) {
      els.bookSearchField.classList.add("is-error");
      els.bookSearchInput.focus();
      showToast("请输入要搜索的书名。", {
        type: "warning",
        title: "还缺一个书名",
      });
      return;
    }
    setSiteSearchBusy(true);
    try {
      const data = await requestJson(
        `/api/search?site=hjwzw&q=${encodeURIComponent(query)}`
      );
      openSearchModal(data);
    } catch (error) {
      els.bookSearchField.classList.add("is-error");
      showToast(error.message || "搜索失败，请稍后重试。", {
        type: "error",
        title: "搜索失败",
        timeout: 6500,
      });
    } finally {
      setSiteSearchBusy(false);
    }
  }

  async function handleCrawlFormSubmit(event) {
    if (state.activeSite === "hjwzw") {
      await handleSiteSearchSubmit(event);
      return;
    }
    await handleStartCrawl(event);
  }

  async function handleStartCrawl(event) {
    event.preventDefault();
    if (state.startBusy) return;
    const url = els.urlInput.value.trim();
    els.urlField.classList.remove("is-error");
    if (!url) {
      els.urlField.classList.add("is-error");
      els.urlInput.focus();
      showToast("请先粘贴作品详情页或章节目录链接。", {
        type: "warning",
        title: "还缺一个链接",
      });
      return;
    }

    setStartBusy(true);
    try {
      const data = await requestJson("/api/crawl", {
        method: "POST",
        body: JSON.stringify({ url }),
      });
      if (data.type === "selection") {
        openRankingModal(data);
        return;
      }
      if (data.type === "browse") {
        openBrowseFromStart(data);
        return;
      }
      if (data.type === "search") {
        openSearchModal(data);
        return;
      }
      if (data.type === "queued") {
        const updateCheck = Boolean(data.update_check);
        showToast(
          updateCheck
            ? "这本书已在书库中，已加入检查更新任务；已有章节不会被重新抓取，若没有新章节则书库保持不变。"
            : data.resumed
              ? "这本书还有未完成的章节，已加入继续爬取任务。"
              : "任务已加入队列，正在解析目录。",
          {
            type: "success",
            title: updateCheck ? "检查更新" : data.resumed ? "继续爬取" : "已开始爬取",
          }
        );
        els.urlInput.value = "";
        await refreshDashboard();
      }
    } catch (error) {
      els.urlField.classList.add("is-error");
      showToast(error.message || "无法开始爬取。", {
        type: "error",
        title: "无法开始爬取",
        timeout: 6500,
      });
    } finally {
      setStartBusy(false);
    }
  }

  // ------------------------------------------------------------------ 弹窗通用
  function openModal(modalElement, focusTarget = null) {
    state.lastFocused = document.activeElement;
    modalElement.hidden = false;
    document.body.classList.add("modal-open");
    window.requestAnimationFrame(() => {
      const target =
        focusTarget ||
        $("input:not([disabled]), button:not([disabled]), [tabindex]:not([tabindex='-1'])", modalElement) ||
        $(".modal", modalElement);
      if (target && typeof target.focus === "function") target.focus();
    });
  }

  function closeModal(modalId, force = false) {
    const modal = document.getElementById(modalId);
    if (!modal || modal.hidden) return;
    if (!force) {
      if (modalId === "rankingModal" && state.ranking && state.ranking.busy) return;
      if (modalId === "browseModal" && state.browse && state.browse.submitting) return;
      if (modalId === "chaptersModal" && state.chapters) {
        if (state.chapters.editor && state.chapters.editor.submitting) return;
        if (
          state.chapters.editor &&
          chapterEditorIsDirty() &&
          !window.confirm("当前章节正文尚未保存，关闭后将被丢弃。确定关闭吗？")
        ) {
          return;
        }
      }
      if (modalId === "keywordModal" && state.keywords) {
        if (state.keywords.busy || state.keywords.applying) return;
      }
      if (modalId === "rateLimitModal" && state.rateLimits) {
        if (state.rateLimits.saving) return;
      }
      if (modalId === "confirmModal" && state.confirm && state.confirm.busy) return;
      if (modalId === "stopTaskModal" && state.stopTask && state.stopTask.busy) return;
    }
    modal.hidden = true;
    if (modalId === "rankingModal") state.ranking = null;
    if (modalId === "searchModal") {
      state.search.requestId += 1;
      state.search = createEmptySearchState();
      showModalError(els.searchError, "");
    }
    if (modalId === "browseModal") {
      state.browse.requestId += 1;
      state.browse = createEmptyBrowseState();
      showModalError(els.browseSubmitError, "");
    }
    if (modalId === "chaptersModal") {
      state.chapters.requestId += 1;
      state.chapters = createEmptyChaptersState();
    }
    if (modalId === "keywordModal") {
      state.keywords.requestId += 1;
      state.keywords = createEmptyKeywordState();
      els.keywordInput.value = "";
      showModalError(els.keywordError, "");
    }
    if (modalId === "rateLimitModal") {
      state.rateLimits = null;
      showModalError(els.rateLimitError, "");
    }
    if (modalId === "confirmModal") state.confirm = null;
    if (modalId === "stopTaskModal") state.stopTask = null;
    if (!document.querySelector(".modal-backdrop:not([hidden])")) {
      document.body.classList.remove("modal-open");
    }
    const previous = state.lastFocused;
    state.lastFocused = null;
    if (previous && typeof previous.focus === "function" && document.contains(previous)) {
      previous.focus();
    }
  }

  function handleGlobalKeydown(event) {
    const modal = document.querySelector(".modal-backdrop:not([hidden])");
    if (!modal) return;
    if (event.key === "Escape") {
      event.preventDefault();
      if (modal.id === "chaptersModal" && state.chapters && state.chapters.editor) {
        closeChapterEditor();
        return;
      }
      closeModal(modal.id);
      return;
    }
    if (event.key !== "Tab") return;
    const focusable = $$(
      "a[href], button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex='-1'])",
      modal
    ).filter((element) => element.offsetParent !== null);
    if (focusable.length === 0) {
      event.preventDefault();
      return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey) {
      if (document.activeElement === first || !modal.contains(document.activeElement)) {
        event.preventDefault();
        last.focus();
      }
    } else if (document.activeElement === last || !modal.contains(document.activeElement)) {
      event.preventDefault();
      first.focus();
    }
  }

  // ------------------------------------------------------------------ 排行榜弹窗
  function setRankingBusy(busy) {
    if (!state.ranking) return;
    state.ranking.busy = busy;
    els.rankSelectAll.disabled = busy;
    $$("input[type='checkbox']", els.rankList).forEach((checkbox) => {
      checkbox.disabled = busy;
    });
    $$("[data-close-modal]", els.rankingModal).forEach((button) => {
      button.disabled = busy;
    });
    els.rankingSubmitBtn.innerHTML = busy
      ? `${icon("loader", "btn-play spin")}<span>正在加入…</span>`
      : `${solidIcon("play", "btn-play")}<span>开始爬取</span>`;
    refreshRankingSubmitState();
  }

  function refreshRankingSubmitState() {
    if (!state.ranking) return;
    els.rankingSubmitBtn.disabled =
      state.ranking.busy || state.ranking.selected.size === 0 || state.ranking.books.length === 0;
  }

  function updateRankingSelection() {
    if (!state.ranking) return;
    const { books, selected } = state.ranking;
    const count = selected.size;
    $$("input[data-rank-check]", els.rankList).forEach((checkbox) => {
      const checked = selected.has(checkbox.value);
      checkbox.checked = checked;
      const row = checkbox.closest(".rank-row");
      if (row) row.classList.toggle("is-selected", checked);
    });
    els.rankSelectAll.checked = books.length > 0 && count === books.length;
    els.rankSelectAll.indeterminate = count > 0 && count < books.length;
    els.rankingSelectedNote.textContent = `已选择 ${count} 本`;
    refreshRankingSubmitState();
  }

  function openRankingModal(data) {
    const books = Array.isArray(data.books) ? data.books : [];
    state.ranking = {
      books,
      selected: new Set(),
      sourceUrl: data.source_url || "",
      busy: false,
    };
    els.rankingSummary.textContent =
      data.message || `在排行榜中找到 ${books.length} 本小说，请选择要爬取的书籍。`;
    showModalError(els.rankingError, "");
    els.rankList.innerHTML =
      books.length > 0
        ? books
            .map(
              (book, index) => `
                <label class="rank-row" data-url="${escapeHtml(book.url)}">
                  <input type="checkbox" value="${escapeHtml(book.url)}" data-rank-check>
                  <span class="rank-index">${String(index + 1).padStart(2, "0")}</span>
                  <span class="rank-title">${escapeHtml(book.title)}</span>
                </label>
              `
            )
            .join("")
        : `<div class="rank-empty">榜单中暂无可选电子书。</div>`;
    els.rankSelectAll.checked = false;
    els.rankSelectAll.indeterminate = false;
    setRankingBusy(false);
    updateRankingSelection();
    const firstCheckbox = $("input[data-rank-check]", els.rankList);
    openModal(els.rankingModal, firstCheckbox || $("[data-close-modal]", els.rankingModal));
  }

  async function submitRankingSelection() {
    if (!state.ranking || state.ranking.busy || state.ranking.selected.size === 0) return;
    const urls = Array.from(state.ranking.selected);
    const sourceUrl = state.ranking.sourceUrl;
    showModalError(els.rankingError, "");
    setRankingBusy(true);
    try {
      const data = await requestJson("/api/crawl", {
        method: "POST",
        body: JSON.stringify({ urls, source_url: sourceUrl }),
      });
      const queuedCount = Array.isArray(data.tasks) ? data.tasks.length : 0;
      const errors = Array.isArray(data.errors) ? data.errors : [];
      if (state.ranking) state.ranking.busy = false;
      closeModal("rankingModal", true);
      if (errors.length > 0) {
        showToast(
          `已加入 ${queuedCount} 本，${errors.length} 本未加入：${errors[0].message}`,
          { type: "warning", title: "部分书籍未加入", timeout: 7000 }
        );
      } else {
        showToast(`已加入 ${queuedCount} 本书，正在依次解析目录。`, {
          type: "success",
          title: queuedCount > 0 ? "已开始爬取" : "任务已提交",
        });
      }
      await refreshDashboard();
    } catch (error) {
      setRankingBusy(false);
      showModalError(els.rankingError, error.message || "无法加入爬取任务。");
    }
  }

  // ------------------------------------------------------------------ 黄金屋中文网搜索
  function setSearchModalBusy(busy) {
    if (!state.search) return;
    state.search.loading = busy;
    els.searchModalBtn.disabled = busy;
    els.searchModalBtn.innerHTML = busy
      ? `${icon("loader", "spin")}<span>搜索中…</span>`
      : `${icon("search")}<span>搜索</span>`;
  }

  function renderSearchResults() {
    if (!state.search) return;
    const { books, loading, loaded, queued, downloading } = state.search;
    if (loading) {
      els.searchResults.innerHTML = `<div class="search-empty">${icon("loader", "spin")} 正在搜索…</div>`;
      return;
    }
    if (!books.length) {
      els.searchResults.innerHTML = `<div class="search-empty">${
        loaded ? "没有找到匹配的小说，请换一个关键词。" : "输入书名搜索后，这里会列出搜索结果。"
      }</div>`;
      return;
    }
    els.searchResults.innerHTML = books
      .map((book, index) => {
        const url = String(book.url || "");
        const isQueued = queued.has(url);
        const isDownloading = downloading.has(url);
        let buttonIcon = icon("download");
        let buttonLabel = "下载";
        if (isQueued) {
          buttonIcon = icon("check");
          buttonLabel = "已加入";
        } else if (isDownloading) {
          buttonIcon = icon("loader", "spin");
          buttonLabel = "下载中…";
        }
        return `
          <article class="search-row" role="listitem">
            <span class="rank-index">${String(index + 1).padStart(2, "0")}</span>
            <div class="search-row-main">
              <h3 class="search-row-title">${escapeHtml(book.title || "未命名")}</h3>
              ${book.intro ? `<p class="search-row-intro">${escapeHtml(book.intro)}</p>` : ""}
            </div>
            <button type="button" class="btn btn-primary btn-sm search-download-btn" data-search-download="${escapeHtml(url)}" ${
              isQueued || isDownloading ? "disabled" : ""
            }>${buttonIcon}<span>${buttonLabel}</span></button>
          </article>
        `;
      })
      .join("");
  }

  function openSearchModal(data) {
    const books = Array.isArray(data.books) ? data.books : [];
    const requestId = (state.search ? state.search.requestId : 0) + 1;
    state.search = {
      ...createEmptySearchState(),
      query: data.query || "",
      books,
      loaded: true,
      requestId,
    };
    els.searchModalInput.value = data.query || "";
    els.searchSummary.textContent =
      data.message ||
      (books.length
        ? `找到 ${books.length} 本小说，请点击「下载」开始采集。`
        : "没有找到匹配的小说，请换一个关键词。");
    showModalError(els.searchError, "");
    setSearchModalBusy(false);
    renderSearchResults();
    openModal(els.searchModal, els.searchModalInput);
  }

  async function searchFromModal() {
    if (!state.search || state.search.loading) return;
    const query = els.searchModalInput.value.trim();
    els.searchModalField.classList.remove("is-error");
    if (!query) {
      els.searchModalField.classList.add("is-error");
      els.searchModalInput.focus();
      showModalError(els.searchError, "请输入要搜索的书名。");
      return;
    }
    const searchState = state.search;
    const requestId = ++searchState.requestId;
    showModalError(els.searchError, "");
    setSearchModalBusy(true);
    renderSearchResults();
    try {
      const data = await requestJson(
        `/api/search?site=hjwzw&q=${encodeURIComponent(query)}`
      );
      if (state.search !== searchState || requestId !== searchState.requestId) return;
      searchState.query = data.query || query;
      searchState.books = Array.isArray(data.books) ? data.books : [];
      searchState.loaded = true;
      els.searchSummary.textContent =
        data.message || `找到 ${searchState.books.length} 本小说。`;
    } catch (error) {
      if (state.search !== searchState || requestId !== searchState.requestId) return;
      searchState.books = [];
      searchState.loaded = true;
      els.searchSummary.textContent = "搜索失败";
      showModalError(els.searchError, error.message || "搜索失败，请稍后重试。");
    } finally {
      if (state.search === searchState && requestId === searchState.requestId) {
        setSearchModalBusy(false);
        renderSearchResults();
      }
    }
  }

  async function downloadSearchBook(url) {
    if (!state.search) return;
    const searchState = state.search;
    if (searchState.queued.has(url) || searchState.downloading.has(url)) return;
    const book = searchState.books.find((item) => item.url === url);
    searchState.downloading.add(url);
    showModalError(els.searchError, "");
    renderSearchResults();
    try {
      const data = await requestJson("/api/crawl", {
        method: "POST",
        body: JSON.stringify({ url }),
      });
      if (state.search !== searchState) return;
      searchState.downloading.delete(url);
      if (data.type === "queued") {
        searchState.queued.add(url);
        const updateCheck = Boolean(data.update_check);
        const title = book && book.title ? `《${book.title}》` : "这本书";
        showToast(
          updateCheck
            ? `${title}已在书库中，已加入检查更新任务；已有章节不会被重新抓取。`
            : data.resumed
              ? `${title}还有未完成的章节，已加入继续爬取任务。`
              : `${title}已加入爬取队列，完成后可在电子书库下载 TXT。`,
          {
            type: "success",
            title: updateCheck ? "检查更新" : data.resumed ? "继续爬取" : "已开始下载",
          }
        );
        await refreshDashboard();
      } else {
        showToast("任务已提交。", { type: "success", title: "已开始下载" });
      }
      if (state.search === searchState) renderSearchResults();
    } catch (error) {
      if (state.search !== searchState) return;
      searchState.downloading.delete(url);
      renderSearchResults();
      showModalError(els.searchError, error.message || "无法开始下载，请稍后重试。");
    }
  }

  function handleSearchResultsClick(event) {
    const button = event.target.closest("[data-search-download]");
    if (!button) return;
    downloadSearchBook(button.dataset.searchDownload);
  }

  // ------------------------------------------------------------------ 分类 / 排行榜浏览
  function browseCopy() {
    const ranking = Boolean(state.browse && state.browse.mode === "ranking");
    return {
      ranking,
      kicker: ranking ? "RANKINGS" : "BROWSE",
      title: ranking ? "排行榜" : "分类阅读",
      railTitle: ranking ? "排行榜" : "分類閱讀",
      railAria: ranking ? "排行榜列表" : "分类列表",
      option: ranking ? "榜单" : "分类",
      listLoadingTitle: ranking ? "正在加载排行榜" : "正在加载分类",
      listLoadingText: ranking
        ? "正在读取排行榜列表…"
        : "正在读取「分類閱讀」分类列表…",
      listLoadError: ranking ? "排行榜加载失败" : "分类加载失败",
      listEmptyTitle: ranking ? "暂无榜单" : "暂无分类",
      listEmptyText: ranking
        ? "没有找到可用的排行榜列表，请稍后重试。"
        : "没有找到可用的分类列表，请稍后重试。",
      chooseTitle: ranking ? "选择一个榜单" : "选择一个分类",
      chooseText: ranking
        ? "选择榜单后，这里会列出书名、最新章节、作者、字数、更新时间和状态，可以翻页继续查看。"
        : "选择分类后，这里会列出书名、最新章节、作者、字数、更新时间和状态，可以翻页继续查看。",
      emptyBooksTitle: ranking ? "这个榜单暂时没有书籍" : "这个分类暂时没有书籍",
      emptyBooksText: ranking
        ? "可以换一个榜单，或者稍后再来查看。"
        : "可以换一个分类，或者稍后再来查看。",
    };
  }

  function browseCategoryName(categoryId) {
    const category = state.browse.categories.find((item) => item.id === categoryId);
    return category ? category.name : browseCopy().option;
  }

  function browsePanelHtml({ iconName = "library", title, text, error = false, spinning = false, retry = false }) {
    return `
      <div class="browse-panel${error ? " is-error" : ""}">
        <span class="panel-icon${spinning ? " is-spinner" : ""}">${spinning ? icon("loader", "spin") : icon(iconName)}</span>
        <h3>${escapeHtml(title)}</h3>
        ${text ? `<p>${escapeHtml(text)}</p>` : ""}
        ${retry ? `<button type="button" class="btn btn-secondary" data-browse-retry>重试</button>` : ""}
      </div>
    `;
  }

  function browseTableHtml(browse) {
    const busy = browse.loadingBooks || browse.submitting;
    const rows = browse.books
      .map((book) => {
        const selected = browse.selected.has(book.url);
        const sourceUrl = safeHttpUrl(book.url);
        const titleHtml = sourceUrl
          ? `<a class="browse-book-link" href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer" title="打开作品详情页">${escapeHtml(book.title)}${icon("external", "title-external")}</a>`
          : escapeHtml(book.title);
        const latest = book.latest_chapter || "—";
        const author = book.author || "—";
        const status = book.status || "—";
        const statusClass = /完[結结]/.test(status)
          ? "is-finished"
          : /連載|连载/.test(status)
            ? "is-ongoing"
            : "is-other";
        return `
          <tr class="browse-row${selected ? " is-selected" : ""}" data-browse-url="${escapeHtml(book.url)}">
            <td class="browse-check-col">
              <input type="checkbox" class="browse-page-check" value="${escapeHtml(book.url)}" ${selected ? "checked" : ""} ${busy ? "disabled" : ""} aria-label="选择《${escapeHtml(book.title)}》">
            </td>
            <td class="browse-col-title">${titleHtml}</td>
            <td class="browse-col-latest" title="${escapeHtml(latest)}"><span class="browse-latest-text">${escapeHtml(latest)}</span></td>
            <td class="browse-col-author" title="${escapeHtml(author)}"><span class="browse-author">${escapeHtml(author)}</span></td>
            <td class="browse-col-words browse-num">${escapeHtml(book.word_count || "—")}</td>
            <td class="browse-col-updated browse-num">${escapeHtml(book.updated || "—")}</td>
            <td class="browse-col-status"><span class="browse-status ${statusClass}">${escapeHtml(status)}</span></td>
          </tr>
        `;
      })
      .join("");
    return `
      <div class="browse-table-wrap${browse.loadingBooks ? " is-loading" : ""}">
        <table class="browse-table">
          <thead>
            <tr>
              <th class="browse-check-col"><input type="checkbox" id="browseSelectPage" ${busy ? "disabled" : ""} aria-label="选择当前页全部书籍"></th>
              <th class="browse-col-title">文章名稱</th>
              <th class="browse-col-latest">最新章節</th>
              <th class="browse-col-author">作者</th>
              <th class="browse-col-words">字數</th>
              <th class="browse-col-updated">更新</th>
              <th class="browse-col-status">狀態</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    `;
  }

  function browsePageItems(currentPage, totalPages) {
    const pages = new Set([1, totalPages]);
    for (let page = Math.max(2, currentPage - 2); page <= Math.min(totalPages - 1, currentPage + 2); page += 1) {
      pages.add(page);
    }
    const sorted = Array.from(pages).sort((left, right) => left - right);
    const items = [];
    sorted.forEach((page, index) => {
      if (index > 0 && page - sorted[index - 1] > 1) items.push("ellipsis");
      items.push(page);
    });
    return items;
  }

  function browsePagerHtml(browse) {
    if (browse.totalPages <= 1) return "";
    const page = browse.page;
    const total = browse.totalPages;
    const disabled = browse.loadingBooks || browse.submitting;
    const buttons = [];
    buttons.push(
      `<button type="button" class="pager-btn" data-browse-page="1" ${disabled || page <= 1 ? "disabled" : ""}>首页</button>`
    );
    buttons.push(
      `<button type="button" class="pager-btn" data-browse-page="${page - 1}" ${disabled || page <= 1 ? "disabled" : ""}>上一页</button>`
    );
    for (const item of browsePageItems(page, total)) {
      if (item === "ellipsis") {
        buttons.push(`<span class="pager-ellipsis">…</span>`);
        continue;
      }
      const current = item === page;
      buttons.push(
        `<button type="button" class="pager-btn${current ? " is-current" : ""}" data-browse-page="${item}" ${disabled || current ? "disabled" : ""} aria-label="第 ${item} 页" ${current ? 'aria-current="page"' : ""}>${item}</button>`
      );
    }
    buttons.push(
      `<button type="button" class="pager-btn" data-browse-page="${page + 1}" ${disabled || page >= total ? "disabled" : ""}>下一页</button>`
    );
    buttons.push(
      `<button type="button" class="pager-btn" data-browse-page="${total}" ${disabled || page >= total ? "disabled" : ""}>末页</button>`
    );
    return `
      <div class="browse-pager">
        <div class="browse-pager-btns">${buttons.join("")}</div>
        <div class="browse-pager-jump">
          <label>跳至 <input id="browseJumpInput" type="number" inputmode="numeric" min="1" max="${total}" value="${page}" ${disabled ? "disabled" : ""} aria-label="跳转页码"> 页</label>
          <button type="button" class="pager-btn pager-jump-btn" id="browseJumpBtn" ${disabled ? "disabled" : ""}>跳转</button>
        </div>
      </div>
    `;
  }

  function browseMainHtml() {
    const browse = state.browse;
    const copy = browseCopy();
    if (browse.errorScope) {
      return browsePanelHtml({
        iconName: "alert",
        title: browse.errorScope === "categories" ? copy.listLoadError : "加载书籍失败",
        text: browse.error || "请稍后重试。",
        error: true,
        retry: true,
      });
    }
    if (!browse.activeCategoryId) {
      if (browse.categoriesLoading) {
        return browsePanelHtml({
          iconName: "loader",
          title: copy.listLoadingTitle,
          text: copy.listLoadingText,
          spinning: true,
        });
      }
      if (browse.categories.length > 0) {
        return browsePanelHtml({
          iconName: "library",
          title: copy.chooseTitle,
          text: copy.chooseText,
        });
      }
      return browsePanelHtml({
        iconName: "library",
        title: copy.listEmptyTitle,
        text: copy.listEmptyText,
      });
    }

    const categoryName = browseCategoryName(browse.activeCategoryId);
    const pageState = browse.loadingBooks
      ? `<span class="browse-loading-text">${icon("loader", "spin")}正在加载…</span>`
      : browse.totalPages > 0
        ? `第 ${browse.page} / ${browse.totalPages} 页`
        : "";
    let html = `
      <div class="browse-toolbar">
        <span class="browse-current-cat">${escapeHtml(categoryName)}</span>
        <span class="browse-page-state">${pageState}</span>
      </div>
    `;
    if (browse.loadingBooks && browse.books.length === 0) {
      return (
        html +
        browsePanelHtml({
          iconName: "loader",
          title: "正在加载书籍",
          text: "正在读取这一页的书籍信息…",
          spinning: true,
        })
      );
    }
    if (browse.books.length === 0) {
      return (
        html +
        browsePanelHtml({
          iconName: "library",
          title: copy.emptyBooksTitle,
          text: copy.emptyBooksText,
        })
      );
    }
    html += browseTableHtml(browse);
    html += browsePagerHtml(browse);
    return html;
  }

  function renderBrowseCategories() {
    const browse = state.browse;
    if (!browse) return;
    const copy = browseCopy();
    els.browseCategoryCount.textContent = browse.categories.length
      ? String(browse.categories.length)
      : "";
    const disabled = browse.categoriesLoading || browse.loadingBooks || browse.submitting;
    const rail = els.browseCategories;
    const scrollTop = rail.scrollTop;
    const scrollLeft = rail.scrollLeft;
    let html;
    if (browse.categories.length === 0) {
      if (browse.categoriesLoading) {
        html = `<div class="browse-rail-state">正在加载${copy.option}…</div>`;
      } else if (browse.errorScope === "categories") {
        html = `<div class="browse-rail-state is-error">${copy.listLoadError}</div>`;
      } else {
        html = `<div class="browse-rail-state">${copy.listEmptyTitle}</div>`;
      }
    } else {
      html = browse.categories
        .map(
          (category) => `
            <button
              type="button"
              class="browse-cat-btn${category.id === browse.activeCategoryId ? " is-active" : ""}"
              data-browse-category="${escapeHtml(category.id)}"
              ${disabled ? "disabled" : ""}
            >${escapeHtml(category.name)}</button>
          `
        )
        .join("");
    }
    rail.innerHTML = html;
    rail.scrollTop = scrollTop;
    rail.scrollLeft = scrollLeft;
  }

  function updateBrowseSelectionUi() {
    const browse = state.browse;
    if (!browse) return;
    const busy = browse.loadingBooks || browse.submitting;
    const pageUrls = browse.books.map((book) => book.url);
    $$(".browse-page-check", els.browseMain).forEach((checkbox) => {
      const selected = browse.selected.has(checkbox.value);
      checkbox.checked = selected;
      checkbox.disabled = busy;
      const row = checkbox.closest(".browse-row");
      if (row) row.classList.toggle("is-selected", selected);
    });
    const selectedOnPage = pageUrls.filter((url) => browse.selected.has(url)).length;
    const selectPage = $("#browseSelectPage", els.browseMain);
    if (selectPage) {
      selectPage.checked = pageUrls.length > 0 && selectedOnPage === pageUrls.length;
      selectPage.indeterminate = selectedOnPage > 0 && selectedOnPage < pageUrls.length;
      selectPage.disabled = busy || pageUrls.length === 0;
    }
    const count = browse.selected.size;
    els.browseFootNote.textContent =
      count > 0
        ? `已选 ${count} 本${count >= BROWSE_SELECT_LIMIT ? "（已达上限）" : ""} · 翻页会保留已选`
        : `翻页会保留已选书籍，一次最多 ${BROWSE_SELECT_LIMIT} 本`;
    els.browseClearBtn.disabled = count === 0 || browse.submitting;
    els.browseCrawlBtn.disabled = count === 0 || browse.submitting;
    els.browseCrawlBtn.innerHTML = browse.submitting
      ? `${icon("loader", "btn-play spin")}<span id="browseCrawlLabel">正在加入…</span>`
      : `${solidIcon("play", "btn-play")}<span id="browseCrawlLabel">爬取所选${count > 0 ? `（${count}）` : ""}</span>`;
  }

  function ensureActiveBrowseCategoryVisible() {
    const active = $(".browse-cat-btn.is-active", els.browseCategories);
    if (!active) return;
    const rail = els.browseCategories;
    const railRect = rail.getBoundingClientRect();
    const rect = active.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    if (rect.left < railRect.left) rail.scrollLeft -= railRect.left - rect.left + 4;
    else if (rect.right > railRect.right) rail.scrollLeft += rect.right - railRect.right + 4;
    if (rect.top < railRect.top) rail.scrollTop -= railRect.top - rect.top + 4;
    else if (rect.bottom > railRect.bottom) rail.scrollTop += rect.bottom - railRect.bottom + 4;
  }

  function renderBrowse() {
    if (!state.browse) return;
    const copy = browseCopy();
    els.browseKicker.textContent = copy.kicker;
    els.browseTitle.textContent = copy.title;
    els.browseRailTitle.textContent = copy.railTitle;
    els.browseRail.setAttribute("aria-label", copy.railAria);
    renderBrowseCategories();
    els.browseMain.innerHTML = browseMainHtml();
    updateBrowseSelectionUi();
    if (!els.browseModal.hidden) {
      window.requestAnimationFrame(ensureActiveBrowseCategoryVisible);
    }
  }

  function setBrowseSubmitError(message) {
    showModalError(els.browseSubmitError, message || "");
  }

  function openBrowseModal(mode = "category") {
    if (!els.browseModal.hidden) return;
    state.browse = createEmptyBrowseState({
      mode: mode === "ranking" ? "ranking" : "category",
      categoriesLoading: true,
    });
    setBrowseSubmitError("");
    renderBrowse();
    $$("[data-close-modal]", els.browseModal).forEach((button) => {
      button.disabled = false;
    });
    openModal(els.browseModal, $("[data-close-modal]", els.browseModal));
    loadBrowseCategories();
  }

  function openBrowseFromStart(data) {
    const categories = Array.isArray(data.categories) ? data.categories : [];
    const category = data.category || null;
    state.browse = createEmptyBrowseState({
      mode: data.mode === "ranking" ? "ranking" : "category",
      categories,
      activeCategoryId: category && category.id ? category.id : null,
      page: Number(data.page) || 1,
      totalPages: Number(data.total_pages) || 1,
      books: Array.isArray(data.books) ? data.books : [],
    });
    setBrowseSubmitError("");
    renderBrowse();
    $$("[data-close-modal]", els.browseModal).forEach((button) => {
      button.disabled = false;
    });
    openModal(els.browseModal, $("[data-close-modal]", els.browseModal));
    window.requestAnimationFrame(ensureActiveBrowseCategoryVisible);
    if (!state.browse.categories.length) {
      loadBrowseCategories();
    }
  }

  async function loadBrowseCategories() {
    const browse = state.browse;
    if (!browse) return;
    const copy = browseCopy();
    const token = ++browse.requestId;
    browse.categoriesLoading = true;
    browse.error = "";
    browse.errorScope = "";
    renderBrowse();
    try {
      const ranking = browse.mode === "ranking";
      const data = await requestJson(
        ranking ? "/api/rankings/types" : "/api/browse/categories"
      );
      if (state.browse !== browse || token !== browse.requestId || els.browseModal.hidden) return;
      const options = ranking ? data.rankings : data.categories;
      browse.categories = Array.isArray(options) ? options : [];
      browse.categoriesLoading = false;
      if (browse.categories.length === 0) {
        browse.error = copy.listEmptyText;
        browse.errorScope = "categories";
        renderBrowse();
        return;
      }
      if (!browse.activeCategoryId) {
        const preferredId = ranking ? browse.categories[0].id : "all";
        const selected =
          browse.categories.find((item) => item.id === preferredId) ||
          browse.categories[0];
        await loadBrowseCategory(selected.id);
        return;
      }
      renderBrowse();
    } catch (error) {
      if (state.browse !== browse || token !== browse.requestId || els.browseModal.hidden) return;
      browse.categoriesLoading = false;
      const message =
        error.message ||
        (browse.mode === "ranking" ? "加载排行榜失败。" : "加载分类失败。");
      browse.error =
        error.status === 404 && message.includes("页面不存在")
          ? "后台服务仍在运行旧版本，请先重启服务，再使用浏览功能。"
          : message;
      browse.errorScope = "categories";
      renderBrowse();
    }
  }

  async function fetchBrowsePage(browse, token, categoryId, pageNumber, reset) {
    try {
      const ranking = browse.mode === "ranking";
      const params = new URLSearchParams(
        ranking
          ? { type: categoryId, page: String(pageNumber) }
          : { category: categoryId, page: String(pageNumber) }
      );
      const data = await requestJson(
        `${ranking ? "/api/rankings" : "/api/browse"}?${params.toString()}`
      );
      if (state.browse !== browse || token !== browse.requestId || els.browseModal.hidden) return;
      const current = ranking ? data.ranking : data.category;
      if (current && current.id) {
        const index = browse.categories.findIndex((item) => item.id === current.id);
        if (index >= 0) browse.categories[index] = current;
        else browse.categories.push(current);
      }
      browse.activeCategoryId = categoryId;
      browse.page = Math.max(1, Number(data.page) || pageNumber);
      browse.totalPages = Math.max(1, Number(data.total_pages) || 1);
      browse.books = Array.isArray(data.books) ? data.books : [];
      browse.loadingBooks = false;
      browse.error = "";
      browse.errorScope = "";
      renderBrowse();
    } catch (error) {
      if (state.browse !== browse || token !== browse.requestId || els.browseModal.hidden) return;
      browse.loadingBooks = false;
      if (reset) {
        browse.books = [];
        browse.page = 1;
        browse.totalPages = 0;
        browse.error = error.message || "加载书籍列表失败。";
        browse.errorScope = "books";
        renderBrowse();
      } else {
        renderBrowse();
        showToast(error.message || "加载这一页失败，请稍后重试。", {
          type: "error",
          title: "翻页失败",
        });
      }
    }
  }

  async function loadBrowseCategory(categoryId) {
    const browse = state.browse;
    if (!browse || browse.submitting || browse.loadingBooks) return;
    if (!browse.categories.some((item) => item.id === categoryId)) return;
    browse.activeCategoryId = categoryId;
    browse.page = 1;
    browse.totalPages = 0;
    browse.books = [];
    browse.loadingBooks = true;
    browse.error = "";
    browse.errorScope = "";
    setBrowseSubmitError("");
    const token = ++browse.requestId;
    renderBrowse();
    await fetchBrowsePage(browse, token, categoryId, 1, true);
  }

  async function loadBrowsePage(pageNumber) {
    const browse = state.browse;
    if (!browse || !browse.activeCategoryId || browse.loadingBooks || browse.submitting) return;
    if (!Number.isInteger(pageNumber) || pageNumber < 1 || pageNumber > browse.totalPages) return;
    if (pageNumber === browse.page && browse.books.length > 0) return;
    browse.loadingBooks = true;
    browse.error = "";
    browse.errorScope = "";
    setBrowseSubmitError("");
    const token = ++browse.requestId;
    renderBrowse();
    await fetchBrowsePage(browse, token, browse.activeCategoryId, pageNumber, false);
  }

  function retryBrowse() {
    const browse = state.browse;
    if (!browse) return;
    if (browse.errorScope === "categories") {
      loadBrowseCategories();
      return;
    }
    if (browse.activeCategoryId) {
      loadBrowseCategory(browse.activeCategoryId);
      return;
    }
    loadBrowseCategories();
  }

  function submitBrowseJump() {
    const browse = state.browse;
    if (!browse || !browse.activeCategoryId || browse.loadingBooks || browse.submitting) return;
    const input = $("#browseJumpInput", els.browseMain);
    if (!input) return;
    const value = Number.parseInt(input.value, 10);
    if (!Number.isFinite(value) || value < 1 || value > browse.totalPages) {
      showToast(`请输入 1 到 ${browse.totalPages} 之间的页码。`, {
        type: "warning",
        title: "页码无效",
      });
      input.focus();
      return;
    }
    if (value === browse.page) return;
    loadBrowsePage(value);
  }

  function updateBrowseBookSelection(url, checked) {
    const browse = state.browse;
    if (!browse || browse.loadingBooks || browse.submitting) return;
    if (checked) {
      if (browse.selected.size >= BROWSE_SELECT_LIMIT) {
        showToast(`一次最多选择 ${BROWSE_SELECT_LIMIT} 本，请先爬取已选书籍。`, {
          type: "warning",
          title: "选择已达上限",
        });
      } else {
        const book = browse.books.find((item) => item.url === url);
        if (book) browse.selected.set(url, book);
      }
    } else {
      browse.selected.delete(url);
    }
    updateBrowseSelectionUi();
  }

  function toggleBrowsePageSelection(selectAll) {
    const browse = state.browse;
    if (!browse || browse.loadingBooks || browse.submitting) return;
    if (selectAll) {
      let skipped = 0;
      for (const book of browse.books) {
        if (browse.selected.has(book.url)) continue;
        if (browse.selected.size >= BROWSE_SELECT_LIMIT) {
          skipped += 1;
          continue;
        }
        browse.selected.set(book.url, book);
      }
      if (skipped > 0) {
        showToast(
          `一次最多选择 ${BROWSE_SELECT_LIMIT} 本，本页有 ${skipped} 本未选中。`,
          { type: "warning", title: "选择已达上限" }
        );
      }
    } else {
      for (const book of browse.books) browse.selected.delete(book.url);
    }
    updateBrowseSelectionUi();
  }

  function setBrowseSubmitting(busy) {
    const browse = state.browse;
    if (!browse) return;
    browse.submitting = busy;
    $$("[data-close-modal]", els.browseModal).forEach((button) => {
      button.disabled = busy;
    });
    renderBrowse();
  }

  async function submitBrowseSelection() {
    const browse = state.browse;
    if (!browse || browse.submitting || browse.selected.size === 0) return;
    const urls = Array.from(browse.selected.keys());
    setBrowseSubmitError("");
    setBrowseSubmitting(true);
    try {
      const data = await requestJson("/api/crawl", {
        method: "POST",
        body: JSON.stringify({ urls }),
      });
      const queuedCount = Array.isArray(data.tasks) ? data.tasks.length : 0;
      const errors = Array.isArray(data.errors) ? data.errors : [];
      browse.submitting = false;
      closeModal("browseModal", true);
      if (errors.length > 0) {
        showToast(
          `已加入 ${queuedCount} 本，${errors.length} 本未加入：${errors[0].message}`,
          { type: "warning", title: "部分书籍未加入", timeout: 7000 }
        );
      } else {
        showToast(`已加入 ${queuedCount} 本书，正在依次解析目录。`, {
          type: "success",
          title: queuedCount > 0 ? "已开始爬取" : "任务已提交",
        });
      }
      await refreshDashboard();
    } catch (error) {
      if (state.browse !== browse) return;
      setBrowseSubmitting(false);
      setBrowseSubmitError(error.message || "无法加入爬取任务。");
      showToast(error.message || "无法加入爬取任务。", {
        type: "error",
        title: "无法加入爬取",
        timeout: 6500,
      });
    }
  }

  function handleBrowseClick(event) {
    const browse = state.browse;
    if (!browse) return;
    const categoryButton = event.target.closest("[data-browse-category]");
    if (categoryButton) {
      loadBrowseCategory(categoryButton.dataset.browseCategory);
      return;
    }
    const pageButton = event.target.closest("[data-browse-page]");
    if (pageButton) {
      const page = Number(pageButton.dataset.browsePage);
      if (Number.isInteger(page)) loadBrowsePage(page);
      return;
    }
    if (event.target.closest("#browseJumpBtn")) {
      submitBrowseJump();
      return;
    }
    if (event.target.closest("[data-browse-retry]")) {
      retryBrowse();
      return;
    }
    if (event.target.closest("#browseClearBtn")) {
      if (!browse.submitting) {
        browse.selected.clear();
        updateBrowseSelectionUi();
      }
      return;
    }
    if (event.target.closest("#browseCrawlBtn")) {
      submitBrowseSelection();
    }
  }

  function handleBrowseChange(event) {
    const browse = state.browse;
    if (!browse || browse.loadingBooks || browse.submitting) return;
    const target = event.target;
    if (target.id === "browseSelectPage") {
      toggleBrowsePageSelection(target.checked);
      return;
    }
    if (target.classList.contains("browse-page-check")) {
      updateBrowseBookSelection(target.value, target.checked);
    }
  }

  function handleBrowseKeydown(event) {
    if (event.key === "Enter" && event.target && event.target.id === "browseJumpInput") {
      event.preventDefault();
      submitBrowseJump();
    }
  }

  // ------------------------------------------------------------------ 章节补救与替换
  function chapterPanelHtml({ iconName = "file", title, text, spinning = false, error = false, retry = false }) {
    return `
      <div class="browse-panel chapter-panel${error ? " is-error" : ""}">
        <span class="panel-icon${spinning ? " is-spinner" : ""}">${spinning ? icon("loader", "spin") : icon(iconName)}</span>
        <h3>${escapeHtml(title)}</h3>
        ${text ? `<p>${escapeHtml(text)}</p>` : ""}
        ${retry ? `<button type="button" class="btn btn-secondary" data-chapters-retry>重试</button>` : ""}
      </div>
    `;
  }

  function chaptersFiltered() {
    const chapters = state.chapters;
    const wantCrawled = chapters.tab === "downloaded";
    const query = chapters.query.trim().toLowerCase();
    return chapters.chapters.filter((chapter) => {
      if (Boolean(chapter.crawled) !== wantCrawled) return false;
      if (!query) return true;
      return `${chapter.idx} ${chapter.title || ""}`.toLowerCase().includes(query);
    });
  }

  function chapterPagerHtml(totalItems, page, totalPages) {
    if (totalPages <= 1) {
      return `
        <div class="browse-pager chapter-pager">
          <div class="browse-pager-btns">
            <span class="chapter-pager-summary">共 ${formatNumber(totalItems)} 章</span>
          </div>
        </div>
      `;
    }
    const buttons = [];
    buttons.push(
      `<button type="button" class="pager-btn" data-chapters-page="1" ${page <= 1 ? "disabled" : ""}>首页</button>`
    );
    buttons.push(
      `<button type="button" class="pager-btn" data-chapters-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>上一页</button>`
    );
    for (const item of browsePageItems(page, totalPages)) {
      if (item === "ellipsis") {
        buttons.push(`<span class="pager-ellipsis">…</span>`);
        continue;
      }
      const current = item === page;
      buttons.push(
        `<button type="button" class="pager-btn${current ? " is-current" : ""}" data-chapters-page="${item}" ${current ? "disabled" : ""} aria-label="第 ${item} 页" ${current ? 'aria-current="page"' : ""}>${item}</button>`
      );
    }
    buttons.push(
      `<button type="button" class="pager-btn" data-chapters-page="${page + 1}" ${page >= totalPages ? "disabled" : ""}>下一页</button>`
    );
    buttons.push(
      `<button type="button" class="pager-btn" data-chapters-page="${totalPages}" ${page >= totalPages ? "disabled" : ""}>末页</button>`
    );
    return `
      <div class="browse-pager chapter-pager">
        <div class="browse-pager-btns">
          <span class="chapter-pager-summary">共 ${formatNumber(totalItems)} 章</span>
          ${buttons.join("")}
        </div>
        <div class="browse-pager-jump">
          <label>跳至 <input id="chaptersJumpInput" type="number" inputmode="numeric" min="1" max="${totalPages}" value="${page}" aria-label="跳转章节列表页码"> 页</label>
          <button type="button" class="pager-btn pager-jump-btn" id="chaptersJumpBtn">跳转</button>
        </div>
      </div>
    `;
  }

  function chapterTableHtml(items) {
    const chapters = state.chapters;
    const failed = chapters.tab === "failed";
    const locked = Boolean(chapters.book && chapters.book.active_task_kind);
    const rows = items
      .map((chapter) => {
        const sourceUrl = safeHttpUrl(chapter.url);
        const source = sourceUrl
          ? `<a class="chapter-source-link" href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer" title="打开原章节页">${icon("external")}<span class="sr-only">打开原章节页</span></a>`
          : "";
        const label = failed ? "补救" : "替换";
        const title = failed ? `补救《${chapter.title || "未命名章节"}》` : `替换《${chapter.title || "未命名章节"}》`;
        const actionTitle = locked ? "任务进行中，暂时不能替换章节" : title;
        const action = `<button type="button" class="btn btn-secondary btn-sm" data-chapter-edit="${chapter.idx}" ${locked ? "disabled" : ""} title="${escapeHtml(actionTitle)}" aria-label="${escapeHtml(actionTitle)}">${icon("edit")}<span>${label}</span></button>`;
        if (failed) {
          return `
            <tr>
              <td class="chapter-index-col">${formatNumber(chapter.idx)}</td>
              <td class="chapter-title-col"><span class="chapter-title-text">${escapeHtml(chapter.title || "未命名章节")}</span>${source}</td>
              <td class="chapter-action-col">${action}</td>
            </tr>
          `;
        }
        return `
          <tr>
            <td class="chapter-index-col">${formatNumber(chapter.idx)}</td>
            <td class="chapter-title-col"><span class="chapter-title-text">${escapeHtml(chapter.title || "未命名章节")}</span>${source}</td>
            <td class="chapter-words-col browse-num">${chapter.word_count ? `${formatNumber(chapter.word_count)} 字` : "—"}</td>
            <td class="chapter-updated-col browse-num">${escapeHtml(formatDate(chapter.crawled_at))}</td>
            <td class="chapter-action-col">${action}</td>
          </tr>
        `;
      })
      .join("");
    const heading = failed
      ? `<tr>
          <th class="chapter-index-col">序号</th>
          <th class="chapter-title-col">章节名称</th>
          <th class="chapter-action-col">操作</th>
        </tr>`
      : `<tr>
          <th class="chapter-index-col">序号</th>
          <th class="chapter-title-col">章节名称</th>
          <th class="chapter-words-col">字数</th>
          <th class="chapter-updated-col">更新时间</th>
          <th class="chapter-action-col">操作</th>
        </tr>`;
    return `
      <div class="chapter-table-wrap">
        <table class="browse-table chapter-table${failed ? " is-failed" : ""}">
          <thead>${heading}</thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    `;
  }

  function renderChapterList() {
    const chapters = state.chapters;
    if (!chapters) return;
    if (chapters.loading) {
      els.chaptersList.innerHTML = chapterPanelHtml({
        iconName: "loader",
        title: "正在加载章节",
        text: "正在读取这本书的章节目录…",
        spinning: true,
      });
      return;
    }
    if (chapters.error) {
      els.chaptersList.innerHTML = chapterPanelHtml({
        iconName: "alert",
        title: "加载章节失败",
        text: chapters.error,
        error: true,
        retry: true,
      });
      return;
    }
    if (!chapters.loaded) {
      els.chaptersList.innerHTML = chapterPanelHtml({
        iconName: "loader",
        title: "正在加载章节",
        text: "正在读取这本书的章节目录…",
        spinning: true,
      });
      return;
    }

    const items = chaptersFiltered();
    const query = chapters.query.trim();
    if (items.length === 0) {
      if (query) {
        els.chaptersList.innerHTML = chapterPanelHtml({
          iconName: "search",
          title: "没有找到匹配的章节",
          text: `没有章节名称或序号包含「${query}」，可以调整搜索内容后再试。`,
        });
      } else if (chapters.tab === "failed") {
        els.chaptersList.innerHTML = chapterPanelHtml({
          iconName: "check",
          title: "没有失败章节",
          text: "这本书的章节都已经获取，可以在「已下载章节」中查看并替换正文。",
        });
      } else {
        els.chaptersList.innerHTML = chapterPanelHtml({
          iconName: "file",
          title: "还没有已下载章节",
          text: "可以先继续爬取，或者在「失败章节」中粘贴正文、上传 TXT 文件进行补救。",
        });
      }
      return;
    }

    const totalPages = Math.max(1, Math.ceil(items.length / CHAPTER_PAGE_SIZE));
    chapters.page = Math.min(Math.max(1, chapters.page), totalPages);
    const start = (chapters.page - 1) * CHAPTER_PAGE_SIZE;
    const visible = items.slice(start, start + CHAPTER_PAGE_SIZE);
    els.chaptersList.innerHTML =
      chapterTableHtml(visible) +
      chapterPagerHtml(items.length, chapters.page, totalPages);
  }

  function renderChapterEditorUi() {
    const chapters = state.chapters;
    const editor = chapters && chapters.editor;
    if (!editor) {
      showModalError(els.chapterEditorError, "");
      return;
    }
    const busy = editor.submitting;
    els.chapterEditorKicker.textContent = editor.crawled ? "替换章节" : "补救章节";
    els.chapterEditorTitle.textContent = `第 ${formatNumber(editor.idx)} 章 · ${editor.title}`;
    els.chapterEditorMeta.textContent = editor.crawled
      ? "这一章已经有正文，保存后会覆盖原内容。"
      : "这一章还没有获取到正文，保存后会补齐。";
    els.chapterPastePane.hidden = editor.mode !== "paste";
    els.chapterFilePane.hidden = editor.mode !== "file";
    $$(".chapter-mode-btn", els.chaptersModal).forEach((button) => {
      const active = button.dataset.chapterMode === editor.mode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
      button.disabled = busy;
    });
    els.chapterTextInput.disabled = busy;
    els.chapterFileInput.disabled = busy;
    els.chapterEditorCancelBtn.disabled = busy;
    els.chapterEditorSaveBtn.disabled = busy;
    els.chapterEditorTip.textContent =
      editor.mode === "file"
        ? "上传的 TXT 会自动识别 UTF-8 / GBK / Big5 编码；保存时会应用屏蔽词、重新生成原文 TXT，并清除旧的简体版。"
        : "保存时会应用屏蔽词并重新生成原文 TXT；已经生成的简体版会被清除，需要重新转换。";
    if (editor.fileBase64) {
      els.chapterFileNote.textContent = `${editor.fileName || "已选择文件"} · ${formatFileSize(editor.fileSize)}`;
      els.chapterFileNote.classList.add("is-selected");
    } else {
      els.chapterFileNote.textContent = "尚未选择文件";
      els.chapterFileNote.classList.remove("is-selected");
    }
    showModalError(els.chapterEditorError, editor.error || "");
    els.chapterEditorSaveBtn.innerHTML = busy
      ? `${icon("loader", "spin")}<span id="chapterEditorSaveLabel">正在保存…</span>`
      : `${icon("check")}<span id="chapterEditorSaveLabel">${editor.crawled ? "保存替换" : "保存补救"}</span>`;
  }

  function renderChaptersModal() {
    const chapters = state.chapters;
    if (!chapters || !chapters.book) return;
    const book = chapters.book;
    const editing = Boolean(chapters.editor);
    const activeKind = book.active_task_kind;
    const activeLabel =
      activeKind === "crawl" ? "爬取" : activeKind === "convert" ? "简体转换" : "后台";
    const statusLabel = STATUS_LABELS[book.status] || book.status || "";
    els.chaptersSummary.textContent = `《${book.title}》 · ${statusLabel} · 已获取 ${formatNumber(book.crawled_chapters)} / ${formatNumber(book.total_chapters)} 章`;
    els.chapterFailedCount.textContent = formatNumber(chapters.failedCount);
    els.chapterDownloadedCount.textContent = formatNumber(chapters.downloadedCount);
    els.chapterFailedTab.classList.toggle("is-active", chapters.tab === "failed");
    els.chapterDownloadedTab.classList.toggle("is-active", chapters.tab === "downloaded");
    els.chapterFailedTab.setAttribute("aria-selected", chapters.tab === "failed" ? "true" : "false");
    els.chapterDownloadedTab.setAttribute("aria-selected", chapters.tab === "downloaded" ? "true" : "false");
    els.chapterFailedTab.disabled = chapters.loading;
    els.chapterDownloadedTab.disabled = chapters.loading;
    els.chapterSearch.disabled = chapters.loading;
    if (els.chapterSearch.value !== chapters.query) {
      els.chapterSearch.value = chapters.query;
    }

    els.chaptersToolbar.hidden = editing;
    els.chaptersList.hidden = editing;
    els.chapterEditor.hidden = !editing;
    const activeNotice =
      !editing && activeKind
        ? `当前有${activeLabel}任务正在进行中，任务完成后才能补救或替换章节。`
        : "";
    const successNotice =
      !editing && !activeKind ? chapters.successNotice || "" : "";
    const notice = activeNotice || successNotice;
    els.chaptersNotice.textContent = notice;
    els.chaptersNotice.hidden = !notice;
    els.chaptersNotice.classList.toggle("is-success", Boolean(successNotice));
    els.chapterEditorCancelBtn.hidden = !editing;
    els.chapterEditorSaveBtn.hidden = !editing;
    els.chaptersCloseBtn.hidden = editing;
    els.chaptersFootNote.textContent = editing
      ? "保存后会立即覆盖这一章的内容，并重新生成原文 TXT。"
      : activeKind
        ? "请等待当前任务结束后再补救或替换章节。"
        : "保存后会重新生成原文 TXT，并清除已生成的简体版。";
    $$("[data-close-modal='chaptersModal']", els.chaptersModal).forEach((button) => {
      button.disabled = editing && chapters.editor && chapters.editor.submitting;
    });

    if (editing) {
      renderChapterEditorUi();
    } else {
      renderChapterList();
    }
  }

  async function loadChapters(bookId) {
    const chapters = state.chapters;
    if (!chapters) return;
    const token = ++chapters.requestId;
    chapters.loading = true;
    chapters.error = "";
    renderChaptersModal();
    try {
      const data = await requestJson(`/api/books/${encodeURIComponent(bookId)}/chapters`);
      if (state.chapters !== chapters || token !== chapters.requestId || els.chaptersModal.hidden) return;
      chapters.book = data.book || chapters.book;
      chapters.chapters = Array.isArray(data.chapters) ? data.chapters : [];
      chapters.failedCount = Number(data.failed_count || 0);
      chapters.downloadedCount = Number(data.downloaded_count || 0);
      chapters.loading = false;
      chapters.loaded = true;
      chapters.error = "";
      renderChaptersModal();
    } catch (error) {
      if (state.chapters !== chapters || token !== chapters.requestId || els.chaptersModal.hidden) return;
      chapters.loading = false;
      const message = error.message || "加载章节列表失败。";
      chapters.error =
        error.status === 404 && message.includes("页面不存在")
          ? "后台服务仍在运行旧版本，请先重启服务，再使用章节补救。"
          : message;
      renderChaptersModal();
    }
  }

  function openChaptersModal(book) {
    if (!els.chaptersModal.hidden) return;
    state.chapters = createEmptyChaptersState();
    state.chapters.book = book;
    state.chapters.failedCount = Math.max(
      0,
      Number(book.total_chapters || 0) - Number(book.crawled_chapters || 0)
    );
    state.chapters.downloadedCount = Number(book.crawled_chapters || 0);
    state.chapters.tab = state.chapters.failedCount > 0 ? "failed" : "downloaded";
    state.chapters.loading = true;
    els.chapterSearch.value = "";
    els.chapterTextInput.value = "";
    els.chapterFileInput.value = "";
    els.chapterFileNote.textContent = "尚未选择文件";
    els.chapterFileNote.classList.remove("is-selected");
    showModalError(els.chapterEditorError, "");
    $$("[data-close-modal='chaptersModal']", els.chaptersModal).forEach((button) => {
      button.disabled = false;
    });
    renderChaptersModal();
    openModal(els.chaptersModal, els.chaptersCloseBtn);
    loadChapters(book.id);
  }

  function openChapterEditor(idx) {
    const chapters = state.chapters;
    if (!chapters || !chapters.book) return;
    if (chapters.book.active_task_kind) {
      showToast("当前有任务正在进行中，任务完成后才能替换章节。", {
        type: "warning",
        title: "暂时不能替换",
      });
      return;
    }
    const chapter = chapters.chapters.find((item) => item.idx === idx);
    if (!chapter) return;
    chapters.successNotice = "";
    chapters.editor = {
      idx: chapter.idx,
      title: chapter.title || "未命名章节",
      crawled: Boolean(chapter.crawled),
      mode: "paste",
      fileBase64: "",
      fileName: "",
      fileSize: 0,
      submitting: false,
      error: "",
    };
    els.chapterTextInput.value = "";
    els.chapterFileInput.value = "";
    showModalError(els.chapterEditorError, "");
    renderChaptersModal();
    els.chapterEditor.scrollTop = 0;
    window.requestAnimationFrame(() => els.chapterTextInput.focus());
  }

  function chapterEditorIsDirty() {
    const chapters = state.chapters;
    const editor = chapters && chapters.editor;
    if (!editor) return false;
    return Boolean(els.chapterTextInput.value.trim() || editor.fileBase64);
  }

  function closeChapterEditor(force = false) {
    const chapters = state.chapters;
    if (!chapters || !chapters.editor) return false;
    if (chapters.editor.submitting) return false;
    if (
      !force &&
      chapterEditorIsDirty() &&
      !window.confirm("当前编辑的章节正文尚未保存，确定返回章节列表吗？")
    ) {
      return false;
    }
    chapters.editor = null;
    els.chapterTextInput.value = "";
    els.chapterFileInput.value = "";
    showModalError(els.chapterEditorError, "");
    renderChaptersModal();
    window.requestAnimationFrame(() => els.chapterSearch.focus());
    return true;
  }

  function setChapterEditorMode(mode) {
    const chapters = state.chapters;
    if (!chapters || !chapters.editor || chapters.editor.submitting) return;
    if (mode !== "paste" && mode !== "file") return;
    chapters.editor.mode = mode;
    chapters.editor.error = "";
    renderChapterEditorUi();
    if (mode === "paste") {
      window.requestAnimationFrame(() => els.chapterTextInput.focus());
    }
  }

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const separator = result.indexOf(",");
        resolve(separator >= 0 ? result.slice(separator + 1) : result);
      };
      reader.onerror = () => reject(reader.error || new Error("读取文件失败"));
      reader.readAsDataURL(file);
    });
  }

  async function handleChapterFileChange(event) {
    const chapters = state.chapters;
    const editor = chapters && chapters.editor;
    if (!editor || editor.submitting) return;
    const file = event.target.files && event.target.files[0];
    editor.error = "";
    if (!file) {
      editor.fileBase64 = "";
      editor.fileName = "";
      editor.fileSize = 0;
      renderChapterEditorUi();
      return;
    }
    const name = file.name || "";
    const looksTextual =
      /\.txt$/i.test(name) || (file.type || "").toLowerCase().startsWith("text/");
    if (!looksTextual) {
      editor.fileBase64 = "";
      editor.fileName = "";
      editor.fileSize = 0;
      editor.error = "请选择 TXT 文本文件。";
      els.chapterFileInput.value = "";
      renderChapterEditorUi();
      return;
    }
    if (file.size > CHAPTER_FILE_LIMIT) {
      editor.fileBase64 = "";
      editor.fileName = "";
      editor.fileSize = 0;
      editor.error = `文件过大，单个 TXT 文件不能超过 ${formatFileSize(CHAPTER_FILE_LIMIT)}。`;
      els.chapterFileInput.value = "";
      renderChapterEditorUi();
      return;
    }
    if (file.size === 0) {
      editor.fileBase64 = "";
      editor.fileName = "";
      editor.fileSize = 0;
      editor.error = "文件是空的，请重新选择。";
      els.chapterFileInput.value = "";
      renderChapterEditorUi();
      return;
    }
    try {
      const base64 = await fileToBase64(file);
      if (state.chapters !== chapters || chapters.editor !== editor) return;
      editor.fileBase64 = base64;
      editor.fileName = name || "已选择文件";
      editor.fileSize = file.size;
      renderChapterEditorUi();
    } catch (error) {
      if (state.chapters !== chapters || chapters.editor !== editor) return;
      editor.fileBase64 = "";
      editor.fileName = "";
      editor.fileSize = 0;
      editor.error = "读取文件失败，请重新选择 TXT 文件。";
      renderChapterEditorUi();
    }
  }

  async function saveChapterReplacement() {
    const chapters = state.chapters;
    const editor = chapters && chapters.editor;
    if (!chapters || !editor || editor.submitting || !chapters.book) return;
    let payload;
    if (editor.mode === "file") {
      if (!editor.fileBase64) {
        editor.error = "请选择要上传的 TXT 文件，或改为粘贴正文。";
        renderChapterEditorUi();
        return;
      }
      payload = { file_base64: editor.fileBase64 };
    } else {
      const content = els.chapterTextInput.value;
      if (!content.trim()) {
        editor.error = "请粘贴章节正文，或改为上传 TXT 文件。";
        renderChapterEditorUi();
        els.chapterTextInput.focus();
        return;
      }
      if (new TextEncoder().encode(content).length > CHAPTER_FILE_LIMIT) {
        editor.error = `章节内容过大，最多支持 ${formatFileSize(CHAPTER_FILE_LIMIT)}。`;
        renderChapterEditorUi();
        return;
      }
      payload = { content };
    }

    const bookId = chapters.book.id;
    const idx = editor.idx;
    const wasFailed = !editor.crawled;
    const previousStatus = chapters.book.status;
    editor.error = "";
    editor.submitting = true;
    renderChaptersModal();
    try {
      const data = await requestJson(
        `/api/books/${encodeURIComponent(bookId)}/chapters/${idx}/replace`,
        { method: "POST", body: JSON.stringify(payload) }
      );
      if (state.chapters !== chapters) return;
      chapters.editor = null;
      els.chapterTextInput.value = "";
      els.chapterFileInput.value = "";
      showModalError(els.chapterEditorError, "");

      const completedNow =
        data.book && data.book.status === "completed" && previousStatus !== "completed";
      let message = wasFailed
        ? `第 ${formatNumber(idx)} 章已补救，原文 TXT 已重新生成。`
        : `第 ${formatNumber(idx)} 章已替换，原文 TXT 已重新生成。`;
      if (completedNow) {
        message = `第 ${formatNumber(idx)} 章已补救，全部章节已补齐，原文 TXT 已重新生成。`;
      }
      if (data.simplified_invalidated) {
        message += "旧的简体版已清除，需要重新转换。";
      }
      if (data.keyword_filtered) {
        message +=
          Number(data.keyword_replacements || 0) > 0
            ? `已按屏蔽词移除 ${formatNumber(data.keyword_replacements)} 处字符串。`
            : "已按当前屏蔽词列表检查正文，未发现需要移除的字符串。";
      }
      chapters.successNotice = message;
      if (wasFailed && Number(data.failed_count || 0) === 0) {
        chapters.tab = "downloaded";
        chapters.page = 1;
        chapters.query = "";
        els.chapterSearch.value = "";
      }
      await loadChapters(bookId);
      await refreshDashboard();
    } catch (error) {
      if (state.chapters !== chapters) return;
      editor.submitting = false;
      editor.error = error.message || "保存章节失败，请稍后重试。";
      renderChaptersModal();
    }
  }

  function scrollChapterListTop() {
    const scroller = els.chaptersList.querySelector(".chapter-table-wrap");
    if (scroller) scroller.scrollTop = 0;
  }

  function setChapterPage(page) {
    const chapters = state.chapters;
    if (!chapters) return;
    const items = chaptersFiltered();
    const totalPages = Math.max(1, Math.ceil(items.length / CHAPTER_PAGE_SIZE));
    if (!Number.isInteger(page) || page < 1 || page > totalPages) return;
    chapters.page = page;
    chapters.successNotice = "";
    renderChaptersModal();
    scrollChapterListTop();
  }

  function submitChapterJump() {
    const chapters = state.chapters;
    if (!chapters) return;
    const input = $("#chaptersJumpInput", els.chaptersList);
    if (!input) return;
    const items = chaptersFiltered();
    const totalPages = Math.max(1, Math.ceil(items.length / CHAPTER_PAGE_SIZE));
    const value = Number.parseInt(input.value, 10);
    if (!Number.isFinite(value) || value < 1 || value > totalPages) {
      showToast(`请输入 1 到 ${totalPages} 之间的页码。`, {
        type: "warning",
        title: "页码无效",
      });
      input.focus();
      return;
    }
    if (value === chapters.page) return;
    setChapterPage(value);
  }

  function handleChaptersClick(event) {
    const chapters = state.chapters;
    if (!chapters) return;
    const tabButton = event.target.closest("[data-chapters-tab]");
    if (tabButton) {
      const tab = tabButton.dataset.chaptersTab;
      if (!chapters.loading && tab !== chapters.tab && (tab === "failed" || tab === "downloaded")) {
        chapters.tab = tab;
        chapters.page = 1;
        chapters.query = "";
        chapters.successNotice = "";
        els.chapterSearch.value = "";
        renderChaptersModal();
        scrollChapterListTop();
      }
      return;
    }
    const pageButton = event.target.closest("[data-chapters-page]");
    if (pageButton) {
      const page = Number(pageButton.dataset.chaptersPage);
      if (Number.isInteger(page)) setChapterPage(page);
      return;
    }
    if (event.target.closest("#chaptersJumpBtn")) {
      submitChapterJump();
      return;
    }
    if (event.target.closest("[data-chapters-retry]")) {
      if (chapters.book) loadChapters(chapters.book.id);
      return;
    }
    const modeButton = event.target.closest("[data-chapter-mode]");
    if (modeButton) {
      setChapterEditorMode(modeButton.dataset.chapterMode);
      return;
    }
    const editButton = event.target.closest("[data-chapter-edit]");
    if (editButton) {
      if (editButton.disabled) return;
      openChapterEditor(Number(editButton.dataset.chapterEdit));
      return;
    }
    if (event.target.closest("#chapterEditorCancelBtn")) {
      closeChapterEditor();
      return;
    }
    if (event.target.closest("#chapterEditorSaveBtn")) {
      saveChapterReplacement();
    }
  }

  function handleChaptersInput(event) {
    const chapters = state.chapters;
    if (!chapters) return;
    if (event.target.id === "chapterSearch") {
      chapters.query = event.target.value;
      chapters.page = 1;
      renderChapterList();
      scrollChapterListTop();
      return;
    }
    if (event.target === els.chapterTextInput && chapters.editor && chapters.editor.error) {
      chapters.editor.error = "";
      showModalError(els.chapterEditorError, "");
    }
  }

  function handleChaptersChange(event) {
    if (event.target.id === "chapterFileInput") {
      handleChapterFileChange(event);
    }
  }

  function handleChaptersKeydown(event) {
    if (event.key === "Enter" && event.target && event.target.id === "chaptersJumpInput") {
      event.preventDefault();
      submitChapterJump();
    }
  }

  // ------------------------------------------------------------------ 屏蔽关键词
  function applyKeywordStatus(data) {
    const keywords = state.keywords;
    if (!keywords || !data) return;
    keywords.keywords = Array.isArray(data.keywords) ? data.keywords : [];
    keywords.downloadEnabled = Boolean(data.download_enabled);
    keywords.appliedBooks = Number(data.applied_books || 0);
    keywords.appliedChapters = Number(data.applied_chapters || 0);
    keywords.loaded = true;
  }

  function keywordControlsBusy(keywords) {
    return Boolean(keywords.loading || keywords.busy || keywords.applying);
  }

  function keywordActionError(error, fallback) {
    const message = error && error.message ? error.message : fallback;
    if (error && error.status === 404 && message.includes("页面不存在")) {
      return "后台服务仍在运行旧版本，请先重启服务，再使用屏蔽词功能。";
    }
    return message;
  }

  function keywordApplySummary(data) {
    const processedBooks = Number(data.processed_books || 0);
    const processedChapters = Number(data.processed_chapters || 0);
    const changedChapters = Number(data.changed_chapters || 0);
    const simplifiedInvalidated = Number(data.simplified_invalidated || 0);
    const textErrors = Number(data.text_errors || 0);
    const totalBooks = Number(data.applied_books || 0);
    const totalChapters = Number(data.applied_chapters || 0);
    const parts = [];
    if (processedChapters === 0) {
      parts.push("没有发现需要处理的历史章节，已处理过的书籍和章节不会再次替换。");
    } else if (changedChapters === 0) {
      parts.push(
        `本次处理了 ${formatNumber(processedBooks)} 本书、${formatNumber(processedChapters)} 个章节，正文中没有匹配到需要移除的字符串。`
      );
    } else {
      parts.push(
        `本次处理了 ${formatNumber(processedBooks)} 本书、${formatNumber(processedChapters)} 个章节，实际修改了 ${formatNumber(changedChapters)} 个章节的正文。`
      );
    }
    parts.push(
      `累计已应用 ${formatNumber(totalBooks)} 本书、${formatNumber(totalChapters)} 个章节。`
    );
    if (simplifiedInvalidated > 0) {
      parts.push(`已清除 ${formatNumber(simplifiedInvalidated)} 本旧简体版。`);
    }
    if (textErrors > 0) {
      parts.push(
        `有 ${formatNumber(textErrors)} 本书的原文 TXT 重新生成失败，请重新下载生成。`
      );
    }
    return parts.join(" ");
  }

  function renderKeywordModal() {
    const keywords = state.keywords;
    if (!keywords) return;
    const busy = keywordControlsBusy(keywords);
    const removable = keywords.keywords.length > 0 && !busy;
    els.keywordDownloadToggle.checked = keywords.downloadEnabled;
    els.keywordDownloadToggle.disabled = busy;
    els.keywordInput.disabled = keywords.busy || keywords.applying;
    els.keywordAddBtn.disabled = busy;
    els.keywordApplyBtn.disabled = busy || keywords.keywords.length === 0;
    els.keywordApplyBtn.innerHTML = keywords.applying
      ? `${icon("loader", "spin")}<span>正在套用…</span>`
      : "套用到历史书籍";
    els.keywordCount.textContent = `${formatNumber(keywords.keywords.length)} 个`;
    els.keywordApplyStats.textContent = keywords.loaded
      ? `已应用书籍 ${formatNumber(keywords.appliedBooks)} 本 · 已处理章节 ${formatNumber(keywords.appliedChapters)} 章`
      : keywords.loading
        ? "正在读取应用记录…"
        : "";

    if (keywords.keywords.length === 0) {
      els.keywordList.innerHTML = `<div class="keyword-empty">${
        keywords.loading
          ? "正在读取关键词列表…"
          : keywords.error
            ? "关键词列表未加载。"
            : "还没有屏蔽关键词。"
      }</div>`;
    } else {
      els.keywordList.innerHTML = keywords.keywords
        .map(
          (item) => `
            <div class="keyword-item" role="listitem">
              <span class="keyword-word">${escapeHtml(item.keyword)}</span>
              <button
                type="button"
                class="icon-btn is-danger keyword-remove"
                data-keyword-delete="${Number(item.id)}"
                aria-label="删除关键词 ${escapeHtml(item.keyword)}"
                ${removable ? "" : "disabled"}
              >
                ${icon("x")}
              </button>
            </div>
          `
        )
        .join("");
    }

    showModalError(els.keywordError, keywords.error || "");
    els.keywordApplyResult.textContent = keywords.applyResult || "";
    els.keywordApplyResult.hidden = !keywords.applyResult;
    els.keywordApplyResult.classList.toggle(
      "is-warning",
      Boolean(keywords.applyWarning)
    );
  }

  function openKeywordModal() {
    if (!els.keywordModal.hidden) return;
    state.keywords = createEmptyKeywordState();
    state.keywords.loading = true;
    els.keywordInput.value = "";
    renderKeywordModal();
    openModal(els.keywordModal, els.keywordInput);
    loadKeywords();
  }

  async function loadKeywords() {
    const keywords = state.keywords;
    if (!keywords) return;
    const token = ++keywords.requestId;
    keywords.loading = true;
    keywords.error = "";
    renderKeywordModal();
    try {
      const data = await requestJson("/api/keywords");
      if (
        state.keywords !== keywords ||
        token !== keywords.requestId ||
        els.keywordModal.hidden
      ) {
        return;
      }
      keywords.loading = false;
      applyKeywordStatus(data);
      renderKeywordModal();
    } catch (error) {
      if (
        state.keywords !== keywords ||
        token !== keywords.requestId ||
        els.keywordModal.hidden
      ) {
        return;
      }
      keywords.loading = false;
      keywords.error = keywordActionError(error, "加载屏蔽词失败。");
      renderKeywordModal();
    }
  }

  function beginKeywordMutation() {
    const keywords = state.keywords;
    if (!keywords) return;
    keywords.requestId += 1;
    keywords.loading = false;
    keywords.busy = true;
    keywords.error = "";
    renderKeywordModal();
  }

  async function submitKeywordForm(event) {
    event.preventDefault();
    const keywords = state.keywords;
    if (!keywords || keywordControlsBusy(keywords)) return;
    const keyword = els.keywordInput.value.trim();
    if (!keyword) {
      keywords.error = "请输入要屏蔽的关键词或字符串。";
      renderKeywordModal();
      els.keywordInput.focus();
      return;
    }
    beginKeywordMutation();
    try {
      const data = await requestJson("/api/keywords", {
        method: "POST",
        body: JSON.stringify({ keyword }),
      });
      if (state.keywords !== keywords || els.keywordModal.hidden) return;
      keywords.busy = false;
      keywords.error = "";
      applyKeywordStatus(data);
      els.keywordInput.value = "";
      renderKeywordModal();
      showToast("已添加屏蔽词。", { type: "success", title: "已添加" });
      els.keywordInput.focus();
    } catch (error) {
      if (state.keywords !== keywords) return;
      keywords.busy = false;
      keywords.error = keywordActionError(error, "添加关键词失败。");
      renderKeywordModal();
    }
  }

  async function deleteKeyword(keywordId) {
    const keywords = state.keywords;
    if (!keywords || keywordControlsBusy(keywords)) return;
    const target = keywords.keywords.find(
      (item) => Number(item.id) === Number(keywordId)
    );
    if (!target) return;
    beginKeywordMutation();
    try {
      const data = await requestJson(`/api/keywords/${Number(keywordId)}`, {
        method: "DELETE",
      });
      if (state.keywords !== keywords || els.keywordModal.hidden) return;
      keywords.busy = false;
      applyKeywordStatus(data);
      renderKeywordModal();
      showToast(`已删除屏蔽词「${target.keyword}」。`, {
        type: "success",
        title: "已删除",
      });
    } catch (error) {
      if (state.keywords !== keywords) return;
      keywords.busy = false;
      keywords.error = keywordActionError(error, "删除关键词失败。");
      renderKeywordModal();
    }
  }

  async function toggleKeywordDownload() {
    const keywords = state.keywords;
    if (!keywords) return;
    if (keywordControlsBusy(keywords)) {
      els.keywordDownloadToggle.checked = keywords.downloadEnabled;
      return;
    }
    const previous = keywords.downloadEnabled;
    const enabled = Boolean(els.keywordDownloadToggle.checked);
    keywords.downloadEnabled = enabled;
    beginKeywordMutation();
    try {
      const data = await requestJson("/api/keywords/settings", {
        method: "POST",
        body: JSON.stringify({ download_enabled: enabled }),
      });
      if (state.keywords !== keywords || els.keywordModal.hidden) return;
      keywords.busy = false;
      applyKeywordStatus(data);
      renderKeywordModal();
      showToast(
        enabled ? "新下载的章节会自动应用屏蔽词。" : "已关闭新下载章节的自动应用。",
        { type: "success", title: enabled ? "自动应用已开启" : "自动应用已关闭" }
      );
    } catch (error) {
      if (state.keywords !== keywords) return;
      keywords.busy = false;
      keywords.downloadEnabled = previous;
      keywords.error = keywordActionError(error, "保存开关失败。");
      renderKeywordModal();
    }
  }

  async function applyKeywordsToHistory() {
    const keywords = state.keywords;
    if (!keywords || keywordControlsBusy(keywords)) return;
    if (keywords.keywords.length === 0) {
      keywords.error = "请先添加要屏蔽的关键词。";
      renderKeywordModal();
      return;
    }
    if (
      !window.confirm(
        "将把当前关键词从历史书籍尚未处理的章节正文中移除，并重新生成原文 TXT；已经处理过的书籍和章节会跳过。是否继续？"
      )
    ) {
      return;
    }
    keywords.requestId += 1;
    keywords.loading = false;
    keywords.applying = true;
    keywords.error = "";
    keywords.applyResult = "";
    keywords.applyWarning = false;
    renderKeywordModal();
    try {
      const data = await requestJson("/api/keywords/apply", {
        method: "POST",
      });
      if (state.keywords !== keywords || els.keywordModal.hidden) return;
      keywords.applying = false;
      applyKeywordStatus(data);
      const processedChapters = Number(data.processed_chapters || 0);
      const textErrors = Number(data.text_errors || 0);
      keywords.applyResult = keywordApplySummary(data);
      keywords.applyWarning = textErrors > 0;
      renderKeywordModal();
      showToast(
        processedChapters > 0
          ? `处理了 ${formatNumber(processedChapters)} 个历史章节。`
          : "没有发现需要处理的历史章节。",
        {
          type: textErrors > 0 ? "warning" : processedChapters > 0 ? "success" : "info",
          title: "历史书籍套用完成",
        }
      );
      await refreshDashboard();
    } catch (error) {
      if (state.keywords !== keywords) return;
      keywords.applying = false;
      keywords.error = keywordActionError(error, "套用历史书籍失败。");
      renderKeywordModal();
      showToast(keywords.error || "套用历史书籍失败。", {
        type: "error",
        title: "套用失败",
        timeout: 6500,
      });
    }
  }

  // ------------------------------------------------------------------ 删除确认
  function setConfirmBusy(busy) {
    if (!state.confirm) return;
    state.confirm.busy = busy;
    els.confirmCancelBtn.disabled = busy;
    $$("[data-close-modal]", els.confirmModal).forEach((button) => {
      button.disabled = busy;
    });
    els.confirmDeleteBtn.disabled = busy;
    els.confirmDeleteBtn.innerHTML = busy
      ? `${icon("loader", "spin")}<span>正在删除…</span>`
      : `${icon("trash")}<span>删除</span>`;
  }

  function openConfirmModal(book) {
    state.confirm = { book, busy: false };
    els.confirmBookTitle.textContent = book.title;
    showModalError(els.confirmError, "");
    setConfirmBusy(false);
    openModal(els.confirmModal, els.confirmCancelBtn);
  }

  async function confirmDelete() {
    if (!state.confirm || state.confirm.busy) return;
    const book = state.confirm.book;
    showModalError(els.confirmError, "");
    setConfirmBusy(true);
    try {
      await requestJson(`/api/books/${encodeURIComponent(book.id)}`, { method: "DELETE" });
      closeModal("confirmModal", true);
      showToast(`《${book.title}》已从书库删除。`, { type: "success", title: "已删除" });
      await refreshDashboard();
    } catch (error) {
      setConfirmBusy(false);
      showModalError(els.confirmError, error.message || "删除失败，请稍后重试。");
    }
  }

  // ------------------------------------------------------------------ 书籍操作
  function parseDispositionFilename(header) {
    if (!header) return "";
    const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(header);
    if (utf8 && utf8[1]) {
      try {
        return decodeURIComponent(utf8[1]);
      } catch (error) {
        // 忽略解码失败，继续尝试普通 filename。
      }
    }
    const quoted = /filename="([^"]+)"/i.exec(header);
    if (quoted && quoted[1]) return quoted[1];
    const plain = /filename=([^;]+)/i.exec(header);
    return plain && plain[1] ? plain[1].trim() : "";
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    anchor.style.display = "none";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1500);
  }

  async function downloadBook(book, format) {
    let response;
    try {
      response = await fetch(
        `/api/books/${encodeURIComponent(book.id)}/download?format=${encodeURIComponent(format)}`,
        { cache: "no-store" }
      );
    } catch (error) {
      throw new ApiRequestError("无法连接后台服务，下载失败。", 0);
    }
    if (!response.ok) {
      let message = `下载失败（HTTP ${response.status}）`;
      try {
        const payload = await response.json();
        if (payload && payload.error) message = payload.error;
      } catch (error) {
        // 保持默认错误提示。
      }
      throw new ApiRequestError(message, response.status);
    }
    const blob = await response.blob();
    const fallback = format === "simplified" ? `${book.title}_简体.txt` : `${book.title}.txt`;
    const filename = parseDispositionFilename(response.headers.get("Content-Disposition")) || fallback;
    triggerBlobDownload(blob, filename);
  }

  function setActionBusy(key, busy) {
    if (busy) state.actionBusy.add(key);
    else state.actionBusy.delete(key);
    renderBooks();
  }

  async function handleBookAction(action, book) {
    const key = `${book.id}:${action}`;
    if (state.actionBusy.has(key)) return;

    if (action === "delete") {
      openConfirmModal(book);
      return;
    }

    if (action === "chapters") {
      const current = state.books.find((item) => item.id === book.id) || book;
      openChaptersModal(current);
      return;
    }

    const resumeLabel = book.status === "completed" ? "检查更新" : "继续爬取";
    setActionBusy(key, true);
    try {
      if (action === "download-original" || action === "download-simplified") {
        await downloadBook(book, action === "download-simplified" ? "simplified" : "original");
        return;
      }

      if (action === "convert" || action === "reconvert") {
        await requestJson(`/api/books/${encodeURIComponent(book.id)}/simplify`, {
          method: "POST",
          body: JSON.stringify({ force: action === "reconvert" }),
        });
        showToast(
          action === "reconvert"
            ? "已开始重新转换，完成后会生成新的简体 TXT。"
            : "已开始转换为简体，完成后会自动刷新。",
          { type: "success", title: "转换已开始" }
        );
        await refreshDashboard();
        return;
      }

      if (action === "resume") {
        await requestJson(`/api/books/${encodeURIComponent(book.id)}/resume`, {
          method: "POST",
          body: "{}",
        });
        showToast(
          resumeLabel === "检查更新"
            ? `《${book.title}》已加入检查更新任务，已有章节不会被重新抓取；若没有新章节，书库保持不变。`
            : `《${book.title}》已加入继续爬取任务。`,
          { type: "success", title: resumeLabel }
        );
        await refreshDashboard();
      }
    } catch (error) {
      const title =
        action === "resume"
          ? `无法${resumeLabel}`
          : action.startsWith("download")
            ? "下载失败"
            : "无法开始转换";
      showToast(error.message || "操作失败，请稍后重试。", {
        type: "error",
        title,
        timeout: 6500,
      });
    } finally {
      setActionBusy(key, false);
    }
  }

  // ------------------------------------------------------------------ 请求间隔
  function rateLimitNumber(value) {
    const text = String(value ?? "").trim();
    if (!text) return null;
    const number = Number(text);
    return Number.isFinite(number) ? number : null;
  }

  function normalizeRateLimitDomain(value) {
    let text = String(value || "").trim();
    if (!text) return "";
    text = text.replace(/^\*\./, "");
    if (text.includes("://")) {
      try {
        text = new URL(text).hostname;
      } catch (error) {
        return "";
      }
    } else {
      text = text.split("/")[0].split("?")[0].split("#")[0];
      if (text.includes("@")) text = text.slice(text.lastIndexOf("@") + 1);
      text = text.replace(/:\d+$/, "");
    }
    return text.trim().replace(/\.$/, "").toLowerCase();
  }

  function clearRateLimitError() {
    showModalError(els.rateLimitError, "");
  }

  function renderRateLimitList() {
    const rl = state.rateLimits;
    if (!rl) return;
    if (rl.loading && !rl.loaded) {
      els.rateLimitCount.textContent = "";
      els.rateLimitList.innerHTML = '<div class="rate-limit-loading">正在加载…</div>';
      return;
    }
    els.rateLimitCount.textContent = `${rl.rows.length} 个域名`;
    if (!rl.rows.length) {
      els.rateLimitList.innerHTML =
        '<div class="rate-limit-empty">还没有域名规则，未列出的域名都会使用默认间隔。</div>';
      return;
    }
    const disabled = rl.saving || rl.loading ? " disabled" : "";
    els.rateLimitList.innerHTML = rl.rows
      .map(
        (row, index) => `
          <div class="rate-limit-row" role="listitem">
            <span class="rate-limit-domain">${escapeHtml(row.domain)}${
              row.known ? '<span class="rate-limit-domain-tag">常用</span>' : ""
            }</span>
            <label class="rate-limit-seconds-field">
              <input
                type="number"
                min="0"
                max="86400"
                step="0.1"
                inputmode="decimal"
                value="${escapeHtml(row.seconds)}"
                data-rate-seconds="${index}"
                aria-label="${escapeHtml(row.domain)} 请求间隔（秒）"
                ${disabled}
              >
              <span>秒</span>
            </label>
            ${
              row.known
                ? ""
                : `<button type="button" class="icon-btn is-danger rate-limit-remove" data-rate-remove="${index}" aria-label="删除域名 ${escapeHtml(row.domain)}">${icon("x")}</button>`
            }
          </div>
        `
      )
      .join("");
  }

  function setRateLimitBusy() {
    const rl = state.rateLimits;
    if (!rl) return;
    const busy = rl.loading || rl.saving;
    els.rateLimitDefaultInput.disabled = busy;
    els.rateLimitDomainInput.disabled = busy;
    els.rateLimitAddSeconds.disabled = busy;
    els.rateLimitAddBtn.disabled = busy;
    els.rateLimitSaveBtn.disabled = busy || !rl.loaded;
    els.rateLimitSaveBtn.textContent = rl.saving ? "保存中…" : "保存设置";
    renderRateLimitList();
  }

  function applyRateLimitSettings(data) {
    const rl = state.rateLimits;
    if (!rl || !data) return;
    rl.defaultSeconds = String(
      data.default_seconds === undefined || data.default_seconds === null
        ? 3
        : data.default_seconds
    );
    rl.rows = (Array.isArray(data.domains) ? data.domains : []).map((item) => ({
      domain: String(item.domain || ""),
      seconds: String(item.seconds ?? rl.defaultSeconds),
      known: Boolean(item.known),
    }));
    rl.loaded = true;
    rl.loading = false;
    els.rateLimitDefaultInput.value = rl.defaultSeconds;
  }

  async function loadRateLimits() {
    const rl = state.rateLimits;
    if (!rl) return;
    const token = ++rl.requestId;
    rl.loading = true;
    setRateLimitBusy();
    try {
      const data = await requestJson("/api/request-intervals");
      if (
        state.rateLimits !== rl ||
        token !== rl.requestId ||
        els.rateLimitModal.hidden
      ) {
        return;
      }
      applyRateLimitSettings(data);
      setRateLimitBusy();
    } catch (error) {
      if (
        state.rateLimits !== rl ||
        token !== rl.requestId ||
        els.rateLimitModal.hidden
      ) {
        return;
      }
      rl.loading = false;
      rl.loaded = false;
      setRateLimitBusy();
      showModalError(
        els.rateLimitError,
        error.message || "加载请求间隔设置失败，请稍后重试。"
      );
    }
  }

  function openRateLimitModal() {
    if (!els.rateLimitModal.hidden) return;
    state.rateLimits = createEmptyRateLimitState();
    els.rateLimitDefaultInput.value = state.rateLimits.defaultSeconds;
    els.rateLimitDomainInput.value = "";
    els.rateLimitAddSeconds.value = "";
    clearRateLimitError();
    setRateLimitBusy();
    openModal(els.rateLimitModal, $(".modal-close", els.rateLimitModal));
    loadRateLimits();
  }

  function handleRateLimitDefaultInput() {
    const rl = state.rateLimits;
    if (!rl) return;
    const previous = rateLimitNumber(rl.defaultSeconds);
    const nextText = els.rateLimitDefaultInput.value;
    const nextNumber = rateLimitNumber(nextText);
    rl.defaultSeconds = nextText;
    if (previous !== null && nextNumber !== null) {
      rl.rows.forEach((row, index) => {
        if (rateLimitNumber(row.seconds) === previous) {
          row.seconds = nextText;
          const input = els.rateLimitList.querySelector(
            `[data-rate-seconds="${index}"]`
          );
          if (input) input.value = nextText;
        }
      });
    }
    clearRateLimitError();
  }

  function handleRateLimitRowInput(event) {
    const input = event.target.closest("[data-rate-seconds]");
    if (!input) return;
    const rl = state.rateLimits;
    const index = Number(input.dataset.rateSeconds);
    if (!rl || !Number.isInteger(index) || !rl.rows[index]) return;
    rl.rows[index].seconds = input.value;
    clearRateLimitError();
  }

  function handleRateLimitListClick(event) {
    const button = event.target.closest("[data-rate-remove]");
    if (!button) return;
    const rl = state.rateLimits;
    const index = Number(button.dataset.rateRemove);
    if (!rl || !Number.isInteger(index) || !rl.rows[index]) return;
    rl.rows.splice(index, 1);
    renderRateLimitList();
    clearRateLimitError();
  }

  function addRateLimitDomain(event) {
    event.preventDefault();
    const rl = state.rateLimits;
    if (!rl || rl.loading || rl.saving) return;
    const domain = normalizeRateLimitDomain(els.rateLimitDomainInput.value);
    if (!domain) {
      showModalError(els.rateLimitError, "请输入有效的域名，例如 tw.hjwzw.com。");
      els.rateLimitDomainInput.focus();
      return;
    }
    if (rl.rows.some((row) => row.domain === domain)) {
      showModalError(els.rateLimitError, `域名 ${domain} 已在列表中。`);
      els.rateLimitDomainInput.focus();
      return;
    }
    const rawSeconds = els.rateLimitAddSeconds.value.trim();
    const seconds =
      rawSeconds === ""
        ? rateLimitNumber(rl.defaultSeconds)
        : rateLimitNumber(rawSeconds);
    if (seconds === null || seconds < 0 || seconds > 86400) {
      showModalError(els.rateLimitError, "请输入 0 到 86400 之间的间隔秒数。");
      els.rateLimitAddSeconds.focus();
      return;
    }
    rl.rows.push({ domain, seconds: String(seconds), known: false });
    els.rateLimitDomainInput.value = "";
    els.rateLimitAddSeconds.value = "";
    clearRateLimitError();
    renderRateLimitList();
    els.rateLimitDomainInput.focus();
  }

  function rateLimitValidationError(message, focusTarget) {
    showModalError(els.rateLimitError, message);
    if (focusTarget && typeof focusTarget.focus === "function") focusTarget.focus();
  }

  async function saveRateLimitSettings() {
    const rl = state.rateLimits;
    if (!rl || rl.loading || rl.saving) return;
    const defaultSeconds = rateLimitNumber(rl.defaultSeconds);
    if (defaultSeconds === null || defaultSeconds < 0 || defaultSeconds > 86400) {
      rateLimitValidationError(
        "请输入 0 到 86400 之间的默认间隔秒数。",
        els.rateLimitDefaultInput
      );
      return;
    }
    const overrides = {};
    for (const row of rl.rows) {
      const seconds = rateLimitNumber(row.seconds);
      if (seconds === null || seconds < 0 || seconds > 86400) {
        rateLimitValidationError(
          `请输入 ${row.domain} 的 0 到 86400 之间的间隔秒数。`,
          null
        );
        return;
      }
      if (seconds !== defaultSeconds) overrides[row.domain] = seconds;
    }
    rl.saving = true;
    clearRateLimitError();
    setRateLimitBusy();
    try {
      const data = await requestJson("/api/request-intervals", {
        method: "POST",
        body: JSON.stringify({
          default_seconds: defaultSeconds,
          overrides,
        }),
      });
      if (state.rateLimits !== rl) return;
      rl.saving = false;
      applyRateLimitSettings(data);
      setRateLimitBusy();
      showToast("请求间隔设置已保存，新的请求会立即按此间隔执行。", {
        type: "success",
        title: "请求间隔已保存",
      });
      closeModal("rateLimitModal", true);
    } catch (error) {
      if (state.rateLimits !== rl) return;
      rl.saving = false;
      setRateLimitBusy();
      showModalError(
        els.rateLimitError,
        error.message || "保存请求间隔失败，请稍后重试。"
      );
    }
  }

  // ------------------------------------------------------------------ 事件绑定
  function bindEvents() {
    els.urlForm.addEventListener("submit", handleCrawlFormSubmit);
    els.urlInput.addEventListener("input", () => els.urlField.classList.remove("is-error"));
    els.bookSearchInput.addEventListener("input", () =>
      els.bookSearchField.classList.remove("is-error")
    );
    els.sitePicker.addEventListener("click", (event) => {
      const button = event.target.closest(".site-option");
      if (!button) return;
      setActiveSite(button.dataset.site, { focus: true });
    });

    els.browseNavBtn.addEventListener("click", () => openBrowseModal("category"));
    els.browseHeroBtn.addEventListener("click", () => openBrowseModal("category"));
    els.rankNavBtn.addEventListener("click", () => openBrowseModal("ranking"));
    els.rankHeroBtn.addEventListener("click", () => openBrowseModal("ranking"));
    els.keywordTopBtn.addEventListener("click", openKeywordModal);
    els.rateLimitTopBtn.addEventListener("click", openRateLimitModal);
    els.notificationTopBtn.addEventListener("click", openNotificationModal);
    els.notificationList.addEventListener("click", handleNotificationListClick);
    els.notificationClearBtn.addEventListener("click", clearNotifications);
    els.rateLimitDefaultInput.addEventListener("input", handleRateLimitDefaultInput);
    els.rateLimitList.addEventListener("input", handleRateLimitRowInput);
    els.rateLimitList.addEventListener("click", handleRateLimitListClick);
    els.rateLimitAddForm.addEventListener("submit", addRateLimitDomain);
    els.rateLimitSaveBtn.addEventListener("click", saveRateLimitSettings);
    els.translationEngineSelect.addEventListener("change", changeTranslationProvider);
    els.keywordForm.addEventListener("submit", submitKeywordForm);
    els.keywordDownloadToggle.addEventListener("change", toggleKeywordDownload);
    els.keywordApplyBtn.addEventListener("click", applyKeywordsToHistory);
    els.keywordList.addEventListener("click", (event) => {
      const button = event.target.closest("[data-keyword-delete]");
      if (button) deleteKeyword(button.dataset.keywordDelete);
    });
    els.keywordInput.addEventListener("input", () => {
      if (state.keywords && state.keywords.error) {
        state.keywords.error = "";
        showModalError(els.keywordError, "");
      }
    });

    els.emptyStartBtn.addEventListener("click", () => {
      window.scrollTo({ top: 0, behavior: "smooth" });
      window.setTimeout(() => els.urlInput.focus(), 280);
    });

    els.searchInput.addEventListener("input", () => {
      state.query = els.searchInput.value;
      renderBooks();
    });

    els.clearSearchBtn.addEventListener("click", () => {
      els.searchInput.value = "";
      state.query = "";
      renderBooks();
      els.searchInput.focus();
    });

    els.bookList.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      const card = button.closest(".book-card");
      if (!card) return;
      const book = state.books.find((item) => item.id === card.dataset.id);
      if (book) handleBookAction(button.dataset.action, book);
    });

    els.taskList.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-task-action]");
      if (!button) return;
      const task = state.tasks.find((item) => item.id === button.dataset.taskId);
      if (task) handleTaskAction(button.dataset.taskAction, task);
    });

    $$("[data-close-modal]").forEach((button) => {
      button.addEventListener("click", () => closeModal(button.dataset.closeModal));
    });

    $$(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("click", (event) => {
        if (event.target === backdrop) closeModal(backdrop.id);
      });
    });

    els.rankList.addEventListener("change", (event) => {
      const checkbox = event.target.closest("input[data-rank-check]");
      if (!checkbox || !state.ranking || state.ranking.busy) return;
      if (checkbox.checked) state.ranking.selected.add(checkbox.value);
      else state.ranking.selected.delete(checkbox.value);
      updateRankingSelection();
    });

    els.rankSelectAll.addEventListener("change", () => {
      if (!state.ranking || state.ranking.busy) return;
      const selectAll = els.rankSelectAll.checked;
      state.ranking.selected = new Set(selectAll ? state.ranking.books.map((book) => book.url) : []);
      updateRankingSelection();
    });

    els.rankingSubmitBtn.addEventListener("click", submitRankingSelection);
    els.searchModalForm.addEventListener("submit", (event) => {
      event.preventDefault();
      searchFromModal();
    });
    els.searchModalInput.addEventListener("input", () => {
      els.searchModalField.classList.remove("is-error");
      if (state.search && state.search.error) {
        state.search.error = "";
        showModalError(els.searchError, "");
      }
    });
    els.searchResults.addEventListener("click", handleSearchResultsClick);
    els.browseModal.addEventListener("click", handleBrowseClick);
    els.browseModal.addEventListener("change", handleBrowseChange);
    els.browseModal.addEventListener("keydown", handleBrowseKeydown);
    els.chaptersModal.addEventListener("click", handleChaptersClick);
    els.chaptersModal.addEventListener("input", handleChaptersInput);
    els.chaptersModal.addEventListener("change", handleChaptersChange);
    els.chaptersModal.addEventListener("keydown", handleChaptersKeydown);
    els.confirmCancelBtn.addEventListener("click", () => closeModal("confirmModal"));
    els.confirmDeleteBtn.addEventListener("click", confirmDelete);
    els.stopTaskCancelBtn.addEventListener("click", () => closeModal("stopTaskModal"));
    els.stopTaskConfirmBtn.addEventListener("click", confirmStopTask);

    $$(".nav-item:not(.nav-action)").forEach((item) => {
      item.addEventListener("click", () => {
        $$(".nav-item:not(.nav-action)").forEach((other) => other.classList.remove("is-active"));
        item.classList.add("is-active");
      });
    });

    document.addEventListener("keydown", handleGlobalKeydown);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshDashboard();
    });
  }

  function init() {
    setActiveSite("b111");
    renderNotifications();
    bindEvents();
    refreshDashboard();
  }

  init();
})();
