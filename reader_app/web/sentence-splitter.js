/*
 * 电子书朗读分句器（纯函数，无框架依赖，可在浏览器 / Node 中运行）。
 *
 * 规则：
 *   R1 引号 / 括号内部不触发切分
 *   R2 引号 / 括号必须成对、可嵌套、不可交叉；不成对时整段返回且 unbalanced=true
 *   R3 只在引号 / 括号外的边界标点处切分
 *   R4 数字内部的 . , :、文件名中的点、英文缩写（Mr. / Dr. 等）不切
 *   R5 连续边界标点（... / ?! / ？！ 等）作为一个整体切分点
 *   R6 超过 maxSegmentChars 且找不到边界时，只在自然停顿处软切，标记 softSplit=true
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
  // 对称引号：开合同形，靠栈顶判断
  var SYMMETRIC = { '"': true, "'": true };
  // R3：与朗读服务端 segment.SENT_END 一致，只在句末标点处切分：
  // 。！？!?…‥；;.（逗号、顿号、冒号属于句内停顿 SECONDARY，不切分）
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
    return !!ch && /\s/.test(ch);
  }

  /** 缓存键用句子规范化；必须与 Python services/tts_cache.py 完全一致。 */
  function normalizeCacheText(text) {
    var out = (text == null ? '' : String(text)).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    out = out.replace(INVISIBLE, '');
    out = out.replace(/[“”„‟«»「」『』＂‘’‚‛＇]/g, function (ch) {
      return QUOTE_MAP[ch] || ch;
    });
    return out.replace(/\s+/g, ' ').trim();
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
      // 中文单引号的收尾符：只有栈顶正好是 ‘ 时才关闭
      if (stack.length && stack[stack.length - 1].ch === '‘') return false;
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

  /**
   * 扫描配对 / 嵌套关系，并记录每个字符前后的引号括号深度。
   * 返回 { balanced, depthBefore, depthAfter, maxDepth, reason }。
   */
  function scanStructure(chars) {
    var stack = [];
    var depthBefore = new Array(chars.length);
    var depthAfter = new Array(chars.length);
    var maxDepth = 0;
    for (var i = 0; i < chars.length; i++) {
      depthBefore[i] = stack.length;
      var ch = chars[i];
      if (SYMMETRIC[ch]) {
        if (isApostrophe(chars, i, stack)) {
          depthAfter[i] = stack.length;
          continue;
        }
        if (stack.length && stack[stack.length - 1].ch === ch) {
          stack.pop();
        } else {
          stack.push({ ch: ch, expected: ch });
        }
      } else if (OPEN_TO_CLOSE[ch]) {
        stack.push({ ch: ch, expected: OPEN_TO_CLOSE[ch] });
      } else if (CLOSERS[ch] && ch !== '’') {
        if (!stack.length || stack[stack.length - 1].expected !== ch) {
          return {
            balanced: false,
            reason: 'unexpected closer',
            depthBefore: depthBefore,
            depthAfter: depthAfter,
            maxDepth: Math.max(maxDepth, stack.length)
          };
        }
        stack.pop();
      } else if (ch === '’') {
        if (isApostrophe(chars, i, stack)) {
          depthAfter[i] = stack.length;
          continue;
        }
        if (!stack.length || stack[stack.length - 1].expected !== ch) {
          return {
            balanced: false,
            reason: 'unexpected closer',
            depthBefore: depthBefore,
            depthAfter: depthAfter,
            maxDepth: Math.max(maxDepth, stack.length)
          };
        }
        stack.pop();
      }
      depthAfter[i] = stack.length;
      if (stack.length > maxDepth) maxDepth = stack.length;
    }
    if (stack.length) {
      return {
        balanced: false,
        reason: 'unclosed opener',
        depthBefore: depthBefore,
        depthAfter: depthAfter,
        maxDepth: maxDepth
      };
    }
    return {
      balanced: true,
      depthBefore: depthBefore,
      depthAfter: depthAfter,
      maxDepth: maxDepth
    };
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

  function hasSpeakable(text) {
    // 至少有一个字母或数字（含中文）；纯标点 / 空引号不合成
    return /[\p{L}\p{N}]/u.test(text);
  }

  var PART_START_OPENERS = "“”‘’\"'「」『』《》〈〉【〔（([{";
  function isPartStart(ch) {
    return !!ch && (/[\p{L}\p{N}]/u.test(ch) || PART_START_OPENERS.indexOf(ch) >= 0);
  }
  function nextPartStartOk(chars, k) {
    var j = k;
    while (j < chars.length && isWhitespace(chars[j])) j++;
    return j >= chars.length || isPartStart(chars[j]);
  }

  /**
   * R6：只在引号 / 括号外部、且位于空白或“的/了/着”之后做软切。
   * 找不到自然停顿就保持原样，绝不在词中间硬切。
   */
  function softSplitText(chars, maxChars) {
    if (chars.length <= maxChars) return [{ chars: chars, soft: false }];
    var parts = [];
    var start = 0;
    while (chars.length - start > maxChars) {
      var slice = chars.slice(start);
      var info = scanStructure(slice);
      var limit = Math.min(maxChars, slice.length - 1);
      var cut = -1;
      // 从后往前找，尽量让前段接近上限；必须先确认切点在引号 / 括号外
      for (var k = limit; k > 0; k--) {
        if (!info.balanced) {
          // 理论上不会走到这里；无法确认时宁可不切
          break;
        }
        if (info.depthBefore[k] !== 0) continue;
        var nextChar = slice[k];
        var prevChar = slice[k - 1];
        if (isWhitespace(nextChar)) {
          if (nextPartStartOk(slice, k)) {
            cut = k;
            break;
          }
        }
        if (PARTICLES.indexOf(prevChar) >= 0 && isPartStart(nextChar)) {
          cut = k;
          break;
        }
      }
      if (cut <= 0) break;
      var piece = slice.slice(0, cut).join('').trim();
      if (piece) parts.push({ chars: Array.from(piece), soft: true });
      start += cut;
    }
    var rest = chars.slice(start).join('').trim();
    if (rest) parts.push({ chars: Array.from(rest), soft: parts.length > 0 });
    return parts.length ? parts : [{ chars: chars, soft: false }];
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
    if (!text.trim()) return [];
    var chars = Array.from(text);
    var structure = scanStructure(chars);

    // R2：不成对 / 交叉嵌套时不做任何猜测，整段交给调用方处理
    if (!structure.balanced) {
      var trimmed = text.trim();
      if (!trimmed) return [];
      return [buildSegment(trimmed, false, true, structure.maxDepth, 0)];
    }

    var rawSegments = [];
    var buf = [];
    var cursor = 0;
    var n = chars.length;
    while (cursor < n) {
      var ch = chars[cursor];
      // 引号 / 括号外换行也视为段落边界
      if ((ch === '\n' || ch === '\r') && structure.depthBefore[cursor] === 0) {
        if (buf.length) {
          rawSegments.push({ text: buf.join('').trim(), soft: false });
          buf = [];
        }
        cursor++;
        continue;
      }
      buf.push(ch);
      if (structure.depthBefore[cursor] === 0 && isBoundary(ch) && !isProtectedPunctuation(chars, cursor)) {
        // R5：连续边界标点（... / ?! / ？！ 等）整体消耗
        var j = cursor + 1;
        while (
          j < n &&
          structure.depthBefore[j] === 0 &&
          isBoundary(chars[j]) &&
          !isProtectedPunctuation(chars, j)
        ) {
          buf.push(chars[j]);
          j++;
        }
        rawSegments.push({ text: buf.join('').trim(), soft: false });
        buf = [];
        cursor = j;
        continue;
      }
      cursor++;
    }
    if (buf.length) rawSegments.push({ text: buf.join('').trim(), soft: false });

    var result = [];
    rawSegments.forEach(function (seg) {
      if (!seg.text || !hasSpeakable(seg.text)) return;
      var parts = softSplitText(Array.from(seg.text), maxChars);
      parts.forEach(function (part) {
        var partText = part.chars.join('').trim();
        if (!partText || !hasSpeakable(partText)) return;
        var info = scanStructure(part.chars);
        result.push(
          buildSegment(partText, part.soft, false, info.maxDepth, result.length)
        );
      });
    });

    // 重新编号，保证外部看到的 index 连续且只与返回列表有关
    result.forEach(function (seg, idx) {
      seg.index = idx;
    });
    return result;
  }

  function splitTextToStrings(rawText, options) {
    return splitTextToSegments(rawText, options).map(function (seg) {
      return seg.text;
    });
  }

  return {
    splitTextToSegments: splitTextToSegments,
    splitTextToStrings: splitTextToStrings,
    // 兼容旧调用名
    splitSentences: splitTextToStrings,
    normalizeCacheText: normalizeCacheText,
    sentenceCacheMd5: sentenceCacheMd5,
    md5Hex: md5Hex,
    DEFAULT_MAX_SEGMENT_CHARS: DEFAULT_MAX
  };
});
