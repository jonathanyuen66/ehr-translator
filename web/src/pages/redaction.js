// Client-side counterpart to server/documents/redaction.py. Works in whole
// words: a range is an inclusive [first word, last word] pair of indexes into
// the review's word list, and `choices` is what the reader decided:
//   { revealed: [index into redactions.auto], manual: [[range, ...], ...] }

export const REDACTED = "[REDACTED]";

// Han characters count one by one, since OCR groups them into "words"
// arbitrarily; anything else is a run of letters or digits.
const PIECE = /\p{Script=Han}|(?:(?!\p{Script=Han})[\p{L}\p{M}\p{N}])+/gu;

function piecesOf(text) {
  return text.normalize("NFKC").toLowerCase().match(PIECE) || [];
}

// A range as shown to the reader: on one line, without the punctuation that
// happens to touch it.
export function phraseText(words, [first, last]) {
  return words
    .slice(first, last + 1)
    .map((w, i) => (first + i < last ? w.text + w.after : w.text))
    .join("")
    .replace(/\s+/g, " ")
    .replace(/(.)[.,;:]+$/, "$1");
}

// A key that's equal for two phrases that differ only in case or punctuation.
export function phraseKey(text) {
  return piecesOf(text).join(" ") || text;
}

// Every place a phrase occurs, as ranges — hiding a name once should hide it
// wherever it appears.
export function findPhrase(words, phrase) {
  const wanted = piecesOf(phrase);
  if (wanted.length === 0) return [];
  const pieces = words.flatMap((w, index) => piecesOf(w.text).map((piece) => ({ piece, index })));

  const ranges = [];
  for (let i = 0; i + wanted.length <= pieces.length; i++) {
    if (wanted.every((piece, k) => pieces[i + k].piece === piece)) {
      const range = [pieces[i].index, pieces[i + wanted.length - 1].index];
      const previous = ranges[ranges.length - 1];
      if (previous && range[0] <= previous[1]) previous[1] = Math.max(previous[1], range[1]);
      else ranges.push(range);
    }
  }
  return ranges;
}

export function hiddenWords(auto, choices) {
  const ranges = [
    ...auto.filter((_, i) => !choices.revealed.includes(i)),
    ...choices.manual.flat(),
  ];
  const hidden = new Set();
  ranges.forEach(([first, last]) => {
    for (let i = first; i <= last; i++) hidden.add(i);
  });
  return hidden;
}

// The text the AI will receive, in chunks so the tokens can be styled.
export function redactedChunks(words, hidden) {
  const chunks = [];
  let plain = "";
  words.forEach((word, i) => {
    if (!hidden.has(i)) {
      plain += word.text + word.after;
    } else if (!hidden.has(i + 1)) {
      chunks.push(plain, REDACTED);
      plain = word.after;
    }
  });
  chunks.push(plain);
  return chunks;
}

// Boxes covering the given words of one page, joining neighbours on the same
// line into a single bar.
export function barsFor(words, indexes, page) {
  const bars = [];
  [...indexes]
    .sort((a, b) => a - b)
    .forEach((i) => {
      if (words[i].page !== page) return;
      const [x0, y0, x1, y1] = words[i].box;
      if (x1 <= 0 || y1 <= 0 || x0 >= 1 || y0 >= 1) return; // outside the visible page
      const bar = bars[bars.length - 1];
      const middle = (y0 + y1) / 2;
      if (bar && bar.last === i - 1 && middle > bar.y0 && middle < bar.y1 && x0 >= bar.x0) {
        bar.last = i;
        bar.x1 = Math.max(bar.x1, x1);
        bar.y0 = Math.min(bar.y0, y0);
        bar.y1 = Math.max(bar.y1, y1);
      } else {
        bars.push({ first: i, last: i, x0, y0, x1, y1 });
      }
    });
  return bars;
}

// The word at (or, with no `within` limit, nearest to) a point on a page.
// x, y and `within` are pixels; the page's size converts them.
export function wordAt(words, page, x, y, width, height, within = Infinity) {
  let best = -1;
  let bestDistance = within;
  words.forEach((w, i) => {
    if (w.page !== page) return;
    const dx = Math.max(w.box[0] * width - x, 0, x - w.box[2] * width);
    const dy = Math.max(w.box[1] * height - y, 0, y - w.box[3] * height);
    // Vertical distance counts for more, so dragging past the end of a line
    // stays on that line.
    const distance = dx + dy * 4;
    if (distance <= bestDistance && (best === -1 || distance < bestDistance)) {
      best = i;
      bestDistance = distance;
    }
  });
  return best;
}
