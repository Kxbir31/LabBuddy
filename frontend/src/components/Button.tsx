import React from "react";

type Variant = "primary" | "secondary" | "danger" | "ghost";
type Size = "sm" | "md" | "lg";

interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  fullWidth?: boolean;
}

const variantClasses: Record<Variant, string> = {
  primary:
    "bg-[var(--accent-primary)] text-[var(--bg-card)] hover:bg-[var(--accent-hover)] active:scale-[0.99] border border-transparent",
  secondary:
    "bg-[var(--bg-alt)] text-[var(--text-primary)] hover:bg-[#EAE3D8] active:scale-[0.99] border border-[var(--border-subtle)]",
  danger:
    "bg-[var(--status-abnormal-bg)] text-[var(--status-abnormal-text)] hover:bg-[#F3DFDA] active:scale-[0.99] border border-[#E5C2BA]",
  ghost:
    "bg-transparent text-[var(--text-secondary)] hover:bg-[var(--bg-alt)] hover:text-[var(--text-primary)] border border-transparent",
};

const sizeClasses: Record<Size, string> = {
  sm: "px-3 py-1.5 text-xs rounded-lg",
  md: "px-4 py-2 text-sm rounded-xl",
  lg: "px-5 py-2.5 text-sm rounded-xl",
};

export function Button({
  variant = "primary",
  size = "md",
  fullWidth = false,
  className = "",
  children,
  disabled,
  type = "button",
  ...rest
}: ButtonProps) {
  return (
    <button
      type={type}
      disabled={disabled}
      className={`inline-flex items-center justify-center gap-2 font-medium transition-colors duration-150 cursor-pointer disabled:opacity-55 disabled:cursor-not-allowed ${variantClasses[variant]} ${sizeClasses[size]} ${fullWidth ? "w-full" : ""} ${className}`}
      {...rest}
    >
      {children}
    </button>
  );
}
