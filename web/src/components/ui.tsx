import type { ButtonHTMLAttributes, ReactNode } from "react";

type Variant = "primary" | "ghost" | "outline";

const VARIANTS: Record<Variant, string> = {
  primary: "bg-accent text-on-accent hover:opacity-90",
  outline: "border border-line bg-bg hover:bg-panel",
  ghost: "hover:bg-panel",
};

export function Button({
  variant = "outline",
  className = "",
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant }) {
  return (
    <button
      type="button"
      className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-[13px] leading-6 whitespace-nowrap transition disabled:opacity-40 ${VARIANTS[variant]} ${className}`}
      {...props}
    />
  );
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
      className={`rounded-full border px-2.5 text-[13px] leading-6 transition ${
        active ? "border-accent bg-accent-soft text-accent" : "border-line text-muted hover:text-fg"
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
      className={`shrink-0 self-start rounded px-1.5 text-[12px] leading-5 ${
        lead ? "bg-lead-soft text-lead" : "bg-accent-soft text-accent"
      }`}
    >
      {source}
    </span>
  );
}
