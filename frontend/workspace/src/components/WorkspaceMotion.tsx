import { AnimatePresence, LazyMotion, MotionConfig, useReducedMotion } from "motion/react";
import * as m from "motion/react-m";
import type { ReactNode } from "react";
import type { View } from "../types";

const loadFeatures = () => import("./workspaceMotionFeatures").then(({ default: features }) => features);

export function WorkspaceMotion({ children }: { children: ReactNode }) {
  return (
    <MotionConfig reducedMotion="user">
      <LazyMotion features={loadFeatures} strict>{children}</LazyMotion>
    </MotionConfig>
  );
}

export function WorkspacePane({ view, children }: { view: View; children: ReactNode }) {
  const reduced = useReducedMotion();
  return (
    <AnimatePresence initial={false}>
      <m.div
        className="workspace-pane"
        data-workspace-view={view}
        key={view}
        initial={reduced ? false : { opacity: 0.78 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.19, ease: [0.22, 0.72, 0.24, 1] }}
      >
        {children}
      </m.div>
    </AnimatePresence>
  );
}
