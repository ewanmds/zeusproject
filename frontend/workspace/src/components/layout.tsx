import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { LayoutGroup } from "motion/react";
import * as m from "motion/react-m";
import { Icon } from "../icons";
import { nav } from "../config";
import { useI18n } from "../i18n";
import type { View } from "../types";

// Magic UI dock with a shared selection surface and stable link hit areas.
export function NavDock({ view, active, onNavigate, preload }: {
  view: View;
  active: number;
  onNavigate: (view: View, moveFocus: boolean) => void;
  preload: (view: View) => void;
}) {
  const { t } = useI18n();
  const labels: Record<string, string> = {
    run: t("nav.run"),
    sessions: t("nav.sessions"),
    performance: t("nav.performance"),
    account: t("nav.account"),
  };
  return (
    <nav
      className="nav layro-dock"
      aria-label="Navigation principale"
      data-layro="magicuidesign/dock"
    >
      <LayoutGroup id="workspace-navigation">
        {nav.map((item) => (
          <a
            key={item.id}
            href={"#" + item.id}
            className={view === item.id ? "active" : ""}
            aria-current={view === item.id ? "page" : undefined}
            onPointerEnter={() => preload(item.id)}
            onFocus={() => preload(item.id)}
            onClick={(event) => {
              if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              onNavigate(item.id, event.detail === 0);
            }}
          >
            {view === item.id && (
              <m.span
                aria-hidden="true"
                className="nav-current-surface"
                layoutId="current-page"
                initial={false}
                transition={{ type: "spring", duration: 0.24, bounce: 0 }}
              />
            )}
            <Icon name={item.icon} size={17} />
            <span>{labels[item.id] || item.name}</span>
            {item.id === "sessions" && active > 0 && (
              <span className="count">{active}</span>
            )}
          </a>
        ))}
      </LayoutGroup>
    </nav>
  );
}
// Layro: educlopez/animated-stepper - controlled, evidence-based completion.
export function SessionStepper({
  connected,
  ready,
}: {
  connected: boolean;
  ready: boolean;
}) {
  const current = !connected ? 0 : !ready ? 1 : 2;
  return (
    <ol
      className="session-steps"
      aria-label="Étapes du lancement"
      data-layro="educlopez/animated-stepper"
    >
      {["Wallet", "Autorisation", "Session"].map((label, index) => (
        <li
          className={
            index < current ? "done" : index === current ? "current" : ""
          }
          aria-current={index === current ? "step" : undefined}
          key={label}
        >
          <span className="session-step-mark">
            {index < current ? <Icon name="check" size={11} /> : index + 1}
          </span>
          {label}
        </li>
      ))}
    </ol>
  );
}
// Layro: preetsuthar17/scroll-area — overflow edges and a keyboard-accessible region.
export function ScrollArea({
  children,
  label,
  className = "",
}: {
  children: ReactNode;
  label: string;
  className?: string;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const update = () => {
      const overflowing =
        el.scrollWidth > el.clientWidth + 1 ||
        el.scrollHeight > el.clientHeight + 1;
      el.tabIndex = overflowing ? 0 : -1;
      el.toggleAttribute(
        "data-more",
        el.scrollTop + el.clientHeight < el.scrollHeight - 1,
      );
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    el.addEventListener("scroll", update, { passive: true });
    return () => {
      observer.disconnect();
      el.removeEventListener("scroll", update);
    };
  }, []);
  return (
    <div
      ref={ref}
      role="region"
      aria-label={label}
      className={"scroll-area " + className}
      data-layro="preetsuthar17/scroll-area"
    >
      {children}
    </div>
  );
}
