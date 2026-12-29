"use client";

import { Check, ChevronDown } from "lucide-react";
import {
  type CSSProperties,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { selectModel, type SelectOption } from "@/lib/select-options";
export type { SelectOption } from "@/lib/select-options";

/**
 * Styled replacement for a native select.
 *
 * Native dropdowns are drawn by the OS, so they ignore the app's theme and
 * look wrong in dark mode. This keeps full keyboard support: type to jump,
 * arrows to move, Enter to choose, Escape to close, and it stays a real
 * labelled control for screen readers.
 */
export function SelectField({
  ariaLabel,
  className = "",
  disabled = false,
  onChange,
  options,
  placeholder = "Select…",
  value,
}: {
  ariaLabel: string;
  className?: string;
  disabled?: boolean;
  onChange: (value: string) => void;
  options: SelectOption[];
  placeholder?: string;
  value: string;
}) {
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [typed, setTyped] = useState("");
  const [menuStyle, setMenuStyle] = useState<CSSProperties>({});
  const rootRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const listId = useId();

  const selected = useMemo(
    () => options.find((option) => option.value === value),
    [options, value],
  );

  const { groups: grouped, options: ordered } = useMemo(() => selectModel(options), [options]);

  useEffect(() => {
    if (!open) return;
    function onPointerDown(event: MouseEvent) {
      const target = event.target as Node;
      if (
        !rootRef.current?.contains(target) &&
        !listRef.current?.contains(target)
      ) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", onPointerDown);
    return () => document.removeEventListener("mousedown", onPointerDown);
  }, [open]);

  useEffect(() => {
    if (!open) return;

    function placeMenu() {
      const trigger = triggerRef.current;
      if (!trigger) return;
      const rect = trigger.getBoundingClientRect();
      const gutter = 12;
      const gap = 5;
      const availableBelow = window.innerHeight - rect.bottom - gutter;
      const availableAbove = rect.top - gutter;
      const placeAbove = availableBelow < 220 && availableAbove > availableBelow;
      const available = placeAbove ? availableAbove : availableBelow;
      const width = Math.min(
        Math.max(rect.width, 240),
        window.innerWidth - gutter * 2,
      );
      const left = Math.min(
        Math.max(gutter, rect.left),
        window.innerWidth - width - gutter,
      );

      setMenuStyle({
        position: "fixed",
        zIndex: 240,
        left,
        right: "auto",
        width,
        maxHeight: Math.max(132, Math.min(280, available - gap)),
        top: placeAbove ? "auto" : rect.bottom + gap,
        bottom: placeAbove ? window.innerHeight - rect.top + gap : "auto",
      });
    }

    placeMenu();
    window.addEventListener("resize", placeMenu);
    // Capture scrolls from the page and any nested dialog/card scroller.
    window.addEventListener("scroll", placeMenu, true);
    return () => {
      window.removeEventListener("resize", placeMenu);
      window.removeEventListener("scroll", placeMenu, true);
    };
  }, [open]);

  useEffect(() => {
    if (!open || !typed) return;
    const timer = window.setTimeout(() => setTyped(""), 700);
    return () => window.clearTimeout(timer);
  }, [open, typed]);

  useEffect(() => {
    if (!open) return;
    listRef.current
      ?.querySelector<HTMLElement>('[data-active="true"]')
      ?.scrollIntoView({ block: "nearest" });
  }, [open, active]);

  function commit(index: number) {
    const option = ordered[index];
    if (!option) return;
    onChange(option.value);
    setOpen(false);
    setTyped("");
    triggerRef.current?.focus();
  }

  function onKeyDown(event: React.KeyboardEvent) {
    if (disabled) return;
    if (event.metaKey || event.ctrlKey || event.altKey || event.nativeEvent.isComposing) return;
    if (!open) {
      if (["Enter", " ", "ArrowDown", "ArrowUp"].includes(event.key)) {
        event.stopPropagation();
        event.preventDefault();
        setActive(Math.max(0, ordered.findIndex((o) => o.value === value)));
        setTyped("");
        setOpen(true);
      }
      return;
    }
    // An open popup owns its navigation and typeahead. A closed control must
    // still let Escape reach the containing dialog.
    if (!["Escape", "ArrowDown", "ArrowUp", "Home", "End", "Tab", "Enter", " "].includes(event.key) &&
        !(event.key.length === 1 && /\S/.test(event.key))) return;
    event.stopPropagation();
    if (event.key === "Escape") {
      event.preventDefault();
      setOpen(false);
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((current) => Math.min(current + 1, Math.max(0, ordered.length - 1)));
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((current) => Math.max(current - 1, 0));
      return;
    }
    if (event.key === "Home") {
      event.preventDefault();
      setActive(0);
      return;
    }
    if (event.key === "End") {
      event.preventDefault();
      setActive(Math.max(0, ordered.length - 1));
      return;
    }
    if (event.key === "Tab") {
      setOpen(false);
      return; // Native Tab traversal must remain available.
    }
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      commit(active);
      return;
    }
    if (event.key.length === 1 && /\S/.test(event.key)) {
      const next = (typed + event.key).toLowerCase();
      setTyped(next);
      const match = ordered.findIndex((option) =>
        option.label.toLowerCase().startsWith(next),
      );
      if (match >= 0) setActive(match);
    }
  }

  return (
    <div className={`select-field ${className}`} ref={rootRef}>
      <button
        aria-activedescendant={open && ordered[active] ? listId + "-" + active : undefined}
        aria-controls={open ? listId : undefined}
        aria-expanded={open}
        aria-haspopup="listbox"
        aria-label={ariaLabel}
        className="select-trigger"
        disabled={disabled}
        onClick={() => {
          if (disabled) return;
          setActive(Math.max(0, ordered.findIndex((o) => o.value === value)));
          setTyped("");
          setOpen((current) => !current);
        }}
        onKeyDown={onKeyDown}
        ref={triggerRef}
        role="combobox"
        type="button"
      >
        <span className="select-value">
          {selected?.color && (
            <em
              aria-hidden="true"
              className="select-swatch"
              style={{ backgroundColor: selected.color }}
            />
          )}
          <span className={selected ? "" : "select-placeholder"}>
            {selected?.label ?? placeholder}
          </span>
        </span>
        <ChevronDown aria-hidden="true" size={13} />
      </button>

      {open &&
        createPortal(
          <div
            aria-label={ariaLabel}
            className="select-menu select-menu-portal"
            id={listId}
            onKeyDown={onKeyDown}
            ref={listRef}
            role="listbox"
            style={menuStyle}
            tabIndex={-1}
          >
            {grouped.map(([group, groupOptions], groupIndex) => (
              <div key={group || "_"}>
                {group && <p className="select-group">{group}</p>}
                {groupOptions.map((option, optionIndex) => {
                  const index = optionIndex + grouped.slice(0, groupIndex)
                    .reduce((count, [, items]) => count + items.length, 0);
                  const isSelected = option.value === value;
                  return (
                    <button
                      aria-selected={isSelected}
                      className="select-option"
                      data-active={index === active}
                      key={option.value}
                      id={listId + "-" + index}
                      onClick={() => commit(index)}
                      onMouseDown={(event) => event.preventDefault()}
                      onMouseEnter={() => setActive(index)}
                      role="option"
                      tabIndex={-1}
                      type="button"
                    >
                      {option.color && (
                        <em
                          aria-hidden="true"
                          className="select-swatch"
                          style={{ backgroundColor: option.color }}
                        />
                      )}
                      <span>
                        {option.label}
                        {option.hint && <small>{option.hint}</small>}
                      </span>
                      {isSelected && <Check size={12} />}
                    </button>
                  );
                })}
              </div>
            ))}
          </div>,
          document.body,
        )}
    </div>
  );
}
