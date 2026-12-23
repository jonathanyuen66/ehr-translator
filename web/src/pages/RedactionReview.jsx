import { useEffect, useMemo, useRef, useState } from "react";
import { getDocument, GlobalWorkerOptions } from "pdfjs-dist";
import pdfWorkerUrl from "pdfjs-dist/build/pdf.worker.mjs?url";
import { confirmReview, fetchDocumentFile, fetchDocumentPreview, fetchReview, saveReview } from "../api";
import { useLanguage } from "../i18n";
import {
  barsFor,
  findPhrase,
  hiddenWords,
  phraseKey,
  phraseText,
  REDACTED,
  redactedChunks,
  wordAt,
} from "./redaction";

GlobalWorkerOptions.workerSrc = pdfWorkerUrl;

const MAX_DEVICE_PIXEL_RATIO = 2;
const AUTOSAVE_DELAY_MS = 600;
// How far from a word, in pixels, a press still counts as being on it.
const PRESS_TOLERANCE = 8;

// The step between uploading and the AI: the reader's own document with the
// automatic redactions drawn on it, for them to correct and then confirm.
// Nothing is sent to the AI until they do. With `practice` (the guided tour)
// it all works the same, but nothing is saved or sent.
export default function RedactionReview({ document: doc, practice = false, onBack, onConfirmed }) {
  const { t } = useLanguage();
  const [review, setReview] = useState(null);
  const [source, setSource] = useState(null); // { pdf } | { imageUrl }
  const [loadError, setLoadError] = useState("");
  const [choices, setChoices] = useState({ revealed: [], manual: [] });
  const [view, setView] = useState("document"); // "document" | "text"
  const [phrase, setPhrase] = useState("");
  const [phraseMessage, setPhraseMessage] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [confirmError, setConfirmError] = useState("");
  const mountedRef = useRef(false);
  const unsavedRef = useRef(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    let pdf;
    let imageUrl;

    async function load() {
      const isPdf = doc.original_filename.toLowerCase().endsWith(".pdf");
      const [data, blob] = await Promise.all([
        fetchReview(doc.id),
        isPdf ? fetchDocumentFile(doc.id) : fetchDocumentPreview(doc.id),
      ]);
      if (cancelled) return;
      if (isPdf) {
        const loaded = await getDocument({ data: await blob.arrayBuffer() }).promise;
        if (cancelled) {
          loaded.destroy();
          return;
        }
        pdf = loaded;
      } else {
        imageUrl = URL.createObjectURL(blob);
      }
      setSource({ pdf, imageUrl });
      setChoices({ revealed: data.redactions.revealed, manual: data.redactions.manual });
      setReview(data);
    }

    load().catch((err) => {
      if (!cancelled) setLoadError(err.message);
    });
    return () => {
      cancelled = true;
      pdf?.destroy();
      if (imageUrl) URL.revokeObjectURL(imageUrl);
    };
  }, [doc.id, doc.original_filename]);

  // Saves as they go, so leaving and coming back doesn't lose anything. A
  // failed save isn't surfaced: confirming always sends the full set anyway.
  useEffect(() => {
    if (!unsavedRef.current) return;
    const timer = setTimeout(flush, AUTOSAVE_DELAY_MS);
    return () => clearTimeout(timer);
  }, [choices]);
  useEffect(() => flush, []);

  function flush() {
    const unsaved = unsavedRef.current;
    unsavedRef.current = null;
    if (unsaved) saveReview(doc.id, unsaved).catch(() => {});
  }

  function change(next) {
    if (confirming) return;
    if (!practice) unsavedRef.current = next;
    setChoices(next);
    setPhraseMessage("");
  }

  async function confirm() {
    if (practice) {
      onConfirmed();
      return;
    }
    unsavedRef.current = null;
    setConfirming(true);
    setConfirmError("");
    try {
      const updated = await confirmReview(doc.id, choices);
      // If they went back to the dashboard meanwhile, leave them there.
      if (mountedRef.current) onConfirmed(updated);
    } catch (err) {
      if (!mountedRef.current) return;
      setConfirmError(err.message);
      setConfirming(false);
    }
  }

  const words = review?.words;
  const auto = review?.redactions.auto;
  const hidden = useMemo(() => (review ? hiddenWords(auto, choices) : new Set()), [review, auto, choices]);

  // Automatic redactions of the same phrase are listed, shown and hidden
  // together: once the AI can read a phrase in one place, hiding it in
  // another protects nothing.
  const autoPhrases = useMemo(() => {
    const byKey = new Map();
    auto?.forEach((range, index) => {
      const text = phraseText(words, range);
      const key = phraseKey(text);
      if (!byKey.has(key)) byKey.set(key, { key, text, indexes: [] });
      byKey.get(key).indexes.push(index);
    });
    return [...byKey.values()];
  }, [auto, words]);
  const isRevealed = (item) => choices.revealed.includes(item.indexes[0]);

  function setRevealed(item, revealed) {
    const others = choices.revealed.filter((i) => !item.indexes.includes(i));
    change({ ...choices, revealed: revealed ? [...others, ...item.indexes] : others });
  }

  function hideRanges(ranges) {
    change({ ...choices, manual: [...choices.manual, ranges] });
  }

  function undoManual(group) {
    change({ ...choices, manual: choices.manual.filter((g) => g !== group) });
  }

  function handlePhraseSubmit(e) {
    e.preventDefault();
    const text = phrase.trim();
    if (!text) return;
    const ranges = findPhrase(words, text);
    const isNew = ranges.some(([first, last]) => {
      for (let i = first; i <= last; i++) if (!hidden.has(i)) return true;
      return false;
    });
    if (isNew) hideRanges(ranges);
    setPhraseMessage(
      ranges.length === 0
        ? t("review.phraseNotFound", { text })
        : isNew
          ? t("review.phraseHidden", { n: ranges.length })
          : t("review.phraseAlreadyHidden")
    );
    if (isNew) setPhrase("");
  }

  const stillHidden = autoPhrases.filter((item) => !isRevealed(item));
  const shown = autoPhrases.filter(isRevealed);
  const pages = review?.pages.map((_, number) => number) || [];

  return (
    <main className="shell shell-viewer">
      <div className="viewer-head">
        <button className="btn-link" onClick={onBack}>
          {t("common.backToDocuments")}
        </button>
        <h1 className="doc-title">{t("review.title")}</h1>
        <p className="review-doc-name">{doc.display_name}</p>
      </div>
      <p className="disclaimer">{practice ? t("review.practiceNote") : t("review.intro")}</p>

      {loadError && <p className="error-text" role="alert">{loadError}</p>}
      {!review && !loadError && <p className="loading-state">{t("documentViewer.loadingDocument")}</p>}

      {review && (
        <div className="viewer-grid">
          <div className="document-pane">
            <div className="lang-switch review-view-switch" role="group" aria-label={t("review.viewLabel")}>
              {["document", "text"].map((name) => (
                <button
                  key={name}
                  className={view === name ? "active" : ""}
                  aria-pressed={view === name}
                  onClick={() => setView(name)}
                >
                  {t(name === "document" ? "review.viewDocument" : "review.viewText")}
                </button>
              ))}
            </div>
            <p className="viewer-hint">{t(view === "document" ? "review.howTo" : "review.textHint")}</p>

            {view === "text" ? (
              <pre className="hiw-doc-sample review-text">
                {redactedChunks(words, hidden).map((chunk, i) =>
                  chunk === REDACTED ? (
                    <mark className="redacted-token" key={i}>
                      {chunk}
                    </mark>
                  ) : (
                    <span key={i}>{chunk}</span>
                  )
                )}
              </pre>
            ) : (
              <Pages
                pages={pages}
                source={source}
                words={words}
                hidden={hidden}
                manual={choices.manual}
                autoPhrases={autoPhrases}
                auto={auto}
                isRevealed={isRevealed}
                disabled={confirming}
                onHide={hideRanges}
                onUndoManual={undoManual}
                onReveal={(item) => setRevealed(item, true)}
              />
            )}
          </div>

          <div className="annotations-pane review-panel">
            <form onSubmit={handlePhraseSubmit}>
              <label className="review-label" htmlFor="review-phrase">
                {t("review.phraseLabel")}
              </label>
              <div className="ask-about-term-form">
                <input
                  id="review-phrase"
                  type="text"
                  autoComplete="off"
                  value={phrase}
                  placeholder={t("review.phrasePlaceholder")}
                  onChange={(e) => setPhrase(e.target.value)}
                  disabled={confirming}
                />
                <button className="btn" type="submit" disabled={confirming || !phrase.trim()}>
                  {t("review.phraseButton")}
                </button>
              </div>
              <p className="viewer-hint" aria-live="polite">
                {phraseMessage}
              </p>
            </form>

            {choices.manual.length > 0 && (
              <PhraseList
                title={t("review.hiddenByYou")}
                items={choices.manual.map((group, i) => ({
                  key: i,
                  text: phraseText(words, group[0]),
                  count: group.length,
                  onClick: () => undoManual(group),
                }))}
                action={t("review.undo")}
                disabled={confirming}
              />
            )}
            {shown.length > 0 && (
              <PhraseList
                title={t("review.shownByYou")}
                items={shown.map((item) => ({
                  ...item,
                  count: item.indexes.length,
                  onClick: () => setRevealed(item, false),
                }))}
                action={t("review.hideAgain")}
                disabled={confirming}
              />
            )}
            {autoPhrases.length === 0 && <p className="review-none">{t("review.noneFound")}</p>}
            {stillHidden.length > 0 && (
              <PhraseList
                title={t("review.hiddenAutomatically")}
                note={t("review.revealWarning")}
                items={stillHidden.map((item) => ({
                  ...item,
                  count: item.indexes.length,
                  onClick: () => setRevealed(item, true),
                }))}
                action={t("review.show")}
                disabled={confirming}
              />
            )}

            <div className="review-confirm">
              <div aria-live="polite">
                {confirming && <p className="review-progress">{t("review.confirming")}</p>}
              </div>
              {confirmError && <p className="error-text" role="alert">{confirmError}</p>}
              {!confirming && (
                <>
                  <button className="btn btn-primary" onClick={confirm}>
                    {t("review.confirm")}
                  </button>
                  <p className="viewer-hint">{t("review.confirmNote")}</p>
                </>
              )}
            </div>
          </div>
        </div>
      )}
    </main>
  );
}

function PhraseList({ title, note, items, action, disabled }) {
  const { t } = useLanguage();
  return (
    <section className="review-list">
      <h2 className="review-label">
        {title} ({items.length})
      </h2>
      {note && <p className="viewer-hint">{note}</p>}
      <ul>
        {items.map((item) => (
          <li key={item.key}>
            <span>
              {item.text}
              {item.count > 1 && <small> {t("review.places", { n: item.count })}</small>}
            </span>
            <button
              className="btn-link"
              onClick={item.onClick}
              disabled={disabled}
              aria-label={`${action}: ${item.text}`}
            >
              {action}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

// The document itself, with a bar over everything hidden. With a mouse, drag
// across words to select them; by touch, where dragging has to stay free for
// scrolling, tap the first word and then the last.
function Pages({
  pages,
  source,
  words,
  hidden,
  manual,
  autoPhrases,
  auto,
  isRevealed,
  disabled,
  onHide,
  onUndoManual,
  onReveal,
}) {
  const { t } = useLanguage();
  const [selection, setSelection] = useState(null); // { anchor, focus } word indexes
  const [selecting, setSelecting] = useState(false);
  const [openWord, setOpenWord] = useState(null); // a hidden word whose bar was clicked
  const pressRef = useRef(null); // { type, word, moved }

  function dismiss() {
    setSelection(null);
    setOpenWord(null);
  }

  useEffect(() => {
    function handleKeyDown(e) {
      if (e.key === "Escape") dismiss();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, []);

  function wordUnder(e, within) {
    // While dragging the pointer can be over a different page than the one
    // it went down on.
    const el = document
      .elementsFromPoint(e.clientX, e.clientY)
      .map((node) => node.closest("[data-page]"))
      .find(Boolean);
    if (!el) return -1;
    const box = el.getBoundingClientRect();
    return wordAt(
      words,
      Number(el.dataset.page),
      e.clientX - box.left,
      e.clientY - box.top,
      box.width,
      box.height,
      within
    );
  }

  function handlePointerDown(e) {
    if (disabled || e.button !== 0) return;
    const word = wordUnder(e, PRESS_TOLERANCE);
    pressRef.current = { type: e.pointerType, word, moved: false };
    if (e.pointerType === "touch") return;
    e.preventDefault();
    document.activeElement?.blur();
    e.currentTarget.setPointerCapture(e.pointerId);
    dismiss();
    if (word !== -1) {
      setSelection({ anchor: word, focus: word });
      setSelecting(true);
    }
  }

  function handlePointerMove(e) {
    const press = pressRef.current;
    if (!selecting || !press) return;
    const word = wordUnder(e);
    if (word === -1) return;
    if (word !== press.word) press.moved = true;
    setSelection({ anchor: press.word, focus: word });
  }

  function handlePointerUp() {
    if (!selecting) return;
    setSelecting(false);
    const { word, moved } = pressRef.current;
    // A click on a bar, rather than a drag across it, opens it.
    if (!moved && hidden.has(word)) {
      setSelection(null);
      setOpenWord(word);
    }
  }

  function handleClick() {
    const press = pressRef.current;
    if (disabled || press?.type !== "touch") return;
    const { word } = press;
    if (word === -1) {
      dismiss();
    } else if (selection) {
      setSelection({ anchor: selection.anchor, focus: word });
    } else if (hidden.has(word)) {
      setOpenWord(word);
    } else {
      setOpenWord(null);
      setSelection({ anchor: word, focus: word });
    }
  }

  const range = selection && [
    Math.min(selection.anchor, selection.focus),
    Math.max(selection.anchor, selection.focus),
  ];
  const selected = [];
  if (range) for (let i = range[0]; i <= range[1]; i++) selected.push(i);

  let popover = null;
  if (range && !selecting) {
    // The selection itself always counts, even if it's only punctuation and
    // so matches nothing.
    const found = findPhrase(words, phraseText(words, range));
    const others = found.filter(([first, last]) => last < range[0] || first > range[1]);
    const ranges = [range, ...others];
    popover = {
      word: range[1],
      body: (
        <>
          <p className="review-popover-text">“{phraseText(words, range)}”</p>
          <div className="review-popover-actions">
            <button
              className="btn btn-primary"
              onClick={() => {
                onHide(ranges);
                dismiss();
              }}
            >
              {t("review.hide", { n: ranges.length })}
            </button>
            <button className="btn" onClick={dismiss}>
              {t("review.cancel")}
            </button>
          </div>
        </>
      ),
    };
  } else if (openWord !== null && hidden.has(openWord)) {
    const covers = ([first, last]) => first <= openWord && openWord <= last;
    const group = manual.find((g) => g.some(covers));
    const item = autoPhrases.find((p) => !isRevealed(p) && p.indexes.some((i) => covers(auto[i])));
    popover = {
      word: openWord,
      body: (
        <>
          <p className="review-popover-text">“{group ? phraseText(words, group.find(covers)) : item.text}”</p>
          {!group && <p className="viewer-hint">{t("review.revealWarning")}</p>}
          <div className="review-popover-actions">
            <button className="btn btn-primary" onClick={dismiss}>
              {t("review.keepHidden")}
            </button>
            <button
              className="btn"
              onClick={() => {
                if (group) onUndoManual(group);
                else onReveal(item);
                dismiss();
              }}
            >
              {group ? t("review.undo") : t("review.show")}
            </button>
          </div>
        </>
      ),
    };
  }

  return (
    <div className="pdf-pages review-pages">
      {pages.map((number) => (
        <div
          key={number}
          className="review-page"
          data-page={number}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={() => setSelecting(false)}
          onClick={handleClick}
        >
          {source.pdf ? (
            <PdfPage pdf={source.pdf} number={number + 1} />
          ) : (
            <img src={source.imageUrl} alt="" draggable={false} />
          )}
          {barsFor(words, hidden, number).map((bar) => (
            <div key={bar.first} className="review-bar" style={boxStyle(bar)} />
          ))}
          {barsFor(words, selected, number).map((bar) => (
            <div key={bar.first} className="review-selection" style={boxStyle(bar)} />
          ))}
          {popover && words[popover.word].page === number && (
            <div
              className="review-popover"
              style={popoverStyle(words[popover.word].box)}
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => e.stopPropagation()}
            >
              {popover.body}
            </div>
          )}
        </div>
      ))}
    </div>
  );
}

function boxStyle({ x0, y0, x1, y1 }) {
  return {
    left: `${x0 * 100}%`,
    top: `${y0 * 100}%`,
    width: `${(x1 - x0) * 100}%`,
    height: `${(y1 - y0) * 100}%`,
  };
}

function popoverStyle([x0, y0, , y1]) {
  const vertical = y1 < 0.8 ? { top: `calc(${y1 * 100}% + 6px)` } : { bottom: `calc(${(1 - y0) * 100}% + 6px)` };
  // 17rem is the popover's width in index.css.
  return { ...vertical, left: `max(0px, min(${x0 * 100}%, 100% - 17rem))` };
}

function PdfPage({ pdf, number }) {
  const canvasRef = useRef(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    let task;

    async function render() {
      const page = await pdf.getPage(number);
      const canvas = canvasRef.current;
      if (cancelled || !canvas) return;
      const base = page.getViewport({ scale: 1 });
      const dpr = Math.min(window.devicePixelRatio || 1, MAX_DEVICE_PIXEL_RATIO);
      const viewport = page.getViewport({ scale: (canvas.clientWidth / base.width) * dpr });
      canvas.width = Math.round(viewport.width);
      canvas.height = Math.round(viewport.height);
      task = page.render({ canvasContext: canvas.getContext("2d"), viewport });
      await task.promise;
    }

    render().catch((err) => {
      if (!cancelled) setError(err.message);
    });
    return () => {
      cancelled = true;
      task?.cancel();
    };
  }, [pdf, number]);

  if (error) return <p className="error-text" role="alert">{error}</p>;
  return <canvas ref={canvasRef} />;
}
