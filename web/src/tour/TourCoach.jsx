import { useEffect, useState } from "react";
import { useLanguage } from "../i18n";
import { TOUR_STEPS } from "./tourSteps";

const SPOTLIGHT_PADDING = 8;
const CALLOUT_WIDTH = 340;
const MARGIN = 12;
// Enough height for the longest step's callout.
const CALLOUT_SPACE = 260;

// Tracks the live viewport rect of the element a step points at. Measured
// every frame while the tour is open rather than on scroll/resize events: the
// target can appear late (annotations still loading) or be pushed around by
// other content loading in, neither of which fires either event.
function useTargetRect(selector) {
  const [rect, setRect] = useState(null);

  useEffect(() => {
    setRect(null);
    if (!selector) return;

    let frame;
    let last = "";
    function measure() {
      const el = document.querySelector(selector);
      if (el) {
        const { top, left, width, height, bottom } = el.getBoundingClientRect();
        if (!last) {
          // A target too tall to fit is shown from its top, where its content
          // starts, instead of centered on its middle.
          el.scrollIntoView({
            block: height > window.innerHeight * 0.8 ? "start" : "center",
            behavior: "smooth",
          });
        }
        const current = [top, left, width, height].join();
        if (current !== last) {
          last = current;
          setRect({ top, left, width, height, bottom });
        }
      }
      frame = requestAnimationFrame(measure);
    }
    measure();
    return () => cancelAnimationFrame(frame);
  }, [selector]);

  return rect;
}

// Below the target if there's room, else above it, else (a target that fills
// the screen) at the foot of the screen, clear of the content at its top.
function calloutPosition(rect) {
  if (!rect) return null;
  const left = Math.min(
    Math.max(rect.left, MARGIN),
    Math.max(window.innerWidth - CALLOUT_WIDTH - MARGIN, MARGIN)
  );
  if (window.innerHeight - rect.bottom > CALLOUT_SPACE) {
    return { top: Math.max(rect.bottom + SPOTLIGHT_PADDING + 4, MARGIN), left };
  }
  if (rect.top > CALLOUT_SPACE) {
    return { bottom: window.innerHeight - rect.top + SPOTLIGHT_PADDING + 4, left };
  }
  return { bottom: MARGIN, left };
}

// The current step lives in Dashboard, since it also decides which screen the
// tour is on.
export default function TourCoach({ stepIndex, onStep, onFinish }) {
  const { t } = useLanguage();
  const step = TOUR_STEPS[stepIndex];
  const rect = useTargetRect(step.selector);
  const steps = t("tour.steps");
  const copy = steps[stepIndex];
  const isLast = stepIndex === TOUR_STEPS.length - 1;

  useEffect(() => {
    function handleKeyDown(e) {
      if (e.key === "Escape") onFinish();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [onFinish]);

  const pos = calloutPosition(rect);

  return (
    <>
      <div
        className="tour-backdrop"
        style={
          rect
            ? {
                top: rect.top - SPOTLIGHT_PADDING,
                left: rect.left - SPOTLIGHT_PADDING,
                width: rect.width + SPOTLIGHT_PADDING * 2,
                height: rect.height + SPOTLIGHT_PADDING * 2,
              }
            : undefined
        }
      />
      <div
        className="tour-callout"
        aria-live="polite"
        style={
          pos
            ? { ...pos, width: CALLOUT_WIDTH }
            : { top: "50%", left: "50%", width: CALLOUT_WIDTH, transform: "translate(-50%, -50%)" }
        }
      >
        <p className="tour-step-count">{t("tour.stepCounter", { step: stepIndex + 1, total: TOUR_STEPS.length })}</p>
        <h3 className="tour-title">{copy.title}</h3>
        <p className="tour-body">{copy.body}</p>
        <div className="tour-actions">
          <button className="btn-link" onClick={onFinish}>
            {t("tour.skip")}
          </button>
          <div className="tour-actions-nav">
            {stepIndex > 0 && (
              <button className="btn" onClick={() => onStep(stepIndex - 1)}>
                {t("tour.back")}
              </button>
            )}
            <button
              className="btn btn-primary"
              onClick={() => (isLast ? onFinish() : onStep(stepIndex + 1))}
            >
              {isLast ? t("tour.done") : t("tour.next")}
            </button>
          </div>
        </div>
      </div>
    </>
  );
}
