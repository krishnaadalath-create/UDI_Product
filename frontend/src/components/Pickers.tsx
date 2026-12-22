// Searchable drop-downs for the designer: one value (a table, a view, a column) or several (a list of columns, shown as removable chips).
// Typing filters the list (any case, several words, best matches first); arrows + Enter or a click choose. A name that is not listed can still be typed:
// lists can be incomplete (capped, or not available offline) and the server checks every name again.
import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { objectValue, rankBy, splitNames, type PickerColumn, type PickerObject } from "../objectSearch";

/** A list of choices. `error`: loading it failed (shown as a problem). `info`: why it is empty, when that is simply the current state, e.g. nothing connected yet (shown quietly). */
export interface Listing<T> { items: T[]; error: string | null; loading: boolean; info?: string }
interface Opt { value: string; name: string; detail?: string; badge?: string }

const SHOWN = 200;  // rows rendered in an open list; typing narrows it further

/** Keyboard + open/close state shared by both drop-downs. */
function useList(count: number) {
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const listRef = useRef<HTMLUListElement>(null);
  useEffect(() => { if (open) listRef.current?.querySelector<HTMLElement>(`[data-index="${active}"]`)?.scrollIntoView({ block: "nearest" }); }, [active, open]);
  const move = (down: boolean) => { if (count) setActive((a) => (down ? (a + 1) % count : (a - 1 + count) % count)); };
  return { open, setOpen, active, setActive, listRef, move };
}

function Options({ id, label, opts, total, active, selected, setActive, choose, listRef, notes }: { id: string; label: string; opts: Opt[]; total: number; active: number;
  selected: (v: string) => boolean; setActive: (i: number) => void; choose: (v: string) => void; listRef: RefObject<HTMLUListElement | null>; notes: ReactNode }) {
  return (
    <ul className="picker-list" id={`${id}-list`} role="listbox" aria-label={`${label} choices`} ref={listRef}>
      {notes}
      {opts.map((o, i) => (
        <li key={o.value} id={`${id}-o${i}`} data-index={i} data-value={o.value} role="option" aria-selected={selected(o.value)}
          className={`${i === active ? "active" : ""}${selected(o.value) ? " selected" : ""}`}
          onMouseDown={(e) => e.preventDefault()} onMouseEnter={() => setActive(i)} onClick={() => choose(o.value)}>
          <span className="picker-name">{o.name}</span>{o.detail && <span className="picker-schema">{o.detail}</span>}
          {o.badge && <span className={`picker-kind ${o.badge}`}>{o.badge}</span>}
        </li>))}
      {total > SHOWN && <li className="picker-note">Showing {SHOWN} of {total}: type to narrow the list.</li>}
    </ul>
  );
}

function notesFor(listing: Listing<unknown>, noun: string, shown: number, typed: string, hasAny: boolean) {
  if (listing.loading) return <li className="picker-note">Loading {noun}s…</li>;
  if (listing.error) return <li className="picker-note err">Could not list {noun}s: {listing.error}. Type the name instead.</li>;
  if (!shown) return <li className="picker-note">{hasAny ? (typed ? `No ${noun} matches "${typed}". Press Enter to use it as typed.` : `Every ${noun} is already chosen.`) : listing.info ? `${listing.info} You can type the name instead.` : `No ${noun}s found. Type the name instead.`}</li>;
  return null;
}

function Status({ listing, noun, count, hint }: { listing: Listing<unknown>; noun: string; count: number; hint?: string }) {
  if (listing.error) return <small className="err">{listing.error}</small>;
  if (listing.loading) return <small className="muted">Loading {noun}s…</small>;
  const why = count === 0 ? listing.info : undefined;  // why the list is empty, when that is just where the flow is right now
  return <small className="muted">{why ? `${hint ? `${hint} ` : ""}${why}` : hint ?? `${count} ${noun}(s) found.`}</small>;
}

// ================================================================================================ one value
function SearchSelect({ label, value, onChange, options, listing, noun, placeholder, hint }: { label: string; value: string; onChange: (v: string) => void; options: Opt[];
  listing: Listing<unknown>; noun: string; placeholder?: string; hint?: string }) {
  const [typed, setTyped] = useState(false);  // false right after opening: show the whole list, not only the current value
  const id = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const matches = useMemo(() => rankBy(options, typed ? value : "", (o) => o.name, (o) => o.value), [options, typed, value]);
  const shown = matches.slice(0, SHOWN);
  const L = useList(shown.length);
  const show = () => {
    if (L.open) return;
    setTyped(false); L.setOpen(true);
    L.setActive(Math.max(0, Math.min(options.findIndex((o) => o.value === value), SHOWN - 1)));
  };
  const choose = (v: string) => { onChange(v); L.setOpen(false); setTyped(false); };
  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); if (!L.open) show(); else L.move(e.key === "ArrowDown"); }
    else if (e.key === "Enter" && L.open && shown[L.active]) { e.preventDefault(); choose(shown[L.active].value); }
    else if (e.key === "Escape" && L.open) { e.preventDefault(); L.setOpen(false); }
    else if (e.key === "Tab") L.setOpen(false);
  };
  return (
    <div className="picker-field">
      <label htmlFor={`${id}-in`}>{label}</label>
      <div className={`picker${L.open ? " open" : ""}`}>
        <input ref={inputRef} id={`${id}-in`} role="combobox" aria-expanded={L.open} aria-controls={`${id}-list`} aria-autocomplete="list" autoComplete="off" spellCheck={false}
          aria-activedescendant={L.open && shown[L.active] ? `${id}-o${L.active}` : undefined}
          value={value} placeholder={placeholder ?? (listing.loading ? "Loading…" : `Search or pick a ${noun}`)}
          onChange={(e) => { onChange(e.target.value); setTyped(true); L.setActive(0); L.setOpen(true); }}
          onFocus={show} onClick={show} onBlur={() => L.setOpen(false)} onKeyDown={onKey} />
        {value && <button type="button" className="picker-clear" tabIndex={-1} aria-label={`Clear ${label}`} onMouseDown={(e) => e.preventDefault()}
          onClick={() => { onChange(""); setTyped(true); L.setActive(0); L.setOpen(true); inputRef.current?.focus(); }}>×</button>}
        <button type="button" className="picker-toggle" tabIndex={-1} aria-label={`Show ${noun}s`} onMouseDown={(e) => e.preventDefault()}
          onClick={() => { inputRef.current?.focus(); if (L.open) L.setOpen(false); else show(); }}>▾</button>
        {L.open && <Options id={id} label={label} opts={shown} total={matches.length} active={L.active} selected={(v) => v === value} setActive={L.setActive}
          choose={choose} listRef={L.listRef} notes={notesFor(listing, noun, shown.length, typed ? value : "", options.length > 0)} />}
      </div>
      <Status listing={listing} noun={noun} count={options.length} hint={hint} />
    </div>
  );
}

// ================================================================================================ several values (chips)
function MultiSearchSelect({ label, value, onChange, options, listing, noun, placeholder, hint }: { label: string; value: string[]; onChange: (v: string[]) => void;
  options: Opt[]; listing: Listing<unknown>; noun: string; placeholder?: string; hint?: string }) {
  const [text, setText] = useState("");
  const id = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const matches = useMemo(() => {
    const taken = new Set(value.map((v) => v.toLowerCase()));
    const pool = options.filter((o) => !taken.has(o.value.toLowerCase()));  // a column already chosen is not offered again
    return text.trim() ? rankBy(pool, text, (o) => o.name, (o) => o.value) : pool;
  }, [options, value, text]);
  const shown = matches.slice(0, SHOWN);
  const L = useList(shown.length);
  const add = (names: string[]) => { const n = splitNames(names.join(","), value); if (n.length) onChange([...value, ...n]); setText(""); L.setActive(0); };
  const remove = (v: string) => onChange(value.filter((x) => x !== v));
  const known = new Set(options.map((o) => o.value.toLowerCase()));
  const unknown = (v: string) => options.length > 0 && !listing.loading && !known.has(v.toLowerCase());  // only judged once the list has loaded
  const missing = value.filter(unknown);
  const commitText = () => { if (text.trim()) add([text]); };
  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); if (!L.open) L.setOpen(true); else L.move(e.key === "ArrowDown"); }
    else if (e.key === "Enter") {
      const pick = L.open ? shown[L.active] : undefined;
      if (!pick && !text.trim()) return;
      e.preventDefault();
      if (pick) add([pick.value]); else commitText();  // nothing matches what was typed: keep it as typed
    }
    else if ((e.key === "," || e.key === ";") && text.trim()) { e.preventDefault(); commitText(); }
    else if (e.key === "Backspace" && !text && value.length) remove(value[value.length - 1]);
    else if (e.key === "Escape" && L.open) { e.preventDefault(); L.setOpen(false); }
    else if (e.key === "Tab") { commitText(); L.setOpen(false); }
  };
  return (
    <div className="picker-field">
      <label htmlFor={`${id}-in`}>{label}</label>
      <div className={`picker multi${L.open ? " open" : ""}`} onMouseDown={(e) => { if (e.target === e.currentTarget) { e.preventDefault(); inputRef.current?.focus(); L.setOpen(true); } }}>
        {value.map((v) => (
          <span className={`chip${unknown(v) ? " unknown" : ""}`} key={v} title={unknown(v) ? `${v} is not in the list of ${noun}s` : undefined}>{v}
            <button type="button" tabIndex={-1} aria-label={`Remove ${v}`} onMouseDown={(e) => e.preventDefault()} onClick={() => remove(v)}>×</button></span>))}
        <input ref={inputRef} id={`${id}-in`} role="combobox" aria-expanded={L.open} aria-controls={`${id}-list`} aria-autocomplete="list" autoComplete="off" spellCheck={false}
          aria-activedescendant={L.open && shown[L.active] ? `${id}-o${L.active}` : undefined}
          value={text} placeholder={value.length ? "" : placeholder ?? (listing.loading ? "Loading…" : `Search or pick ${noun}s`)}
          onChange={(e) => { const t = e.target.value; if (/[,;\n]/.test(t)) { add([t]); return; } setText(t); L.setActive(0); L.setOpen(true); }}
          onPaste={(e) => { const t = e.clipboardData.getData("text"); if (/[,;\n]/.test(t)) { e.preventDefault(); add([text + t]); } }}
          onFocus={() => L.setOpen(true)} onClick={() => L.setOpen(true)} onBlur={() => { commitText(); L.setOpen(false); }} onKeyDown={onKey} />
        <button type="button" className="picker-toggle" tabIndex={-1} aria-label={`Show ${noun}s`} onMouseDown={(e) => e.preventDefault()}
          onClick={() => { inputRef.current?.focus(); L.setOpen(!L.open); }}>▾</button>
        {L.open && <Options id={id} label={label} opts={shown} total={matches.length} active={L.active} selected={() => false} setActive={L.setActive}
          choose={(v) => add([v])} listRef={L.listRef} notes={notesFor(listing, noun, shown.length, text, options.length > 0)} />}
      </div>
      {missing.length > 0 && <small className="err" role="status">Not found: {missing.join(", ")}. Remove {missing.length > 1 ? "them" : "it"} or check the name{missing.length > 1 ? "s" : ""}.</small>}
      <Status listing={listing} noun={noun} count={options.length} hint={hint} />
    </div>
  );
}

// ================================================================================================ the pickers the editors use
/** A table or view. `kind` limits the list to one kind; without it each row is badged TABLE / VIEW. */
export function ObjectPicker({ label, value, onChange, objects, kind, placeholder, hint }: { label: string; value: string; onChange: (v: string) => void;
  objects: Listing<PickerObject>; kind?: "table" | "view" | "file" | null; placeholder?: string; hint?: string }) {
  const options = useMemo(() => objects.items.filter((o) => !kind || o.kind === kind)
    .map((o) => ({ value: objectValue(o), name: o.name, detail: o.schema ?? undefined, badge: kind ? undefined : o.kind })), [objects.items, kind]);
  const noun = kind ?? "table or view";
  return <SearchSelect label={label} value={value} onChange={onChange} options={options} listing={objects} noun={noun} placeholder={placeholder} hint={hint} />;
}

const colOpts = (cols: PickerColumn[]): Opt[] => cols.map((c) => ({ value: c.name, name: c.name, detail: c.type }));
const colHint = (cols: Listing<PickerColumn>, none: string) => (cols.items.length ? undefined : cols.loading || cols.error || cols.info ? undefined : none);

/** One column. */
export function ColumnSelect({ label, value, onChange, columns, placeholder, hint }: { label: string; value: string; onChange: (v: string) => void;
  columns: Listing<PickerColumn>; placeholder?: string; hint?: string }) {
  const options = useMemo(() => colOpts(columns.items), [columns.items]);
  return <SearchSelect label={label} value={value} onChange={onChange} options={options} listing={columns} noun="column" placeholder={placeholder}
    hint={hint ?? colHint(columns, "Choose the table, view or query first to list its columns.")} />;
}

/** Several columns, in the order chosen (that order matters for order_by and composite keys). */
export function ColumnsSelect({ label, value, onChange, columns, placeholder, hint }: { label: string; value: string[]; onChange: (v: string[]) => void;
  columns: Listing<PickerColumn>; placeholder?: string; hint?: string }) {
  const options = useMemo(() => colOpts(columns.items), [columns.items]);
  return <MultiSearchSelect label={label} value={value} onChange={onChange} options={options} listing={columns} noun="column" placeholder={placeholder}
    hint={hint ?? colHint(columns, "Choose the table, view or query first to list its columns.")} />;
}
