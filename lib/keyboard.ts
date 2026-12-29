type KeyboardOwnershipEvent = Pick<
  KeyboardEvent,
  "defaultPrevented" | "isComposing" | "metaKey" | "ctrlKey" | "altKey" | "target"
>;

/** Global review shortcuts must defer to native and custom interactive fields. */
export function keyboardOwnedByControl(event: KeyboardOwnershipEvent): boolean {
  if (event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) {
    return true;
  }
  const target = event.target as HTMLElement | null;
  return Boolean(
    target?.isContentEditable ||
    target?.closest?.(
      'input, textarea, select, button, [role="combobox"], [role="listbox"], [role="option"], [aria-haspopup="listbox"], [data-keyboard-owner]',
    ),
  );
}
