/*
 * 电子书朗读分句器（纯函数，无框架依赖，可在浏览器 / Node 中运行）。
 *
 * 规则：
 *   R1–R3 仅保护已配对区间，句末标点连同闭引号切分。
 *   R4 数字内部的 . , :、文件名中的点、英文缩写（Mr. / Dr. 等）不切
 *   R5 连续句末标点（... / ?! / ？！ 等）作为一个整体切分点
 *   R6 超长时优先自然停顿，最后按码点硬切。
 *   R7 返回 { text, index, softSplit, unbalanced, quoteDepth }
 *
 * 浏览器用法：<script src="sentence-splitter.js"></script> 后使用
 *   SentenceSplitter.splitTextToSegments(text)
 * Node 用法：
 *   const { splitTextToSegments } = require('./sentence-splitter.js')
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.SentenceSplitter = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  var DEFAULT_MAX = 160;
  var MD5_VERSION = 4;
  var SPLITTER_VERSION = 5;
  var OPEN_TO_CLOSE = {
    '“': '”',
    '‘': '’',
    '「': '」',
    '『': '』',
    '《': '》',
    '〈': '〉',
    '【': '】',
    '〔': '〕',
    '（': '）',
    '(': ')',
    '[': ']',
    '{': '}'
  };
  var CLOSERS = {};
  Object.keys(OPEN_TO_CLOSE).forEach(function (key) {
    CLOSERS[OPEN_TO_CLOSE[key]] = key;
  });
  // R3：句末标点。中文句号/问叹号/分号、英文 . ! ? ;、省略号；
  // 逗号、顿号、冒号是句内停顿，不触发切分。
  var BOUNDARY = '。！？!?…‥；;.';
  var PARTICLES = '的了着';
  var INVISIBLE = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2060\ufeff]/g;
  var QUOTE_MAP = {
    '“': '"', '”': '"', '„': '"', '‟': '"', '«': '"', '»': '"',
    '「': '"', '」': '"', '『': '"', '』': '"', '＂': '"',
    '‘': "'", '’': "'", '‚': "'", '‛': "'", '＇': "'"
  };

  var ABBREVIATIONS = [
    'mr', 'mrs', 'ms', 'dr', 'prof', 'sr', 'jr', 'st', 'vs', 'etc',
    'fig', 'no', 'vol', 'inc', 'ltd', 'co', 'corp', 'e.g', 'i.e', 'a.m', 'p.m'
  ];

  function isAlnum(ch) {
    return !!ch && /[A-Za-z0-9]/.test(ch);
  }

  function isDigit(ch) {
    return !!ch && /[0-9]/.test(ch);
  }

  function isWhitespace(ch) {
    return !!ch && /[\p{White_Space}\u001c-\u001f]/u.test(ch);
  }

  /** 缓存键用句子规范化；必须与 Python services/tts_cache.py 完全一致。 */
  function normalizeCacheText(text) {
    var out = (text == null ? '' : String(text)).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    out = out.replace(INVISIBLE, '');
    out = out.replace(/[“”„‟«»「」『』＂‘’‚‛＇]/g, function (ch) {
      return QUOTE_MAP[ch] || ch;
    });
    return out.replace(/[\p{White_Space}\u001c-\u001f]+/gu, ' ').trim();
  }

  function md5Hex(text) {
    // 纯 JS MD5：前端可以直接算 L1 句子摘要，不依赖后端或第三方库。
    var bytes = typeof TextEncoder !== 'undefined'
      ? new TextEncoder().encode(String(text))
      : (function () {
          var utf8 = unescape(encodeURIComponent(String(text)));
          var arr = new Uint8Array(utf8.length);
          for (var i = 0; i < utf8.length; i++) arr[i] = utf8.charCodeAt(i);
          return arr;
        })();
    var i;
    var K = md5Hex.K || (md5Hex.K = (function () {
      var k = new Uint32Array(64);
      for (var j = 0; j < 64; j++) k[j] = Math.floor(Math.abs(Math.sin(j + 1)) * 4294967296) >>> 0;
      return k;
    })());
    var S = md5Hex.S || (md5Hex.S = [
      7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
      5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
      4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
      6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21
    ]);
    var total = (((bytes.length + 8) >> 6) + 1) << 6;
    var buf = new Uint8Array(total);
    buf.set(bytes);
    buf[bytes.length] = 0x80;
    var bitLen = bytes.length * 8;
    var view = new DataView(buf.buffer);
    view.setUint32(total - 8, bitLen >>> 0, true);
    view.setUint32(total - 4, Math.floor(bitLen / 4294967296), true);
    var a0 = 0x67452301;
    var b0 = 0xefcdab89;
    var c0 = 0x98badcfe;
    var d0 = 0x10325476;
    for (var offset = 0; offset < total; offset += 64) {
      var M = new Uint32Array(16);
      for (i = 0; i < 16; i++) M[i] = view.getUint32(offset + i * 4, true);
      var a = a0, b = b0, c = c0, d = d0;
      for (i = 0; i < 64; i++) {
        var f, g;
        if (i < 16) { f = (b & c) | (~b & d); g = i; }
        else if (i < 32) { f = (d & b) | (~d & c); g = (5 * i + 1) % 16; }
        else if (i < 48) { f = b ^ c ^ d; g = (3 * i + 5) % 16; }
        else { f = c ^ (b | ~d); g = (7 * i) % 16; }
        var sum = (a + f + K[i] + M[g]) >>> 0;
        var rot = (sum << S[i]) | (sum >>> (32 - S[i]));
        var next = (b + rot) >>> 0;
        a = d; d = c; c = b; b = next;
      }
      a0 = (a0 + a) >>> 0;
      b0 = (b0 + b) >>> 0;
      c0 = (c0 + c) >>> 0;
      d0 = (d0 + d) >>> 0;
    }
    var words = [a0, b0, c0, d0];
    var hex = '';
    for (i = 0; i < words.length; i++) {
      for (var j = 0; j < 4; j++) {
        var byte = (words[i] >>> (j * 8)) & 0xff;
        hex += (byte < 16 ? '0' : '') + byte.toString(16);
      }
    }
    return hex;
  }

  function sentenceCacheMd5(text) {
    return md5Hex(normalizeCacheText(text));
  }

  function isBoundary(ch) {
    return BOUNDARY.indexOf(ch) >= 0;
  }

  function isApostrophe(chars, i, stack) {
    var ch = chars[i];
    var prev = chars[i - 1];
    var next = chars[i + 1];
    if (ch === "’") {
      // don’t / students’ 这类词内撇号，即使外层是单引号也不能当收尾符
      if (isAlnum(prev) && isAlnum(next)) return true;
      if (stack.length && stack[stack.length - 1].expected === '’') return false;
      return isAlnum(prev) || isAlnum(next);
    }
    if (ch !== "'") return false;
    // don't / it's 这类词内撇号，即使外层是单引号也不能当收尾符
    if (isAlnum(prev) && isAlnum(next)) return true;
    // 栈顶已经是单引号时，它是收尾符，不是撇号
    if (stack.length && stack[stack.length - 1].ch === "'") return false;
    // students'（所有格）在词尾、且不存在单引号上下文时按撇号处理
    if (isAlnum(prev) && stack.length === 0) return true;
    return false;
  }

  function scanStructure(chars) {
    var stack = [];
    var depth = new Array(chars.length + 1).fill(0);
    var balanced = true, maxDepth = 0;
    var aliases = { '"': '”', "'": '’', '＂': '”', '＇': '’' };
    for (var i = 0; i < chars.length; i++) {
      var ch = chars[i];
      if ((ch === "'" || ch === '’') && isApostrophe(chars, i, stack)) continue;
      if (OPEN_TO_CLOSE[ch]) {
        stack.push({ ch: ch, expected: OPEN_TO_CLOSE[ch], start: i });
      } else if (aliases[ch] || CLOSERS[ch]) {
        var expected = aliases[ch] || ch;
        if (stack.length && stack[stack.length - 1].expected === expected) {
          depth[stack.pop().start + 1]++;
          depth[i + 1]--;
        } else if (aliases[ch]) {
          stack.push({ ch: ch, expected: expected, start: i });
        } else {
          balanced = false;
        }
      }
    }
    for (var j = 1; j < depth.length; j++) {
      depth[j] += depth[j - 1];
      maxDepth = Math.max(maxDepth, depth[j]);
    }
    return { balanced: balanced && !stack.length, depthBefore: depth, depthAfter: depth.slice(1), maxDepth: maxDepth };
  }

  function wordBefore(chars, dotIndex) {
    var i = dotIndex - 1;
    var out = '';
    while (i >= 0 && /[A-Za-z.]/.test(chars[i])) {
      out = chars[i] + out;
      i--;
    }
    return out;
  }

  function isAbbreviation(chars, i) {
    if (chars[i] !== '.' || i === 0) return false;
    var word = wordBefore(chars, i);
    if (!word) return false;
    if (ABBREVIATIONS.indexOf(word.toLowerCase()) >= 0) return true;
    // U.S. / a.m. / e.g. 这类带点的缩写
    if (/^([A-Za-z]\.)+[A-Za-z]$/.test(word)) return true;
    // 单个大写首字母通常是人名缩写：“J. K. Rowling”
    if (/^[A-Z]$/.test(word)) {
      var next = chars[i + 1];
      return !next || isWhitespace(next) || next === '"' || next === '“';
    }
    return false;
  }

  function isProtectedPunctuation(chars, i) {
    var ch = chars[i];
    var prev = chars[i - 1];
    var next = chars[i + 1];
    if (ch === '.') {
      // 小数点、版本号、文件名（a.py / README.md）
      if (isAlnum(prev) && isAlnum(next)) return true;
      // .5 这种省略整数部分的小数
      if (isDigit(next) && (!prev || isWhitespace(prev) || prev === '(' || prev === '（')) return true;
      // 连续点属于省略号，不按“数字点”处理
      if (isAbbreviation(chars, i)) return true;
    }
    if (ch === ',' && isDigit(prev) && isDigit(next)) return true;
    if (ch === ':' && isDigit(prev) && isDigit(next)) return true;
    // URL 的 ://、Windows 盘符 C:\ 不应该成为切分点
    if (ch === ':' && chars[i + 1] === '/' && chars[i + 2] === '/') return true;
    if (ch === ':' && isAlnum(prev) && (chars[i + 1] === '\\' || chars[i + 1] === '/')) return true;
    return false;
  }

  var SECONDARY = '，,、：:';

  var PART_START_OPENERS = "“”‘’\"'「」『』《》〈〉【〔（([{";
  function isPartStart(ch) {
    return !!ch && (/[\p{L}\p{N}]/u.test(ch) || PART_START_OPENERS.indexOf(ch) >= 0);
  }
  function softSplitText(chars, maxChars) {
    if (chars.length <= maxChars) return [{ chars: chars, soft: false }];
    var depth = scanStructure(chars).depthBefore;
    var pauses = new Map(), strength = 0, first = 0;
    for (var j = 0; j < chars.length; j++) {
      var ch = chars[j];
      if ((isBoundary(ch) || SECONDARY.includes(ch)) && !isProtectedPunctuation(chars, j)) {
        if (!strength) first = j;
        strength = Math.max(strength, isBoundary(ch) ? 5 : 3);
      } else if (strength && (CLOSERS[ch] || depth[j + 1] < depth[j])) {
        continue;
      } else {
        if (strength) pauses.set(j, [first, strength]);
        strength = 0;
      }
    }
    if (strength) pauses.set(chars.length, [first, strength]);
    var parts = [], start = 0;
    while (chars.length - start > maxChars) {
      var cut = start + maxChars, best = 0;
      for (var k = cut; k > start; k--) {
        var prev = chars[k - 1], rank;
        var pause = pauses.get(k);
        if (pause && pause[0] >= start) {
          rank = pause[1];
        } else if ((isWhitespace(prev) || PARTICLES.includes(prev)) && isPartStart(chars[k])) {
          rank = 1;
        } else {
          continue;
        }
        if (!depth[k]) rank++;
        if (rank > best) {
          best = rank;
          cut = k;
        }
      }
      parts.push({ chars: chars.slice(start, cut), soft: true });
      start = cut;
    }
    parts.push({ chars: chars.slice(start), soft: true });
    return parts;
  }

  function buildSegment(text, softSplit, unbalanced, quoteDepth, index) {
    return {
      text: text,
      index: index,
      softSplit: !!softSplit,
      unbalanced: !!unbalanced,
      quoteDepth: quoteDepth
    };
  }

  function splitTextToSegments(rawText, options) {
    options = options || {};
    var maxChars = Number(options.maxSegmentChars || DEFAULT_MAX);
    if (!isFinite(maxChars) || maxChars < 1) maxChars = DEFAULT_MAX;
    maxChars = Math.floor(maxChars);
    var text = rawText == null ? '' : String(rawText);
    var chars = Array.from(text);
    var structure = scanStructure(chars);
    var depth = structure.depthBefore;
    var result = [], start = 0, i = 0, n = chars.length;
    while (i < n) {
      var ch = chars[i++];
      if (isBoundary(ch) && !isProtectedPunctuation(chars, i - 1)) {
        while (i < n) {
          var c = chars[i];
          if (isBoundary(c) && !isProtectedPunctuation(chars, i)) i++;
          else if (CLOSERS[c] || depth[i + 1] < depth[i]) i++;
          else break;
        }
      } else if (ch !== '\r' && ch !== '\n' && i < n) {
        continue;
      }
      if (depth[i]) continue;
      while (i < n && isWhitespace(chars[i])) i++;
      softSplitText(chars.slice(start, i), maxChars).forEach(function (part) {
        var info = scanStructure(part.chars);
        result.push(buildSegment(part.chars.join(''), part.soft, !structure.balanced,
                                 info.maxDepth, result.length));
      });
      start = i;
    }
    if (start < n) {
      softSplitText(chars.slice(start), maxChars).forEach(function (part) {
        var info = scanStructure(part.chars);
        result.push(buildSegment(part.chars.join(''), part.soft, !structure.balanced,
                                 info.maxDepth, result.length));
      });
    }
    return result;
  }

  function splitTextToStrings(rawText, options) {
    return splitTextToSegments(rawText, options).map(function (seg) {
      return seg.text;
    });
  }

  function trimSentence(text) {
    return String(text == null ? "" : text).replace(/^[\p{White_Space}\u001c-\u001f\ufeff]+|[\p{White_Space}\u001c-\u001f\ufeff]+$/gu, "");
  }

  function chapterSentenceLines(text) {
    return String(text == null ? "" : text).split(/\r\n|\r|\n/)
      .map(trimSentence).filter(Boolean)
      .map(function (line) { return splitTextToStrings(line).map(trimSentence).filter(Boolean); })
      .filter(function (row) { return row.length; });
  }

  // Offline reader identity mirrors the backend identity.book_id_from_md5
  // compact JSON v2 contract. Managed books always use the backend ID.
  function bookIdFromMd5(digest) {
    digest = String(digest || '').toLowerCase();
    if (!/^[a-f0-9]{32}$/.test(digest)) throw new Error('无效的书本内容MD5');
    return 'bk_' + md5Hex(JSON.stringify(['book-id-v2', digest, MD5_VERSION, SPLITTER_VERSION,
      {max_segment_chars: DEFAULT_MAX}]));
  }

  return {
    splitTextToSegments: splitTextToSegments,
    chapterSentenceLines: chapterSentenceLines,
    splitTextToStrings: splitTextToStrings,
    // 兼容旧调用名
    splitSentences: splitTextToStrings,
    normalizeCacheText: normalizeCacheText,
    sentenceCacheMd5: sentenceCacheMd5,
    md5Hex: md5Hex,
    bookIdFromMd5: bookIdFromMd5,
    MD5_VERSION: MD5_VERSION,
    SPLITTER_VERSION: SPLITTER_VERSION,
    DEFAULT_MAX_SEGMENT_CHARS: DEFAULT_MAX
  };
});
