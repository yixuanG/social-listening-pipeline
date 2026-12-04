import type { ButtonHTMLAttributes, ReactNode } from "react";

// 样式照shadcn-admin（MIT，Copyright (c) 2024 Sat Naing）的button、badge、tabs改写。
// 只拷样式，不引Radix：下拉框、弹窗这类组件在WorkBuddy的小面板里容易被裁切。

type Variant = "primary" | "ghost" | "outline";
type Size = "sm" | "md" | "icon";

const BASE =
  "inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-md text-[13px] font-medium transition-all outline-none disabled:pointer-events-none disabled:opacity-50 focus-visible:ring-[3px] focus-visible:ring-ring/50";

const VARIANTS: Record<Variant, string> = {
  primary: "bg-accent text-on-accent shadow-xs hover:bg-accent/90",
  outline: "border border-line bg-bg shadow-xs hover:bg-panel",
  ghost: "hover:bg-panel",
};

const SIZES: Record<Size, string> = {
  sm: "h-8 px-3",
  md: "h-9 px-4",
  icon: "size-8",
};

export function Button({
  variant = "outline",
  size = "sm",
  className = "",
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant; size?: Size }) {
  return <button type="button" className={`${BASE} ${VARIANTS[variant]} ${SIZES[size]} ${className}`} {...props} />;
}

export function Chip({
  active,
  children,
  onClick,
}: {
  active: boolean;
  children: ReactNode;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={`h-7 rounded-md border px-2.5 text-[12px] font-medium shadow-xs transition-all outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50 ${
        active ? "border-accent bg-accent text-on-accent" : "border-line bg-bg text-muted hover:bg-panel hover:text-fg"
      }`}
    >
      {children}
    </button>
  );
}

export function SourceTag({ source }: { source: string }) {
  const lead = source.includes("仅话题标签") || source === "评论";
  return (
    <span
      className={`inline-flex shrink-0 items-center self-start rounded-md px-1.5 text-[11px] leading-5 font-medium ${
        lead ? "bg-lead-soft text-lead" : "bg-panel text-fg"
      }`}
    >
      {source}
    </span>
  );
}

export function TabList({ children }: { children: ReactNode }) {
  return (
    <div role="tablist" className="inline-flex h-9 w-fit items-center rounded-lg bg-panel p-[3px] text-muted">
      {children}
    </div>
  );
}

export function TabButton({
  id,
  controls,
  selected,
  onClick,
  children,
}: {
  id: string;
  controls: string;
  selected: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      id={id}
      role="tab"
      aria-controls={controls}
      aria-selected={selected}
      onClick={onClick}
      className={`inline-flex h-full items-center rounded-md border px-2.5 text-[13px] font-medium whitespace-nowrap transition-all outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50 ${
        selected ? "border-line bg-bg text-fg shadow-sm" : "border-transparent hover:text-fg"
      }`}
    >
      {children}
    </button>
  );
}
