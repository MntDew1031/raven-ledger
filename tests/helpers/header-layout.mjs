// Pass this read-only DOM function to the browser's evaluate method on a
// signed-in page. Unit tests cannot prove CSS geometry: run it at phone,
// short-landscape, and desktop sizes with both a photo and initial avatar.
export function measureHeaderLayout() {
  const header = document.querySelector(".topbar");
  if (!header) throw new Error("No signed-in header is visible");
  const box = (element) => {
    if (!element) return null;
    const { x, y, width, height } = element.getBoundingClientRect();
    return { x, y, width, height };
  };
  const controls = Array.from(header.querySelectorAll("button, a.profile-avatar"))
    .filter((element) => element.getBoundingClientRect().width > 0)
    .map((element) => ({
      name: element.getAttribute("aria-label") ?? element.getAttribute("title"),
      box: box(element),
      icon: box(element.querySelector("svg")),
    }));
  return {
    viewport: { width: window.innerWidth, height: window.innerHeight },
    clientWidth: document.documentElement.clientWidth,
    pageWidth: document.documentElement.scrollWidth,
    compact: window.matchMedia("(max-width: 760px), (orientation: landscape) and (max-height: 500px) and (max-width: 932px)").matches,
    controls,
    avatar: box(header.querySelector(".avatar-stack img, .avatar-stack i")),
    identity: box(header.querySelector(".household-switcher")),
  };
}

export function headerLayoutProblems(layout) {
  const problems = [];
  const near = (left, right) => Math.abs(left - right) <= 0.5;
  if (!layout.avatar || !near(layout.avatar.width, 29) || !near(layout.avatar.height, 29)) {
    problems.push("The household avatar must remain 29 × 29 CSS pixels");
  }
  const profile = layout.controls.find((control) => control.name === "Open profile settings");
  if (profile && (!near(profile.box.width, 36) || !near(profile.box.height, 36))) {
    problems.push("The desktop profile avatar must remain 36 × 36 CSS pixels");
  }
  if (layout.pageWidth > layout.clientWidth + 1) problems.push("The page overflows horizontally");
  if (layout.identity?.height > 44) problems.push("The household name wraps and stretches the header");
  if (layout.compact) {
    if (layout.controls.length !== 5) problems.push("The compact header must expose five controls");
    for (const control of layout.controls) {
      const { box, icon, name } = control;
      if (!near(box.width, 44) || !near(box.height, 44)) problems.push(`${name}: target is not 44 × 44`);
      if (!icon || !near(box.x + box.width / 2, icon.x + icon.width / 2) ||
          !near(box.y + box.height / 2, icon.y + icon.height / 2)) {
        problems.push(`${name}: icon is not centered`);
      }
    }
  }
  const items = [...layout.controls.map((control) => control.box), layout.identity]
    .filter(Boolean).sort((left, right) => left.x - right.x);
  for (let index = 1; index < items.length; index += 1) {
    if (items[index].x < items[index - 1].x + items[index - 1].width - 0.5) {
      problems.push("Header controls and household identity overlap");
    }
  }
  return problems;
}
