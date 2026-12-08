import { button } from "../dom";

/** Populate a segmented radio group with one tab stop, preserving its buttons when selection changes. */
export function settingsRadio<T extends string>(
  group: HTMLElement,
  choices: readonly (readonly [T, string])[],
  onSelect: (value: T) => void,
): (value: T) => void {
  const buttons = choices.map(([value, label], index) => {
    const node = button(label, () => onSelect(value));
    node.setAttribute("role", "radio");
    if (group.id) node.id = `${group.id}-${value}`;
    node.addEventListener("keydown", (event) => {
      const direction = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1
        : event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 0;
      if (!direction) return;
      event.preventDefault();
      const next = (index + direction + choices.length) % choices.length;
      buttons[next]?.focus();
      buttons[next]?.click();
    });
    return node;
  });
  group.append(...buttons);
  return (value) => buttons.forEach((node, index) => {
    const selected = choices[index]?.[0] === value;
    node.setAttribute("aria-checked", String(selected));
    node.tabIndex = selected ? 0 : -1;
  });
}
