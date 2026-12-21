/*
 * 章节编号校验（后台批量合成页用，纯函数，可在浏览器 / Node 运行）。
 *
 * 支持：
 *   - “第1章 / 第一章 / 第十二章 / 第 3 章”
 *   - “1. 开端 / 2、承接”这类行首阿拉伯数字
 *   - 标题末尾的 (1)、(2)、（3）等括号编号
 * 只在编号区间内部找缺口，不要求从 1 开始（摘录/分卷场景）。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.ChapterUtils = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  var DIGITS = {
    '零': 0, '〇': 0, '○': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
    '五': 5, '六': 6, '七': 7, '八': 8, '九': 9
  };
  var UNITS = { '十': 10, '百': 100, '千': 1000 };
  var NUMBER_TOKEN = '[0-9零〇○一二三四五六七八九十百千万两]+';

  function parseNumberToken(token) {
    var raw = String(token == null ? '' : token).trim();
    if (!raw) return null;
    if (/^\d+$/.test(raw)) return parseInt(raw, 10);
    if (!new RegExp('^' + NUMBER_TOKEN + '$').test(raw)) return null;
    var total = 0;
    var section = 0;
    var number = 0;
    for (var i = 0; i < raw.length; i++) {
      var ch = raw[i];
      if (Object.prototype.hasOwnProperty.call(DIGITS, ch)) {
        number = DIGITS[ch];
      } else if (Object.prototype.hasOwnProperty.call(UNITS, ch)) {
        section += (number || 1) * UNITS[ch];
        number = 0;
      } else if (ch === '万') {
        total += (section + number || 1) * 10000;
        section = 0;
        number = 0;
      } else {
        return null;
      }
    }
    return total + section + number;
  }

  function chapterNumber(title) {
    var text = String(title == null ? '' : title);
    var match = text.match(new RegExp('第\\s*(' + NUMBER_TOKEN + ')\\s*[章节回话幕]'));
    if (match) return parseNumberToken(match[1]);
    match = text.match(/^\s*(\d+)\s*(?:[.、:：]|\s|$)/);
    if (match) return parseInt(match[1], 10);
    return null;
  }

  function parenSuffix(title) {
    var text = String(title == null ? '' : title).trim();
    var match = text.match(new RegExp('^(.*?)\\s*[（(]\\s*(' + NUMBER_TOKEN + ')\\s*[）)]\\s*$'));
    if (!match) return null;
    return {
      base: match[1].replace(/\s+/g, ' ').trim(),
      number: parseNumberToken(match[2])
    };
  }

  function gaps(values) {
    var unique = Array.from(new Set(values.filter(function (n) {
      return Number.isFinite(Number(n));
    }).map(Number))).sort(function (a, b) { return a - b; });
    if (unique.length < 2) return [];
    var missing = [];
    for (var n = unique[0]; n <= unique[unique.length - 1]; n++) {
      if (unique.indexOf(n) < 0) missing.push(n);
    }
    return missing;
  }

  function findChapterIssues(chapters) {
    var rows = Array.isArray(chapters) ? chapters : [];
    var issues = [];

    var numbered = [];
    rows.forEach(function (row, position) {
      var title = String((row && row.title) || '');
      var n = chapterNumber(title);
      if (n != null) numbered.push(n);
    });
    if (numbered.length >= 2) {
      var missing = gaps(numbered);
      if (missing.length) {
        issues.push({
          type: 'chapter-number',
          missing: missing,
          message: '章节编号可能缺少：' + missing.map(function (n) {
            return '第' + n + '章';
          }).join('、') + '（当前有编号的章节：' + Array.from(new Set(numbered)).sort(function (a, b) {
            return a - b;
          }).join('、') + '）'
        });
      }
    }

    var groups = Object.create(null);
    rows.forEach(function (row) {
      var title = String((row && row.title) || '');
      var suffix = parenSuffix(title);
      if (!suffix || suffix.number == null) return;
      if (!groups[suffix.base]) groups[suffix.base] = [];
      groups[suffix.base].push(suffix.number);
    });
    Object.keys(groups).forEach(function (base) {
      var values = groups[base];
      if (values.length < 2) return;
      var missing = gaps(values);
      if (!missing.length) return;
      issues.push({
        type: 'parenthetical',
        base: base,
        missing: missing,
        message: '《' + base + '》后的括号编号可能缺少：' + missing.map(function (n) {
          return '(' + n + ')';
        }).join('、')
      });
    });
    return issues;
  }

  /**
   * 某一章在朗读服务端、指定音色下的合成完成百分比。
   * row 是 readaloud/corpora 的 chapters[] 行；没有数据时返回 0。
   */
  function serverChapterPercent(voiceId, row, variantId) {
    var target = String(voiceId == null ? '' : voiceId);
    if (!target || !row) return 0;
    var targetVariant = String(variantId == null ? '' : variantId);
    var cells = Array.isArray(row.voices) ? row.voices : [];
    var best = 0;
    cells.forEach(function (cell) {
      if (!cell || String(cell.voice_id || '') !== target) return;
      var cellVariant = String(cell.variant_id || '');
      if (targetVariant && cellVariant && cellVariant !== targetVariant) return;
      var done = Number(cell.chunks_done || 0);
      var total = Number(cell.chunks_total || 0);
      var pct = 0;
      if (cell.ready || (total > 0 && done >= total)) pct = 100;
      else if (total > 0) pct = Math.max(0, Math.min(99.9, done / total * 100));
      if (pct > best) best = pct;
    });
    return Math.round(best * 10) / 10;
  }

  /** 合成 N 字耗时 seconds 秒 → 每千字耗时（秒）；数据不完整返回 null。 */
  function perThousandSeconds(seconds, chars) {
    var s = Number(seconds);
    var c = Number(chars);
    if (!Number.isFinite(s) || !Number.isFinite(c) || s < 0 || c <= 0) return null;
    return s / c * 1000;
  }

  /**
   * 某一章在本地已经下载的完成百分比。
   * 本地块数取该音色本地语料 cell.chunks 的最大值；期望块数优先读服务端
   * chunks_total（同一音色），其次按当前 chunk_sentences 与章节句数推算。
   */
  function localChapterPercent(voiceId, row, chunkSentences) {
    var target = String(voiceId == null ? '' : voiceId);
    if (!target || !row) return 0;
    var localChunks = 0;
    (Array.isArray(row.local) ? row.local : []).forEach(function (cell) {
      if (cell && String(cell.voice_id || '') === target) {
        localChunks = Math.max(localChunks, Number(cell.chunks || 0));
      }
    });
    if (localChunks <= 0) return 0;

    var expected = 0;
    var remoteCells = Array.isArray(row.voices) ? row.voices : [];
    remoteCells.forEach(function (cell) {
      if (cell && String(cell.voice_id || '') === target) {
        expected = Math.max(expected, Number(cell.chunks_total || 0));
      }
    });
    if (!expected) {
      remoteCells.forEach(function (cell) {
        expected = Math.max(expected, Number((cell && cell.chunks_total) || 0));
      });
    }
    if (!expected) {
      var sentences = Number(row.sentences || 0);
      var perChunk = Number(chunkSentences || 0);
      if (sentences > 0 && perChunk > 0) expected = Math.ceil(sentences / perChunk);
    }
    if (expected <= 0) return 100;
    return Math.round(Math.min(100, localChunks / expected * 100) * 10) / 10;
  }

  return {
    parseNumberToken: parseNumberToken,
    chapterNumber: chapterNumber,
    parenSuffix: parenSuffix,
    findChapterIssues: findChapterIssues,
    serverChapterPercent: serverChapterPercent,
    perThousandSeconds: perThousandSeconds,
    localChapterPercent: localChapterPercent
  };
});
