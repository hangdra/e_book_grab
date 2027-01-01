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
  const SERIAL_STATUS_LABELS = {
    unknown: "连载状态：未知",
    ongoing: "连载状态：连载中",
    completed: "连载状态：已完结",
  };
  const SERIAL_STATUS_SHORT_LABELS = {
    unknown: "未知",
    ongoing: "连载中",
    completed: "已完结",
  };
  const SERIAL_STATUS_OPTIONS = [
    {
      value: "ongoing",
      label: "连载中",
      hint: "还在更新，保留「检查更新」按钮",
    },
    {
      value: "completed",
      label: "已完结",
      hint: "整本已完结，不再显示「检查更新」按钮",
    },
    {
      value: "unknown",
      label: "未知",
      hint: "状态不确定，仍可以检查更新",
    },
  ];

  function serialStatusValue(book) {
    const value = book && book.serial_status;
    return Object.prototype.hasOwnProperty.call(SERIAL_STATUS_LABELS, value)
      ? value
      : "unknown";
  }

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const BROWSE_SELECT_LIMIT = 100;
  const CHAPTER_PAGE_SIZE = 20;
  const CHAPTER_FILE_LIMIT = 2 * 1024 * 1024;
  const UPLOAD_FILE_LIMIT = 50 * 1024 * 1024;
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
      noncompliantCount: 0,
      downloadedCount: 0,
      tab: "failed",
      query: "",
      page: 1,
      loading: false,
      loaded: false,
      error: "",
      successNotice: "",
      editor: null,
      reader: null,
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

  function createEmptySettingsState() {
    return {
      tab: "translation",
      threshold: "1000",
      thresholdLoaded: false,
      thresholdLoading: false,
      thresholdSaving: false,
      thresholdDirty: false,
      thresholdError: "",
      thresholdRequestId: 0,
      preprocessLoaded: false,
      preprocessLoading: false,
      preprocessSaving: false,
      preprocessError: "",
      preprocessScripts: [],
      preprocessSavedScripts: [],
      preprocessFilters: new Set(["title_level_1", "title_level_2", "content"]),
      preprocessDrag: null,
      preprocessRequestId: 0,
      preprocessSelectedBookIds: new Set(),
      preprocessCleaning: false,
      preprocessCleanError: "",
    };
  }

  function createEmptySearchState() {
    return {
      site: "",
      query: "",
      books: [],
      loading: false,
      loadingMore: false,
      loaded: false,
      error: "",
      queued: new Set(),
      downloading: new Set(),
      page: 1,
      totalPages: 1,
      hasNext: false,
      requestId: 0,
    };
  }

  const SEARCH_SITES = {
    hjwzw: {
      name: "黄金屋中文网",
      placeholder: "输入书名搜索，例如：英雄志",
      hint: "输入书名搜索，点击搜索结果中的「下载」开始采集",
    },
    ixdzs: {
      name: "爱下电子书",
      placeholder: "输入书名或作者搜索，例如：凤歌",
      hint: "输入书名或作者搜索，点击搜索结果中的「下载」下载 TXT 并加入书库",
    },
  };
  const URL_SITE_HINTS = {
    b111: "支持作品详情页和章节目录页",
    kanunu: "粘贴努努书坊的作品目录页链接，例如 https://www.kanunu8.com/book4/9332/index.html",
  };

  function isSearchSite(site) {
    return Object.prototype.hasOwnProperty.call(SEARCH_SITES, site);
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
    searchKicker: $("#searchKicker"),
    searchSummary: $("#searchSummary"),
    searchResults: $("#searchResults"),
    searchError: $("#searchError"),
    searchMoreBtn: $("#searchMoreBtn"),
    searchMoreLabel: $("#searchMoreLabel"),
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
    emptyUploadBtn: $("#emptyUploadBtn"),
    uploadBookBtn: $("#uploadBookBtn"),
    uploadModal: $("#uploadModal"),
    uploadForm: $("#uploadForm"),
    uploadFileInput: $("#uploadFileInput"),
    uploadFileNote: $("#uploadFileNote"),
    uploadTitleInput: $("#uploadTitleInput"),
    uploadAuthorInput: $("#uploadAuthorInput"),
    uploadError: $("#uploadError"),
    uploadSubmitBtn: $("#uploadSubmitBtn"),
    uploadSubmitLabel: $("#uploadSubmitLabel"),
    uploadCancelBtn: $("#uploadCancelBtn"),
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
    chapterNoncompliantTab: $("#chapterNoncompliantTab"),
    chapterDownloadedTab: $("#chapterDownloadedTab"),
    chapterFailedCount: $("#chapterFailedCount"),
    chapterNoncompliantCount: $("#chapterNoncompliantCount"),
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
    chapterReader: $("#chapterReader"),
    chapterReaderKicker: $("#chapterReaderKicker"),
    chapterReaderVolume: $("#chapterReaderVolume"),
    chapterReaderVolumeInput: $("#chapterReaderVolumeInput"),
    chapterReaderTitle: $("#chapterReaderTitle"),
    chapterReaderTitleInput: $("#chapterReaderTitleInput"),
    chaptersHeadDivider: $("#chaptersHeadDivider"),
    chaptersHeadVolumeDivider: $("#chaptersHeadVolumeDivider"),
    chapterReaderMeta: $("#chapterReaderMeta"),
    chapterReaderVersionTag: $("#chapterReaderVersionTag"),
    chapterReaderVersionBtn: $("#chapterReaderVersionBtn"),
    chapterReaderEditBtn: $("#chapterReaderEditBtn"),
    chapterReaderSaveBtn: $("#chapterReaderSaveBtn"),
    chapterReaderUndoBtn: $("#chapterReaderUndoBtn"),
    chapterReaderNotice: $("#chapterReaderNotice"),
    chapterReaderError: $("#chapterReaderError"),
    chapterReaderPane: $("#chapterReaderPane"),
    chapterReaderPrevBtn: $("#chapterReaderPrevBtn"),
    chapterReaderNextBtn: $("#chapterReaderNextBtn"),
    chapterReaderBackBtn: $("#chapterReaderBackBtn"),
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
    rateLimitDefaultInput: $("#rateLimitDefaultInput"),
    rateLimitCount: $("#rateLimitCount"),
    rateLimitList: $("#rateLimitList"),
    rateLimitAddForm: $("#rateLimitAddForm"),
    rateLimitDomainInput: $("#rateLimitDomainInput"),
    rateLimitAddSeconds: $("#rateLimitAddSeconds"),
    rateLimitAddBtn: $("#rateLimitAddBtn"),
    rateLimitError: $("#rateLimitError"),
    rateLimitSaveBtn: $("#rateLimitSaveBtn"),
    settingsTopBtn: $("#settingsTopBtn"),
    settingsModal: $("#settingsModal"),
    chapterThresholdForm: $("#chapterThresholdForm"),
    chapterThresholdInput: $("#chapterThresholdInput"),
    chapterThresholdSaveBtn: $("#chapterThresholdSaveBtn"),
    chapterThresholdError: $("#chapterThresholdError"),
    preprocessAllList: $("#preprocessAllList"),
    preprocessOrderList: $("#preprocessOrderList"),
    preprocessAllEmpty: $("#preprocessAllEmpty"),
    preprocessOrderEmpty: $("#preprocessOrderEmpty"),
    preprocessFilterTags: $("#preprocessFilterTags"),
    preprocessAllCount: $("#preprocessAllCount"),
    preprocessOrderCount: $("#preprocessOrderCount"),
    preprocessError: $("#preprocessError"),
    preprocessStatus: $("#preprocessStatus"),
    preprocessReloadBtn: $("#preprocessReloadBtn"),
    preprocessBookList: $("#preprocessBookList"),
    preprocessBookEmpty: $("#preprocessBookEmpty"),
    preprocessBookCount: $("#preprocessBookCount"),
    preprocessSelectAllBooks: $("#preprocessSelectAllBooks"),
    preprocessCleanBtn: $("#preprocessCleanBtn"),
    preprocessCleanError: $("#preprocessCleanError"),
    preprocessCleanHint: $("#preprocessCleanHint"),
    chapterDeleteModal: $("#chapterDeleteModal"),
    chapterDeleteIndex: $("#chapterDeleteIndex"),
    chapterDeleteName: $("#chapterDeleteName"),
    chapterDeleteError: $("#chapterDeleteError"),
    chapterDeleteCancelBtn: $("#chapterDeleteCancelBtn"),
    chapterDeleteConfirmBtn: $("#chapterDeleteConfirmBtn"),
    chapterDeleteConfirmLabel: $("#chapterDeleteConfirmLabel"),
    chapterInsertModal: $("#chapterInsertModal"),
    chapterInsertAnchor: $("#chapterInsertAnchor"),
    chapterInsertText: $("#chapterInsertText"),
    chapterInsertError: $("#chapterInsertError"),
    chapterInsertCancelBtn: $("#chapterInsertCancelBtn"),
    chapterInsertConfirmBtn: $("#chapterInsertConfirmBtn"),
    chapterInsertConfirmLabel: $("#chapterInsertConfirmLabel"),
    confirmModal: $("#confirmModal"),
    confirmBookTitle: $("#confirmBookTitle"),
    confirmError: $("#confirmError"),
    confirmCancelBtn: $("#confirmCancelBtn"),
    confirmDeleteBtn: $("#confirmDeleteBtn"),
    stopTaskModal: $("#stopTaskModal"),
    stopTaskTitle: $("#stopTaskTitle"),
    stopTaskDetail: $("#stopTaskDetail"),
    stopTaskError: $("#stopTaskError"),
    stopTaskCancelBtn: $("#stopTaskCancelBtn"),
    stopTaskConfirmBtn: $("#stopTaskConfirmBtn"),
    switchEngineModal: $("#switchEngineModal"),
    switchEngineDesc: $("#switchEngineDesc"),
    switchEngineList: $("#switchEngineList"),
    switchEngineError: $("#switchEngineError"),
    bookInfoModal: $("#bookInfoModal"),
    bookInfoTitle: $("#bookInfoTitle"),
    bookInfoAuthor: $("#bookInfoAuthor"),
    bookInfoPublishedAt: $("#bookInfoPublishedAt"),
    bookInfoIntro: $("#bookInfoIntro"),
    bookInfoSource: $("#bookInfoSource"),
    bookInfoCrawledAt: $("#bookInfoCrawledAt"),
    bookInfoChapters: $("#bookInfoChapters"),
    serialStatusModal: $("#serialStatusModal"),
    serialStatusTitle: $("#serialStatusTitle"),
    serialStatusDesc: $("#serialStatusDesc"),
    serialStatusOptions: $("#serialStatusOptions"),
    serialStatusError: $("#serialStatusError"),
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
    settings: createEmptySettingsState(),
    chapterDelete: null,
    chapterInsert: null,
    upload: null,
    translation: {
      defaultProvider: "baidu",
      providers: [],
      saving: false,
      loaded: false,
    },
    confirm: null,
    stopTask: null,
    switchEngine: null,
    serialStatus: null,
    taskBusy: new Set(),
    actionBusy: new Set(),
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

  // ------------------------------------------------------------------ 局部更新
  // 轮询刷新时不能把整段列表用 innerHTML 重写：旧节点被换掉后，浏览器里
  // 正在框选的文字会立刻取消，悬浮中的卡片也会重新播放过渡动画。这里
  // 复用原来的节点，只同步真正变化的属性，文本则用 replaceData 做最小
  // 改动，选区中未变化的文字（以及按钮焦点）都会保留。
  const patchedElementHtml = new WeakMap();

  function updateTextNode(node, value) {
    const current = node.nodeValue || "";
    const next = value == null ? "" : String(value);
    if (current === next) return;
    let start = 0;
    const shared = Math.min(current.length, next.length);
    while (start < shared && current.charCodeAt(start) === next.charCodeAt(start)) start += 1;
    let oldEnd = current.length;
    let newEnd = next.length;
    while (
      oldEnd > start &&
      newEnd > start &&
      current.charCodeAt(oldEnd - 1) === next.charCodeAt(newEnd - 1)
    ) {
      oldEnd -= 1;
      newEnd -= 1;
    }
    node.replaceData(start, oldEnd - start, next.slice(start, newEnd));
  }

  function setElementText(element, value) {
    if (!element) return;
    const text = value == null ? "" : String(value);
    if (element.textContent === text) return;
    if (element.childNodes.length === 1 && element.firstChild.nodeType === 3) {
      updateTextNode(element.firstChild, text);
    } else {
      element.textContent = text;
    }
  }

  function canMorphNode(current, next) {
    if (current.nodeType !== next.nodeType) return false;
    if (current.nodeType === 3) return true;
    if (current.nodeType !== 1) return current.nodeName === next.nodeName;
    if (current.nodeName !== next.nodeName) return false;
    const currentAction = current.dataset.taskAction || current.dataset.action || "";
    const nextAction = next.dataset.taskAction || next.dataset.action || "";
    if (currentAction || nextAction) return currentAction === nextAction;
    return (current.getAttribute("class") || "") === (next.getAttribute("class") || "");
  }

  function syncElementAttributes(current, next) {
    for (let index = current.attributes.length - 1; index >= 0; index -= 1) {
      const name = current.attributes[index].name;
      if (!next.hasAttribute(name)) current.removeAttribute(name);
    }
    for (const attribute of Array.from(next.attributes)) {
      if (current.getAttribute(attribute.name) !== attribute.value) {
        current.setAttribute(attribute.name, attribute.value);
      }
    }
  }

  function morphNode(current, next) {
    if (current.nodeType === 3) {
      updateTextNode(current, next.nodeValue);
      return current;
    }
    if (current.nodeType !== 1 || current.nodeName !== next.nodeName) return next;
    syncElementAttributes(current, next);
    morphChildren(current, next);
    return current;
  }

  function morphChildren(currentParent, nextParent) {
    let cursor = currentParent.firstChild;
    for (const nextChild of Array.from(nextParent.childNodes)) {
      let match = null;
      for (let candidate = cursor; candidate; candidate = candidate.nextSibling) {
        if (canMorphNode(candidate, nextChild)) {
          match = candidate;
          break;
        }
      }
      if (!match) {
        currentParent.insertBefore(nextChild, cursor);
        continue;
      }
      if (match !== cursor) currentParent.insertBefore(match, cursor);
      morphNode(match, nextChild);
      cursor = match.nextSibling;
    }
    while (cursor) {
      const following = cursor.nextSibling;
      currentParent.removeChild(cursor);
      cursor = following;
    }
  }

  function createElementFromHtml(html) {
    const template = document.createElement("template");
    template.innerHTML = html;
    const element = template.content.firstElementChild;
    if (element) patchedElementHtml.set(element, html);
    return element;
  }

  function patchElementHtml(element, html) {
    if (!element) return null;
    if (patchedElementHtml.get(element) === html) return element;
    const template = document.createElement("template");
    template.innerHTML = html;
    const next = template.content.firstElementChild;
    if (!next) return element;
    if (element.nodeName !== next.nodeName) {
      element.replaceWith(next);
      patchedElementHtml.set(next, html);
      return next;
    }
    morphNode(element, next);
    patchedElementHtml.set(element, html);
    return element;
  }

  function captureSelection() {
    const selection = window.getSelection ? window.getSelection() : null;
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) return null;
    return {
      anchorNode: selection.anchorNode,
      anchorOffset: selection.anchorOffset,
      focusNode: selection.focusNode,
      focusOffset: selection.focusOffset,
    };
  }

  function selectionNodeLength(node) {
    if (!node) return 0;
    return node.nodeType === 3 ? node.nodeValue.length : node.childNodes.length;
  }

  function restoreSelection(snapshot) {
    if (!snapshot) return;
    const selection = window.getSelection ? window.getSelection() : null;
    if (!selection || (selection.rangeCount > 0 && !selection.isCollapsed)) return;
    const { anchorNode, focusNode } = snapshot;
    if (!anchorNode || !focusNode || !anchorNode.isConnected || !focusNode.isConnected) return;
    try {
      selection.setBaseAndExtent(
        anchorNode,
        Math.min(snapshot.anchorOffset, selectionNodeLength(anchorNode)),
        focusNode,
        Math.min(snapshot.focusOffset, selectionNodeLength(focusNode))
      );
    } catch (error) {
      // 选区在节点被移除后不再可恢复，保持浏览器默认行为即可。
    }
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

  function formatDateTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    const pad = (number) => String(number).padStart(2, "0");
    return (
      `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
      ` ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
    );
  }

  function formatEtaLabel(seconds) {
    if (seconds === null || seconds === undefined) return "";
    const total = Number(seconds);
    if (!Number.isFinite(total) || total < 0) return "";
    if (total < 60) return "预计剩余不到 1 分钟";
    const minutes = Math.round(total / 60);
    if (minutes < 60) return `预计剩余 ${minutes} 分钟`;
    const hours = Math.floor(minutes / 60);
    const restMinutes = minutes % 60;
    if (hours < 24) {
      return restMinutes
        ? `预计剩余 ${hours} 小时 ${restMinutes} 分钟`
        : `预计剩余 ${hours} 小时`;
    }
    const days = Math.floor(hours / 24);
    const restHours = hours % 24;
    return restHours
      ? `预计剩余 ${days} 天 ${restHours} 小时`
      : `预计剩余 ${days} 天`;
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

    const previousIdentity=JSON.stringify(state.books.map(b=>[b.work_id||b.id,b.book_md5||null,b.revision||null]));
    const nextIdentity=JSON.stringify(nextBooks.map(b=>[b.work_id||b.id,b.book_md5||null,b.revision||null]));
    state.books = nextBooks;
    if(!firstLoad && previousIdentity!==nextIdentity){
      window.notifyBookCatalogChanged?.();
      window.dispatchEvent(new CustomEvent("local-book-catalog-refresh"));
    }
    state.tasks = nextTasks;
    state.stats = data.stats || {};
    if (data.translation) applyTranslationSettings(data.translation);
    if (data.chapter_settings) applyChapterSettings(data.chapter_settings);
    state.loaded = true;
    if(libraryFocus)libraryFocus.fresh=true;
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
    const selection = captureSelection();
    try {
      renderStats();
      renderTasks();
      renderBooks();
      if (
        state.settings &&
        els.settingsModal &&
        !els.settingsModal.hidden &&
        state.settings.tab === "preprocess"
      ) {
        renderPreprocessBookList();
      }
    } finally {
      // 选中的整段文字被更新时浏览器可能把选区折叠；只要原节点还在，
      // 就把它放回原来的位置，仍在框选时不要把选区弄丢。
      restoreSelection(selection);
    }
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

  function translationProviderLabel(providerId) {
    if (!providerId) return "";
    const providers =
      (state.translation && state.translation.providers) || [];
    const found = providers.find((provider) => provider.id === providerId);
    if (found) return found.label;
    if (els.translationEngineSelect) {
      const option = Array.from(els.translationEngineSelect.options).find(
        (item) => item.value === providerId
      );
      if (option) return option.textContent;
    }
    return String(providerId);
  }

  function bookSimplifiedProvider(book) {
    if (!book) return "";
    return (
      book.simplified_provider ||
      (state.translation && state.translation.defaultProvider) ||
      ""
    );
  }

  function otherTranslationProviders(providerId) {
    const providers =
      (state.translation && state.translation.providers) || [];
    return providers.filter((provider) => provider.id !== providerId);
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
      renderBooks();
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

  // ------------------------------------------------------------------ 设置弹窗
  const SETTINGS_TABS = new Set([
    "translation",
    "rate",
    "keywords",
    "chapter",
    "preprocess",
    "predict",
    "replace",
  ]);

  function applyChapterSettings(data, { force = false } = {}) {
    const settings = state.settings;
    if (!settings || !data) return;
    const value = Number(data.noncompliant_word_threshold);
    if (!Number.isInteger(value) || value <= 0) return;
    settings.threshold = String(value);
    settings.thresholdLoaded = true;
    if (
      (force || !settings.thresholdDirty) &&
      els.chapterThresholdInput &&
      document.activeElement !== els.chapterThresholdInput
    ) {
      els.chapterThresholdInput.value = settings.threshold;
    }
  }

  function renderChapterSettingsState() {
    const settings = state.settings;
    if (!settings) return;
    const busy = settings.thresholdLoading || settings.thresholdSaving;
    els.chapterThresholdInput.disabled = busy;
    els.chapterThresholdSaveBtn.disabled = busy || !settings.thresholdLoaded;
    els.chapterThresholdSaveBtn.textContent = settings.thresholdSaving
      ? "保存中…"
      : "保存";
    showModalError(els.chapterThresholdError, settings.thresholdError || "");
  }

  async function loadChapterSettings() {
    const settings = state.settings;
    if (!settings) return;
    const token = ++settings.thresholdRequestId;
    settings.thresholdLoading = true;
    renderChapterSettingsState();
    try {
      const data = await requestJson("/api/chapter-settings");
      if (state.settings !== settings || token !== settings.thresholdRequestId) return;
      settings.thresholdLoading = false;
      settings.thresholdDirty = false;
      applyChapterSettings(data, { force: true });
      els.chapterThresholdInput.value = settings.threshold;
      renderChapterSettingsState();
    } catch (error) {
      if (state.settings !== settings || token !== settings.thresholdRequestId) return;
      settings.thresholdLoading = false;
      settings.thresholdError =
        error.message || "加载不合规章节设置失败，请稍后重试。";
      renderChapterSettingsState();
    }
  }

  function handleChapterThresholdInput() {
    const settings = state.settings;
    if (!settings) return;
    settings.threshold = els.chapterThresholdInput.value;
    settings.thresholdDirty = true;
    if (settings.thresholdError) {
      settings.thresholdError = "";
      showModalError(els.chapterThresholdError, "");
    }
  }

  async function submitChapterThreshold(event) {
    event.preventDefault();
    const settings = state.settings;
    if (!settings || settings.thresholdLoading || settings.thresholdSaving) return;
    const text = els.chapterThresholdInput.value.trim();
    const value = Number(text);
    if (!/^[0-9]+$/.test(text) || !Number.isSafeInteger(value) || value <= 0) {
      settings.thresholdError = "请输入一个正整数。";
      renderChapterSettingsState();
      els.chapterThresholdInput.focus();
      return;
    }
    settings.thresholdSaving = true;
    settings.thresholdError = "";
    renderChapterSettingsState();
    try {
      const data = await requestJson("/api/chapter-settings", {
        method: "POST",
        body: JSON.stringify({ noncompliant_word_threshold: value }),
      });
      if (state.settings !== settings) return;
      settings.thresholdSaving = false;
      settings.thresholdDirty = false;
      applyChapterSettings(data, { force: true });
      els.chapterThresholdInput.value = settings.threshold;
      renderChapterSettingsState();
      showToast(
        `字数少于 ${formatNumber(settings.threshold)} 字的已下载章节会归为不合规章节。`,
        { type: "success", title: "不合规章节字数已保存" }
      );
    } catch (error) {
      if (state.settings !== settings) return;
      settings.thresholdSaving = false;
      settings.thresholdError =
        error.message || "保存不合规章节字数失败，请稍后重试。";
      renderChapterSettingsState();
    }
  }

  // ------------------------------------------------------------------ 预处理脚本
  const PREPROCESS_FIELD_LABELS = {
    title_level_1: "卷",
    title_level_2: "章",
    content: "正文",
  };

  function applyPreprocessSettings(data) {
    const settings = state.settings;
    if (!settings || !data) return;
    settings.preprocessLoaded = true;
    settings.preprocessScripts = Array.isArray(data.scripts)
      ? data.scripts.map((item) => ({
          name: String(item.name || ""),
          description: String(item.description || ""),
          target: item.target || "",
          targets: Array.isArray(item.targets) ? item.targets.map((value) => String(value)) : [],
          legacy: Boolean(item.legacy),
          enabled: Boolean(item.enabled),
          usage_count: Number(item.usage_count || 0),
          last_used_at: String(item.last_used_at || ""),
          error: item.error ? String(item.error) : "",
        }))
      : [];
    settings.preprocessSavedScripts = settings.preprocessScripts.map((item) => ({ ...item }));
  }

  function preprocessSignature(scripts) {
    return (scripts || [])
      .map((item) => `${item.name}:${item.enabled ? 1 : 0}`)
      .join("|");
  }

  function preprocessScriptHasValidTargets(script) {
    const targets = Array.isArray(script.targets) ? script.targets : [];
    return targets.some(
      (value) =>
        value === "title_level_1" ||
        value === "title_level_2" ||
        value === "content"
    );
  }

  function preprocessScriptMatchesFilters(script) {
    const settings = state.settings;
    const active = settings && settings.preprocessFilters;
    if (!active || active.size === 0) return true;
    const targets = Array.isArray(script.targets) ? script.targets : [];
    if (targets.length === 0) return true;
    return targets.some((value) => active.has(value));
  }

  function preprocessSortByUsage(a, b) {
    const at = a.last_used_at || "";
    const bt = b.last_used_at || "";
    if (at !== bt) return at < bt ? 1 : -1;
    if ((a.usage_count || 0) !== (b.usage_count || 0)) {
      return (b.usage_count || 0) - (a.usage_count || 0);
    }
    return a.name.localeCompare(b.name);
  }

  function preprocessScriptHeadHtml(script) {
    const labels = PREPROCESS_FIELD_LABELS;
    const targets = Array.isArray(script.targets) ? script.targets : [];
    const targetText = targets.length
      ? `清洗字段：${targets.map((value) => labels[value] || value).join("、")}${script.legacy ? "（旧的字符串协议）" : ""}`
      : "";
    return `<code class="preprocess-name">${escapeHtml(script.name)}</code>${
      targetText ? `<p class="preprocess-target">${escapeHtml(targetText)}</p>` : ""
    }`;
  }

  function preprocessScriptDocHtml(script) {
    return script.error
      ? `脚本错误：${escapeHtml(script.error)}`
      : escapeHtml(script.description || "这个脚本没有填写说明。");
  }

  function preprocessPoolItemHtml(script, busy) {
    const picked = Boolean(script.enabled);
    const action = picked
      ? `<button type="button" class="preprocess-pick-btn is-selected" data-preprocess-remove aria-label="移除 ${escapeHtml(script.name)}" title="从右侧执行顺序里移除"${busy ? " disabled" : ""}>−</button>`
      : `<button type="button" class="preprocess-pick-btn" data-preprocess-add aria-label="添加 ${escapeHtml(script.name)}" title="添加到右侧执行顺序"${busy ? " disabled" : ""}>+</button>`;
    return `
      <div class="preprocess-item preprocess-pool-item${picked ? " is-picked" : ""}${script.error ? " has-error" : ""}" data-preprocess-name="${escapeHtml(script.name)}" role="listitem">
        <div class="preprocess-copy">
          ${preprocessScriptHeadHtml(script)}
          <p class="preprocess-doc">${preprocessScriptDocHtml(script)}</p>
        </div>
        ${action}
      </div>`;
  }

  function preprocessOrderItemHtml(script, busy, index) {
    return `
      <div class="preprocess-item preprocess-order-item${script.error ? " has-error" : ""}" data-preprocess-name="${escapeHtml(script.name)}" role="listitem" draggable="${busy ? "false" : "true"}">
        <span class="preprocess-handle" aria-hidden="true" title="拖动调整执行顺序">⋮⋮</span>
        <span class="preprocess-order-index" aria-hidden="true">${index + 1}</span>
        <div class="preprocess-copy">
          ${preprocessScriptHeadHtml(script)}
          <p class="preprocess-doc">${preprocessScriptDocHtml(script)}</p>
        </div>
        <button type="button" class="preprocess-pick-btn is-selected" data-preprocess-remove aria-label="移除 ${escapeHtml(script.name)}" title="从执行顺序里移除"${busy ? " disabled" : ""}>−</button>
      </div>`;
  }

  function renderPreprocessState() {
    const settings = state.settings;
    if (!settings) return;
    const scripts = settings.preprocessScripts || [];
    const busy = settings.preprocessLoading || settings.preprocessSaving;
    const enabledCount = scripts.filter((item) => item.enabled).length;
    els.preprocessReloadBtn.disabled = busy;
    els.preprocessReloadBtn.textContent = settings.preprocessLoading
      ? "读取中…"
      : "重新读取脚本";
    $$("[data-preprocess-filter]", els.preprocessFilterTags).forEach((button) => {
      const field = button.dataset.preprocessFilter;
      const active = !settings.preprocessFilters || settings.preprocessFilters.has(field);
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    showModalError(els.preprocessError, settings.preprocessError || "");
    els.preprocessAllCount.textContent = `${formatNumber(scripts.length)} 个`;
    els.preprocessOrderCount.textContent = `${formatNumber(enabledCount)} 个已选`;
    let status = "";
    if (settings.preprocessLoading) {
      status = "正在读取 deal_e_book/ 目录下的脚本…";
    } else if (settings.preprocessSaving) {
      status = "正在保存…";
    } else if (settings.preprocessLoaded) {
      status = `已选择 ${enabledCount} / ${scripts.length} 个脚本；右侧从上到下就是执行顺序`;
    }
    els.preprocessStatus.textContent = status;
    renderPreprocessBookState();
  }

  function renderPreprocessList() {
    const settings = state.settings;
    if (!settings) return;
    const scripts = settings.preprocessScripts || [];
    const busy = settings.preprocessLoading || settings.preprocessSaving;
    const visible = scripts
      .filter(preprocessScriptMatchesFilters)
      .slice()
      .sort(preprocessSortByUsage);
    els.preprocessAllList.innerHTML = visible
      .map((script) => preprocessPoolItemHtml(script, busy))
      .join("");
    els.preprocessAllEmpty.hidden = busy || visible.length > 0;
    const ordered = scripts.filter((item) => item.enabled);
    els.preprocessOrderList.innerHTML = ordered
      .map((script, index) => preprocessOrderItemHtml(script, busy, index))
      .join("");
    els.preprocessOrderEmpty.hidden = busy || ordered.length > 0;
    renderPreprocessState();
  }

  async function loadPreprocessScripts({ announce = false } = {}) {
    const settings = state.settings;
    if (!settings) return;
    const token = ++settings.preprocessRequestId;
    settings.preprocessLoading = true;
    settings.preprocessError = "";
    renderPreprocessList();
    try {
      const data = await requestJson("/api/preprocess-settings");
      if (state.settings !== settings || token !== settings.preprocessRequestId) return;
      settings.preprocessLoading = false;
      settings.preprocessSaving = false;
      applyPreprocessSettings(data);
      renderPreprocessList();
      if (announce) {
        showToast(`已重新读取 ${settings.preprocessScripts.length} 个预处理脚本。`, {
          type: "success",
          title: "脚本已刷新",
        });
      }
    } catch (error) {
      if (state.settings !== settings || token !== settings.preprocessRequestId) return;
      settings.preprocessLoading = false;
      settings.preprocessError =
        error.status === 404
          ? "后台服务还没有加载预处理脚本接口，请重启服务后刷新页面。"
          : error.message || "读取预处理脚本失败，请稍后重试。";
      renderPreprocessList();
    }
  }

  async function savePreprocessSettings() {
    const settings = state.settings;
    if (!settings || settings.preprocessSaving) return;
    const payload = settings.preprocessScripts.map((item) => ({
      name: item.name,
      enabled: Boolean(item.enabled),
    }));
    settings.preprocessSaving = true;
    settings.preprocessError = "";
    renderPreprocessList();
    try {
      const data = await requestJson("/api/preprocess-settings", {
        method: "POST",
        body: JSON.stringify({ scripts: payload }),
      });
      if (state.settings !== settings) return;
      settings.preprocessSaving = false;
      applyPreprocessSettings(data);
      renderPreprocessList();
    } catch (error) {
      if (state.settings !== settings) return;
      settings.preprocessSaving = false;
      settings.preprocessError =
        error.message || "保存预处理脚本设置失败，请稍后重试。";
      settings.preprocessScripts = settings.preprocessSavedScripts.map((item) => ({
        ...item,
      }));
      renderPreprocessList();
      showToast(settings.preprocessError, {
        type: "error",
        title: "保存失败",
        timeout: 6500,
      });
    }
  }

  function handlePreprocessToggle(event) {
    const button = event.target.closest(
      "button[data-preprocess-add], button[data-preprocess-remove]"
    );
    if (!button) return;
    const settings = state.settings;
    if (!settings || settings.preprocessSaving || settings.preprocessLoading) return;
    const item = button.closest("[data-preprocess-name]");
    if (!item) return;
    const script = settings.preprocessScripts.find(
      (entry) => entry.name === item.dataset.preprocessName
    );
    if (!script) return;
    const add = button.hasAttribute("data-preprocess-add");
    if (add === Boolean(script.enabled)) return;
    if (add) {
      script.enabled = true;
      // 新添加的脚本放到右侧执行顺序的最后面。
      const scripts = settings.preprocessScripts;
      scripts.splice(scripts.indexOf(script), 1);
      let insertAt = 0;
      scripts.forEach((entry, index) => {
        if (entry.enabled) insertAt = index + 1;
      });
      scripts.splice(insertAt, 0, script);
    } else {
      script.enabled = false;
    }
    renderPreprocessList();
    savePreprocessSettings();
  }

  function handlePreprocessFilterChange(event) {
    const button = event.target.closest("[data-preprocess-filter]");
    if (!button) return;
    const settings = state.settings;
    if (!settings) return;
    if (!settings.preprocessFilters) {
      settings.preprocessFilters = new Set(Object.keys(PREPROCESS_FIELD_LABELS));
    }
    const field = button.dataset.preprocessFilter;
    if (settings.preprocessFilters.has(field)) {
      settings.preprocessFilters.delete(field);
    } else {
      settings.preprocessFilters.add(field);
    }
    renderPreprocessList();
  }

  function handlePreprocessDragStart(event) {
    const settings = state.settings;
    const item = event.target.closest(".preprocess-order-item");
    if (!settings || !item || settings.preprocessSaving || settings.preprocessLoading) return;
    settings.preprocessDrag = item.dataset.preprocessName;
    item.classList.add("is-dragging");
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", item.dataset.preprocessName);
    }
  }

  function handlePreprocessDragOver(event) {
    const settings = state.settings;
    const dragging = $(".preprocess-order-item.is-dragging", els.settingsModal);
    if (!settings || !dragging || settings.preprocessSaving) return;
    const list = event.target.closest(".preprocess-list");
    if (!list || list !== els.preprocessOrderList || dragging.parentElement !== list) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
    const target = event.target.closest(".preprocess-order-item");
    if (!target || target === dragging) return;
    const rect = target.getBoundingClientRect();
    if (event.clientY > rect.top + rect.height / 2) target.after(dragging);
    else target.before(dragging);
  }

  function handlePreprocessDrop(event) {
    if (state.settings && state.settings.preprocessDrag) event.preventDefault();
  }

  function handlePreprocessDragEnd(event) {
    const settings = state.settings;
    const item = event.target.closest(".preprocess-order-item");
    if (item) item.classList.remove("is-dragging");
    if (!settings || !settings.preprocessDrag) return;
    settings.preprocessDrag = null;
    const names = $$(".preprocess-order-item", els.preprocessOrderList).map(
      (node) => node.dataset.preprocessName
    );
    const byName = new Map(
      settings.preprocessScripts.map((entry) => [entry.name, entry])
    );
    const enabledInOrder = names
      .map((name) => byName.get(name))
      .filter((entry) => entry && entry.enabled);
    let enabledIndex = 0;
    const reordered = settings.preprocessScripts.map((entry) =>
      entry.enabled ? enabledInOrder[enabledIndex++] : entry
    );
    if (preprocessSignature(reordered) === preprocessSignature(settings.preprocessScripts)) {
      return;
    }
    settings.preprocessScripts = reordered;
    savePreprocessSettings();
  }

  function renderPreprocessBookList() {
    const settings = state.settings;
    if (!settings) return;
    const books = state.books || [];
    const known = new Set(books.map((book) => String(book.id)));
    Array.from(settings.preprocessSelectedBookIds).forEach((id) => {
      if (!known.has(id)) settings.preprocessSelectedBookIds.delete(id);
    });
    const busy = settings.preprocessCleaning;
    els.preprocessBookList.innerHTML = books
      .map((book) => {
        const id = String(book.id);
        const selected = settings.preprocessSelectedBookIds.has(id);
        return `
          <label class="preprocess-book-item">
            <input type="checkbox" data-preprocess-book="${escapeHtml(id)}"${selected ? " checked" : ""}${busy ? " disabled" : ""}>
            <span class="preprocess-book-title">${escapeHtml(book.title || "未命名书籍")}</span>
            <span class="preprocess-book-meta">${formatNumber(book.crawled_chapters || 0)} / ${formatNumber(book.total_chapters || 0)} 章</span>
          </label>`;
      })
      .join("");
    renderPreprocessBookState();
  }

  function renderPreprocessBookState() {
    const settings = state.settings;
    if (!settings) return;
    const books = state.books || [];
    const selectedIds = settings.preprocessSelectedBookIds;
    const selectedCount = books.filter((book) =>
      selectedIds.has(String(book.id))
    ).length;
    const enabledCount = (settings.preprocessScripts || []).filter(
      (script) => script.enabled && preprocessScriptHasValidTargets(script)
    ).length;
    const busy =
      settings.preprocessLoading ||
      settings.preprocessSaving ||
      settings.preprocessCleaning;
    els.preprocessBookCount.textContent = books.length
      ? `已选 ${selectedCount} / ${books.length} 本`
      : "";
    els.preprocessBookEmpty.hidden = books.length > 0;
    els.preprocessCleanBtn.disabled =
      busy || selectedCount === 0 || enabledCount === 0;
    els.preprocessCleanBtn.textContent = settings.preprocessCleaning
      ? "正在清洗…"
      : "清洗所选电子书";
    els.preprocessSelectAllBooks.disabled = busy || books.length === 0;
    els.preprocessSelectAllBooks.checked =
      books.length > 0 && selectedCount === books.length;
    els.preprocessSelectAllBooks.indeterminate =
      selectedCount > 0 && selectedCount < books.length;
    if (!enabledCount) {
      els.preprocessCleanHint.textContent = "请先在上方勾选至少一个预处理脚本";
    } else if (!selectedCount) {
      els.preprocessCleanHint.textContent = `将使用已勾选的 ${enabledCount} 个脚本`;
    } else {
      els.preprocessCleanHint.textContent = `将使用 ${enabledCount} 个已勾选脚本清洗 ${selectedCount} 本书`;
    }
    showModalError(els.preprocessCleanError, settings.preprocessCleanError || "");
    $$("input[data-preprocess-book]", els.preprocessBookList).forEach((input) => {
      input.disabled = busy;
    });
  }

  function handlePreprocessBookChange(event) {
    const checkbox = event.target.closest("input[data-preprocess-book]");
    if (!checkbox) return;
    const settings = state.settings;
    if (!settings || settings.preprocessCleaning) return;
    if (checkbox.checked) {
      settings.preprocessSelectedBookIds.add(checkbox.dataset.preprocessBook);
    } else {
      settings.preprocessSelectedBookIds.delete(checkbox.dataset.preprocessBook);
    }
    settings.preprocessCleanError = "";
    renderPreprocessBookState();
  }

  function handlePreprocessSelectAllChange() {
    const settings = state.settings;
    if (!settings || settings.preprocessCleaning) return;
    const selectAll = els.preprocessSelectAllBooks.checked;
    settings.preprocessSelectedBookIds = new Set(
      selectAll ? (state.books || []).map((book) => String(book.id)) : []
    );
    settings.preprocessCleanError = "";
    renderPreprocessBookList();
  }

  async function submitPreprocessClean() {
    const settings = state.settings;
    if (!settings || settings.preprocessCleaning) return;
    const bookIds = (state.books || [])
      .filter((book) => settings.preprocessSelectedBookIds.has(String(book.id)))
      .map((book) => String(book.id));
    if (bookIds.length === 0) {
      settings.preprocessCleanError = "请先勾选要清洗的电子书。";
      renderPreprocessBookState();
      return;
    }
    const enabledCount = (settings.preprocessScripts || []).filter(
      (script) => script.enabled && preprocessScriptHasValidTargets(script)
    ).length;
    if (enabledCount === 0) {
      settings.preprocessCleanError =
        "请先在设置中勾选至少一个预处理脚本。";
      renderPreprocessBookState();
      return;
    }
    settings.preprocessCleaning = true;
    settings.preprocessCleanError = "";
    renderPreprocessBookState();
    try {
      const data = await requestJson("/api/preprocess/clean", {
        method: "POST",
        body: JSON.stringify({ book_ids: bookIds }),
      });
      settings.preprocessCleaning = false;
      const results = Array.isArray(data.results) ? data.results : [];
      const errors = Array.isArray(data.errors) ? data.errors : [];
      let requeuedCount = 0;
      for (const item of results) {
        const skippedCount = Array.isArray(item.skipped_scripts)
          ? item.skipped_scripts.length
          : 0;
        const skippedText =
          skippedCount > 0
            ? `，跳过 ${formatNumber(skippedCount)} 个已是最新的脚本`
            : "";
        let simplifiedText = "";
        if (item.simplified_requeued) {
          requeuedCount += 1;
          simplifiedText = "，已自动重新开始生成简体版";
        } else if (item.simplified_invalidated) {
          simplifiedText = "，旧简体版已失效，需要重新点击「转为简体」";
        }
        addNotification(
          `预处理清洗任务已清洗《${item.title || "未命名书籍"}》，共修改 ${formatNumber(item.changed_lines || 0)} 行文本${skippedText}${simplifiedText}。`,
          { type: "success", title: "预处理清洗完成" }
        );
      }
      for (const item of errors) {
        addNotification(
          `预处理清洗任务清洗《${item.title || "未命名书籍"}》失败：${item.error || "未知错误"}`,
          { type: "error", title: "预处理清洗失败" }
        );
      }
      if (results.length > 0) {
        const total = results.reduce(
          (sum, item) => sum + Number(item.changed_lines || 0),
          0
        );
        showToast(
          `预处理清洗任务完成：清洗 ${formatNumber(results.length)} 本书，共修改 ${formatNumber(total)} 行文本。${
            requeuedCount > 0
              ? `已自动重新开始生成 ${formatNumber(requeuedCount)} 本书的简体版。`
              : ""
          }`,
          {
            type: errors.length ? "warning" : "success",
            title: "预处理清洗完成",
            record: false,
          }
        );
      } else if (errors.length > 0) {
        showToast(`预处理清洗失败：${errors[0].error || "未知错误"}`, {
          type: "error",
          title: "预处理清洗失败",
          record: false,
        });
      }
      await refreshDashboard();
      renderPreprocessBookList();
      renderPreprocessState();
    } catch (error) {
      settings.preprocessCleaning = false;
      settings.preprocessCleanError =
        error.message || "预处理清洗失败，请稍后重试。";
      renderPreprocessBookState();
      showToast(settings.preprocessCleanError, {
        type: "error",
        title: "预处理清洗失败",
        timeout: 6500,
      });
    }
  }

  function renderSettingsModal() {
    const settings = state.settings;
    if (!settings) return;
    $$("[data-settings-tab]", els.settingsModal).forEach((button) => {
      const active = button.dataset.settingsTab === settings.tab;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    $$("[data-settings-panel]", els.settingsModal).forEach((panel) => {
      panel.hidden = panel.dataset.settingsPanel !== settings.tab;
    });
  }

  function setSettingsTab(tab) {
    if (!SETTINGS_TABS.has(tab)) return;
    const settings = state.settings;
    if (!settings || settings.tab === tab) return;
    settings.tab = tab;
    renderSettingsModal();
    if (tab === "preprocess") renderPreprocessBookList();
    if (tab === "predict" || tab === "replace") setupTextTool(tab);
  }

  window.onLocalBookAdded = () => refreshDashboard();

  async function openMatchChapter(book, sample, post, data, updateChapter) {
    const target = {book_id: book.book_id, chapter: sample.chapter, revision: sample.revision,
      minimum: data.minimum, maximum: data.maximum};
    const shared = book.book_id.includes(":");
    const dialog = document.createElement("dialog");
    dialog.className = "prediction-editor";
    dialog.innerHTML = '<small></small><h3></h3><p></p><textarea aria-label="所属章节正文" spellcheck="false" disabled></textarea>' +
      '<div role="status">正在加载正文…</div><footer><button class="btn btn-secondary">关闭</button>' +
      '<button class="btn btn-primary" disabled></button></footer>';
    const area = $("textarea", dialog);
    const status = $('[role="status"]', dialog);
    const [close, save] = $$("button", dialog);
    $("small", dialog).textContent = book.name;
    $("h3", dialog).textContent = sample.title || "正文";
    $("p", dialog).textContent = (sample.offset == null ? "匹配句 · " : "匹配内容 · ") + sample.text;
    save.textContent = shared ? "另存到清洗库" : "保存本章";
    const hint = shared ? "仅修改本章，整本另存为清洗库修订副本，来源保留。" :
      "仅修改本章正文，保存后需重新生成已有的简体版。";
    let initial = "", saving = false;
    function dismiss() {
      if (!saving && (area.value === initial || confirm("放弃本章尚未保存的修改？"))) dialog.close();
    }
    close.onclick = dismiss;
    dialog.oncancel = event => { event.preventDefault(); dismiss(); };
    dialog.onclose = () => dialog.remove();
    dialog.onkeydown = event => {
      event.stopPropagation();
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
        event.preventDefault();
        save.click();
      }
    };
    document.body.append(dialog);
    dialog.showModal();
    try {
      const {content} = await post("prediction-chapter", target);
      if (!dialog.open) return;
      area.value = content;
      initial = area.value;
      area.disabled = false;
      status.textContent = hint;
      area.focus();
      const text = sample.text.replace(/\r\n?/g, "\n");
      let start;
      if (sample.offset != null) {
        // Python indexes Unicode code points, textarea selections use UTF-16.
        start = Array.from(content).slice(0, sample.offset).join("").replace(/\r\n?/g, "\n").length;
      } else {
        const positions = [];
        for (let i = 0; text && (i = initial.indexOf(text, i)) !== -1; i += text.length) positions.push(i);
        const score = i => Number(!!sample.before && initial.slice(0, i).endsWith(sample.before)) +
          Number(!!sample.after && initial.startsWith(sample.after, i + text.length));
        start = positions.sort((a, b) => score(b) - score(a))[0];
      }
      if (start !== undefined) {
        area.setSelectionRange(start, start + text.length);
        const mirror = area.cloneNode();
        mirror.style.cssText = "position:absolute;visibility:hidden;height:0;min-height:0;width:" + area.offsetWidth + "px";
        mirror.value = initial.slice(0, start + text.length);
        dialog.append(mirror);
        area.scrollTop = Math.max(0, mirror.scrollHeight - area.clientHeight / 2);
        mirror.remove();
      } else status.textContent = "分句与原文格式不同，请在本章内核对。 " + hint;
    } catch (error) {
      status.textContent = error.message;
      return;
    }
    area.oninput = () => { save.disabled = !area.value.trim() || area.value === initial; };
    save.onclick = async () => {
      saving = close.disabled = save.disabled = area.readOnly = true;
      status.textContent = "正在保存…";
      try {
        const result = await post("prediction-chapter", {...target, content: area.value});
        dialog.close();
        showToast(result.copy_id ? "已另存《" + result.title + "》" : "本章正文已保存");
        await updateChapter(sample.chapter, result);
        refreshDashboard();
      } catch (error) {
        saving = close.disabled = save.disabled = area.readOnly = false;
        status.textContent = error.message;
        if (!dialog.open) showToast("正文已保存，请重新获取匹配结果。");
      }
    };
  }

  async function setupTextTool(tab) {
    const panel = document.querySelector('[data-settings-panel="' + tab + '"]');
    const books = $(".tool-books", panel);
    const form = $("form", panel);
    const output = $(".tool-output", panel);
    if (panel.dataset.busy) return;
    const selected = () => $$("input[data-book]:checked", books).map(box => box.value);
    const choices = [...state.books];
    if (tab === "predict" && window.localBookOptions) {
      choices.push(...await window.localBookOptions().catch(() => []));
    }
    const keep = new Set(selected());
    books.innerHTML = '<label><input type="checkbox" data-all>全选 · ' + choices.length + ' 本</label>' +
      choices.map(book => '<label><input type="checkbox" data-book value="' +
        escapeHtml(book.id) + '"' + (keep.has(book.id) ? ' checked' : '') + '>' +
        escapeHtml(book.title) + '</label>').join("");
    const all = $("[data-all]", books);
    function sync() {
      const n = selected().length;
      all.checked = n > 0 && n === choices.length;
      all.indeterminate = n > 0 && !all.checked;
    }
    sync();
    books.onchange = event => {
      if (event.target === all) $$("[data-book]", books).forEach(box => box.checked = all.checked);
      sync();
      output.replaceChildren();
    };
    form.oninput = () => output.replaceChildren();
    function busy(value) {
      if (value) panel.dataset.busy = "1";
      else delete panel.dataset.busy;
      $$("input,select,button", panel).forEach(el => el.disabled = value);
      if (!value) for (const item of $$("article", output)) item.updateSelection?.();
    }
    const post = async (action, data) => {
      const result = await requestJson("/api/text/" + action, {
        method: "POST", body: JSON.stringify(data)
      });
      // An already running server may still return the entire list.
      if (action === "find" && data.limit_preview) {
        for (const book of result.results) book.samples = book.samples.slice(0, 100);
      }
      return result;
    };
    form.onsubmit = async event => {
      event.preventDefault();
      if (panel.dataset.busy) return;
      const data = Object.fromEntries(new FormData(form));
      data.book_ids = selected();
      if (!data.book_ids.length) { output.textContent = "请至少选择一本书。"; return; }
      const predict = tab === "predict";
      if (!predict) data.limit_preview = data.limit_preview === "on";
      if (predict) {
        data.minimum = Number(data.minimum);
        data.maximum = Number(data.maximum);
        if (data.minimum > data.maximum) { output.textContent = "最少字数不能超过最多字数。"; return; }
      }
      busy(true);
      output.textContent = predict ? "正在逐章预切分…" : "正在查找正文…";
      try {
        const {results} = await post(predict ? "predict" : "find", data);
        output.replaceChildren();
        for (const row of results) {
          const entry = document.createElement("article");
          const description = predict ? row.count + " 条切分句子 · " + data.minimum + "～" +
            data.maximum + " 字（含） / 共 " + row.total + " 条" :
            row.count + " 处匹配 · " + row.changed + " 章会修改";
          entry.innerHTML = '<div class="tool-heading"><strong>' + escapeHtml(row.name) +
            ' · ' + description + '</strong></div>';
          const groups = predict ? row.groups : [row];
          const rendered = new Map();
          function updateChapter(chapter, result) {
            if (result.copy_id) {
              const box = $$("input[data-book]", books).find(b => b.value === row.book_id);
              if (box) {
                box.value = result.copy_id;
                box.parentElement.lastChild.textContent = result.title;
              }
              row.book_id = result.copy_id;
              row.name = result.title;
              for (const group of groups) {
                for (const sample of group.samples) Object.assign(sample, result.mapping[sample.chapter]);
              }
              chapter = result.mapping[chapter].chapter;
            }
            row.count += result.after.count - result.before.count;
            row.total += result.after.total - result.before.total;
            $(".tool-heading strong", entry).textContent = row.name + " · " + row.count +
              " 条切分句子 · " + data.minimum + "～" + data.maximum + " 字（含） / 共 " + row.total + " 条";
            const sizes = new Set([...result.before.groups, ...result.after.groups].map(g => g.length));
            for (const length of sizes) {
              let group = groups.find(g => g.length === length);
              if (!group) {
                group = {length, count: 0, samples: []};
                groups.push(group);
                groups.sort((a,b) => a.length - b.length);
              }
              const old = result.before.groups.find(g => g.length === length);
              const fresh = result.after.groups.find(g => g.length === length);
              group.count += (fresh?.count || 0) - (old?.count || 0);
              const kept = group.samples.filter(s => s.chapter !== chapter);
              group.samples = kept.concat(fresh?.samples || [])
                .sort((a,b) => a.chapter - b.chapter);
              renderGroup(group);
            }
          }
          let checked = predict ? null : new Uint8Array(row.samples.length).fill(1);
          function renderGroup(group) {
            const previous = rendered.get(group.length);
            if (!group.samples.length) {
              previous?.remove();
              rendered.delete(group.length);
              return;
            }
            const details = document.createElement("details");
            details.open = previous?.open ?? (!predict || entry.isConnected || (groups.length === 1 && results.length === 1));
            const label = predict ? group.length + " 字 · 共 " + group.count + " 条" :
              (group.count > group.samples.length ? "仅显示前 " : "全部匹配 · ") + group.samples.length + " 条";
            details.innerHTML = "<summary>" + label + "</summary><ol></ol>";
            const list = $("ol", details);
            function renderItem(s, index) {
              const item = document.createElement("li");
              item.innerHTML = (predict ? "" : '<input type="checkbox" aria-label="替换此处"> ') + "<small>" + escapeHtml(s.title || "正文") +
                (predict ? " · " + s.length + " 字" : "") + "</small>" +
                escapeHtml(s.before) + "<mark>" + escapeHtml(s.text) + "</mark>" +
                escapeHtml(s.after) + (predict ? "" : " → " + escapeHtml(s.value || "（删除）"));
              if (!predict) {
                const box = $("input", item);
                box.dataset.index = index;
                box.checked = !!checked[index];
              }
              const link = document.createElement("button");
              link.type = "button";
              link.className = "prediction-link";
              link.title = "打开并编辑所属章节正文";
              link.setAttribute("aria-label", link.title + " · " + (s.title || "正文"));
              link.textContent = "🔗";
              link.onclick = () => openMatchChapter(row, s, post, data, predict ? updateChapter : refreshMatches);
              $("small", item).append(link);
              return item;
            }
            if (predict) group.samples.forEach((s, i) => list.append(renderItem(s, i)));
            else {
              const total = group.samples.length;
              const windowSize = 500;
              const batchSize = 100;
              const lastStart = Math.max(0, total - windowSize);
              let firstMatch = 0;
              function fillWindow(start) {
                const end = Math.min(start + windowSize, total);
                while (list.children.length && firstMatch < start) {
                  list.firstElementChild.remove();
                  firstMatch++;
                }
                while (firstMatch + list.children.length > end) list.lastElementChild.remove();
                while (firstMatch > start) {
                  firstMatch--;
                  list.prepend(renderItem(group.samples[firstMatch], firstMatch));
                }
                for (let i = firstMatch + list.children.length; i < end; i++) {
                  list.append(renderItem(group.samples[i], i));
                }
                list.start = firstMatch + 1;
                if (lastStart) $("summary", details).textContent =
                  "滚动浏览 · 第 " + (start + 1) + "～" + end + " 条 / 共 " + total + " 条";
              }
              fillWindow(firstMatch);
              if (lastStart) {
                list.className = "match-window";
                list.onscroll = () => {
                  if (panel.dataset.busy || !list.clientHeight) return;
                  const down = list.scrollHeight - list.clientHeight - list.scrollTop < 200;
                  if (!down && list.scrollTop > 200) return;
                  const next = Math.min(lastStart, Math.max(0, firstMatch + (down ? batchSize : -batchSize)));
                  if (next === firstMatch) return;
                  // Anchor a retained row so wrapped lines don't cause scroll jumps.
                  const anchor = list.children[down ? batchSize : windowSize - batchSize - 1];
                  const top = anchor.getBoundingClientRect().top;
                  fillWindow(next);
                  list.scrollTop += anchor.getBoundingClientRect().top - top;
                };
              }
            }
            if (previous) previous.replaceWith(details);
            else {
              const next = groups.find(g => g.length > group.length && rendered.has(g.length));
              entry.insertBefore(details, next ? rendered.get(next.length) : null);
            }
            rendered.set(group.length, details);
          }
          groups.forEach(renderGroup);
          output.append(entry);
          if (predict || !row.count) continue;
          const button = document.createElement("button");
          button.className = "btn btn-secondary btn-sm";
          const replaceAll = document.createElement("button");
          replaceAll.className = "btn btn-secondary btn-sm";
          replaceAll.textContent = "替换全部匹配";
          const toggle = document.createElement("label");
          toggle.innerHTML = '<input type="checkbox" checked> ' + (data.limit_preview ? "全选预览项" : "全选本书匹配");
          const master = $("input", toggle);
          let selected = checked.length;
          function showSelection() {
            master.disabled = !checked.length;
            master.checked = selected > 0 && selected === checked.length;
            master.indeterminate = selected > 0 && !master.checked;
            button.textContent = "替换已选 " + selected + " 处";
            button.disabled = !selected || !row.changed;
            replaceAll.hidden = !data.limit_preview;
            replaceAll.disabled = !row.count || !row.changed;
            $(".tool-heading strong", entry).textContent = row.name + " · 共 " + row.count + " 处匹配";
          }
          entry.onchange = event => {
            if (event.target === master) {
              checked.fill(Number(master.checked));
              $$("li input", entry).forEach(box => box.checked = master.checked);
              selected = master.checked ? checked.length : 0;
            } else {
              checked[event.target.dataset.index] = Number(event.target.checked);
              selected += event.target.checked ? 1 : -1;
            }
            showSelection();
          };
          entry.updateSelection = showSelection;
          showSelection();
          $(".tool-heading", entry).append(toggle, button, replaceAll);
          const status = document.createElement("p");
          entry.append(status);
          async function refreshMatches(chapter) {
            const excluded = new Set();
            let reviewChapter = false;
            checked.forEach((chosen, i) => {
              if (chosen) return;
              const hit = row.samples[i];
              excluded.add(hit.revision + ":" + hit.offset);
              if (hit.chapter === chapter) reviewChapter = true;
            });
            busy(true);
            status.textContent = "正在更新本书的匹配结果…";
            try {
              // The replacement revision covers the entire book, including unmatched chapters.
              const {results} = await post("find", {...data, book_ids: [row.book_id]});
              Object.assign(row, results[0]);
              checked = new Uint8Array(row.samples.length);
              selected = 0;
              row.samples.forEach((hit, i) => {
                checked[i] = !(reviewChapter && hit.chapter === chapter) &&
                  !excluded.has(hit.revision + ":" + hit.offset);
                if (checked[i]) selected++;
              });
              renderGroup(row);
              status.textContent = !checked.length ? "本书已无匹配。" :
                reviewChapter ? "修改前本章有未勾选项，请重新勾选本章需要替换的内容。" : "";
            } catch (error) {
              delete entry.updateSelection;
              entry.textContent = "《" + row.name + "》正文已保存，请重新查找。" + error.message;
            } finally {
              busy(false);
            }
          }
          button.onclick = () => applyReplacement(false);
          replaceAll.onclick = () => applyReplacement(true);
          async function applyReplacement(all) {
            const indices = all ? undefined : [];
            if (!all) checked.forEach((chosen, i) => { if (chosen) indices.push(i); });
            if (!all && !indices.length) return;
            const scope = all
              ? "全书全部 " + row.count + " 处匹配（包括未显示和未勾选的项目）"
              : "已勾选的 " + indices.length + " 处匹配（涉及 " +
                new Set(indices.map(i => row.samples[i].chapter)).size + " 章）";
            if (!window.confirm("确认修改《" + row.name + "》" + scope + "？替换为 " + (data.replacement || "（删除）") +
              "。将先备份，旧译文将失效。")) return;
            busy(true);
            status.textContent = "正在备份并替换…";
            try {
              const res = await post("replace", {...data, book_ids: [row.book_id],
                revision: row.revision, confirm: true, selected: indices, replace_all: all});
              const info = res.results[0];
              if (!info.changed) {
                status.textContent = "选中的匹配项无需修改。";
                return;
              }
              delete entry.updateSelection;
              entry.textContent = "《" + row.name + "》已修改 " + info.changed + " 章。备份位于 " +
                info.backup_dir + "。" + (info.simplified_invalidated ? "请重新转换简体。" : "") +
                "统一书目已更新；后续合成按新正文版本匹配已有语料。";
              $('[data-settings-panel="predict"] .tool-output', els.settingsModal).replaceChildren();
              refreshDashboard();
            } catch (err) {
              status.textContent = err.message;
            } finally {
              busy(false);
            }
          }
        }
      } catch (err) { output.textContent = err.message; }
      finally { busy(false); }
    };
  }

  function openSettingsModal(tab = "translation") {
    if (!els.settingsModal.hidden) return;
    const settings = state.settings;
    settings.tab = SETTINGS_TABS.has(tab) ? tab : "translation";
    settings.thresholdDirty = false;
    settings.thresholdError = "";
    state.keywords = createEmptyKeywordState();
    state.rateLimits = createEmptyRateLimitState();
    els.keywordInput.value = "";
    els.rateLimitDefaultInput.value = state.rateLimits.defaultSeconds;
    els.rateLimitDomainInput.value = "";
    els.rateLimitAddSeconds.value = "";
    showModalError(els.keywordError, "");
    showModalError(els.rateLimitError, "");
    showModalError(els.chapterThresholdError, "");
    settings.preprocessError = "";
    settings.preprocessCleanError = "";
    els.chapterThresholdInput.value = settings.threshold;
    renderSettingsModal();
    renderKeywordModal();
    setRateLimitBusy();
    renderChapterSettingsState();
    renderPreprocessBookList();
    openModal(els.settingsModal, $(".settings-nav-item.is-active", els.settingsModal));
    loadKeywords();
    loadRateLimits();
    loadChapterSettings();
    loadPreprocessScripts();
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
            message: `《${book.title}》的简体版已生成，可以下载了。`,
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
      const title = taskBookTitle(task);
      toasts.push({
        type: "error",
        title: title ? `《${title}》任务未完成` : "任务未完成",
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

    setElementText(els.statBooks, formatNumber(bookCount));
    setElementText(els.statChapters, formatNumber(stats.chapters || 0));
    setElementText(els.statWords, formatWordCount(stats.words || 0));
    setElementText(els.statSimplified, formatNumber(stats.simplified || 0));
    if (processing > 0) {
      setElementText(els.statBooksNote, `${completed} 本已完成 · ${processing} 本进行中`);
    } else if (bookCount > 0) {
      setElementText(els.statBooksNote, `${completed} 本已完成`);
    } else {
      setElementText(els.statBooksNote, "等待第一本书");
    }
  }

  // ------------------------------------------------------------------ 任务动态
  function taskBookTitle(task) {
    if (!task) return "";
    if (task.book_title) return String(task.book_title);
    if (!task.book_id) return "";
    const book = state.books.find((item) => item.id === task.book_id);
    return book && book.title ? String(book.title) : "";
  }

  function taskContextLabel(task) {
    const title = taskBookTitle(task);
    if (title) return `《${title}》`;
    const sourceUrl = safeHttpUrl(task && task.source_url);
    if (!sourceUrl) return "";
    try {
      return new URL(sourceUrl).hostname;
    } catch (error) {
      return "";
    }
  }

  function taskDisplayName(task) {
    const title = taskBookTitle(task);
    if (title) return `《${title}》`;
    const kindLabel =
      task && task.kind === "convert"
        ? "简体转换任务"
        : task && task.kind === "crawl"
          ? "爬取任务"
          : "任务";
    const context = taskContextLabel(task);
    return context ? `${kindLabel}（${context}）` : kindLabel;
  }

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
    const etaLabel =
      task.kind === "crawl" && task.status === "running"
        ? formatEtaLabel(task.eta_seconds)
        : "";
    const contextLabel = taskContextLabel(task);
    const kindHtml = contextLabel
      ? `${escapeHtml(kindLabel)}<span class="task-context">${escapeHtml(contextLabel)}</span>`
      : escapeHtml(kindLabel);

    if (failed) {
      return `
        <article class="task-card is-failed" data-task-id="${escapeHtml(task.id)}">
          <span class="task-state-icon">${stateIcon}</span>
          <div class="task-main">
            <div class="task-topline">
              <span class="task-kind">${kindHtml}</span>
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
            <span class="task-kind">${kindHtml}</span>
            <span class="task-status-chip">${statusChip}</span>
            ${etaLabel ? `<span class="task-eta" title="根据最近 10 章的平均耗时估算">${escapeHtml(etaLabel)}</span>` : ""}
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

  function syncTaskList(tasks) {
    const list = els.taskList;
    const cards = new Map();
    for (const card of Array.from(list.children)) {
      const id = card.getAttribute("data-task-id");
      if (id) cards.set(id, card);
    }
    const wanted = new Set(tasks.map((task) => String(task.id)));
    for (const [id, card] of cards) {
      if (!wanted.has(id)) {
        card.remove();
        cards.delete(id);
      }
    }
    let cursor = list.firstElementChild;
    for (const task of tasks) {
      const id = String(task.id);
      const existing = cards.get(id);
      const card = existing
        ? patchElementHtml(existing, taskCardHtml(task))
        : createElementFromHtml(taskCardHtml(task));
      if (!card) continue;
      if (card !== cursor) list.insertBefore(card, cursor);
      else cursor = cursor.nextElementSibling;
    }
    while (cursor) {
      const following = cursor.nextElementSibling;
      cursor.remove();
      cursor = following;
    }
  }

  function renderTasks() {
    const counts = taskCounts();
    const hasTasks = state.tasks.length > 0;
    if (els.taskSection.hidden === hasTasks) els.taskSection.hidden = !hasTasks;
    if (counts.running > 0) {
      setElementText(
        els.taskSummary,
        `${counts.running} 个任务进行中${
          counts.paused > 0 ? ` · ${counts.paused} 个已暂停` : ""
        }`
      );
    } else if (counts.paused > 0) {
      setElementText(els.taskSummary, `${counts.paused} 个任务已暂停`);
    } else {
      setElementText(els.taskSummary, "最近没有新任务");
    }
    syncTaskList(state.tasks);
    if (counts.open > 0) {
      setElementText(els.navTaskCount, String(counts.open));
      if (els.navTaskCount.hidden) els.navTaskCount.hidden = false;
    } else {
      if (!els.navTaskCount.hidden) els.navTaskCount.hidden = true;
      setElementText(els.navTaskCount, "");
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
      const taskName = taskDisplayName(task);
      showToast(
        action === "pause"
          ? "当前章节或转换分块处理完后会停下，已爬取的章节不会丢失。"
          : "进度会自动刷新。",
        {
          type: "success",
          title: action === "pause" ? `${taskName}正在暂停` : `${taskName}已继续`,
        }
      );
      await refreshDashboard();
    } catch (error) {
      showToast(error.message || "任务操作失败，请稍后重试。", {
        type: "error",
        title: `${taskDisplayName(task)}操作失败`,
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
    els.stopTaskTitle.textContent = `停止${taskDisplayName(task)}`;
    els.stopTaskDetail.textContent =
      task.kind === "convert"
        ? "停止后本次转换会取消，已转换完成的章节会保留，之后点击「重试转换」会从下一章继续。"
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
      const taskName = taskDisplayName(task);
      showToast(
        task.kind === "convert"
          ? "任务已停止，已转换完成的章节会保留，可点击「重试转换」从下一章继续。"
          : "任务已停止，已爬取的章节会保留。",
        {
          type: "success",
          title: `${taskName}已停止`,
        }
      );
      await refreshDashboard();
    } catch (error) {
      setStopTaskBusy(false);
      showModalError(els.stopTaskError, error.message || "停止失败，请稍后重试。");
    } finally {
      state.taskBusy.delete(`${task.id}:stop`);
      renderTasks();
    }
  }

  // ------------------------------------------------------------------ 书籍信息
  function openBookInfoModal(book) {
    els.bookInfoTitle.textContent = `《${book.title || "未命名"}》`;
    els.bookInfoAuthor.textContent = book.author || "佚名";
    els.bookInfoPublishedAt.textContent = book.published_at || "—";
    els.bookInfoIntro.textContent = book.intro || "—";
    const sourceUrl = safeHttpUrl(book.source_url || book.directory_url || "");
    const sourceText = book.source_url || book.directory_url || "";
    if (book.is_local_upload) {
      els.bookInfoSource.removeAttribute("href");
      els.bookInfoSource.textContent = book.upload_source === "IP上传" ? "IP上传的 TXT 文件" : "本地上传的 TXT 文件";
    } else if (sourceUrl) {
      els.bookInfoSource.href = sourceUrl;
      els.bookInfoSource.textContent = sourceText || sourceUrl;
    } else {
      els.bookInfoSource.removeAttribute("href");
      els.bookInfoSource.textContent = sourceText || "—";
    }
    const crawledAt =
      book.last_crawled_at !== undefined
        ? book.last_crawled_at
        : book.completed_at || book.updated_at;
    els.bookInfoCrawledAt.textContent = formatDateTime(crawledAt);
    const total = Number(book.total_chapters || 0);
    const crawled = Number(book.crawled_chapters || 0);
    els.bookInfoChapters.textContent = total > 0 ? `${crawled}/${total}` : `${crawled}`;
    openModal(els.bookInfoModal, $(".modal-close", els.bookInfoModal));
  }

  // ------------------------------------------------------------------ 切换翻译引擎
  function setSwitchEngineBusy(busy, providerId = "") {
    const current = state.switchEngine;
    if (!current) return;
    current.busy = busy;
    $$(".switch-engine-option", els.switchEngineList).forEach((button) => {
      button.disabled = busy;
      const action = $(".switch-engine-option-action", button);
      if (!action) return;
      action.textContent =
        busy && button.dataset.engineProvider === providerId
          ? "正在提交…"
          : "使用此引擎转换";
    });
    $$("[data-close-modal]", els.switchEngineModal).forEach((button) => {
      button.disabled = busy;
    });
  }

  function openSwitchEngineModal(book) {
    const conversionProvider = bookSimplifiedProvider(book);
    const providers = otherTranslationProviders(conversionProvider);
    if (providers.length === 0) {
      showToast("当前没有其他可用的翻译引擎。", {
        type: "error",
        title: "无法切换翻译引擎",
      });
      return;
    }
    state.switchEngine = { bookId: book.id, busy: false };
    els.switchEngineDesc.textContent = book.original_simplified
      ? `《${book.title}》原文已是简体。请选择另一个可用引擎重新翻译；只会更新这本书，默认翻译设置保持不变。`
      : `《${book.title}》现有简体版由「${translationProviderLabel(conversionProvider)}」转换。` +
        "请选择另一个可用引擎重新转换；只会更新这本书，默认翻译设置保持不变。";
    els.switchEngineList.innerHTML = providers
      .map(
        (provider) => `
          <button type="button" class="switch-engine-option" data-engine-provider="${escapeHtml(provider.id)}">
            <span class="switch-engine-option-name">${escapeHtml(provider.label)}</span>
            <span class="switch-engine-option-action">使用此引擎转换</span>
          </button>`
      )
      .join("");
    showModalError(els.switchEngineError, "");
    openModal(els.switchEngineModal, $(".switch-engine-option", els.switchEngineList));
  }

  async function submitSwitchEngine(providerId) {
    const current = state.switchEngine;
    if (!current || current.busy) return;
    const book = state.books.find((item) => item.id === current.bookId);
    if (!book) return;
    const provider = otherTranslationProviders(bookSimplifiedProvider(book)).find(
      (item) => item.id === providerId
    );
    if (!provider) return;
    setSwitchEngineBusy(true, providerId);
    showModalError(els.switchEngineError, "");
    try {
      await requestJson(`/api/books/${encodeURIComponent(book.id)}/simplify`, {
        method: "POST",
        body: JSON.stringify({ force: true, provider: providerId }),
      });
      closeModal("switchEngineModal", true);
      showToast(
        `《${book.title}》将使用${provider.label}重新转换，完成后会更新简体版。`,
        { type: "success", title: "已切换翻译引擎" }
      );
      await refreshDashboard();
    } catch (error) {
      setSwitchEngineBusy(false);
      showModalError(
        els.switchEngineError,
        error.message || "切换翻译引擎失败，请稍后重试。"
      );
    }
  }

  // ------------------------------------------------------------------ 连载状态
  function setSerialStatusBusy(busy) {
    const current = state.serialStatus;
    if (!current) return;
    current.busy = busy;
    $$(".serial-status-option", els.serialStatusOptions).forEach((button) => {
      button.disabled = busy;
    });
    $$("[data-close-modal]", els.serialStatusModal).forEach((button) => {
      button.disabled = busy;
    });
  }

  function openSerialStatusModal(book) {
    state.serialStatus = { bookId: book.id, busy: false };
    const current = serialStatusValue(book);
    els.serialStatusTitle.textContent = `《${book.title || "未命名"}》`;
    els.serialStatusDesc.textContent =
      "点击下面的状态即可修改。修改会保存到书库，刷新页面或重启服务后仍然生效。";
    els.serialStatusOptions.innerHTML = SERIAL_STATUS_OPTIONS.map(
      (option) => `
        <button
          type="button"
          class="serial-status-option${option.value === current ? " is-current" : ""}"
          data-serial-status="${option.value}"
        >
          <span class="serial-status-option-name">${escapeHtml(option.label)}</span>
          <span class="serial-status-option-hint">${escapeHtml(option.hint)}</span>
          ${option.value === current ? '<span class="serial-status-option-current">当前</span>' : ""}
        </button>
      `
    ).join("");
    showModalError(els.serialStatusError, "");
    openModal(
      els.serialStatusModal,
      $(".serial-status-option.is-current", els.serialStatusOptions) ||
        $(".serial-status-option", els.serialStatusOptions)
    );
  }

  async function submitSerialStatus(value) {
    const current = state.serialStatus;
    if (!current || current.busy) return;
    const book = state.books.find((item) => item.id === current.bookId);
    if (!book) return;
    if (serialStatusValue(book) === value) {
      closeModal("serialStatusModal", true);
      return;
    }
    setSerialStatusBusy(true);
    showModalError(els.serialStatusError, "");
    try {
      await requestJson(
        `/api/books/${encodeURIComponent(book.id)}/serial-status`,
        {
          method: "POST",
          body: JSON.stringify({ serial_status: value }),
        }
      );
      closeModal("serialStatusModal", true);
      showToast(
        `《${book.title}》的连载状态已修改为「${SERIAL_STATUS_SHORT_LABELS[value] || value}」。`,
        { type: "success", title: "连载状态已保存" }
      );
      await refreshDashboard();
    } catch (error) {
      setSerialStatusBusy(false);
      showModalError(
        els.serialStatusError,
        error.message || "保存连载状态失败，请稍后重试。"
      );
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
    const md5Id = "clean:" + book.id;
    const bookMd5 = book.book_md5 || window.localBookMd5s?.get(md5Id) || "";
    const md5Text = bookMd5 || (crawled > 0 ? "待核对" : "暂无正文");
    flags.push(`<span class="badge-flag book-md5-tag" data-local-book-md5="${escapeHtml(md5Id)}" data-canonical-md5="${escapeHtml(book.book_md5 || "")}" data-empty="${crawled > 0 ? "0" : "1"}" title="原文版整书内容 MD5">book_md5: ${escapeHtml(md5Text)}</span>`);
    const publicBookId=book.tts_book_id||book.book_id||"";
    if(publicBookId)flags.push(`<span class="badge-flag book-md5-tag" title="${escapeHtml(publicBookId)}">book_id: ${escapeHtml(publicBookId)}</span>`);
    if (book.simplified_status === "done" && book.has_simplified) {
      flags.push(`<span class="badge-flag">简体版</span>`);
    }
    const serialStatus = serialStatusValue(book);
    const localUpload = Boolean(book.is_local_upload);
    if (book.upload_source === "IP上传") {
      flags.push('<span class="badge-flag" title="从批量合成上传入口导入工作台">IP上传</span>');
    }
    if (!localUpload) {
      flags.push(
        `<button type="button" class="badge-flag serial-status-tag is-${serialStatus}" data-action="serial-status" title="点击修改连载状态">${escapeHtml(SERIAL_STATUS_LABELS[serialStatus])}</button>`
      );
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
    actions.push(
      `<button type="button" class="btn btn-secondary btn-sm" data-action="view" title="查看书籍信息">${icon("eye")}<span>查看</span></button>`
    );
    if (crawled > 0 && !book.original_simplified) {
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
      const conversionProvider = bookSimplifiedProvider(book);
      const defaultProvider = state.translation.defaultProvider || "";
      if (conversionProvider === defaultProvider) {
        const providerLabel =
          translationProviderLabel(conversionProvider) || "当前默认翻译";
        actions.push(
          `<button type="button" class="btn btn-secondary btn-sm" data-action="switch-engine" ${crawlBusy ? "disabled" : ""} title="当前简体版由${escapeHtml(providerLabel)}转换，点击选择其他引擎重新转换">${icon("refresh")}切换为其他引擎翻译</button>`
        );
      } else {
        actions.push(
          `<button type="button" class="link-action" data-action="reconvert" ${reconverting || crawlBusy ? "disabled" : ""}>${reconverting ? "正在提交…" : "重新转换"}</button>`
        );
      }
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

    if (total > 0 && crawled === total) {
      const publishing = state.actionBusy.has(book.id + ":publish");
      actions.push(`<button type="button" class="btn btn-primary btn-sm" data-action="publish" ${activeTaskBusy || publishing ? "disabled" : ""}>${publishing ? "正在打开…" : "打开阅读库"}</button>`);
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

    if (
      (status === "completed" || status === "partial" || status === "failed") &&
      total > 0 &&
      !activeTaskBusy &&
      !localUpload &&
      !(status === "completed" && serialStatus === "completed")
    ) {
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

  // 轮询刷新时不能整段重写书库：替换掉正在 :hover 的 .book-card 会让
  // transform 过渡从头播放，鼠标停在卡片上时就会规律地“跳”一下。
  let libraryMd5Signature = "";
  let libraryFocus=null;
  function libraryTargetFromHash(){
    const match=/^#library\?(.*)$/.exec(location.hash);
    if(!match)return null;
    const q=new URLSearchParams(match[1]),bookId=(q.get("book_id")||"").trim();
    return bookId?{bookId,workId:(q.get("work_id")||"").trim(),fresh:false,attempted:false}:null;
  }
  function setLibraryFocusStatus(message,kind){
    const el=document.getElementById("libraryFocusStatus");
    if(!el)return;el.hidden=!message;el.dataset.kind=kind||"";setElementText(el,message||"");
  }
  function setupLibraryFocus(){
    libraryFocus=libraryTargetFromHash();
    if(libraryFocus){
      // Explicit navigation clears prior search once; normal polling/search remains untouched.
      state.query="";els.searchInput.value="";
      setLibraryFocusStatus("正在按 book_id 定位目标正文…","waiting");
      if(state.loaded)refreshDashboard();
    }else{setLibraryFocusStatus("",null);}
    for(const card of els.bookList.children)card.classList.remove("is-library-target");
  }
  function applyLibraryFocus(){
    const target=libraryFocus;
    if(!target||!target.fresh)return;
    const same=state.books.filter(book=>String(book.book_id||book.tts_book_id||"")===target.bookId);
    const match=same.length===1?same[0]:same.find(book=>target.workId&&String(book.work_id||book.id)===target.workId);
    const card=match&&Array.from(els.bookList.children).find(node=>node.dataset.id===String(match.id));
    for(const node of els.bookList.children)node.classList.toggle("is-library-target",node===card);
    if(!match){
      setLibraryFocusStatus(same.length?"目标 book_id 对应多个当前记录，无法唯一定位。":"目标正文版本已变化或未在清洗书库，不会跳到同名的其他版本。","warning");
      target.attempted=true;return;
    }
    if(!card){setLibraryFocusStatus("已核实目标正文，当前搜索条件未显示它。","waiting");return;}
    setLibraryFocusStatus("已定位正文：《"+(match.title||target.bookId)+"》","found");
    if(target.attempted)return;
    target.attempted=true;
    requestAnimationFrame(()=>{
      if(libraryFocus!==target||!card.isConnected||!card.classList.contains("is-library-target"))return;
      card.setAttribute("tabindex","-1");card.focus({preventScroll:true});card.scrollIntoView({block:"center",behavior:"instant"});
    });
  }
  function renderBooks() {
    if (!state.loaded) return;
    const allBooks = state.books;
    const md5Signature = JSON.stringify(allBooks.map(b => [b.id, b.updated_at, b.crawled_chapters, b.word_count]));
    if (md5Signature !== libraryMd5Signature) {
      libraryMd5Signature = md5Signature;
      if(allBooks.some(b=>!Object.hasOwn(b,"book_md5"))) window.refreshLocalBookMd5s?.();
    }
    const query = state.query.trim().toLowerCase();
    const filtered = query
      ? allBooks.filter((book) => `${book.title || ""} ${book.author || ""}`.toLowerCase().includes(query))
      : allBooks;

    setElementText(
      els.libraryCount,
      query
        ? `${formatNumber(filtered.length)} / ${formatNumber(allBooks.length)} 本`
        : `${formatNumber(allBooks.length)} 本`
    );

    if (allBooks.length === 0) {
      els.bookList.innerHTML = "";
      els.emptyState.hidden = false;
      els.noResults.hidden = true;
      applyLibraryFocus();return;
    }
    if (filtered.length === 0) {
      els.bookList.innerHTML = "";
      els.emptyState.hidden = true;
      els.noResults.hidden = false;
      applyLibraryFocus();return;
    }
    els.emptyState.hidden = true;
    els.noResults.hidden = true;
    const cards = filtered.map(bookCardHtml);
    const existing = Array.from(els.bookList.children);
    const canPatch =
      existing.length === cards.length &&
      existing.every(
        (card, index) =>
          card.classList.contains("book-card") &&
          card.dataset.id === String(filtered[index].id)
      );
    if (!canPatch) {
      els.bookList.innerHTML = cards.join("");
      Array.from(els.bookList.children).forEach((card, index) => {
        patchedElementHtml.set(card, cards[index]);
      });
      applyLibraryFocus();return;
    }
    existing.forEach((card, index) => {
      patchElementHtml(card, cards[index]);
    });
    applyLibraryFocus();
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
    const nextSite =
      isSearchSite(site) || site === "b111" || site === "kanunu" ? site : "b111";
    state.activeSite = nextSite;
    $$(".site-option", els.sitePicker).forEach((button) => {
      const active = button.dataset.site === nextSite;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const searchSite = isSearchSite(nextSite);
    const copy = searchSite ? SEARCH_SITES[nextSite] : null;
    els.urlPanel.hidden = searchSite;
    els.searchPanel.hidden = !searchSite;
    els.quickLinks.hidden = searchSite || nextSite !== "b111";
    els.urlHint.textContent = copy
      ? copy.hint
      : URL_SITE_HINTS[nextSite] || "支持作品详情页和章节目录页";
    if (copy) els.bookSearchInput.placeholder = copy.placeholder;
    els.urlField.classList.remove("is-error");
    els.bookSearchField.classList.remove("is-error");
    if (focus) {
      (searchSite ? els.bookSearchInput : els.urlInput).focus();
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
      const site = state.activeSite;
      const data = await requestJson(
        `/api/search?site=${encodeURIComponent(site)}&q=${encodeURIComponent(query)}`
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
    if (isSearchSite(state.activeSite)) {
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
  const modalFocusReturn = new WeakMap();

  function topVisibleModal() {
    const visible = $$(".modal-backdrop:not([hidden])");
    return visible.length ? visible[visible.length - 1] : null;
  }

  function openModal(modalElement, focusTarget = null) {
    modalFocusReturn.set(modalElement, document.activeElement);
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
        if (state.chapters.reader && state.chapters.reader.saving) return;
        if (
          state.chapters.editor &&
          chapterEditorIsDirty() &&
          !window.confirm("当前章节正文尚未保存，关闭后将被丢弃。确定关闭吗？")
        ) {
          return;
        }
        if (
          state.chapters.reader &&
          state.chapters.reader.editing &&
          chapterReaderEditIsDirty(state.chapters.reader) &&
          !window.confirm("当前修改尚未保存，关闭后将被丢弃。确定关闭吗？")
        ) {
          return;
        }
      }
      if (modalId === "settingsModal") {
        if (state.keywords && (state.keywords.busy || state.keywords.applying)) return;
        if (state.rateLimits && state.rateLimits.saving) return;
        if (state.settings && state.settings.thresholdSaving) return;
      }
      if (modalId === "chapterDeleteModal" && state.chapterDelete && state.chapterDelete.busy) return;
      if (modalId === "chapterInsertModal" && state.chapterInsert && state.chapterInsert.busy) return;
      if (modalId === "confirmModal" && state.confirm && state.confirm.busy) return;
      if (modalId === "stopTaskModal" && state.stopTask && state.stopTask.busy) return;
      if (modalId === "switchEngineModal" && state.switchEngine && state.switchEngine.busy) return;
      if (modalId === "serialStatusModal" && state.serialStatus && state.serialStatus.busy) return;
      if (modalId === "uploadModal" && state.upload && state.upload.submitting) return;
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
      Narrator.close();
      state.chapters.requestId += 1;
      state.chapters = createEmptyChaptersState();
    }
    if (modalId === "serialStatusModal") state.serialStatus = null;
    if (modalId === "settingsModal") {
      state.keywords.requestId += 1;
      state.keywords = createEmptyKeywordState();
      els.keywordInput.value = "";
      showModalError(els.keywordError, "");
      if (state.rateLimits) state.rateLimits.requestId += 1;
      state.rateLimits = null;
      showModalError(els.rateLimitError, "");
      state.settings.thresholdRequestId += 1;
      state.settings.thresholdLoading = false;
      state.settings.thresholdSaving = false;
      state.settings.thresholdDirty = false;
      state.settings.thresholdError = "";
      state.settings.tab = "translation";
      showModalError(els.chapterThresholdError, "");
    }
    if (modalId === "chapterDeleteModal") state.chapterDelete = null;
    if (modalId === "chapterInsertModal") state.chapterInsert = null;
    if (modalId === "uploadModal") {
      state.upload = null;
      els.uploadForm.reset();
      els.uploadFileInput.value = "";
      showModalError(els.uploadError, "");
    }
    if (modalId === "confirmModal") state.confirm = null;
    if (modalId === "stopTaskModal") state.stopTask = null;
    if (modalId === "switchEngineModal") state.switchEngine = null;
    if (!document.querySelector(".modal-backdrop:not([hidden])")) {
      document.body.classList.remove("modal-open");
    }
    const previous = modalFocusReturn.get(modal);
    modalFocusReturn.delete(modal);
    if (previous && typeof previous.focus === "function" && document.contains(previous)) {
      previous.focus();
    }
  }

  function handleGlobalKeydown(event) {
    const modal = topVisibleModal();
    if (!modal) return;
    if (event.key === "Escape") {
      event.preventDefault();
      if (modal.id === "chaptersModal" && state.chapters) {
        if (state.chapters.editor) {
          closeChapterEditor();
          return;
        }
        if (state.chapters.reader) {
          closeChapterReader();
          return;
        }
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

  function updateSearchSummary() {
    const search = state.search;
    if (!search) return;
    if (search.loading) {
      els.searchSummary.textContent = "正在搜索…";
      return;
    }
    if (!search.loaded) {
      els.searchSummary.textContent = "输入书名搜索后，这里会列出搜索结果。";
      return;
    }
    if (!search.books.length) {
      els.searchSummary.textContent = "没有找到匹配的小说，请换一个关键词。";
      return;
    }
    const totalPages = Math.max(1, Number(search.totalPages) || 1);
    els.searchSummary.textContent = `第 ${search.page} / ${totalPages} 页 · 已加载 ${search.books.length} 本小说`;
  }

  function updateSearchMoreButton() {
    const search = state.search;
    const show = Boolean(search && search.loaded && search.hasNext);
    els.searchMoreBtn.hidden = !show;
    els.searchMoreBtn.disabled = Boolean(search && search.loadingMore);
    if (!show) return;
    const nextPage = (Number(search.page) || 1) + 1;
    els.searchMoreLabel.textContent = search.loadingMore
      ? "加载中…"
      : `多加载 1 页（第 ${nextPage} 页）`;
    els.searchMoreBtn.title = `继续加载第 ${nextPage} 页搜索结果`;
  }

  function renderSearchResults() {
    if (!state.search) return;
    updateSearchMoreButton();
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
        const metaParts = [];
        if (book.author) metaParts.push(`<span>作者：${escapeHtml(book.author)}</span>`);
        if (book.word_count) metaParts.push(`<span>${escapeHtml(book.word_count)}</span>`);
        if (book.status) metaParts.push(`<span class="search-row-status">${escapeHtml(book.status)}</span>`);
        const metaHtml = metaParts.length ? `<p class="search-row-meta">${metaParts.join("")}</p>` : "";
        return `
          <article class="search-row" role="listitem">
            <span class="rank-index">${String(index + 1).padStart(2, "0")}</span>
            <div class="search-row-main">
              <h3 class="search-row-title">${escapeHtml(book.title || "未命名")}</h3>
              ${metaHtml}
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
    const site = SEARCH_SITES[data.site]
      ? data.site
      : isSearchSite(state.activeSite)
        ? state.activeSite
        : "hjwzw";
    const requestId = (state.search ? state.search.requestId : 0) + 1;
    state.search = {
      ...createEmptySearchState(),
      site,
      query: data.query || "",
      books,
      loaded: true,
      page: Number(data.page) || 1,
      totalPages: Number(data.total_pages) || 1,
      hasNext: Boolean(data.has_next),
      requestId,
    };
    els.searchModalInput.value = data.query || "";
    els.searchModalInput.placeholder = SEARCH_SITES[site].placeholder;
    els.searchKicker.textContent = SEARCH_SITES[site].name;
    showModalError(els.searchError, "");
    setSearchModalBusy(false);
    updateSearchSummary();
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
    const site = searchState.site || state.activeSite || "hjwzw";
    const requestId = ++searchState.requestId;
    showModalError(els.searchError, "");
    setSearchModalBusy(true);
    updateSearchSummary();
    renderSearchResults();
    try {
      const data = await requestJson(
        `/api/search?site=${encodeURIComponent(site)}&q=${encodeURIComponent(query)}&page=1`
      );
      if (state.search !== searchState || requestId !== searchState.requestId) return;
      searchState.query = data.query || query;
      searchState.books = Array.isArray(data.books) ? data.books : [];
      searchState.page = Number(data.page) || 1;
      searchState.totalPages = Number(data.total_pages) || 1;
      searchState.hasNext = Boolean(data.has_next);
      searchState.loaded = true;
      updateSearchSummary();
    } catch (error) {
      if (state.search !== searchState || requestId !== searchState.requestId) return;
      searchState.books = [];
      searchState.page = 1;
      searchState.totalPages = 1;
      searchState.hasNext = false;
      searchState.loaded = true;
      updateSearchSummary();
      showModalError(els.searchError, error.message || "搜索失败，请稍后重试。");
    } finally {
      if (state.search === searchState && requestId === searchState.requestId) {
        setSearchModalBusy(false);
        updateSearchSummary();
        renderSearchResults();
      }
    }
  }

  async function loadMoreSearchResults() {
    if (
      !state.search ||
      state.search.loading ||
      state.search.loadingMore ||
      !state.search.hasNext
    ) {
      return;
    }
    const searchState = state.search;
    const site = searchState.site || state.activeSite;
    const nextPage = (Number(searchState.page) || 1) + 1;
    const requestId = ++searchState.requestId;
    searchState.loadingMore = true;
    showModalError(els.searchError, "");
    updateSearchMoreButton();
    try {
      const data = await requestJson(
        `/api/search?site=${encodeURIComponent(site)}&q=${encodeURIComponent(
          searchState.query
        )}&page=${nextPage}`
      );
      if (state.search !== searchState || requestId !== searchState.requestId) return;
      const incoming = Array.isArray(data.books) ? data.books : [];
      const known = new Set(searchState.books.map((book) => book.url));
      const fresh = incoming.filter((book) => book && !known.has(book.url));
      searchState.books = searchState.books.concat(fresh);
      searchState.page = Number(data.page) || nextPage;
      searchState.totalPages = Number(data.total_pages) || searchState.totalPages;
      searchState.hasNext = Boolean(data.has_next) && incoming.length > 0;
      updateSearchSummary();
      if (!incoming.length) showModalError(els.searchError, "没有更多搜索结果了。");
    } catch (error) {
      if (state.search !== searchState || requestId !== searchState.requestId) return;
      showModalError(els.searchError, error.message || "加载下一页失败，请稍后重试。");
    } finally {
      if (state.search === searchState && requestId === searchState.requestId) {
        searchState.loadingMore = false;
        updateSearchMoreButton();
        renderSearchResults();
        els.searchResults.scrollTop = els.searchResults.scrollHeight;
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
        body: JSON.stringify({
          url,
          title: book && book.title ? String(book.title) : undefined,
        }),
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
    const statuses = {};
    for (const [url, item] of browse.selected) {
      if (item && item.status) statuses[url] = item.status;
    }
    setBrowseSubmitError("");
    setBrowseSubmitting(true);
    try {
      const data = await requestJson("/api/crawl", {
        method: "POST",
        body: JSON.stringify({ urls, statuses }),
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

  function chapterVolumeTitleMap(chapters) {
    const titles = new Map();
    let current = "";
    for (const chapter of chapters || []) {
      if (!chapter) continue;
      if (chapter.kind === "volume") {
        current = String(chapter.title || "").trim();
        continue;
      }
      const hasOwnVolume = Object.prototype.hasOwnProperty.call(
        chapter,
        "volume_title"
      );
      const volume = hasOwnVolume
        ? String(chapter.volume_title || "").trim()
        : current;
      if (volume) titles.set(chapter.idx, volume);
    }
    return titles;
  }

  function chapterDisplayTitle(chapter, volumeTitles) {
    const title = chapter.simplified_title || chapter.title || "未命名章节";
    const volume =
      chapter.simplified_volume_title ||
      (volumeTitles ? volumeTitles.get(chapter.idx) || "" : "");
    return volume ? `${volume}  ${title}` : title;
  }

  function chapterOrdinal(chapter) {
    // 卷条目只负责分组，不占章节序号；旧接口没有 ordinal 时退回 idx。
    const value = chapter ? chapter.ordinal : null;
    return value == null ? Number(chapter && chapter.idx) || 0 : Number(value);
  }

  function chapterListCounts(chapters) {
    let failed = 0;
    let downloaded = 0;
    let noncompliant = 0;
    for (const chapter of chapters || []) {
      if (chapter.kind === "volume") continue;
      if (!chapter.crawled) failed += 1;
      else if (chapter.noncompliant) noncompliant += 1;
      else downloaded += 1;
    }
    return { failed, noncompliant, downloaded };
  }

  function chapterReadableEntries(chapters) {
    return (chapters || []).filter(
      (chapter) => chapter.kind !== "volume" && chapter.crawled
    );
  }

  function chaptersFiltered() {
    const chapters = state.chapters;
    const tab = chapters.tab;
    const query = chapters.query.trim().toLowerCase();
    const volumeTitles = chapterVolumeTitleMap(chapters.chapters);
    return chapters.chapters.filter((chapter) => {
      // 卷条目只是分组标题，不单独显示；它的标题会写在每一章前面。
      if (chapter.kind === "volume") return false;
      if (tab === "failed") {
        if (chapter.crawled) return false;
      } else if (tab === "noncompliant") {
        if (!chapter.crawled || !chapter.noncompliant) return false;
      } else if (!chapter.crawled || chapter.noncompliant) {
        return false;
      }
      if (!query) return true;
      const displayTitle = chapterDisplayTitle(chapter, volumeTitles);
      return `${chapterOrdinal(chapter)} ${displayTitle}`
        .toLowerCase()
        .includes(query);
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
    const noncompliant = chapters.tab === "noncompliant";
    const locked = Boolean(chapters.book && chapters.book.active_task_kind);
    const volumeTitles = chapterVolumeTitleMap(chapters.chapters);
    const rows = items
      .map((chapter) => {
        const displayTitle = chapterDisplayTitle(chapter, volumeTitles);
        const sourceUrl = safeHttpUrl(chapter.url);
        const source = sourceUrl
          ? `<a class="chapter-source-link" href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer" title="打开原章节页">${icon("external")}<span class="sr-only">打开原章节页</span></a>`
          : "";
        const label = failed ? "补救" : "替换";
        const title = failed ? `补救《${displayTitle}》` : `替换《${displayTitle}》`;
        const actionTitle = locked ? "任务进行中，暂时不能替换章节" : title;
        const action = `<button type="button" class="btn btn-secondary btn-sm" data-chapter-edit="${chapter.idx}" ${locked ? "disabled" : ""} title="${escapeHtml(actionTitle)}" aria-label="${escapeHtml(actionTitle)}">${icon("edit")}<span>${label}</span></button>`;
        const deleteTitle = `删除《${displayTitle}》`;
        const deleteAction = `<button type="button" class="btn btn-danger btn-sm" data-chapter-delete="${chapter.idx}" ${locked ? "disabled" : ""} title="${escapeHtml(locked ? "任务进行中，暂时不能删除章节" : deleteTitle)}" aria-label="${escapeHtml(deleteTitle)}">${icon("trash")}<span>删除</span></button>`;
        const readTitle = `阅读《${displayTitle}》`;
        const read = failed
          ? ""
          : `<button type="button" class="chapter-read-btn" data-chapter-read="${chapter.idx}" title="${escapeHtml(readTitle)}" aria-label="${escapeHtml(readTitle)}">${icon("eye")}<span>阅读</span></button>`;
        const insertTitle = `在第 ${formatNumber(chapterOrdinal(chapter))} 章前后插入章节`;
        const insertTitleText = locked ? "任务进行中，暂时不能插入章节" : insertTitle;
        const insert = `<button type="button" class="chapter-read-btn chapter-insert-btn" data-chapter-insert="${chapter.idx}" ${locked ? "disabled" : ""} title="${escapeHtml(insertTitleText)}" aria-label="${escapeHtml(insertTitleText)}">${icon("plus")}<span>插入</span></button>`;
        if (failed) {
          return `
            <tr>
              <td class="chapter-index-col">${formatNumber(chapterOrdinal(chapter))}</td>
              <td class="chapter-title-col"><span class="chapter-title-text">${escapeHtml(displayTitle)}</span>${insert}${source}</td>
              <td class="chapter-action-col"><div class="chapter-row-actions">${action}${deleteAction}</div></td>
            </tr>
          `;
        }
        return `
          <tr>
            <td class="chapter-index-col">${formatNumber(chapterOrdinal(chapter))}</td>
            <td class="chapter-title-col"><span class="chapter-title-text">${escapeHtml(displayTitle)}</span>${read}${insert}${source}</td>
            <td class="chapter-words-col browse-num">${chapter.word_count ? `${formatNumber(chapter.word_count)} 字` : "—"}</td>
            <td class="chapter-updated-col browse-num">${escapeHtml(formatDate(chapter.crawled_at))}</td>
            <td class="chapter-action-col"><div class="chapter-row-actions">${action}${deleteAction}</div></td>
          </tr>
        `;
      })
      .join("");
    const heading = failed
      ? `<tr>
          <th class="chapter-index-col" title="按全部章节顺序编号，不合规章节也占号；卷条目不占号">序号</th>
          <th class="chapter-title-col">章节名称</th>
          <th class="chapter-action-col">操作</th>
        </tr>`
      : `<tr>
          <th class="chapter-index-col" title="按全部章节顺序编号，不合规章节也占号；卷条目不占号">序号</th>
          <th class="chapter-title-col">章节名称</th>
          <th class="chapter-words-col">字数</th>
          <th class="chapter-updated-col">更新时间</th>
          <th class="chapter-action-col">操作</th>
        </tr>`;
    return `
      <div class="chapter-table-wrap">
        <table class="browse-table chapter-table${failed ? " is-failed" : ""}${noncompliant ? " is-noncompliant" : ""}">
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
      } else if (chapters.tab === "noncompliant") {
        els.chaptersList.innerHTML = chapterPanelHtml({
          iconName: "check",
          title: "没有不合规章节",
          text: "已下载章节的字数都不少于设定阈值，可以在「已下载章节」中查看正文。",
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
    const volumeTitles = chapterVolumeTitleMap(chapters.chapters);
    els.chapterEditorTitle.textContent =
      `第 ${formatNumber(editor.ordinal ?? editor.idx)} 章 · ${chapterDisplayTitle(editor, volumeTitles)}`;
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
        ? "上传的 TXT 会自动识别 UTF-8 / GBK / Big5 编码；保存时会应用屏蔽词，并清除旧的简体版。"
        : "保存时会应用屏蔽词；已经生成的简体版会被清除，需要重新转换。";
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

  function chapterReaderPanelHtml({ iconName = "file", title, text, spinning = false, error = false, retry = false }) {
    return `
      <div class="browse-panel chapter-panel${error ? " is-error" : ""}">
        <span class="panel-icon${spinning ? " is-spinner" : ""}">${spinning ? icon("loader", "spin") : icon(iconName)}</span>
        <h3>${escapeHtml(title)}</h3>
        ${text ? `<p>${escapeHtml(text)}</p>` : ""}
        ${retry ? `<button type="button" class="btn btn-secondary" data-chapter-reader-retry>重试</button>` : ""}
      </div>
    `;
  }

  function chapterReaderDisplayContent(reader) {
    if (!reader) return "";
    return String(
      reader.mode === "simplified" ? reader.simplifiedContent || "" : reader.content || ""
    );
  }

  function chapterReaderDisplayTitle(reader) {
    if (!reader) return "";
    if (reader.mode === "simplified" && reader.simplifiedTitle) {
      return reader.simplifiedTitle;
    }
    return reader.title || "";
  }

  function chapterReaderDisplayVolume(reader) {
    if (!reader) return "";
    if (reader.mode === "simplified" && reader.simplifiedVolumeTitle) {
      return reader.simplifiedVolumeTitle;
    }
    return reader.volumeTitle || "";
  }

  function chapterReaderEditValue(reader) {
    if (!reader || !reader.editing) return "";
    const textarea = $("#chapterReaderTextarea", els.chapterReaderPane);
    return textarea ? textarea.value : String(reader.draft || "");
  }

  function chapterReaderTitleEditValue(reader) {
    if (!reader || !reader.editing) return "";
    const input = els.chapterReaderTitleInput;
    return input ? input.value : String(reader.draftTitle || "");
  }

  function chapterReaderVolumeTitleEditValue(reader) {
    if (!reader || !reader.editing) return "";
    const input = els.chapterReaderVolumeInput;
    return input ? input.value : String(reader.draftVolumeTitle || "");
  }

  function chapterReaderEditIsDirty(reader = state.chapters && state.chapters.reader) {
    if (!reader || !reader.editing) return false;
    if (chapterReaderEditValue(reader) !== String(reader.editBase || "")) return true;
    if (
      chapterReaderTitleEditValue(reader).trim() !==
      String(reader.editBaseTitle || "").trim()
    ) {
      return true;
    }
    if (
      chapterReaderVolumeTitleEditValue(reader).trim() !==
      String(reader.editBaseVolumeTitle || "").trim()
    ) {
      return true;
    }
    return false;
  }

  function chapterReaderCountWords(text) {
    return String(text || "").replace(/\s+/g, "").length;
  }

  function renderChapterReaderUi() {
    const chapters = state.chapters;
    const reader = chapters && chapters.reader;
    if (!reader) return;
    Narrator.close();
    const editing = Boolean(reader.editing);
    const busy = Boolean(reader.saving);
    const loaded = Boolean(reader.loaded && !reader.loading && !reader.error);
    const hasSimplified = Boolean(reader.simplifiedAvailable);
    const showingSimplified = loaded && hasSimplified && reader.mode === "simplified";
    const activeTask = Boolean(chapters.book && chapters.book.active_task_kind);

    els.chapterReaderKicker.textContent = `本地阅读 · 第 ${formatNumber(reader.ordinal ?? reader.idx)} 章`;
    const volumeTitles = chapterVolumeTitleMap(chapters.chapters);
    const headingTitle = chapterReaderDisplayTitle(reader) || "未命名章节";
    const headingVolume = chapterReaderDisplayVolume(reader) || "";
    els.chapterReaderTitle.textContent = headingTitle;
    els.chapterReaderVolume.textContent = headingVolume;
    els.chapterReaderTitle.hidden = editing;
    els.chapterReaderVolume.hidden = editing || !headingVolume;
    els.chaptersHeadVolumeDivider.hidden = editing ? false : !headingVolume;
    els.chapterReaderTitleInput.hidden = !editing;
    els.chapterReaderVolumeInput.hidden = !editing;
    if (editing) {
      els.chapterReaderTitleInput.value = String(
        reader.draftTitle == null ? headingTitle : reader.draftTitle
      );
      els.chapterReaderVolumeInput.value = String(
        reader.draftVolumeTitle == null ? headingVolume : reader.draftVolumeTitle
      );
      els.chapterReaderTitleInput.disabled = busy;
      els.chapterReaderVolumeInput.disabled = busy;
    }
    const meta = [];
    if (chapters.book && chapters.book.title) meta.push(`《${chapters.book.title}》`);
    if (loaded) {
      meta.push(`${formatNumber(chapterReaderCountWords(chapterReaderDisplayContent(reader)))} 字`);
    }
    if (loaded && reader.isSimplified) meta.push("本章原文已是简体");
    if (reader.crawledAt) meta.push(`更新于 ${formatDate(reader.crawledAt)}`);
    if (reader.downloadedCount && reader.position) {
      meta.push(`已下载 ${formatNumber(reader.position)} / ${formatNumber(reader.downloadedCount)} 章`);
    }
    els.chapterReaderMeta.textContent = meta.join(" · ");
    els.chapterReaderVersionTag.hidden = !loaded;
    els.chapterReaderVersionTag.textContent = showingSimplified ? "简体版" : "原版";
    els.chapterReaderVersionTag.classList.toggle("is-simplified", showingSimplified);
    els.chapterReaderVersionBtn.hidden = !loaded || !hasSimplified || editing;
    els.chapterReaderVersionBtn.disabled = busy;
    els.chapterReaderVersionBtn.innerHTML = showingSimplified
      ? `${icon("refresh")}<span>阅读原版</span>`
      : `${icon("refresh")}<span>阅读简体</span>`;
    els.chapterReaderVersionBtn.title = showingSimplified
      ? "切换到章节原文"
      : "切换到简体版正文";
    els.chapterReaderEditBtn.hidden = !loaded || editing;
    els.chapterReaderEditBtn.disabled = busy || activeTask || showingSimplified;
    els.chapterReaderEditBtn.title = showingSimplified ? "简体仅预览；请先切换原版再编辑正文。" : activeTask
      ? "这本书有任务正在进行中，暂时不能修改章节。"
      : "修改这一章的卷名、章节名和正文";
    els.chapterReaderEditBtn.innerHTML = `${icon("edit")}<span>修改</span>`;
    els.chapterReaderSaveBtn.hidden = !editing;
    els.chapterReaderUndoBtn.hidden = !editing;
    els.chapterReaderSaveBtn.disabled = busy;
    els.chapterReaderUndoBtn.disabled = busy;
    els.chapterReaderSaveBtn.innerHTML = busy
      ? `${icon("loader", "spin")}<span>正在保存…</span>`
      : `${icon("check")}<span>保存</span>`;
    els.chapterReaderUndoBtn.innerHTML = `${icon("x")}<span>撤销</span>`;
    els.chapterReaderPrevBtn.disabled = reader.loading || busy || editing || !reader.prev;
    els.chapterReaderNextBtn.disabled = reader.loading || busy || editing || !reader.next;
    els.chapterReaderPrevBtn.title = editing
      ? "请先保存或撤销本次修改"
      : reader.prev
        ? `上一章：${chapterDisplayTitle(reader.prev, volumeTitles)}`
        : "没有上一章";
    els.chapterReaderNextBtn.title = editing
      ? "请先保存或撤销本次修改"
      : reader.next
        ? `下一章：${chapterDisplayTitle(reader.next, volumeTitles)}`
        : "没有下一章";
    els.chapterReaderNotice.textContent = reader.notice || "";
    els.chapterReaderNotice.hidden = !reader.notice || editing;
    els.chapterReaderError.textContent = reader.editError || "";
    els.chapterReaderError.hidden = !reader.editError;
    els.chapterReaderPane.classList.toggle("is-editing", editing && loaded);

    if (reader.loading) {
      els.chapterReaderPane.innerHTML = chapterReaderPanelHtml({
        iconName: "loader",
        title: "正在读取章节正文",
        text: "正在从本地书库读取这一章的正文…",
        spinning: true,
      });
      return;
    }
    if (reader.error) {
      els.chapterReaderPane.innerHTML = chapterReaderPanelHtml({
        iconName: "alert",
        title: "无法加载章节正文",
        text: reader.error,
        error: true,
        retry: true,
      });
      return;
    }
    if (editing) {
      const draft = String(reader.draft == null ? chapterReaderDisplayContent(reader) : reader.draft);
      els.chapterReaderPane.innerHTML = [
        '<div class="chapter-reader-editor">',
        '<textarea id="chapterReaderTextarea" class="chapter-reader-textarea" spellcheck="false"',
        ' aria-label="编辑章节正文" placeholder="在此输入章节正文……"></textarea>',
        "</div>",
      ].join("");
      const textarea = $("#chapterReaderTextarea", els.chapterReaderPane);
      if (textarea) {
        textarea.value = draft;
        textarea.disabled = busy;
      }
      return;
    }
    const paragraphs = chapterReaderDisplayContent(reader)
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    if (paragraphs.length === 0) {
      els.chapterReaderPane.innerHTML = chapterReaderPanelHtml({
        iconName: "file",
        title: "这一章暂时没有正文",
        text: showingSimplified
          ? "简体版中这一章的正文为空，可以切换到原版查看。"
          : "本地书库中这一章的正文为空。",
      });
      return;
    }
    els.chapterReaderPane.innerHTML = `<article class="chapter-reader-content">${paragraphs
      .map((paragraph) => `<p>${escapeHtml(paragraph)}</p>`)
      .join("")}</article>`;
    Narrator.open({
      url: `/api/books/${chapters.book.id}/chapters/${reader.idx}/speech`,
      edition: reader.mode, body: chapterReaderDisplayContent(reader), requestJson,
      autoplay: reader.autoplay,
      onListen: () => {
        chapters.lastListened = { idx: reader.idx, edition: reader.mode, title: reader.title };
      },
      next: reader.next ? () => openChapterReader(reader.next.idx, true, reader.mode) : null,
    });
    reader.autoplay = false;
  }

  async function loadChapterReader(chapters, reader) {
    try {
      const data = await requestJson(
        `/api/books/${encodeURIComponent(chapters.book.id)}/chapters/${reader.idx}`
      );
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      const chapter = data.chapter || {};
      reader.revision=data.book?.revision||null;
      reader.title = chapter.title || reader.title;
      reader.volumeTitle =
        chapter.volume_title != null
          ? String(chapter.volume_title || "")
          : chapterVolumeTitleMap(chapters.chapters).get(reader.idx) || "";
      reader.simplifiedTitle = chapter.simplified_title || "";
      reader.simplifiedVolumeTitle = chapter.simplified_volume_title || "";
      reader.content = chapter.content || "";
      reader.wordCount = Number(chapter.word_count || 0);
      reader.crawledAt = chapter.crawled_at || null;
      reader.url = chapter.url || reader.url;
      // 卷条目没有正文，上一章 / 下一章只在真正的章节之间跳转。
      const readable = chapterReadableEntries(chapters.chapters);
      const position = readable.findIndex((item) => item.idx === reader.idx);
      if (position >= 0) {
        reader.prev = position > 0 ? readable[position - 1] : null;
        reader.next = position + 1 < readable.length ? readable[position + 1] : null;
        reader.downloadedCount = readable.length;
        reader.position = position + 1;
      } else {
        reader.prev = data.prev || null;
        reader.next = data.next || null;
        reader.downloadedCount = Number(data.downloaded_count || 0);
        reader.position = data.downloaded_position || null;
      }
      reader.simplifiedAvailable = Boolean(chapter.simplified_available);
      reader.simplifiedContent = chapter.simplified_content || "";
      reader.isSimplified = Boolean(chapter.is_simplified);
      reader.mode = reader.simplifiedAvailable && reader.preferredEdition === "simplified" ? "simplified" : "original";
      reader.editing = false;
      reader.saving = false;
      reader.editError = "";
      reader.draft = "";
      reader.editBase = "";
      reader.draftTitle = "";
      reader.editBaseTitle = "";
      reader.draftVolumeTitle = "";
      reader.editBaseVolumeTitle = "";
      reader.loading = false;
      reader.loaded = true;
      reader.error = "";
      renderChapterReaderUi();
      els.chapterReaderPane.scrollTop = 0;
    } catch (error) {
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      reader.loading = false;
      const message = error.message || "加载章节正文失败。";
      reader.error =
        error.status === 404 && message.includes("页面不存在")
          ? "后台服务仍在运行旧版本，请先重启服务，再使用章节阅读。"
          : message;
      reader.editing = false;
      reader.saving = false;
      renderChapterReaderUi();
    }
  }

  function openChapterReader(idx, autoplay = false, preferredEdition = null) {
    const chapters = state.chapters;
    if (!chapters || !chapters.book) return;
    const chapter = chapters.chapters.find((item) => item.idx === idx);
    if (!chapter || !chapter.crawled) return;
    const reader = {
      idx,
      ordinal: chapter.ordinal,
      title: chapter.title || "未命名章节",
      volumeTitle:
        chapter.volume_title != null
          ? String(chapter.volume_title || "")
          : chapterVolumeTitleMap(chapters.chapters).get(idx) || "",
      simplifiedTitle: chapter.simplified_title || "",
      simplifiedVolumeTitle: chapter.simplified_volume_title || "",
      loading: true,
      loaded: false,
      error: "",
      content: "",
      simplifiedAvailable: false,
      simplifiedContent: "",
      isSimplified: Boolean(chapter.is_simplified),
      mode: "original",
      editing: false,
      saving: false,
      draft: "",
      editBase: "",
      draftTitle: "",
      editBaseTitle: "",
      draftVolumeTitle: "",
      editBaseVolumeTitle: "",
      editError: "",
      notice: "",
      wordCount: Number(chapter.word_count || 0),
      crawledAt: chapter.crawled_at || null,
      url: chapter.url || "",
      prev: null,
      next: null,
      downloadedCount: 0,
      position: null,
    };
    reader.autoplay = autoplay;
    reader.preferredEdition = preferredEdition;
    chapters.reader = reader;
    chapters.successNotice = "";
    renderChaptersModal();
    loadChapterReader(chapters, reader);
    window.requestAnimationFrame(() => {
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      els.chapterReaderPane.focus({ preventScroll: true });
    });
  }

  function closeChapterReader(force = false) {
    const chapters = state.chapters;
    if (!chapters || !chapters.reader) return false;
    const reader = chapters.reader;
    if (reader.saving) return false;
    if (
      !force &&
      reader.editing &&
      chapterReaderEditIsDirty(reader) &&
      !window.confirm("当前修改尚未保存，确定离开并放弃本次修改吗？")
    ) {
      return false;
    }
    const idx = chapters.reader.idx;
    chapters.reader = null;
    renderChaptersModal();
    window.requestAnimationFrame(() => {
      const button = els.chaptersList.querySelector(`[data-chapter-read="${idx}"]`);
      if (button) button.focus();
      else els.chapterSearch.focus();
    });
    return true;
  }

  function toggleChapterReaderVersion() {
    const chapters = state.chapters;
    const reader = chapters && chapters.reader;
    if (!chapters || !reader || reader.loading || reader.error || reader.editing) return;
    if (!reader.simplifiedAvailable) return;
    reader.mode = reader.mode === "simplified" ? "original" : "simplified";
    reader.notice = "";
    reader.editError = "";
    renderChaptersModal();
    els.chapterReaderPane.scrollTop = 0;
  }

  function startChapterReaderEdit() {
    const chapters = state.chapters;
    const reader = chapters && chapters.reader;
    if (!chapters || !reader || reader.loading || reader.error || reader.editing) return;
    if(reader.mode==="simplified"){showToast("请先切换原版再编辑正文。",{type:"warning"});return;}
    if (chapters.book && chapters.book.active_task_kind) {
      showToast("当前有任务正在进行中，任务完成后才能修改章节。", {
        type: "warning",
        title: "暂时不能修改",
      });
      return;
    }
    reader.editing = true;
    reader.saving = false;
    reader.editError = "";
    reader.notice = "";
    reader.editBase = chapterReaderDisplayContent(reader);
    reader.draft = reader.editBase;
    reader.editBaseTitle = chapterReaderDisplayTitle(reader) || "";
    reader.draftTitle = reader.editBaseTitle;
    reader.editBaseVolumeTitle = chapterReaderDisplayVolume(reader) || "";
    reader.draftVolumeTitle = reader.editBaseVolumeTitle;
    renderChaptersModal();
    window.requestAnimationFrame(() => {
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      const textarea = $("#chapterReaderTextarea", els.chapterReaderPane);
      if (!textarea) return;
      textarea.focus();
      textarea.setSelectionRange(0, 0);
      textarea.scrollTop = 0;
      els.chapterReaderPane.scrollTop = 0;
    });
  }

  function cancelChapterReaderEdit() {
    const chapters = state.chapters;
    const reader = chapters && chapters.reader;
    if (!chapters || !reader || !reader.editing || reader.saving) return;
    reader.editing = false;
    reader.saving = false;
    reader.editError = "";
    reader.draft = "";
    reader.editBase = "";
    reader.draftTitle = "";
    reader.editBaseTitle = "";
    reader.draftVolumeTitle = "";
    reader.editBaseVolumeTitle = "";
    renderChaptersModal();
    window.requestAnimationFrame(() => {
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      els.chapterReaderEditBtn.focus();
    });
  }

  async function saveChapterReaderEdit() {
    const chapters = state.chapters;
    const reader = chapters && chapters.reader;
    if (!chapters || !reader || !reader.editing || reader.saving || !chapters.book || reader.mode==="simplified") return;
    const content = chapterReaderEditValue(reader);
    const title = chapterReaderTitleEditValue(reader).trim();
    const volumeTitle = chapterReaderVolumeTitleEditValue(reader).trim();
    if (!title) {
      reader.editError = "章节名不能为空。";
      renderChapterReaderUi();
      const input = els.chapterReaderTitleInput;
      if (input) input.focus();
      return;
    }
    if (!content.trim()) {
      reader.editError = "章节正文不能为空。";
      renderChapterReaderUi();
      const textarea = $("#chapterReaderTextarea", els.chapterReaderPane);
      if (textarea) textarea.focus();
      return;
    }
    if (new TextEncoder().encode(content).length > CHAPTER_FILE_LIMIT) {
      reader.editError = `章节内容过大，最多支持 ${formatFileSize(CHAPTER_FILE_LIMIT)}。`;
      renderChapterReaderUi();
      return;
    }
    if (!chapterReaderEditIsDirty(reader)) {
      cancelChapterReaderEdit();
      return;
    }
    reader.draft = content;
    reader.draftTitle = title;
    reader.draftVolumeTitle = volumeTitle;
    reader.saving = true;
    reader.editError = "";
    renderChapterReaderUi();
    const bookId = chapters.book.id;
    const idx = reader.idx;
    const payload = {content,title,volume_title:volumeTitle,...(reader.revision?{expected_revision:reader.revision}:{})};
    try {
      const data = await requestJson(
        `/api/books/${encodeURIComponent(bookId)}/chapters/${idx}/replace`,
        { method: "POST", body: JSON.stringify(payload) }
      );
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      reader.saving = false;
      reader.editing = false;
      reader.draft = "";
      reader.editBase = "";
      reader.draftTitle = "";
      reader.editBaseTitle = "";
      reader.draftVolumeTitle = "";
      reader.editBaseVolumeTitle = "";
      const parts = ["修改已保存。"];
      if (data.simplified_invalidated) {
        parts.push("旧的简体版已清除，需要重新转换。");
      }
      if (data.keyword_filtered) {
        parts.push(
          Number(data.keyword_replacements || 0) > 0
            ? `已按屏蔽词移除 ${formatNumber(data.keyword_replacements)} 处字符串。`
            : "已按当前屏蔽词列表检查正文，未发现需要移除的字符串。"
        );
      }
      if (data.book) chapters.book = data.book;
      reader.loading = true;
      reader.loaded = false;
      reader.error = "";
      renderChaptersModal();
      await loadChapters(bookId);
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      await loadChapterReader(chapters, reader);
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      reader.notice = parts.join("");
      renderChapterReaderUi();
      await refreshDashboard();
    } catch (error) {
      if (state.chapters !== chapters || chapters.reader !== reader) return;
      reader.saving = false;
      reader.editError = error.message || "保存修改失败，请稍后重试。";
      renderChaptersModal();
      window.requestAnimationFrame(() => {
        if (state.chapters !== chapters || chapters.reader !== reader) return;
        const textarea = $("#chapterReaderTextarea", els.chapterReaderPane);
        if (!textarea) return;
        textarea.focus();
        textarea.setSelectionRange(content.length, content.length);
      });
    }
  }

  function retryChapterReader() {
    const chapters = state.chapters;
    const reader = chapters && chapters.reader;
    if (!chapters || !reader || reader.loading) return;
    reader.loading = true;
    reader.error = "";
    renderChapterReaderUi();
    loadChapterReader(chapters, reader);
  }

  function renderChaptersModal() {
    const chapters = state.chapters;
    if (!chapters || !chapters.book) return;
    const book = chapters.book;
    const editing = Boolean(chapters.editor);
    const reading = Boolean(chapters.reader);
    const activeKind = book.active_task_kind;
    const activeLabel =
      activeKind === "crawl" ? "爬取" : activeKind === "convert" ? "简体转换" : "后台";
    const statusLabel = STATUS_LABELS[book.status] || book.status || "";
    const chapterTotal =
      chapters.downloadedCount + chapters.noncompliantCount + chapters.failedCount;
    const crawledCount = chapters.downloadedCount + chapters.noncompliantCount;
    const noncompliantNote =
      chapters.noncompliantCount > 0
        ? `（含不合规章节 ${formatNumber(chapters.noncompliantCount)} 章）`
        : "";
    els.chaptersSummary.textContent = `《${book.title}》 · ${statusLabel} · 已获取 ${formatNumber(crawledCount)} / ${formatNumber(chapterTotal)} 章${noncompliantNote}`;
    els.chaptersSummary.title =
      "已获取包含已下载章节和不合规章节；不合规章节不计入「已下载章节」标签。";
    els.chaptersModal.classList.toggle("is-reading", reading);
    els.chaptersSummary.hidden = reading;
    els.chaptersHeadDivider.hidden = !reading;
    if (!reading) {
      els.chapterReaderTitle.hidden = true;
      els.chapterReaderVolume.hidden = true;
      els.chaptersHeadVolumeDivider.hidden = true;
      els.chapterReaderTitleInput.hidden = true;
      els.chapterReaderVolumeInput.hidden = true;
    }
    els.chapterFailedCount.textContent = formatNumber(chapters.failedCount);
    els.chapterNoncompliantCount.textContent = formatNumber(chapters.noncompliantCount);
    els.chapterDownloadedCount.textContent = formatNumber(chapters.downloadedCount);
    els.chapterFailedTab.classList.toggle("is-active", chapters.tab === "failed");
    els.chapterNoncompliantTab.classList.toggle("is-active", chapters.tab === "noncompliant");
    els.chapterDownloadedTab.classList.toggle("is-active", chapters.tab === "downloaded");
    els.chapterFailedTab.setAttribute("aria-selected", chapters.tab === "failed" ? "true" : "false");
    els.chapterNoncompliantTab.setAttribute("aria-selected", chapters.tab === "noncompliant" ? "true" : "false");
    els.chapterDownloadedTab.setAttribute("aria-selected", chapters.tab === "downloaded" ? "true" : "false");
    els.chapterFailedTab.disabled = chapters.loading;
    els.chapterNoncompliantTab.disabled = chapters.loading;
    els.chapterDownloadedTab.disabled = chapters.loading;
    els.chapterSearch.disabled = chapters.loading;
    if (els.chapterSearch.value !== chapters.query) {
      els.chapterSearch.value = chapters.query;
    }

    els.chaptersToolbar.hidden = editing || reading;
    els.chaptersList.hidden = editing || reading;
    els.chapterEditor.hidden = !editing;
    if (!reading) Narrator.close();
    const resume = $("#resumeSpeech");
    const last = chapters.lastListened;
    resume.hidden = !last || chapters.loading;
    resume.title = last?.title || "";
    resume.onclick = last ? () => openChapterReader(last.idx, false, last.edition) : null;
    els.chapterReader.hidden = !reading;
    const activeNotice =
      !editing && !reading && activeKind
        ? `当前有${activeLabel}任务正在进行中，任务完成后才能补救或替换章节。`
        : "";
    const successNotice =
      !editing && !reading && !activeKind ? chapters.successNotice || "" : "";
    const notice = activeNotice || successNotice;
    els.chaptersNotice.textContent = notice;
    els.chaptersNotice.hidden = !notice;
    els.chaptersNotice.classList.toggle("is-success", Boolean(successNotice));
    els.chapterEditorCancelBtn.hidden = !editing;
    els.chapterEditorSaveBtn.hidden = !editing;
    els.chapterReaderBackBtn.hidden = !reading;
    els.chaptersCloseBtn.hidden = editing || reading;
    const readerEditing = reading && Boolean(chapters.reader.editing);
    els.chaptersFootNote.textContent = editing
      ? "保存后会立即覆盖这一章的内容。"
      : reading
        ? readerEditing
          ? "卷名、章节名和正文的修改只在点击「保存」后生效；「撤销」会放弃本次全部修改。"
          : "正文读取自本地书库，阅读不会修改章节内容。"
        : activeKind
          ? "请等待当前任务结束后再补救或替换章节。"
          : "保存后会清除已生成的简体版。";
    const chaptersBusy =
      (editing && chapters.editor && chapters.editor.submitting) ||
      (reading && chapters.reader && chapters.reader.saving);
    $$("[data-close-modal='chaptersModal']", els.chaptersModal).forEach((button) => {
      button.disabled = Boolean(chaptersBusy);
    });

    if (editing) {
      renderChapterEditorUi();
    } else if (reading) {
      renderChapterReaderUi();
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
      chapters.lastListened = data.last_listened;
      let ordinal = 0;
      chapters.chapters = (
        Array.isArray(data.chapters) ? data.chapters : []
      ).map((chapter) => {
        if (chapter.kind === "volume") return { ...chapter, ordinal: null };
        ordinal += 1;
        return { ...chapter, ordinal };
      });
      const counts = chapterListCounts(chapters.chapters);
      chapters.failedCount = counts.failed;
      chapters.noncompliantCount = counts.noncompliant;
      chapters.downloadedCount = counts.downloaded;
      if (
        chapters.tab === "downloaded" &&
        chapters.downloadedCount === 0 &&
        chapters.noncompliantCount > 0
      ) {
        chapters.tab = "noncompliant";
      }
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
      expectedRevision:chapters.book.revision||null,
      idx: chapter.idx,
      ordinal: chapter.ordinal,
      title: chapter.title || "未命名章节",
      volume_title: chapter.volume_title || "",
      simplified_title: chapter.simplified_title || "",
      simplified_volume_title: chapter.simplified_volume_title || "",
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
    if(editor.expectedRevision)payload.expected_revision=editor.expectedRevision;
    const idx = editor.idx;
    const ordinal = editor.ordinal ?? idx;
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
        ? `第 ${formatNumber(ordinal)} 章已补救。`
        : `第 ${formatNumber(ordinal)} 章已替换。`;
      if (completedNow) {
        message = `第 ${formatNumber(ordinal)} 章已补救，全部章节已补齐。`;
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
        chapters.tab =
          data.chapter && data.chapter.noncompliant
            ? "noncompliant"
            : "downloaded";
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

  function setChapterDeleteBusy(busy) {
    const pending = state.chapterDelete;
    if (!pending) return;
    pending.busy = busy;
    els.chapterDeleteCancelBtn.disabled = busy;
    $$("[data-close-modal]", els.chapterDeleteModal).forEach((button) => {
      button.disabled = busy;
    });
    els.chapterDeleteConfirmBtn.disabled = busy;
    els.chapterDeleteConfirmLabel.textContent = busy ? "正在删除…" : "删除本章";
  }

  function openChapterDeleteModal(idx) {
    const chapters = state.chapters;
    if (!chapters || !chapters.book) return;
    if (chapters.book.active_task_kind) {
      showToast("当前有任务正在进行中，任务完成后才能删除章节。", {
        type: "warning",
        title: "暂时不能删除",
      });
      return;
    }
    const chapter = chapters.chapters.find((item) => item.idx === idx);
    if (!chapter || chapter.kind === "volume") return;
    const volumeTitles = chapterVolumeTitleMap(chapters.chapters);
    state.chapterDelete = {
      bookId: chapters.book.id,
      idx,
      ordinal: chapter.ordinal,
      displayTitle: chapterDisplayTitle(chapter, volumeTitles),
      busy: false,
    };
    els.chapterDeleteIndex.textContent = formatNumber(chapter.ordinal ?? idx);
    els.chapterDeleteName.textContent = state.chapterDelete.displayTitle;
    showModalError(els.chapterDeleteError, "");
    setChapterDeleteBusy(false);
    openModal(els.chapterDeleteModal, els.chapterDeleteCancelBtn);
  }

  async function confirmDeleteChapter() {
    const pending = state.chapterDelete;
    if (!pending || pending.busy) return;
    const chapters = state.chapters;
    showModalError(els.chapterDeleteError, "");
    setChapterDeleteBusy(true);
    try {
      const data = await requestJson(
        `/api/books/${encodeURIComponent(pending.bookId)}/chapters/${pending.idx}`,
        { method: "DELETE" }
      );
      state.chapterDelete = null;
      closeModal("chapterDeleteModal", true);
      const parts = [
        `第 ${formatNumber(pending.ordinal ?? pending.idx)} 章已删除。`,
      ];
      if (data.simplified_invalidated) {
        parts.push("旧的简体版已清除，需要重新转换。");
      }
      parts.push("该章及其后的清洗记录已清空，下次清洗会重新执行。");
      if (chapters && chapters.book && data.book) chapters.book = data.book;
      if (chapters) chapters.successNotice = parts.join("");
      await loadChapters(pending.bookId);
      await refreshDashboard();
      showToast(parts[0], { type: "success", title: "已删除本章" });
    } catch (error) {
      pending.busy = false;
      setChapterDeleteBusy(false);
      showModalError(
        els.chapterDeleteError,
        error.message || "删除本章失败，请稍后重试。"
      );
    }
  }

  function setChapterInsertBusy(busy) {
    const pending = state.chapterInsert;
    if (!pending) return;
    pending.busy = busy;
    els.chapterInsertCancelBtn.disabled = busy;
    $$("[data-close-modal]", els.chapterInsertModal).forEach((button) => {
      button.disabled = busy;
    });
    els.chapterInsertConfirmBtn.disabled = busy;
    els.chapterInsertConfirmLabel.textContent = busy ? "正在插入…" : "插入章节";
    els.chapterInsertText.disabled = busy;
    $$('input[name="chapterInsertPosition"]', els.chapterInsertModal).forEach((input) => {
      input.disabled = busy;
    });
  }

  function openChapterInsertModal(idx) {
    const chapters = state.chapters;
    if (!chapters || !chapters.book) return;
    if (chapters.book.active_task_kind) {
      showToast("当前有任务正在进行中，任务完成后才能插入章节。", {
        type: "warning",
        title: "暂时不能插入",
      });
      return;
    }
    const chapter = chapters.chapters.find((item) => item.idx === idx);
    if (!chapter || chapter.kind === "volume") return;
    const volumeTitles = chapterVolumeTitleMap(chapters.chapters);
    const displayTitle = chapterDisplayTitle(chapter, volumeTitles);
    state.chapterInsert = {
      bookId: chapters.book.id,
      idx: chapter.idx,
      ordinal: chapter.ordinal,
      displayTitle,
      busy: false,
    };
    els.chapterInsertAnchor.textContent =
      `第 ${formatNumber(chapter.ordinal ?? chapter.idx)} 章 · ${displayTitle}`;
    els.chapterInsertText.value = "";
    const afterInput = $('input[name="chapterInsertPosition"][value="after"]', els.chapterInsertModal);
    if (afterInput) afterInput.checked = true;
    showModalError(els.chapterInsertError, "");
    setChapterInsertBusy(false);
    openModal(els.chapterInsertModal, els.chapterInsertText);
    window.requestAnimationFrame(() => {
      if (state.chapterInsert) els.chapterInsertText.focus();
    });
  }

  function chapterInsertPosition() {
    const selected = $('input[name="chapterInsertPosition"]:checked', els.chapterInsertModal);
    return selected && selected.value === "before" ? "before" : "after";
  }

  async function confirmInsertChapter() {
    const pending = state.chapterInsert;
    if (!pending || pending.busy) return;
    const chapters = state.chapters;
    const text = els.chapterInsertText.value;
    if (!text.trim()) {
      showModalError(els.chapterInsertError, "请粘贴包含章节标题和正文的内容。");
      els.chapterInsertText.focus();
      return;
    }
    const position = chapterInsertPosition();
    showModalError(els.chapterInsertError, "");
    setChapterInsertBusy(true);
    try {
      const data = await requestJson(
        `/api/books/${encodeURIComponent(pending.bookId)}/chapters/${pending.idx}/insert`,
        {
          method: "POST",
          body: JSON.stringify({ position, text }),
        }
      );
      const inserted = Array.isArray(data.inserted) ? data.inserted : [];
      const names = inserted
        .map((item) => `《${item.title || "未命名章节"}》`)
        .join("、");
      const parts = [
        `已在此章${position === "before" ? "之前" : "之后"}插入 ${formatNumber(inserted.length)} 章${names ? `：${names}` : ""}。`,
      ];
      if (data.simplified_invalidated) {
        parts.push("旧的简体版已清除，需要重新转换。");
      }
      if (data.keyword_filtered && data.keyword_replacements) {
        parts.push(`已按屏蔽词移除 ${formatNumber(data.keyword_replacements)} 处字符串。`);
      }
      state.chapterInsert = null;
      closeModal("chapterInsertModal", true);
      if (chapters && chapters.book && data.book) chapters.book = data.book;
      if (chapters) chapters.successNotice = parts.join("");
      await loadChapters(pending.bookId);
      if (chapters && state.chapters === chapters) {
        const insertedIdx = inserted.length ? Number(inserted[0].idx) : null;
        const target = chapters.chapters.find((item) => item.idx === insertedIdx);
        if (target) {
          chapters.tab = target.noncompliant ? "noncompliant" : "downloaded";
          chapters.query = "";
          if (els.chapterSearch) els.chapterSearch.value = "";
          const order = chaptersFiltered().findIndex((item) => item.idx === insertedIdx);
          chapters.page = order >= 0 ? Math.max(1, Math.ceil((order + 1) / CHAPTER_PAGE_SIZE)) : 1;
          renderChaptersModal();
          scrollChapterListTop();
        }
      }
      await refreshDashboard();
      showToast(parts[0], { type: "success", title: "已插入章节" });
    } catch (error) {
      pending.busy = false;
      setChapterInsertBusy(false);
      showModalError(
        els.chapterInsertError,
        error.message || "插入章节失败，请稍后重试。"
      );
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
      if (
        !chapters.loading &&
        tab !== chapters.tab &&
        (tab === "failed" || tab === "noncompliant" || tab === "downloaded")
      ) {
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
    const readButton = event.target.closest("[data-chapter-read]");
    if (readButton) {
      if (readButton.disabled) return;
      openChapterReader(Number(readButton.dataset.chapterRead));
      return;
    }
    const insertButton = event.target.closest("[data-chapter-insert]");
    if (insertButton) {
      if (insertButton.disabled) return;
      openChapterInsertModal(Number(insertButton.dataset.chapterInsert));
      return;
    }
    if (event.target.closest("#chapterReaderBackBtn")) {
      closeChapterReader();
      return;
    }
    const readerNavButton = event.target.closest("#chapterReaderPrevBtn, #chapterReaderNextBtn");
    if (readerNavButton) {
      const reader = chapters.reader;
      if (!reader || reader.loading || reader.editing) return;
      const target = readerNavButton.id === "chapterReaderPrevBtn" ? reader.prev : reader.next;
      if (target) openChapterReader(target.idx);
      return;
    }
    if (event.target.closest("#chapterReaderVersionBtn")) {
      toggleChapterReaderVersion();
      return;
    }
    if (event.target.closest("#chapterReaderEditBtn")) {
      startChapterReaderEdit();
      return;
    }
    if (event.target.closest("#chapterReaderSaveBtn")) {
      saveChapterReaderEdit();
      return;
    }
    if (event.target.closest("#chapterReaderUndoBtn")) {
      cancelChapterReaderEdit();
      return;
    }
    if (event.target.closest("[data-chapter-reader-retry]")) {
      retryChapterReader();
      return;
    }
    const modeButton = event.target.closest("[data-chapter-mode]");
    if (modeButton) {
      setChapterEditorMode(modeButton.dataset.chapterMode);
      return;
    }
    const deleteButton = event.target.closest("[data-chapter-delete]");
    if (deleteButton) {
      if (deleteButton.disabled) return;
      openChapterDeleteModal(Number(deleteButton.dataset.chapterDelete));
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
    const readerFieldId = event.target.id;
    if (
      readerFieldId === "chapterReaderTextarea" ||
      readerFieldId === "chapterReaderTitleInput" ||
      readerFieldId === "chapterReaderVolumeInput"
    ) {
      const reader = chapters.reader;
      if (!reader || !reader.editing) return;
      if (readerFieldId === "chapterReaderTextarea") {
        reader.draft = event.target.value;
      } else if (readerFieldId === "chapterReaderTitleInput") {
        reader.draftTitle = event.target.value;
      } else {
        reader.draftVolumeTitle = event.target.value;
      }
      if (reader.editError) {
        reader.editError = "";
        els.chapterReaderError.textContent = "";
        els.chapterReaderError.hidden = true;
      }
      return;
    }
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
      return;
    }
    if (
      event.target &&
      (event.target.id === "chapterReaderTextarea" ||
        event.target.id === "chapterReaderTitleInput" ||
        event.target.id === "chapterReaderVolumeInput") &&
      (event.metaKey || event.ctrlKey) &&
      event.key.toLowerCase() === "s"
    ) {
      event.preventDefault();
      saveChapterReaderEdit();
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
      parts.push(`有 ${formatNumber(textErrors)} 本书处理失败，请稍后重试。`);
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
        els.settingsModal.hidden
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
        els.settingsModal.hidden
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
      if (state.keywords !== keywords || els.settingsModal.hidden) return;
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
      if (state.keywords !== keywords || els.settingsModal.hidden) return;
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
      if (state.keywords !== keywords || els.settingsModal.hidden) return;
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
        "将把当前关键词从历史书籍尚未处理的章节正文中移除；已经处理过的书籍和章节会跳过。是否继续？"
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
      if (state.keywords !== keywords || els.settingsModal.hidden) return;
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

  // ------------------------------------------------------------------ 上传整本 TXT
  function createEmptyUploadState() {
    return { fileBase64: "", fileName: "", fileSize: 0, submitting: false, error: "" };
  }

  function uploadTitleFromFilename(name) {
    const base = String(name || "").replace(/^.*[\\/]/, "");
    return base.replace(/\.txt$/i, "").trim().slice(0, 120);
  }

  function renderUploadState() {
    const upload = state.upload;
    if (!upload) return;
    const hasFile = Boolean(upload.fileBase64);
    els.uploadFileNote.textContent = hasFile
      ? `已选择 ${upload.fileName}（${formatFileSize(upload.fileSize)}）`
      : "尚未选择文件";
    els.uploadFileNote.classList.toggle("is-selected", hasFile);
    showModalError(els.uploadError, upload.error || "");
    els.uploadSubmitBtn.disabled = upload.submitting || !hasFile;
    els.uploadSubmitLabel.textContent = upload.submitting ? "正在添加…" : "添加到书库";
    els.uploadFileInput.disabled = upload.submitting;
    els.uploadTitleInput.disabled = upload.submitting;
    els.uploadAuthorInput.disabled = upload.submitting;
    els.uploadCancelBtn.disabled = upload.submitting;
    $$("[data-close-modal='uploadModal']", els.uploadModal).forEach((button) => {
      button.disabled = upload.submitting;
    });
  }

  function openUploadModal() {
    if (state.upload && state.upload.submitting) return;
    state.upload = createEmptyUploadState();
    els.uploadForm.reset();
    els.uploadFileInput.value = "";
    renderUploadState();
    openModal(els.uploadModal, els.uploadFileInput);
  }

  function clearUploadFile(errorMessage) {
    const upload = state.upload;
    if (!upload) return;
    upload.fileBase64 = "";
    upload.fileName = "";
    upload.fileSize = 0;
    upload.error = errorMessage || "";
    els.uploadFileInput.value = "";
    renderUploadState();
  }

  async function handleUploadFileChange(event) {
    const upload = state.upload;
    if (!upload || upload.submitting) return;
    const file = event.target.files && event.target.files[0];
    if (!file) {
      clearUploadFile("");
      return;
    }
    const name = file.name || "";
    const looksTextual =
      /\.txt$/i.test(name) || (file.type || "").toLowerCase() === "text/plain";
    if (!looksTextual) {
      clearUploadFile("请选择 TXT 文本文件。");
      return;
    }
    if (file.size === 0) {
      clearUploadFile("文件是空的，请重新选择。");
      return;
    }
    if (file.size > UPLOAD_FILE_LIMIT) {
      clearUploadFile(
        `文件过大，单个 TXT 文件不能超过 ${formatFileSize(UPLOAD_FILE_LIMIT)}。`
      );
      return;
    }
    upload.error = "";
    renderUploadState();
    try {
      const base64 = await fileToBase64(file);
      if (state.upload !== upload) return;
      upload.fileBase64 = base64;
      upload.fileName = name;
      upload.fileSize = file.size;
      if (!els.uploadTitleInput.value.trim()) {
        els.uploadTitleInput.value = uploadTitleFromFilename(name);
      }
      renderUploadState();
    } catch (error) {
      if (state.upload !== upload) return;
      clearUploadFile("读取文件失败，请重新选择 TXT 文件。");
    }
  }

  async function submitUploadForm(event) {
    event.preventDefault();
    const upload = state.upload;
    if (!upload || upload.submitting) return;
    if (!upload.fileBase64) {
      upload.error = "请先选择要上传的 TXT 文件。";
      renderUploadState();
      return;
    }
    const title = els.uploadTitleInput.value.trim();
    const author = els.uploadAuthorInput.value.trim();
    upload.error = "";
    upload.submitting = true;
    renderUploadState();
    try {
      const data = await requestJson("/api/library/upload", {
        method: "POST",
        body: JSON.stringify({
          filename: upload.fileName,
          file_base64: upload.fileBase64,
          title,
          author,
        }),
      });
      state.upload = null;
      closeModal("uploadModal", true);
      const book = data.book || {};
      const count = Number(data.chapter_count || 0);
      let message = `《${book.title || title || upload.fileName}》已加入书库，共 ${formatNumber(count)} 章。`;
      const appliedScripts = Array.isArray(data.preprocess_scripts)
        ? data.preprocess_scripts
        : [];
      if (appliedScripts.length > 0) {
        message += `已执行 ${appliedScripts.length} 个预处理脚本。`;
      }
      if (book.simplified_status === "converting") {
        message += "正在自动转为简体，可在任务动态中查看进度。";
      }
      showToast(message, { type: "success", title: "添加成功" });
      await refreshDashboard();
    } catch (error) {
      if (state.upload !== upload) return;
      upload.submitting = false;
      upload.error = error.message || "添加电子书失败，请稍后重试。";
      renderUploadState();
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

    if (action === "view") {
      const current = state.books.find((item) => item.id === book.id) || book;
      openBookInfoModal(current);
      return;
    }

    if (action === "serial-status") {
      if (book.is_local_upload) return;
      const current = state.books.find((item) => item.id === book.id) || book;
      openSerialStatusModal(current);
      return;
    }

    if (action === "switch-engine") {
      const current = state.books.find((item) => item.id === book.id) || book;
      openSwitchEngineModal(current);
      return;
    }

    const resumeLabel = book.status === "completed" ? "检查更新" : "继续爬取";
    setActionBusy(key, true);
    try {
      if (action === "publish") {
        if(book.work_id && book.book_md5){window.location.href="/ds2V2.html?book="+encodeURIComponent(book.work_id);return;}
        const format = "original";
        if (!window.confirm(`打开《${book.title}》的当前原文定稿？\n阅读、工作台和合成共用这份正文；简体派生仅预览或导出。`)) return;
        const result = await requestJson(`/api/books/${book.id}/publish`, {
          method: "POST", body: JSON.stringify({ format }),
        });
        showToast(`《${result.name || book.title}》已在统一书目，可从阅读库打开。`, {type:"success"});
        window.notifyBookCatalogChanged?.(result);
        return;
      }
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
            ? "已开始重新转换，完成后会更新简体版。"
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
          : action === "publish" ? "推送失败"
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
        els.settingsModal.hidden
      ) {
        return;
      }
      applyRateLimitSettings(data);
      setRateLimitBusy();
    } catch (error) {
      if (
        state.rateLimits !== rl ||
        token !== rl.requestId ||
        els.settingsModal.hidden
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
    els.settingsTopBtn.addEventListener("click", () => openSettingsModal("translation"));
    els.settingsModal.addEventListener("click", (event) => {
      const tabButton = event.target.closest("[data-settings-tab]");
      if (tabButton) setSettingsTab(tabButton.dataset.settingsTab);
    });
    els.chapterThresholdForm.addEventListener("submit", submitChapterThreshold);
    els.chapterThresholdInput.addEventListener("input", handleChapterThresholdInput);
    els.preprocessAllList.addEventListener("click", handlePreprocessToggle);
    els.preprocessOrderList.addEventListener("click", handlePreprocessToggle);
    els.preprocessOrderList.addEventListener("dragstart", handlePreprocessDragStart);
    els.preprocessOrderList.addEventListener("dragover", handlePreprocessDragOver);
    els.preprocessOrderList.addEventListener("drop", handlePreprocessDrop);
    els.preprocessOrderList.addEventListener("dragend", handlePreprocessDragEnd);
    els.preprocessFilterTags.addEventListener("click", handlePreprocessFilterChange);
    els.preprocessReloadBtn.addEventListener("click", () =>
      loadPreprocessScripts({ announce: true })
    );
    els.preprocessBookList.addEventListener("change", handlePreprocessBookChange);
    els.preprocessSelectAllBooks.addEventListener(
      "change",
      handlePreprocessSelectAllChange
    );
    els.preprocessCleanBtn.addEventListener("click", submitPreprocessClean);
    els.chapterDeleteConfirmBtn.addEventListener("click", confirmDeleteChapter);
    els.chapterInsertConfirmBtn.addEventListener("click", confirmInsertChapter);
    els.chapterInsertText.addEventListener("input", () => {
      if (!els.chapterInsertError.hidden) {
        showModalError(els.chapterInsertError, "");
      }
    });
    els.notificationTopBtn.addEventListener("click", openNotificationModal);
    els.notificationList.addEventListener("click", handleNotificationListClick);
    els.notificationClearBtn.addEventListener("click", clearNotifications);
    els.rateLimitDefaultInput.addEventListener("input", handleRateLimitDefaultInput);
    els.rateLimitList.addEventListener("input", handleRateLimitRowInput);
    els.rateLimitList.addEventListener("click", handleRateLimitListClick);
    els.rateLimitAddForm.addEventListener("submit", addRateLimitDomain);
    els.rateLimitSaveBtn.addEventListener("click", saveRateLimitSettings);
    els.translationEngineSelect.addEventListener("change", changeTranslationProvider);
    els.switchEngineList.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-engine-provider]");
      if (!button) return;
      submitSwitchEngine(button.dataset.engineProvider);
    });
    els.serialStatusOptions.addEventListener("click", (event) => {
      const button = event.target.closest("[data-serial-status]");
      if (!button) return;
      submitSerialStatus(button.dataset.serialStatus);
    });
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

    els.uploadBookBtn.addEventListener("click", openUploadModal);
    els.emptyUploadBtn.addEventListener("click", openUploadModal);
    els.uploadForm.addEventListener("submit", submitUploadForm);
    els.uploadFileInput.addEventListener("change", handleUploadFileChange);
    els.uploadTitleInput.addEventListener("input", () => {
      if (state.upload && state.upload.error) {
        state.upload.error = "";
        showModalError(els.uploadError, "");
      }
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
    els.searchMoreBtn.addEventListener("click", loadMoreSearchResults);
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
    window.addEventListener("book-catalog-changed",()=>refreshDashboard());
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

  const synthDesk = $("#synthDesk");
  const synthServer = $("#synthServer");
  let synthLoad = 0;
  function setSynthLinks() {
    const production = document.getElementById("production-link");
    if (production && ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname)) {
      production.hidden = false;
      production.href = "/tts/production";
    }
    for (const link of synthDesk.querySelectorAll("[data-tool]")) {
      if (synthServer.value) link.href = synthServer.value + link.dataset.tool;
      else link.removeAttribute("href");
    }
  }

  async function loadSynthDesk() {
    const id = ++synthLoad;
    const previous = synthServer.value;
    synthServer.disabled = true;
    synthServer.replaceChildren();
    setSynthLinks();
    const hint = $("#synthHint");
    hint.textContent = "正在读取服务配置…";
    async function read(path) {
      const response = await fetch("/api/library/" + path, {cache: "no-store"});
      if (!response.ok) throw Error(response.status);
      return response.json();
    }
    const [local, catalog] = await Promise.all([
      read("local-speech").catch(() => null), read("services").catch(() => null)
    ]);
    if (id !== synthLoad || !synthDesk.open) return;
    const services = new Map();
    function add(name, address) {
      let url;
      try { url = new URL(address); } catch { return; }
      if (!["https:", "http:"].includes(url.protocol)) return;
      const base = url.href.replace(/\/+$/, "");
      if (!services.has(base)) services.set(base, name + " · " + url.host);
    }
    if (local?.running) {
      const localUrl = new URL(local.url);
      if (localUrl.hostname === "127.0.0.1") localUrl.hostname = location.hostname;
      add("本机合成", localUrl.href);
    }
    const rows = catalog?.services || [];
    for (const row of rows.sort((a,b) => Number(b.is_default) - Number(a.is_default))) {
      add(row.name, row.url);
    }
    for (const [url, name] of services) synthServer.add(new Option(name, url));
    if (services.has(previous)) synthServer.value = previous;
    synthServer.disabled = !services.size;
    hint.textContent = services.size ? "工具将在新标签页中打开。" :
      (!catalog || !local) ? "服务配置读取失败，请刷新重试。" :
      "请先添加远程朗读服务，或在本机合成开关中启动服务。";
    setSynthLinks();
  }
  synthServer.addEventListener("change", setSynthLinks);
  $("#synthReload").addEventListener("click", loadSynthDesk);
  synthDesk.addEventListener("close", () => {
    if (location.hash === "#synthesis") history.replaceState(null, "", location.pathname + location.search);
  });
  let deskStarted = false;
  function enterDesk() {
    const synthesis = location.hash === "#synthesis";
    const home = !location.hash || synthesis;
    if (!synthesis && synthDesk.open) synthDesk.close();
    $("#homeDesk").hidden = !home;
    $(".app-shell").hidden = home;
    if (synthesis && !synthDesk.open) {
      synthDesk.showModal();
      loadSynthDesk();
    }
    setupLibraryFocus();
    if (!home && !deskStarted) {
      deskStarted = true;
      init();
    }
    if (!home && (location.hash === "#library"||location.hash.startsWith("#library?"))) {
      document.getElementById("library")?.scrollIntoView();
    }
  }
  window.addEventListener("hashchange", enterDesk);
  window.addEventListener("library-refocus",()=>{if(location.hash.startsWith("#library?"))setupLibraryFocus();});
  enterDesk();
})();
