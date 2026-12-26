"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useId, useRef, useState, useSyncExternalStore } from "react";
import {
  FlaskConical, LayoutDashboard, Banknote, MessageSquare, Search, ListFilter,
  LineChart, CalendarDays, ClipboardList, Settings, Bot, ScrollText, Bug,
  Menu, X, ChevronDown, PanelLeftClose, PanelLeftOpen, ArrowLeftRight,
  Landmark, Download, Upload, type LucideIcon,
} from "lucide-react";
import type { SymbolsOverview } from "@/types/symbols";

type Item = { href: string; label: string; icon: LucideIcon };
type Section = { label: string; icon: LucideIcon; items: Item[]; active: (path: string) => boolean };

const SECTIONS: Section[] = [
  {
    label: "Investments",
    icon: LineChart,
    active: (path) => ["/symbols", "/plans", "/portfolio"].some((href) => isActive(path, href)),
    items: [
      { href: "/symbols", label: "Symbols", icon: LineChart },
      { href: "/portfolio/movements", label: "Movements", icon: ArrowLeftRight },
      { href: "/portfolio/accounts", label: "Accounts", icon: Landmark },
      { href: "/symbols/calendar", label: "Calendar", icon: CalendarDays },
      { href: "/plans", label: "Action Plans", icon: ClipboardList },
    ],
  },
  {
    label: "Screener",
    icon: Search,
    active: (path) => isActive(path, "/screener"),
    items: [
      { href: "/screener/dgi", label: "DGI", icon: Search },
      { href: "/screener/options", label: "Options", icon: ListFilter },
    ],
  },
  {
    label: "Settings",
    icon: Settings,
    active: (path) => isActive(path, "/settings"),
    items: [
      { href: "/settings/config", label: "Configuration", icon: Settings },
      { href: "/settings/export", label: "Export Backup", icon: Download },
      { href: "/settings/import", label: "Import Backup", icon: Upload },
      { href: "/settings/ai-providers", label: "AI Providers", icon: Bot },
      { href: "/settings/logs", label: "Agent Logs", icon: ScrollText },
      { href: "/settings/debug", label: "Debug", icon: Bug },
    ],
  },
];

function isActive(pathname: string, href: string, exact = false) {
  return pathname === href || (!exact && pathname.startsWith(href + "/"));
}

const COLLAPSE_KEY = "portfolio-income-lab:nav-collapsed";
const CHANGE_EVENT = "portfolio-income-lab:nav-change";
let fallbackCollapsed = false;
let storageUnavailable = false;

function subscribeCollapsed(callback: () => void) {
  window.addEventListener("storage", callback);
  window.addEventListener(CHANGE_EVENT, callback);
  return () => {
    window.removeEventListener("storage", callback);
    window.removeEventListener(CHANGE_EVENT, callback);
  };
}

function getCollapsed() {
  if (storageUnavailable) return fallbackCollapsed;
  try {
    return window.localStorage.getItem(COLLAPSE_KEY) === "true";
  } catch {
    return fallbackCollapsed;
  }
}

function setCollapsed(value: boolean) {
  fallbackCollapsed = value;
  try {
    window.localStorage.setItem(COLLAPSE_KEY, String(value));
  } catch {
    storageUnavailable = true;
  }
  window.dispatchEvent(new Event(CHANGE_EVENT));
}

const navItem = (active: boolean) =>
  `flex w-full items-center gap-3 rounded-[var(--radius)] px-3 py-2.5 text-left text-sm no-underline transition-colors ${
    active ? "bg-bg-hover text-text!" : "text-text-muted! hover:bg-bg-hover hover:text-text!"
  }`;

function Brand({ collapsed = false }: { collapsed?: boolean }) {
  return (
    <Link href="/dashboard" title={collapsed ? "Portfolio Income Lab" : undefined} className="group flex min-w-0 items-center gap-2.5 no-underline">
      <span className="grid h-8 w-8 shrink-0 place-items-center rounded-[10px] bg-[image:var(--grad-blue)] text-white shadow-[var(--shadow-glow-blue)] transition-transform group-hover:scale-105">
        <FlaskConical size={17} />
      </span>
      {!collapsed && (
        <span className="flex min-w-0 flex-col leading-tight">
          <span className="whitespace-nowrap text-[0.95rem] font-semibold text-gradient">Portfolio Income Lab</span>
          <span className="text-[0.65rem] font-normal text-text-muted">DGI, Dividends &amp; Options</span>
        </span>
      )}
    </Link>
  );
}

export function SideNav() {
  const pathname = usePathname();
  const collapsed = useSyncExternalStore(subscribeCollapsed, getCollapsed, () => false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const mobilePanelRef = useRef<HTMLElement>(null);
  const [prevPath, setPrevPath] = useState(pathname);
  if (prevPath !== pathname) {
    setPrevPath(pathname);
    setMobileOpen(false);
  }

  useEffect(() => {
    if (!mobileOpen) return;
    const previousFocus = document.activeElement as HTMLElement | null;
    const panel = mobilePanelRef.current;
    panel?.querySelector<HTMLButtonElement>('button[aria-label="Close navigation menu"]')?.focus();
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") setMobileOpen(false);
      if (event.key !== "Tab" || !panel) return;
      const focusable = panel.querySelectorAll<HTMLElement>('a[href], button:not([disabled]), input:not([disabled])');
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previousFocus?.focus();
    };
  }, [mobileOpen]);

  return (
    <>
      <div className="sticky top-0 z-[100] flex items-center justify-between border-b border-border/70 bg-bg-card/95 px-4 py-3 backdrop-blur-xl md:hidden">
        <Brand />
        <button type="button" onClick={() => setMobileOpen(true)} aria-label="Open navigation menu" aria-expanded={mobileOpen} aria-controls="mobile-navigation" className="grid h-9 w-9 place-items-center rounded-[var(--radius)] border border-border text-text-muted hover:bg-bg-hover hover:text-text">
          <Menu size={18} />
        </button>
      </div>
      <aside className={`sticky top-0 hidden h-screen shrink-0 flex-col border-r border-border/70 bg-bg-card/95 transition-[width] duration-200 md:flex ${collapsed ? "w-16" : "w-64"}`}>
        <div className={`flex min-h-[72px] items-center border-b border-border/70 px-4 ${collapsed ? "justify-center" : "justify-between gap-2"}`}>
          <Brand collapsed={collapsed} />
          {!collapsed && <CollapseButton collapsed={false} onClick={() => setCollapsed(true)} />}
        </div>
        {collapsed && <div className="flex justify-center pt-3"><CollapseButton collapsed onClick={() => setCollapsed(false)} /></div>}
        <Navigation pathname={pathname} collapsed={collapsed} onExpand={() => setCollapsed(false)} />
      </aside>
      {mobileOpen && (
        <div className="fixed inset-0 z-[110] md:hidden">
          <button type="button" aria-label="Close navigation menu" onClick={() => setMobileOpen(false)} className="absolute inset-0 h-full w-full bg-black/60" />
          <aside id="mobile-navigation" ref={mobilePanelRef} role="dialog" aria-modal="true" aria-label="Navigation menu" className="relative flex h-full w-72 max-w-[85vw] flex-col border-r border-border bg-bg-card shadow-lg">
            <div className="flex min-h-[72px] items-center justify-between border-b border-border/70 px-4">
              <Brand />
              <button type="button" onClick={() => setMobileOpen(false)} aria-label="Close navigation menu" className="grid h-9 w-9 place-items-center rounded-[var(--radius)] text-text-muted hover:bg-bg-hover hover:text-text"><X size={18} /></button>
            </div>
            <Navigation pathname={pathname} collapsed={false} onExpand={() => {}} onNavigate={() => setMobileOpen(false)} />
          </aside>
        </div>
      )}
    </>
  );
}

function CollapseButton({ collapsed, onClick }: { collapsed: boolean; onClick: () => void }) {
  const label = collapsed ? "Expand navigation" : "Collapse navigation";
  return (
    <button type="button" onClick={onClick} aria-label={label} title={label} className="grid h-8 w-8 shrink-0 place-items-center rounded-[var(--radius)] text-text-muted hover:bg-bg-hover hover:text-text">
      {collapsed ? <PanelLeftOpen size={18} /> : <PanelLeftClose size={18} />}
    </button>
  );
}

function Navigation({ pathname, collapsed, onExpand, onNavigate }: { pathname: string; collapsed: boolean; onExpand: () => void; onNavigate?: () => void }) {
  const [openSections, setOpenSections] = useState<Record<string, boolean>>({});
  const [prevPath, setPrevPath] = useState(pathname);
  if (prevPath !== pathname) {
    setPrevPath(pathname);
    setOpenSections({});
  }

  function section(section: Section) {
    const active = section.active(pathname);
    const open = openSections[section.label] ?? active;
    const Icon = section.icon;
    return (
      <div key={section.label}>
        <button
          type="button"
          title={collapsed ? section.label : undefined}
          aria-label={section.label}
          aria-expanded={!collapsed && open}
          onClick={() => {
            if (collapsed) {
              onExpand();
              setOpenSections((current) => ({ ...current, [section.label]: true }));
            } else {
              setOpenSections((current) => ({ ...current, [section.label]: !open }));
            }
          }}
          className={`${navItem(active)} ${collapsed ? "justify-center" : ""}`}
        >
          <Icon size={17} className="shrink-0" />
          {!collapsed && <><span className="flex-1">{section.label}</span><ChevronDown size={15} className={`transition-transform ${open ? "rotate-180" : ""}`} /></>}
        </button>
        {!collapsed && open && (
          <div className="ml-5 mt-1 space-y-0.5 border-l border-border pl-2">
            {section.items.map(({ href, label, icon: ItemIcon }) => {
              const itemActive = isActive(pathname, href, href === "/symbols");
              return (
                <Link key={href} href={href} onClick={onNavigate} aria-current={itemActive ? "page" : undefined} className={navItem(itemActive)}>
                  <ItemIcon size={15} className="shrink-0" /> {label}
                </Link>
              );
            })}
          </div>
        )}
      </div>
    );
  }

  function link(href: string, label: string, Icon: LucideIcon, active: boolean) {
    return (
      <Link href={href} onClick={onNavigate} title={collapsed ? label : undefined} aria-label={label} aria-current={active ? "page" : undefined} className={`${navItem(active)} ${collapsed ? "justify-center" : ""}`}>
        <Icon size={17} className="shrink-0" /> {!collapsed && label}
      </Link>
    );
  }

  return (
    <nav aria-label="Main navigation" className="min-h-0 flex-1 overflow-y-auto px-2 py-4">
      <div className="space-y-1">
        {collapsed ? (
          <button type="button" title="Search symbol" aria-label="Search symbol" onClick={onExpand} className={`${navItem(false)} justify-center`}><Search size={17} /></button>
        ) : <div className="px-1 pb-3"><SymbolSearch onNavigate={onNavigate} /></div>}
        {link("/dashboard", "Agents HQ", LayoutDashboard, pathname === "/" || isActive(pathname, "/dashboard"))}
        {section(SECTIONS[0])}
        {link("/economics", "Economics", Banknote, isActive(pathname, "/economics"))}
        {link("/chat", "Chat", MessageSquare, isActive(pathname, "/chat", true))}
        {section(SECTIONS[1])}
        {section(SECTIONS[2])}
      </div>
    </nav>
  );
}

type Suggestion = { symbol: string; display_name: string };

function SymbolSearch({ onNavigate }: { onNavigate?: () => void }) {
  const router = useRouter();
  const listId = useId();
  const [q, setQ] = useState("");
  const [all, setAll] = useState<Suggestion[] | null>(null);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const boxRef = useRef<HTMLDivElement>(null);

  async function ensureLoaded() {
    if (all !== null) return;
    try {
      const res = await fetch("/api/symbols/overview");
      const data: SymbolsOverview = await res.json();
      setAll((data.rows ?? []).map((r) => ({ symbol: r.symbol, display_name: r.display_name ?? "" })));
    } catch {
      setAll([]);
    }
  }

  useEffect(() => {
    function onClick(e: MouseEvent) {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) setOpen(false);
    }
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, []);

  const query = q.trim().toUpperCase();
  const matches = query
    ? (all ?? []).filter((s) => s.symbol.toUpperCase().includes(query) || s.display_name.toUpperCase().includes(query))
      .sort((a, b) => Number(!a.symbol.toUpperCase().startsWith(query)) - Number(!b.symbol.toUpperCase().startsWith(query)) || a.symbol.localeCompare(b.symbol))
      .slice(0, 8)
    : [];

  function go(sym: string) {
    const s = sym.trim().toUpperCase();
    if (!s) return;
    setOpen(false);
    setQ("");
    onNavigate?.();
    router.push(`/symbols/${encodeURIComponent(s)}`);
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setOpen(true);
      setActive((i) => Math.min(i + 1, Math.max(matches.length - 1, 0)));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => Math.max(i - 1, 0));
    } else if (e.key === "Enter") {
      e.preventDefault();
      go(matches[active]?.symbol ?? query);
    } else if (e.key === "Escape") {
      setOpen(false);
    }
  }

  return (
    <div ref={boxRef} className="relative">
      <input
        value={q}
        onChange={(e) => { setQ(e.target.value); setOpen(true); setActive(0); }}
        onFocus={() => { ensureLoaded(); if (q) setOpen(true); }}
        onKeyDown={onKeyDown}
        placeholder="🔍 Search symbol…"
        autoComplete="off"
        spellCheck={false}
        aria-label="Search symbol"
        role="combobox"
        aria-expanded={open && matches.length > 0}
        aria-controls={listId}
        className="w-full rounded-[var(--radius-pill)] border border-border bg-bg-input px-3.5 py-1.5 text-[0.9rem] text-text placeholder:text-text-muted focus:border-accent-blue focus:outline-none"
      />
      {open && query && matches.length > 0 && (
        <ul id={listId} role="listbox" className="absolute left-0 right-0 z-[120] mt-2 max-h-80 overflow-auto rounded-[var(--radius)] border border-border bg-bg-card py-1 shadow-lg">
          {matches.map((m, i) => (
            <li key={m.symbol} role="option" aria-selected={i === active}>
              <button type="button" onMouseEnter={() => setActive(i)} onClick={() => go(m.symbol)} className={`flex w-full items-center justify-between gap-3 px-4 py-2 text-left text-sm ${i === active ? "bg-bg-hover" : ""}`}>
                <span className="font-mono font-semibold text-text">{m.symbol}</span>
                {m.display_name && <span className="truncate text-xs text-text-muted">{m.display_name}</span>}
              </button>
            </li>
          ))}
        </ul>
      )}
      {open && query && matches.length === 0 && all !== null && (
        <div className="absolute left-0 right-0 z-[120] mt-2 rounded-[var(--radius)] border border-border bg-bg-card px-4 py-2 text-sm text-text-muted shadow-lg">
          No matches. Press Enter to open “{query}”.
        </div>
      )}
    </div>
  );
}
