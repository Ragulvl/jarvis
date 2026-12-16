import { KeyboardEvent, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { CheckIcon, ChevronDownIcon } from "./Icons";

export interface GlassSelectOption {
  value: string;
  label: string;
  hint?: string;
  group?: string;
  disabled?: boolean;
}

interface PopPos {
  left: number;
  width: number;
  top?: number;
  bottom?: number;
  maxHeight: number;
  flip: boolean;
}

/** Accessible, zero-dependency custom dark-glass dropdown matching JARVIS's Sci-Fi Glass theme. */
export default function GlassSelect({
  id,
  value,
  options,
  onChange,
  placeholder = "Choose…",
  disabled = false,
  ariaLabel,
  className = "",
}: {
  id?: string;
  value: string;
  options: GlassSelectOption[];
  onChange: (value: string) => void;
  placeholder?: string;
  disabled?: boolean;
  ariaLabel?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const [activeIdx, setActiveIdx] = useState(-1);
  const [pos, setPos] = useState<PopPos | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popRef = useRef<HTMLDivElement>(null);
  const listboxId = useId();

  const selected = useMemo(() => options.find((o) => o.value === value) ?? null, [options, value]);

  const nextEnabled = (from: number, dir: 1 | -1): number => {
    if (!options.length) return -1;
    let i = from;
    for (let step = 0; step < options.length; step++) {
      i = (i + dir + options.length) % options.length;
      if (!options[i].disabled) return i;
    }
    return -1;
  };

  const firstEnabled = () => options.findIndex((o) => !o.disabled);
  const lastEnabled = () => {
    for (let i = options.length - 1; i >= 0; i--) {
      if (!options[i].disabled) return i;
    }
    return -1;
  };

  const openMenu = () => {
    if (disabled || !options.length) return;
    const selIdx = options.findIndex((o) => o.value === value && !o.disabled);
    setActiveIdx(selIdx >= 0 ? selIdx : firstEnabled());
    setOpen(true);
  };

  const computePos = () => {
    const el = triggerRef.current;
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const drawerBody = el.closest(".drawer-body");
    if (drawerBody) {
      const dr = drawerBody.getBoundingClientRect();
      if (r.bottom < dr.top || r.top > dr.bottom) return null;
    }
    if (r.bottom < 0 || r.top > window.innerHeight || r.right < 0 || r.left > window.innerWidth) {
      return null;
    }
    const width = Math.max(r.width, 180);
    const left = Math.max(12, Math.min(r.left, window.innerWidth - width - 12));
    const availBelow = window.innerHeight - r.bottom - 18;
    const availAbove = r.top - 18;
    const flip = availBelow < 200 && availAbove > availBelow;
    const maxHeight = Math.max(72, Math.min(280, Math.floor(flip ? availAbove : availBelow)));
    return {
      left,
      width,
      top: flip ? undefined : r.bottom + 6,
      bottom: flip ? window.innerHeight - r.top + 6 : undefined,
      maxHeight,
      flip,
    };
  };

  useLayoutEffect(() => {
    if (!open) return;
    const update = () => {
      const next = computePos();
      if (!next) {
        setOpen(false);
        return;
      }
      setPos(next);
    };
    update();
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, [open, options]);

  useEffect(() => {
    if (!open) return;
    const onMouseDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (triggerRef.current?.contains(target) || popRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onScroll = (e: Event) => {
      const target = e.target as Node | null;
      if (target && popRef.current?.contains(target)) return;
      const next = computePos();
      if (!next) setOpen(false);
      else setPos(next);
    };
    const onKeyGlobal = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    window.addEventListener("mousedown", onMouseDown);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("keydown", onKeyGlobal, true);
    return () => {
      window.removeEventListener("mousedown", onMouseDown);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("keydown", onKeyGlobal, true);
    };
  }, [open]);

  useEffect(() => {
    if (!open || activeIdx < 0 || !popRef.current) return;
    const item = popRef.current.querySelector<HTMLElement>(`[data-idx="${activeIdx}"]`);
    item?.scrollIntoView({ block: "nearest" });
  }, [open, activeIdx]);

  const choose = (opt: GlassSelectOption) => {
    if (opt.disabled) return;
    setOpen(false);
    if (opt.value !== value) onChange(opt.value);
    triggerRef.current?.focus();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return;
    if (!open) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openMenu();
      }
      return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIdx((i) => nextEnabled(i < 0 ? -1 : i, 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIdx((i) => nextEnabled(i < 0 ? 0 : i, -1));
    } else if (e.key === "Home") {
      e.preventDefault();
      setActiveIdx(firstEnabled());
    } else if (e.key === "End") {
      e.preventDefault();
      setActiveIdx(lastEnabled());
    } else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (activeIdx >= 0 && options[activeIdx]) choose(options[activeIdx]);
    } else if (e.key === "Tab") {
      setOpen(false);
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const ch = e.key.toLowerCase();
      const idx = options.findIndex((o, i) => i > activeIdx && !o.disabled && o.label.toLowerCase().startsWith(ch));
      const wrap = idx >= 0 ? idx : options.findIndex((o) => !o.disabled && o.label.toLowerCase().startsWith(ch));
      if (wrap >= 0) setActiveIdx(wrap);
    }
  };

  const portalHost = typeof document !== "undefined" ? (document.querySelector(".app") ?? document.body) : null;

  return (
    <div className={`glass-select ${open ? "is-open" : ""} ${className}`}>
      <button
        ref={triggerRef}
        id={id}
        type="button"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listboxId : undefined}
        aria-activedescendant={open && activeIdx >= 0 ? `${listboxId}-opt-${activeIdx}` : undefined}
        aria-label={ariaLabel}
        disabled={disabled}
        className="glass-select-trigger"
        onClick={() => (open ? setOpen(false) : openMenu())}
        onKeyDown={onKeyDown}
      >
        <span className={`glass-select-value ${selected ? "" : "placeholder"}`} title={selected ? selected.label : undefined}>
          {selected ? selected.label : placeholder}
        </span>
        <ChevronDownIcon size={14} className="glass-select-arrow" />
      </button>
      {open &&
        pos &&
        portalHost &&
        createPortal(
          <div
            ref={popRef}
            id={listboxId}
            role="listbox"
            aria-label={ariaLabel}
            className={`glass glass-select-pop ${pos.flip ? "flip" : ""}`}
            style={{
              left: pos.left,
              width: pos.width,
              top: pos.top,
              bottom: pos.bottom,
              maxHeight: pos.maxHeight,
            }}
          >
            {options.map((opt, idx) => {
              const prevGroup = idx > 0 ? options[idx - 1].group : undefined;
              const showGroup = opt.group && opt.group !== prevGroup;
              const isSelected = opt.value === value;
              const isActive = idx === activeIdx;
              return (
                <div key={`${opt.value}-${idx}`}>
                  {showGroup && <div className="glass-select-group">{opt.group}</div>}
                  <button
                    id={`${listboxId}-opt-${idx}`}
                    data-idx={idx}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    disabled={opt.disabled}
                    className={`glass-select-opt ${isSelected ? "selected" : ""} ${isActive ? "active" : ""}`}
                    title={opt.hint ? `${opt.label} — ${opt.hint}` : opt.label}
                    onMouseEnter={() => !opt.disabled && setActiveIdx(idx)}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => choose(opt)}
                  >
                    <span className="glass-select-opt-main">
                      <span className="glass-select-opt-label">{opt.label}</span>
                      {opt.hint && <span className="glass-select-opt-hint">{opt.hint}</span>}
                    </span>
                    {isSelected && <CheckIcon size={13} className="glass-select-check" />}
                  </button>
                </div>
              );
            })}
          </div>,
          portalHost,
        )}
    </div>
  );
}
