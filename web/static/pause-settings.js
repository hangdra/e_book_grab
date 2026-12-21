/*
 * 句末停顿设置（纯函数，浏览器 / Node 通用）。
 *
 * 与服务端 novel-tts 的默认值保持一致：
 *   服务端只把 segments[].pause_after_ms 写进 manifest，不再把句末静音拼进音频；
 *   阅读器按书库设置决定使用 manifest 里的值，还是用自己的“符号 → 毫秒”表覆盖。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.PauseSettings = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  var SYMBOLS = [
    { key: '。', label: '句号 。' },
    { key: '！', label: '感叹号 ！' },
    { key: '？', label: '问号 ？' },
    { key: '!', label: '英文感叹号 !' },
    { key: '?', label: '英文问号 ?' },
    { key: '…', label: '省略号 …' },
    { key: '‥', label: '两点省略 ‥' },
    { key: '；', label: '分号 ；' },
    { key: ';', label: '英文分号 ;' },
    { key: '，', label: '逗号 ，' },
    { key: ',', label: '英文逗号 ,' },
    { key: '、', label: '顿号 、' },
    { key: '：', label: '冒号 ：' },
    { key: ':', label: '英文冒号 :' },
    { key: '.', label: '英文句点 .' },
    { key: 'default', label: '其他结束符（默认）' },
    { key: 'empty', label: '空 / 仅闭引号' }
  ];

  var DEFAULTS = {
    '。': 420,
    '！': 380,
    '？': 380,
    '!': 380,
    '?': 380,
    '…': 600,
    '‥': 220,
    '；': 350,
    ';': 350,
    '，': 180,
    ',': 180,
    '、': 180,
    '：': 180,
    ':': 180,
    '.': 220,
    'default': 220,
    'empty': 200
  };

  // 与服务端 segment.pause_after_ms() 一致：只剥掉这些句尾闭合符。
  var CLOSERS = '”’」』）)';

  function clampInt(value, fallback) {
    var n = Number(value);
    if (!isFinite(n)) n = fallback;
    n = Math.round(n);
    return Math.max(0, Math.min(10000, n));
  }

  /** 把任意输入补齐成完整的“符号 → 毫秒”表（只接受已知符号）。 */
  function normalize(raw) {
    var out = {};
    Object.keys(DEFAULTS).forEach(function (key) { out[key] = DEFAULTS[key]; });
    if (raw && typeof raw === 'object') {
      Object.keys(DEFAULTS).forEach(function (key) {
        if (Object.prototype.hasOwnProperty.call(raw, key)) {
          out[key] = clampInt(raw[key], DEFAULTS[key]);
        }
      });
    }
    return out;
  }

  /** 句末判定用的最后一个字符：去掉句尾闭引号 / 闭括号。 */
  function tailSymbol(text) {
    var s = text == null ? '' : String(text);
    var i = s.length - 1;
    while (i >= 0 && CLOSERS.indexOf(s[i]) >= 0) i -= 1;
    return i >= 0 ? s[i] : '';
  }

  /** 某句话对应符号表里的哪个键（empty / 具体符号 / default）。 */
  function pauseKey(text) {
    var ch = tailSymbol(text);
    if (!ch) return 'empty';
    return Object.prototype.hasOwnProperty.call(DEFAULTS, ch) ? ch : 'default';
  }

  /**
   * “逐符号是否使用书库值”的开关表。
   * raw 里显式给出的符号按 true/false 归一；没给出的沿用旧版 pause_source：
   * custom = 全部打开，server = 全部关闭。
   */
  function normalizeOverrides(raw, source) {
    var fallback = source === 'custom';
    var out = {};
    SYMBOLS.forEach(function (item) {
      var key = item.key;
      if (raw && typeof raw === 'object' &&
          Object.prototype.hasOwnProperty.call(raw, key)) {
        var value = raw[key];
        if (typeof value === 'string') {
          value = !(value === '' || value === '0' || value === 'false' ||
            value === 'off' || value === 'server');
        }
        out[key] = !!value;
      } else {
        out[key] = fallback;
      }
    });
    return out;
  }

  /** 这句话的符号开关是否打开（打开 = 用书库毫秒值，关闭 = 用服务端 pause_after_ms）。 */
  function isOverridden(text, overrides, source) {
    var map = normalizeOverrides(overrides, source);
    return !!map[pauseKey(text)];
  }

  /** 按自定义表计算某句的句末停顿（毫秒）。 */
  function pauseMs(text, pauses) {
    var cfg = normalize(pauses);
    var ch = tailSymbol(text);
    if (!ch) return cfg.empty;
    return Object.prototype.hasOwnProperty.call(cfg, ch) ? cfg[ch] : cfg['default'];
  }

  return {
    SYMBOLS: SYMBOLS,
    DEFAULTS: DEFAULTS,
    normalize: normalize,
    normalizeOverrides: normalizeOverrides,
    tailSymbol: tailSymbol,
    pauseKey: pauseKey,
    isOverridden: isOverridden,
    pauseMs: pauseMs
  };
});
