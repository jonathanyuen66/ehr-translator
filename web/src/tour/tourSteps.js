// One entry per translated string in i18n `tour.steps` (see
// web/src/i18n/strings.js) — index-aligned, not merged into the same file,
// since this half is structural (which real element each step points at)
// while the other half is translated copy. `selector` is null for the
// intro step, which is centered with no spotlight. `screen` is which screen the
// step happens on: the redaction review, or the finished explanation.
export const TOUR_STEPS = [
  { screen: "review", selector: null },
  { screen: "review", selector: ".review-pages" },
  { screen: "review", selector: ".review-pages" },
  { screen: "review", selector: ".review-view-switch" },
  { screen: "review", selector: ".review-confirm" },
  { screen: "viewer", selector: ".document-pane" },
  { screen: "viewer", selector: ".findings-list" },
  { screen: "viewer", selector: ".pdf-pages" },
  { screen: "viewer", selector: ".global-lang-switch" },
  { screen: "viewer", selector: ".ask-about-term-form" },
  { screen: "viewer", selector: ".viewer-head" },
];

export const FIRST_VIEWER_STEP = TOUR_STEPS.findIndex((step) => step.screen === "viewer");
